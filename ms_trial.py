"""Replay unmatched Multi-Scrobbler plays on a disposable in-memory SQLite backup."""
import argparse
import hashlib
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from ms_sync import approve, classify, read_export


def history(db, last_id):
    digest = hashlib.sha256()
    for row in db.execute("SELECT * FROM scrobble WHERE id <= ? ORDER BY id", (last_id,)):
        digest.update(repr(tuple(row)).encode())
    return digest.digest()


def trial(path, records):
    with closing(sqlite3.connect(":memory:")) as db:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as src:
            src.backup(db)
        db.execute("PRAGMA foreign_keys=ON")
        before, last = db.execute("SELECT count(*), coalesce(max(id),0) FROM scrobble").fetchone()
        original = history(db, last)
        entities = ("artist", "album", "track")
        existing = {k: {row[0] for row in db.execute(f"SELECT {k}_id FROM {k}")}
                    for k in entities}
        results = list(classify(db, records))
        print(Counter((records[u]["source"], s) for u, s, _ in results))
        targets = [u for u, s, _ in results if s == "unmatched"]
        for uid in targets:
            with db:
                db.execute("BEGIN IMMEDIATE")
                ident = approve(db, records, uid)
                row = db.execute("""SELECT artist, album, track, artist_id, album_id, track_id,
                                    uts, source FROM scrobble WHERE id=?""", (ident,)).fetchone()
                if row[6:] != (records[uid]["uts"], records[uid]["source"]):
                    raise RuntimeError("Playback start or source changed")
                print(uid, row[:3], row[6:], {k: (v, "reused" if v in existing[k] else "new")
                                             for k, v in zip(entities, row[3:6])})
        changes = db.total_changes
        with db:
            db.execute("BEGIN IMMEDIATE")
            for uid in targets:
                if approve(db, records, uid) is not None:
                    raise RuntimeError("Repeat inserted a play")
        after = db.execute("SELECT count(*) FROM scrobble").fetchone()[0]
        if db.total_changes != changes or after != before + len(targets) or history(db, last) != original:
            raise RuntimeError("Replay or history invariant failed")
        print(f"{before} -> {after}, historical rows unchanged, replay writes 0")


def batch_trial(path, records, since, observed):
    """Simulate stopping Last.fm at the boundary on a disposable snapshot."""
    from ms_batch import import_batch

    with closing(sqlite3.connect(":memory:")) as db:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as src:
            src.backup(db)
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            removed = db.execute("DELETE FROM scrobble WHERE source='lastfm' AND uts>=?",
                                 (since,)).rowcount
        last = db.execute("SELECT coalesce(max(id),0) FROM scrobble").fetchone()[0]
        original = history(db, last)
        options = dict(since=since, observed=observed, limit=len(records))
        first = import_batch(db, records, **options)
        replay = import_batch(db, records, **options)
        if replay["inserted"] or history(db, last) != original:
            raise RuntimeError("Replay or historical integrity check failed")
        print("Last.fm rows withheld on copy", removed)
        print("Batch", first)
        print("Replay", replay)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path)
    parser.add_argument("--db", type=Path, default=Path("files/lastfmstats.sqlite"))
    parser.add_argument("--simulate-since", type=int, help="Unix cutover time on copy only")
    args = parser.parse_args()
    if args.simulate_since is None:
        trial(args.db, read_export(args.export))
    else:
        batch_trial(args.db, read_export(args.export), args.simulate_since,
                    int(args.export.stat().st_mtime))
