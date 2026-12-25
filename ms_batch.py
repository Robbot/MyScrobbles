"""Transactional import of validated Multi-Scrobbler player records."""
from collections import Counter
import sqlite3

from ms_sync import eligibility, insert_play


def import_batch(db, records, *, since, observed, delay=300, limit=50, jellyfin_only=False):
    """Own the transaction. Only consider plays starting at or after cutover."""
    if db.in_transaction or since <= 0 or delay < 0 or limit < 1:
        raise ValueError("Invalid batch parameters or active transaction")
    counts = Counter()
    candidates = []
    for uid, play in records.items():
        if not uid or uid != play["uid"]:
            raise ValueError("UID mismatch")
        if jellyfin_only and play["source"] != "jellyfin":
            continue
        status = eligibility(play)
        if jellyfin_only and status == "hold-jellyfin":
            # eligibility has already checked source, player, timestamp and duration.
            status = "candidate"
        if status != "candidate":
            counts[status] += 1
        elif play["uts"] < since:
            counts["historical"] += 1
        elif play["uts"] + min(240, play["duration"] / 2) + delay > observed:
            counts["pending"] += 1
        else:
            candidates.append(play)

    db.execute("PRAGMA foreign_keys=ON")
    db.row_factory = sqlite3.Row
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS ms_receipt(
            uid TEXT PRIMARY KEY, scrobble_id INTEGER UNIQUE NOT NULL)""")
        for play in sorted(candidates, key=lambda p: (p["uts"], p["uid"])):
            uid, t = play["uid"], play["uts"]
            receipt = db.execute("""SELECT s.uts,s.source FROM ms_receipt r
                LEFT JOIN scrobble s ON s.id=r.scrobble_id WHERE r.uid=?""", (uid,)).fetchone()
            if receipt:
                if tuple(receipt) != (t, play["source"]):
                    raise ValueError(f"Inconsistent receipt for {uid}")
                counts["replayed"] += 1
                continue
            if counts["inserted"] >= limit:
                counts["deferred"] += 1
                continue
            # Legacy plays can carry different tags and Plex completion offsets.
            if db.execute("""SELECT 1 FROM scrobble s WHERE uts BETWEEN ? AND ?
                    AND (abs(uts-?) <= 5 OR track_id IS NULL OR (? = 0 AND NOT EXISTS
                         (SELECT 1 FROM ms_receipt WHERE scrobble_id=s.id))) LIMIT 1""",
                          (t-300, t+300, t, jellyfin_only)).fetchone():
                counts["review-nearby"] += 1
                continue
            db.execute("SAVEPOINT candidate")
            ident = insert_play(db, play)
            # Compare resolved identities so aliases cannot evade duplicate checks.
            # A repeat after the listening threshold can be a separate play.
            if db.execute("""SELECT 1 FROM scrobble s JOIN scrobble n ON n.id=?
                    WHERE s.uts BETWEEN ? AND ? AND s.id<>n.id AND s.track_id=n.track_id
                    AND (s.source<>n.source OR abs(s.uts-n.uts) < ?) LIMIT 1""",
                          (ident, t-300, t+300, min(240, play["duration"]/2))).fetchone():
                db.execute("ROLLBACK TO candidate")
                counts["review-repeat"] += 1
            else:
                db.execute("INSERT INTO ms_receipt VALUES (?,?)", (uid, ident))
                counts["inserted"] += 1
            db.execute("RELEASE candidate")
        db.execute("DROP TRIGGER IF EXISTS temp.ms_block_update")
    return counts
