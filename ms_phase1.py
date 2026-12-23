"""Read-only checks for source retention, phone submissions and possible resumes."""
import argparse
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from ms_sync import base, norm, read_export


def audit(db, stage, records, boundary):
    prior = {row[0] for row in stage.execute(
        "SELECT DISTINCT uid FROM ms_observation WHERE observed < ?", (boundary,))}
    print("Pre-start UIDs", len(prior), "absent from latest export", len(prior - records.keys()))
    phones = set()
    unmatched = {row[0] for row in stage.execute("SELECT uid FROM ms_stage WHERE status='unmatched'")}
    for uid, r in records.items():
        t = r.get("uts")
        if not t or (r["source"] != "pano" and uid not in unmatched):
            continue
        stamp = datetime.fromtimestamp(t, timezone.utc).isoformat()
        phone = r["source"] == "pano"
        rows = db.execute("SELECT uts,artist,track FROM scrobble WHERE uts BETWEEN ? AND ?",
                          (t, t) if phone else (t-21600, t-1))
        matches = [ts for ts, artist, track in rows if norm(artist) == norm(r["artist"])
                   and base(track) == base(r["track"])]
        if phone:
            key = t, norm(r["artist"]), base(r["track"])
            received = datetime.fromisoformat(r["received"].replace("Z", "+00:00"))
            lag = received.timestamp() - t
            print(stamp, r["track"], "exact-time matches", len(matches), "retry", key in phones,
                  "receipt lag (s)", round(lag, 1))
            phones.add(key)
        else:
            print(stamp, r["track"], "prior same title (s ago)",
                  t-max(matches) if matches else None, "listened (s)", r["listened"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=Path, default=Path("files"))
    parser.add_argument("--started", type=int, required=True, help="Container start, Unix seconds")
    args = parser.parse_args()
    root = args.files.resolve()
    records = read_export(root / "ms_exports/latest.jsonl")
    with closing(sqlite3.connect((root / "lastfmstats.sqlite").as_uri()+"?mode=ro", uri=True)) as db, \
            closing(sqlite3.connect((root / "ms_stage.sqlite").as_uri()+"?mode=ro", uri=True)) as stage:
        audit(db, stage, records, args.started)
