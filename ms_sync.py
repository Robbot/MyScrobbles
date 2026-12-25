"""Run from project root. Compare an ms_preview JSONL export, stage or approve one UID."""
import argparse
import json
import math
import os
import re
import sqlite3
import unicodedata
from collections import Counter
from pathlib import Path
from datetime import datetime, timezone

def norm(s):
    return ' '.join(unicodedata.normalize('NFC', s).casefold().replace('’',"'").replace('‘',"'").split())

def version(s):
    return re.sub(r' [(]([^()]+)[)]$',r' - \1',norm(s))

def base(s):
    return re.sub(r' - (?:\d{4} )?remaster(?:ed)?(?: \d{4})?$','',version(s))

def read_export(path):
    records = {}
    with path.open(encoding="utf8") as lines:
        for line in lines:
            r = json.loads(line)
            uid = r["uid"]
            if not isinstance(uid, str) or not uid.strip() or uid in records:
                raise ValueError("Missing or repeated UID")
            records[uid] = r
    if not records:
        raise ValueError("Empty export")
    return records


def eligibility(r):
    if r["source"] == "pano":
        if (r.get("method") == "ingress" and r.get("status") == "hold-pano"
                and type(r.get("played_ms")) is int and type(r.get("uts")) is int
                and 0 < r["uts"] == r["played_ms"] // 1000
                and all(isinstance(r.get(k), str) and r[k].strip() for k in ("artist", "track"))):
            return "hold-pano"
        return "invalid"
    if r["method"] == "backlog":
        return "hold-backlog"
    if r["status"] != "candidate":
        return r["status"] if r["status"] in ("hold-backlog", "below-threshold") else "invalid"
    if (r["method"] != "player" or r["source"] not in ("plex", "spotify", "jellyfin")
            or any(not isinstance(r.get(k), str) or not r[k].strip()
                   for k in ("artist", "album", "track"))
            or type(r.get("played_ms")) is not int or type(r.get("uts")) is not int
            or not 0 < r["uts"] == r["played_ms"] // 1000
            or any(type(r.get(k)) not in (int, float) or not math.isfinite(r[k])
                   for k in ("duration", "listened"))):
        return "invalid"
    if r["duration"] <= 30 or r["listened"] < min(240, r["duration"] / 2):
        return "below-threshold"
    return "hold-jellyfin" if r["source"] == "jellyfin" else "candidate"


def nearby_conflicts(db, r):
    # Apply the same conservative guard to staging and approval. A source
    # encoding error can hide a duplicate from the normal title comparison.
    t = r["uts"]
    return [(ident, ts - t, title, source)
            for ident, ts, artist, title, source in db.execute(
                "SELECT id,uts,artist,track,source FROM scrobble WHERE uts BETWEEN ? AND ?",
                (t - 600, t + 600))
            if abs(ts - t) <= 5 or norm(artist) == norm(r["artist"])]


def classify(db, records):
    statuses = {uid: eligibility(r) for uid, r in records.items()}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ms_receipt'").fetchone():
        for uid in records:
            if db.execute("SELECT 1 FROM ms_receipt WHERE uid=?", (uid,)).fetchone():
                statuses[uid] = "imported"
    # Pano can resend the same play under different UIDs. Keep both for
    # inspection without changing claims for Spotify and Plex.
    pano_seen = set()
    for uid, r in records.items():
        if statuses[uid] == "hold-pano":
            key = (r["uts"], norm(r["artist"]), norm(r["track"]))
            if key in pano_seen:
                statuses[uid] = "pano-retry"
            pano_seen.add(key)
    claims=Counter()
    all_hits={}
    latest=db.execute("SELECT max(uts) FROM scrobble WHERE source='lastfm'").fetchone()[0]
    for uid,r in records.items():
        if statuses[uid]!='candidate':
            continue
        t=r['uts']
        hits=[]
        for i,ts,a,b,src in db.execute('SELECT id,uts,artist,track,source FROM scrobble WHERE uts BETWEEN ? AND ?', (t-300,t+300)):
            if norm(a)==norm(r['artist']) and base(b)==base(r['track']):
                hits.append((i,ts-t,b,src))
                claims[i]+=1
        all_hits[uid]=hits
    for uid,r in records.items():
        hits=all_hits.get(uid,[])
        status=statuses[uid]
        if status in ("hold-pano", "pano-retry", "hold-jellyfin"):
            hits = nearby_conflicts(db, r)
        if status=='candidate':
            if not hits:
                hits = nearby_conflicts(db, r)
                if hits:
                    status = "review-nearby"
                else:
                    status = "pending" if latest is None or latest < r["uts"] + 300 else "unmatched"
            elif len(hits)>1 or claims[hits[0][0]]>1:
                status='ambiguous'
            else:
                i,d,b,src=hits[0]
                plex=r['source']=='plex'
                expected=min(r['duration']/2,240) if plex else 0
                if src!='lastfm':
                    status='existing-other'
                elif version(b)!=version(r['track']):
                    status='review-remaster'
                elif abs(d-expected)>(10 if plex else 5):
                    status='review-time'
                else:
                    status='likely-match'
        yield uid,status,json.dumps(hits,ensure_ascii=False)

def approve(db, records, uid):
    """Recheck under the caller's write lock. Roll back on any exception."""
    if not db.in_transaction or not db.execute("PRAGMA foreign_keys").fetchone()[0]:
        raise ValueError("Requires a transaction with foreign keys enabled")
    status = {u: s for u, s, _ in classify(db, records)}[uid]
    if status == "imported":
        return None
    if status != "unmatched":
        raise ValueError(f"Cannot approve {status}")
    r = records[uid]
    if uid != r["uid"]:
        raise ValueError("UID mismatch")
    db.execute("""CREATE TABLE IF NOT EXISTS ms_receipt(
        uid TEXT PRIMARY KEY, scrobble_id INTEGER UNIQUE NOT NULL)""")
    ident = insert_play(db, r)
    db.execute("INSERT INTO ms_receipt VALUES (?,?)", (uid, ident))
    return ident


def insert_play(db, r):
    from app.db.entities import get_resolver
    from app.services.ingest import RawScrobble, ingest_scrobble
    t = r["uts"]
    db.row_factory=sqlite3.Row
    db.execute("""CREATE TEMP TRIGGER IF NOT EXISTS ms_block_update BEFORE UPDATE ON main.scrobble
                BEGIN SELECT RAISE(ABORT,'Existing scrobble update blocked'); END""")
    raw=RawScrobble(artist_name=r['artist'],track_name=r['track'],album_name=r['album'],uts=t,source=r['source'])
    # The optional heuristic opens the live DB and mismatch notifications
    # commit the caller's transaction. Keep exact mappings and resolution local.
    outcome = ingest_scrobble(db, get_resolver(db), raw, commit=False,
                              run_album_autocorrect=False, run_track_validation=False)
    rows=db.execute('SELECT id,artist_id,album_id,track_id FROM scrobble WHERE uts=? AND source=?',(t,r['source'])).fetchall()
    if not outcome.inserted or len(rows)!=1 or None in tuple(rows[0]):
        raise ValueError('New fully resolved play required')
    return rows[0][0]

def observe_statuses(st, results):
    """Record initial sightings and changes only, in the staging transaction."""
    st.execute("""CREATE TABLE IF NOT EXISTS ms_observation(
        id INTEGER PRIMARY KEY, uid TEXT NOT NULL, observed INTEGER NOT NULL,
        status TEXT NOT NULL)""")
    st.execute("""CREATE INDEX IF NOT EXISTS ms_observation_uid
                  ON ms_observation(uid, id)""")
    now = int(datetime.now(timezone.utc).timestamp())
    st.executemany("""INSERT INTO ms_observation(uid, observed, status)
        SELECT :uid, :now, :status WHERE :status IS NOT (
          SELECT status FROM ms_observation WHERE uid=:uid ORDER BY id DESC LIMIT 1
        )""", ({"uid": uid, "status": state, "now": now} for uid, state, _ in results))


def stage_results(path, records, results):
    stage = path.with_name("ms_stage.sqlite")
    if stage.is_symlink() or (stage.exists() and stage.samefile(path)):
        raise ValueError("Stage must be separate")
    with sqlite3.connect(stage) as st:
        st.execute('BEGIN IMMEDIATE')
        st.execute('CREATE TABLE IF NOT EXISTS ms_stage(uid TEXT PRIMARY KEY,payload TEXT,status TEXT,hits TEXT)')
        results = list(results)
        observe_statuses(st, results)
        st.executemany('INSERT INTO ms_stage VALUES(?,?,?,?) ON CONFLICT(uid) DO UPDATE SET payload=excluded.payload,status=excluded.status,hits=excluded.hits',
                       [(u,json.dumps(records[u]),s,h) for u,s,h in results])
    return stage


def run():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('export',type=Path)
    p.add_argument('--db',type=Path,default=Path('files/lastfmstats.sqlite'))
    mode=p.add_mutually_exclusive_group()
    mode.add_argument('--dry-run',action='store_true')
    mode.add_argument('--stage',action='store_true')
    mode.add_argument('--commit',metavar='UID')
    args=p.parse_args()
    records = read_export(args.export)
    path=args.db.resolve()
    write=args.commit is not None
    db=sqlite3.connect(path.as_uri()+('?mode=rw' if write else '?mode=ro'),uri=True)
    db.execute("PRAGMA foreign_keys=ON")
    stage=path.with_name('ms_stage.sqlite')
    if stage.exists() and stage.samefile(path): p.error('Stage must be separate')
    if write:
        if args.commit not in records: p.error('Unknown UID')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ms_receipt'").fetchone():
            if db.execute("SELECT 1 FROM ms_receipt WHERE uid=?", (args.commit,)).fetchone():
                db.close()
                print("Already imported")
                return
        with sqlite3.connect(stage.as_uri()+'?mode=ro',uri=True) as st:
            old=st.execute('SELECT payload,status FROM ms_stage WHERE uid=?',(args.commit,)).fetchone()
        if not old or old[1]!='unmatched' or json.loads(old[0])!=records[args.commit]:
            p.error('Requires unchanged staged unmatched UID')
        backup=path.with_name(path.name+'.'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')+'.bak')
        with sqlite3.connect(backup) as dest: db.backup(dest)
        print('Backup',backup)
    with db:
        db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        if write:
            ident = approve(db, records, args.commit)
        else:
            results = list(classify(db, records))
    db.close()
    if write:
        print("Already imported" if ident is None else f"Inserted {ident}")
        return
    if args.stage:
        stage_results(path, records, results)
        print('Staged',stage)
    for u,s,h in results:
        r=records[u]
        if s not in ('likely-match','hold-backlog','below-threshold'):
            print(u,s,r['artist'],r['track'],r['album'],h)
    for k,n in sorted(Counter((records[u]['source'],s) for u,s,h in results).items()):
        print(*k,n)

def main():
    old_umask = os.umask(0o077)
    try:
        run()
    finally:
        os.umask(old_umask)


if __name__=='__main__':
    main()
