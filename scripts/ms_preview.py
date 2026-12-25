"""Read-only Multi-Scrobbler preview. Optionally pipe JSON lines to a Lab host."""
import argparse, datetime, json, sqlite3, sys
from pathlib import Path
from collections import Counter

def classify(row):
    uid, source, ms, payload = row
    obj = json.loads(payload)
    d, meta = obj['data'], obj['meta']
    method = meta.get('parsedFrom')
    stamp = datetime.datetime.fromisoformat(d['playDate'].replace('Z','+00:00'))
    if stamp.tzinfo is None or not isinstance(ms,(int,float)) or ms <= 0:
        raise ValueError('invalid timestamp')
    artist, title = d['artists'][0]['name'], d['track']['name']
    duration, listened = d.get('duration'), d.get('listenedFor')
    if source == "pano":
        # Ingress has no reliable listenedFor. Preserve the submitted timestamp
        # and receipt time independently and never manufacture eligibility.
        valid = method == "ingress" and abs(stamp.timestamp()*1000-ms) <= 1000
        return dict(uid=uid, source=source, method=method,
                    status="hold-pano" if valid else "check-time",
                    played_ms=ms, uts=int(ms // 1000) if valid else None,
                    artist=artist, track=title, album=(d.get("album") or {}).get("name"),
                    duration=duration, listened=listened, received=meta.get("seenAt"))
    if method == 'backlog':
        status = 'hold-backlog'
    elif method != 'player' or not artist or not title:
        status = 'review'
    elif abs(stamp.timestamp()*1000-ms) > 1000:
        status = 'check-time'
    elif not duration or duration <= 0 or listened is None or listened < 0:
        status = 'check-duration'
    elif duration <= 30 or listened < min(duration/2,240):
        status = 'below-threshold'
    else:
        status = 'candidate'
    return dict(uid=uid,source=source,method=method,status=status,
                played_ms=ms,uts=int(ms//1000) if status=='candidate' else None,
                artist=artist,track=title,album=(d.get('album') or {}).get('name'),
                duration=duration,listened=listened)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database',nargs='?',default='config/ms.db')
    parser.add_argument('--jsonl',action='store_true',help='emit all rows as JSON lines')
    args=parser.parse_args()
    db=sqlite3.connect(Path(args.database).resolve().as_uri()+'?mode=ro',uri=True)
    counts=Counter()
    for i,row in enumerate(db.execute("""SELECT p.uid,
        CASE WHEN c.type='endpointlz' THEN 'pano' ELSE c.type END,p.playedAt,p.play
        FROM plays p JOIN components c ON c.id=p.componentId
        WHERE c.mode='source' AND p.state='discovered' AND (c.type IN ('spotify','plex','jellyfin')
        OR (c.type='endpointlz' AND c.uid='pano'))
        ORDER BY p.playedAt DESC,p.id DESC""")):
        try:
            r=classify(row)
        except (ValueError,TypeError,KeyError,IndexError,AttributeError,OverflowError) as exc:
            print('Invalid row',row[0],exc,file=sys.stderr)
            counts[row[1],'invalid']+=1
            continue
        counts[r['source'],r['status']]+=1
        if args.jsonl:
            print(json.dumps(r,allow_nan=False))
        elif i<20:
            utc=datetime.datetime.fromtimestamp(r['played_ms']/1000,datetime.timezone.utc)
            print(f"{utc:%F %T} UTC {r['source']:8} {r['status']:16} {r['artist']} — {r['track']}")
    db.close()
    for (source,status),n in sorted(counts.items()):
        print(source,status,n,file=sys.stderr)
if __name__=='__main__':
    main()
