"""Read-only views of Multi-Scrobbler staging and successful export snapshots."""
from collections import Counter
from contextlib import closing
import json
import os
import sqlite3
import subprocess
import time

REVIEW = {"review-time", "review-remaster", "review-nearby", "ambiguous", "existing-other"}
COMPARED = REVIEW | {"likely-match", "unmatched"}
PAGE_SIZE = 50


def timer_state():
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show", "myscrobbles-stage.timer", "-p", "ActiveState",
             "--value"], timeout=2, capture_output=True, text=True,
            env={**os.environ, "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"})
        return result.stdout.strip() if result.returncode == 0 else "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def summary(counts):
    compared = sum(counts[s] for s in COMPARED)
    matched = counts["likely-match"]
    return dict(total=sum(counts.values()), imported=counts["imported"], compared=compared, matched=matched,
                held=counts["hold-pano"] + counts["hold-jellyfin"], retries=counts["pano-retry"], invalid=counts["invalid"],
                rate=f"{matched / compared:.1%}" if compared else "—",
                review=sum(counts[s] for s in REVIEW), missing=counts["unmatched"],
                pending=counts["pending"], backlog=counts["hold-backlog"])


def observation_report(db):
    """Report each UID once, even if a match disappears and returns."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ms_observation'").fetchone():
        return None
    started, oldest = db.execute("""
        SELECT (SELECT min(observed) FROM ms_observation),
               (SELECT min(json_extract(payload,'$.uts')) FROM ms_stage
                WHERE status='pending')""").fetchone()
    later = db.execute("""
        WITH first_match AS (
            SELECT uid, min(id) AS match_id FROM ms_observation
            WHERE status='likely-match' GROUP BY uid
        ), waiting AS (
            SELECT o.uid, min(o.observed) AS since,
                   max(o.status='unmatched') AS was_missing
            FROM ms_observation o JOIN first_match f ON f.uid=o.uid
            WHERE o.id < f.match_id AND o.status IN ('pending','unmatched')
            GROUP BY o.uid
        )
        SELECT count(*), coalesce(sum(w.was_missing),0), max(m.observed-w.since)
        FROM waiting w JOIN first_match f ON f.uid=w.uid
        JOIN ms_observation m ON m.id=f.match_id""").fetchone()
    return dict(started=started, oldest=oldest, later=later[0], missing=later[1],
                longest=later[2])


def report(path, source, status, page):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("BEGIN")
        groups = db.execute("""SELECT json_extract(payload,'$.source'), status, count(*)
                               FROM ms_stage GROUP BY 1,2""").fetchall()
        counts = {name: Counter() for name in ("Spotify", "Plex", "Pano", "Jellyfin", "All")}
        for name, state, n in groups:
            counts[name.capitalize()][state] += n
            counts["All"][state] += n

        observations = observation_report(db)
        daily = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='ms_daily'").fetchone():
            for day, stamp, runs, raw in db.execute(
                    "SELECT day,completed,runs,counts FROM ms_daily ORDER BY day DESC LIMIT 30"):
                totals = Counter()
                for name, state, n in json.loads(raw):
                    totals[state] += n
                daily.append(dict(day=day, stamp=stamp, runs=runs, **summary(totals)))
        age = (int(time.time()) - daily[0]["stamp"]) if daily else None

        where = " WHERE 1=1"
        params = []
        if source:
            where += " AND json_extract(payload,'$.source')=?"
            params.append(source)
        if status:
            where += " AND status=?"
            params.append(status)
        total = db.execute("SELECT count(*) FROM ms_stage" + where, params).fetchone()[0]
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(page, pages)
        rows = []
        for uid, payload, state, hits in db.execute(
                "SELECT uid,payload,status,hits FROM ms_stage" + where +
                " ORDER BY json_extract(payload,'$.played_ms') DESC,uid LIMIT ? OFFSET ?",
                [*params, PAGE_SIZE, (page - 1) * PAGE_SIZE]):
            play = json.loads(payload)
            expected = None
            if play["source"] not in ("pano", "jellyfin") and play.get("uts") and play.get("duration"):
                expected = min(play["duration"] / 2, 240) if play["source"] == "plex" else 0
            history = db.execute(
                "SELECT observed,status FROM ms_observation WHERE uid=? ORDER BY id",
                (uid,)).fetchall() if observations else []
            rows.append(dict(uid=uid, play=play, state=state, hits=json.loads(hits), history=history,
                             expected=expected))
    return dict(observations=observations, cards={name: summary(c) for name, c in counts.items()},
                statuses=sorted(counts["All"].items()), daily=daily, age=age,
                rows=rows, total=total, page=page, pages=pages)
