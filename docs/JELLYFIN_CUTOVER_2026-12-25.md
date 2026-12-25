# Jellyfin production cutover and Last.fm forwarding

25 December 2026 · All times UTC

Jellyfin is the first source feeding MyScrobbles independently of Last.fm.
Multi-Scrobbler 0.21.7 now also sends Jellyfin plays to Last.fm. Losing
Last.fm history access will not interrupt the direct Jellyfin import.
The remaining migration target is 10 January, ahead of the reported
18 January 2027 API deadline. The effect on write access is still unconfirmed.

| Source | MyScrobbles ingestion | Multi-Scrobbler to Last.fm |
| --- | --- | --- |
| Jellyfin | Direct production import every five minutes | Enabled |
| Spotify | Last.fm sync plus independent observation | Excluded |
| Plex | Last.fm sync plus independent observation | Excluded |
| Pano | Observe submissions only in Multi-Scrobbler | Excluded |

## Why the change was needed

The 24 December mobile session produced seven pairs in local history.
Last.fm cleanup retained one per pair, matching Pano to the second. Pano
delivered all seven together nearly three hours later. The second timestamps
were 7–157 seconds later. The Jellyfin Last.fm plugin was a plausible second
sender, but the submitting client was not proven. The user removed that
plugin. We did not delete the extra local rows. Keep the plugin off to avoid
another submission path. No MusicBrainz or ListenBrainz settings were changed.

## Deployment and verification

- Verified Jellyfin 12.4.0 from the Docker container and authenticated the
  configured account. Native Jellyfin polling began at 14:33. The user
  allowlist contains only the intended listener. Mobile playback was observed.
- Deployed the read-only exporter in scripts/ms_preview.py. Added Jellyfin
  validation, staging, nearby history, a dashboard filter and import counts.
  The default pull still stages only. The general batch and single-play
  approval paths keep Jellyfin on hold.
- Created a private SQLite backup at
  `files/backups/pre_jellyfin_20261225_151343.sqlite` on the application host.
  Rehearsed six inserts on a copy. Replay inserted zero. Checked all 207,837
  existing scrobbles against the backup after deployment. No differences,
  foreign key violations or SQLite quick check errors were found.
- Installed the [systemd drop-in](../systemd/jellyfin-import.conf) for the
  existing user timer. Production recovered six plays at 15:14. The next
  observation showed six imported and one waiting. Normal title cleaning
  still applies, including removal of some version labels. The original
  tags remain available in staging.
- Moved Docker source settings from Compose environment files to the private
  `config/config.json`. Saved the previous Compose file and database in
  `before-lastfm-routing/` on the Docker host. Verified initialization of
  all four sources and their routes after recreation. Only Jellyfin targets
  client ID `jellyfinLastfm`. The others target `stagingOnly`, deliberately
  unmatched. Do not assign that ID or name to a real client. An empty client
  list would send to all clients. Check this when adding sources.
- The operator configured the HTTPS proxy. The public callback
  `/lastfm/callback` redirects to `/api/lastfm/callback`. Both must preserve
  query parameters. The dashboard, login and auth API must be reachable on
  the same HTTPS hostname from the LAN. Sign in there before starting client
  authorization. A session on the private IP does not carry over. The Pano
  validation endpoint remained reachable. External dashboard denial was
  not independently tested.
- Last.fm initialized at 16:00:51 and accepted four queued Jellyfin plays
  by 16:00:56. At 16:05 the regular Last.fm sync inserted zero and reconciled
  zero. The subsequent API check found each of those four timestamps once.
  All 12 Jellyfin plays had local receipts. Eight earlier plays were absent
  from Last.fm. No manual backfill was performed.

## Operating the hybrid importer

The fixed lower bound is 14:40 UTC (1798209600). Only validated Jellyfin
player events longer than 30 seconds qualify. Require half the duration or
240 seconds listened, whichever comes first, plus a five-minute safety delay
from that threshold before import. Each batch writes at most 50 new plays.
A transaction commits each batch with its UID receipts. Replays check the
stored source and time. Close timestamps, unresolved nearby history and
possible repeats can hold a play for review.

The Last.fm cursor now follows Last.fm rows only. A later Last.fm submission
with matching canonical artist and track IDs within 30 seconds preserves
the Jellyfin row and receipt. Different IDs or wider offsets can escape
this guard. Check the reverse arrival order too. A Last.fm row arriving
first can hold the direct import for review.

Use the admin Multi-Scrobbler page and the following checks on the app host.

```bash
systemctl --user status myscrobbles-stage.timer
journalctl --user -u myscrobbles-stage.service -n 30
sqlite3 -readonly files/lastfmstats.sqlite "SELECT source,count(*) FROM scrobble JOIN ms_receipt ON scrobble.id=ms_receipt.scrobble_id GROUP BY source"
```

To stop only local imports, move the drop-in out of the service directory
and reload the user manager as described in the [plan](MULTI_SCROBBLER_PLAN.md).
To pause outbound submissions, disable the Last.fm client separately.
Preserve receipts and newer plays. Keep all credentials, session files,
live configurations, backups and exports outside Git.

## Follow-up

1. Check a fresh post-authorization play on both sides, including arrival
   order, mobile Pano overlap, desktop playback and an intentional repeat.
2. Review the eight local-only plays and the seven older local duplicate
   candidates separately before any backfill or deletion.
3. Verify external dashboard restrictions. Review normalization of live
   versions and monitor the five-minute timer and daily Last.fm gap check.
4. Rehearse Plex next. Resolve Spotify repeat detection, backlog timing and
   Pano retry handling. Audit startup and metadata API dependencies before
   retiring the Last.fm jobs. Do not enable the general importer in parallel.
