"""Fetch the Docker preview and stage only complete exports. Writing history requires an explicit cutover timestamp."""
import argparse
from collections import Counter
import fcntl
import os
import json
import time
from pathlib import Path
import sqlite3
import subprocess
import tempfile

from ms_sync import read_export

REMOTE = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
          "-o", "ConnectTimeout=10", "docker",
          "cd ~/multi-scrobbler && python3 ms_preview.py --jsonl"]


def validate(path, summary):
    records = read_export(path)
    reported = {}
    for line in summary.splitlines():
        source, status, count = line.split()
        if (source not in ("spotify", "plex", "pano", "jellyfin") or status == "invalid"
                or (source, status) in reported):
            raise ValueError("Unexpected exporter diagnostics or skipped rows")
        reported[source, status] = int(count)
    if reported != Counter((r["source"], r["status"]) for r in records.values()):
        raise ValueError("Export counts differ from remote summary")
    return records


def pull(db, directory, *, since=None, jellyfin_since=None, delay=300, limit=50):
    if since is not None and jellyfin_since is not None:
        raise ValueError("Choose only one import mode")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "pull.lock").open("a") as lock, tempfile.TemporaryDirectory(dir=directory) as tmp:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = Path(tmp) / "latest.jsonl"
        observed = int(time.time())
        with path.open("xb") as out:
            result = subprocess.run(REMOTE, stdout=out, stderr=subprocess.PIPE,
                                    text=True, timeout=90, check=True)
        records = validate(path, result.stderr)
        counts = stage_records(db, records)
        path.replace(directory / "latest.jsonl")
        if since is not None or jellyfin_since is not None:
            from contextlib import closing
            from ms_batch import import_batch
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=rw", uri=True,
                                         timeout=30)) as conn:
                report = import_batch(conn, records, observed=observed,
                                      jellyfin_only=jellyfin_since is not None,
                                      since=since if jellyfin_since is None else jellyfin_since,
                                      delay=delay, limit=limit)
            print("Batch", sorted(report.items()))
            if report["inserted"]:
                # Refresh classifications against the newly committed receipts.
                counts = stage_records(db, records)
        record_success(db.resolve().with_name("ms_stage.sqlite"), counts)
        print("Staged", len(records), "records", sorted(counts.items()))


def record_success(stage, counts):
    """Keep the last complete export per UTC observation day, never sum repeated plays."""
    now = int(time.time())
    snapshot = [[source, status, n] for (source, status), n in counts.items()]
    with sqlite3.connect(stage.as_uri() + "?mode=rw", uri=True) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS ms_daily(
            day TEXT PRIMARY KEY, completed INTEGER NOT NULL,
            runs INTEGER NOT NULL, counts TEXT NOT NULL)""")
        conn.execute("""INSERT INTO ms_daily VALUES(date(?, 'unixepoch'), ?, 1, ?)
            ON CONFLICT(day) DO UPDATE SET completed=excluded.completed,
            runs=runs+1, counts=excluded.counts""", (now, now, json.dumps(snapshot)))


def stage_records(db, records):
    from ms_sync import classify, stage_results
    from contextlib import closing

    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        results = list(classify(conn, records))
    stage_results(db.resolve(), records, results)
    return Counter((records[u]["source"], s) for u, s, _ in results)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("files/lastfmstats.sqlite"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--jellyfin-since", type=int, help="Import only Jellyfin plays from this UTC Unix second")
    mode.add_argument("--import-since", type=int, help="Enable writes from this Unix second")
    parser.add_argument("--delay", type=int, default=300)
    parser.add_argument("--limit", type=int, default=50)
    args = parser.parse_args()
    pull(args.db, args.db.resolve().parent / "ms_exports",
         since=args.import_since, jellyfin_since=args.jellyfin_since, delay=args.delay, limit=args.limit)
