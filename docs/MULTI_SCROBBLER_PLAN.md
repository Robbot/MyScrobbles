# Multi-Scrobbler integration plan

**25 December 2026 · Jellyfin imports active · Other Multi-Scrobbler sources staged only**

See the [25 December deployment report](JELLYFIN_CUTOVER_2026-12-25.md) for forwarding, verification and outstanding work.

The five-minute user timer uses the optional systemd/jellyfin-import.conf drop-in
under ~/.config/systemd/user/myscrobbles-stage.service.d/. The fixed boundary
1798209600 is 14:40 UTC. Eligible Jellyfin player records wait until half the
duration (maximum 240 seconds) plus five minutes after the start. Imports and
UID receipts commit together. The dashboard refreshes after inserts. Review
held plays in the staging view and batch counts in the service journal.

Last.fm remains active for other sources. Its cursor uses only Last.fm rows.
A later Last.fm submission matching the Jellyfin artist and track IDs within
30 seconds preserves the direct play. Larger shifts and different track IDs
may need manual reconciliation. Pano remains observation only.

To pause direct ingestion, move only the jellyfin-import.conf drop-in outside
the service directory and run systemctl --user daemon-reload. Verify that
ExecStart has no import flags. Keep the staging timer and receipts intact.
Do not restore an old snapshot over intervening plays.

## Historical rehearsal notes (before Jellyfin cutover)

The goal is to make Multi-Scrobbler the primary source of Spotify and Plex listening history while preserving historical scrobbles, canonical entities, aliases and metadata corrections. Last.fm can eventually become an optional destination and metadata provider.

**Production remains unchanged.** The trial used a disposable SQLite copy. Last.fm synchronisation is still enabled. The five-minute timer writes only to staging and the private export directory. Neither missing play has been imported into production.

## 22 December 2026 batch rehearsal

Repeat the cutover simulation with the latest validated export. This opens the live
database read-only, withholds Last.fm rows from midnight UTC on the in-memory
copy, imports twice and verifies the retained history.

```bash
.venv/bin/python ms_trial.py files/ms_exports/latest.jsonl --simulate-since 1797897600
```

The 23:20 snapshot had 41 Last.fm plays in that window. The simulation inserted
33 Spotify plays with one pending and zero additional inserts on replay. Four
Annuszka plays had only backlog evidence. A backlog entry close to T'Pau's
China in Your Hand named a different song. Keep backlog and Pano on hold.
No Plex candidates fell in this window.

The timer still stages only. The optional writer in ms_stage_pull.py requires
`--import-since UNIX_SECONDS` with a fixed inclusive start. It uses only the
current validated export, waits until the listening threshold plus `--delay`
(default 300 seconds) has elapsed at pull start, and inserts up to `--limit`
(default 50) per transaction. Receipts commit with the plays. A successful
export does not guarantee every upstream listen was captured. Review the
batch output separately from the dashboard, which compares against Last.fm
before the batch runs. Deferred plays must remain in subsequent exports.

Do not run the general --import-since writer alongside Last.fm. Late Last.fm reconciliation is still
outstanding. Before a live switch, account for both recurring sync jobs, the
daily gap check and the manual admin sync action.

## Current architecture

| Component | Location and role |
| --- | --- |
| Docker VM | Multi-Scrobbler stores plays in `~/multi-scrobbler/config/ms.db`. The remote `ms_preview.py` exports all discovered Spotify and Plex source plays, including backlog records. |
| Lab VM | Run the Flask project commands from `~/MyScrobbles`. |
| Export | `/tmp/ms_export.jsonl` contains the 96-record sample used in this trial. |
| Production | `files/lastfmstats.sqlite` is the read-only reference for staging and trials. |
| Staging | `files/ms_stage.sqlite` stores each UID, payload, classification and matching history rows. |

Use `ms_sync.py` for current classifications and `ms_trial.py` for isolated ingestion.

## Matching and eligibility

- Convert Unix milliseconds to whole seconds with `played_ms // 1000`. Verify the exported `uts` agrees. Preserve playback start for new scrobbles.
- Accept player records from Spotify and Plex with a UID, artist, album and track. Reject duplicate UIDs within an export. Hold all backlog records until their timestamps are validated.
- Require duration greater than 30 seconds and listened time of at least `min(duration / 2, 240)` seconds.
- Normalise Unicode apostrophes, whitespace and case. Recognise equivalent version punctuation. Flag remaster differences for separate review.
- Search history within 300 seconds of playback start. Treat multiple hits or competing claims on one historical play as ambiguous. Flag hits from other sources separately.
- For Spotify, allow a Last.fm timestamp within 5 seconds of playback start. For Plex, allow 10 seconds either side of playback start plus `min(duration / 2, 240)` seconds. These offsets apply only to matching.
- If no title matches, flag any play within five seconds or the same artist within ten minutes as `review-nearby`. Otherwise keep the record pending until the latest Last.fm timestamp reaches at least 300 seconds beyond playback start. This temporary dependency must be removed before cutover.

## Trial evidence

The 18 December snapshot contained 178,715 Last.fm scrobbles and 28,834 CSV imports. The classifier reproduced the full staging breakdown.

| Classification | Plex | Spotify | Total |
| --- | ---: | ---: | ---: |
| Likely match | 29 | 8 | 37 |
| Review time | 2 | 1 | 3 |
| Review remaster | 0 | 2 | 2 |
| Below threshold | 1 | 0 | 1 |
| Unmatched | 0 | 2 | 2 |
| Hold backlog | 0 | 51 | 51 |
| **Total** | **32** | **64** | **96** |

Both unmatched Spotify plays resolved to existing entities. Times are UTC on 18 December 2026.

| Start | Artist | Canonical album | Canonical track | Artist ID | Album ID | Track ID |
| --- | --- | --- | --- | ---: | ---: | ---: |
| 13:34:02 | The Beatles | Help! | Ticket to Ride | 1273 | 168 | 575 |
| 10:18:44 | Led Zeppelin | In Through the out Door | All My Love | 743 | 1262 | 6318 |

The incoming titles were “Ticket To Ride - Remastered 2009” and “All My Love - Remaster”. The shared ingestion code removed the remaster suffixes and retained both original playback starts.

The in-memory copy grew from **207,549 to 207,551** scrobbles. A hash of all original scrobble rows stayed identical. Replaying both UIDs produced **zero writes**. The sample contained no unmatched Plex plays, so a new Plex insertion still needs a representative trial.

### Reproduce the checks

Run from the project root with a local export. Counts can change as Last.fm history advances.

```bash
.venv/bin/python ms_sync.py /tmp/ms_export.jsonl --dry-run
.venv/bin/python ms_trial.py /tmp/ms_export.jsonl
LASTFM_API_KEY=test-key LASTFM_USERNAME=test-user SECRET_KEY=test-secret \
  .venv/bin/python -m pytest --no-cov -q
```

The full suite passed 151 tests, including 18 in `tests/test_ms_sync.py` and 70 in `tests/test_scrobble_reconciliation.py`. Coverage includes matching boundaries, eligibility, punctuation, remaster review, competing claims, UID replay, entity reuse, receipt rollback and changed staged payloads.

## Ingestion safeguards and limitations

The importer uses `RawScrobble`, `ingest_scrobble()` and `get_resolver()` from the existing application. It retains exact metadata corrections, title cleaning, alias resolution, compilation handling and the existing uniqueness indexes.

Manual approval requires an unchanged staged unmatched payload. The importer takes a backup, rechecks classification under a write lock, enables foreign keys and blocks updates to existing scrobbles. It writes the play and its unique `ms_receipt` UID in one transaction. A receipt failure rolls back the play and newly created entities.

Two optional features are disabled for Multi-Scrobbler ingestion only.

| Option | Reason | Required change |
| --- | --- | --- |
| `run_album_autocorrect=False` | `app/services/validate_albums.py` opens the production path directly and can write quality issues independently. | Pass the caller’s connection through lookups and issue logging. |
| `run_track_validation=False` | `app/db/notifications.py` commits a supplied connection immediately. | Let the caller own the transaction and test rollback with a mismatch notification. |

## Rollout plan

### 1. Automated staging

- [x] Fetch JSONL over noninteractive SSH with strict host key checking. Check the per-source summary, reject skipped rows and duplicate UIDs, and atomically replace the last successful export.
- [x] Enable the five-minute user timer with lingering, an exclusive lock and a two-minute service timeout. The job opens listening history read-only and has no approval step.
- [x] Test failed transfers, truncated exports, repeated pulls and a scheduled run.
- [ ] Verify UID stability and export retention across a Docker restart or extended outage.

The Lab VM requires the SSH host alias `docker`, a trusted host key and unattended access to the existing remote command `cd ~/multi-scrobbler && python3 ms_preview.py --jsonl`. The exporter is managed separately on the Docker VM. Its JSONL output goes to stdout and its source, status and count summaries go to stderr.

To install on the Lab VM from `~/MyScrobbles` as the service user, run

```bash
install -d ~/.config/systemd/user
install -m 644 systemd/myscrobbles-stage.{service,timer} ~/.config/systemd/user/
loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now myscrobbles-stage.timer
systemctl --user start myscrobbles-stage.service
systemctl --user list-timers myscrobbles-stage.timer
journalctl --user -u myscrobbles-stage.service -n 20
```

To pause future pulls, run `systemctl --user disable --now myscrobbles-stage.timer`. The last validated export remains in `files/ms_exports/latest.jsonl`.

### 2. Observe both sources in parallel

- [x] Open **Admin → Multi-Scrobbler** at `/admin/multi-scrobbler` to check timer state, filter staged plays and inspect offsets. A warning appears after 15 minutes without a successful pull.
- [x] Store the last complete export summary per UTC day and the number of successful pulls in `ms_daily`. The dashboard shows up to 30 observation days. These snapshots overlap and must not be summed. The live cards count all retained staging UIDs, including older records absent from a later export.
- [ ] Keep Last.fm synchronisation active for a recommended minimum of seven days.
- [ ] Track match rates by source, Plex offset errors, late Last.fm arrivals, missing plays, review counts and oldest pending record.
- [ ] Inspect repeated tracks, consecutive same-artist plays, short tracks, skips and overlapping exports. Trial an eligible unmatched Plex play on a copy.
- [ ] Validate backlog timestamps independently. Keep uncertain records on hold.

### 3. Prepare controlled ingestion

- [ ] Replace the Last.fm timestamp dependency with a verified export completeness boundary and configurable delay. Test continued ingestion when Last.fm stops advancing.
- [ ] Reconcile late Last.fm arrivals against Multi-Scrobbler plays, including Plex offsets. Preserve playback start and prevent cross-source duplicates.
- [ ] Replace the ten-minute same-artist veto with canonical track-aware checks that distinguish genuine repeat listens.
- [ ] Make optional validation transaction-safe and test failure recovery. Keep ambiguous, remaster, timing and backlog cases out of automatic ingestion.
- [ ] Rehearse a batch import, replay, interrupted run and restore on a fresh copy. Report counts, historical integrity and unresolved cases before seeking production approval.

### 4. Switch the primary source

- [ ] After approval, back up production and start with a small monitored batch. Verify receipts, timestamps, entity IDs and counts before expanding.
- [ ] Confirm the Flask application can start and display history without mandatory Last.fm credentials. Review remaining API dependencies separately from listening-history ingestion.
- [ ] Retire the existing Last.fm ingestion schedule only after explicit approval and successful independent operation. Preserve all historical records.
- [ ] If anomalies appear, pause the new writer, retain staging and receipts, and reconcile affected UIDs before resuming. Account for intervening writes before any restore.

## Repository handoff

Keep database files, listening-history exports, backups, credentials and SSH keys out of Git.

## Phase 1 findings, 23 December 2026

All times UTC. The audit used source play records, Spotify inputs, container logs,
local history and a disposable history copy. Repeat the local comparison with
`.venv/bin/python ms_phase1.py --started 1797609467`. The time is the creation
of the current container. Use the actual new start time for future comparisons.
The local comparison cannot reconstruct listen ranges or source log decisions.

### Five gaps on 22 December

| Local start | Track | Source evidence |
| --- | --- | --- |
| 15:41:45 | China in Your Hand | 111.46 s tracked, below half. A later player session began halfway through and qualified. |
| 17:22:27 | Kansas | 71.14 s tracked, below half. A later 20.28 s session also failed. |
| 21:00:29 | Dream Attack | Player rejected as identical. Backlog at 21:05:47, 318 s later, duration 318.626 s. |
| 22:37:54 | The Perfect Kiss | Same rejection. Backlog at 22:42:43, 289 s later, duration 289.373 s. |
| 23:00:52 | Dream Attack | Same rejection. Backlog at 23:06:11, 319 s later, duration 318.626 s. |

The New Order player logs show new starts and transitions to the next song.
The source reported identical timestamps even though these starts were distinct.
Investigate the upstream comparison before switching. Spotify supplied the backlog
timestamps directly in played_at. Offsets for T'Pau and Kansas were 126 and 861 s.
Subtracting track duration universally would produce wrong starts. Keep automatic
backlog ingestion off. Logged time measures observed playback only.

### Six unmatched Spotify candidates

Each listen range started above zero and ended at track duration. All had an
earlier same-artist/title listen. These are possible resumptions, not proven
duplicates. Do not backfill them automatically or suppress every repeat.

| Track | Start position (s) | Tracked (s) | Earlier listen (s before) |
| --- | ---: | ---: | ---: |
| All My Love | 29.82 | 323.90 | 3069 |
| Ticket to Ride | 21.31 | 168.38 | 10970 |
| I Surrender | 108.56 | 133.33 | 1809 |
| No Destruction | 17.51 | 140.76 | 9084 |
| Rammstein | 115.41 | 152.34 | 1411 |
| China in Your Hand | 153.13 | 153.65 | 2351 |

### Validation

- All 14 Pano submissions had unique artist/title/start combinations and one
  exact-second local match each. Receipt lag was at least the threshold in every
  case. Two shared a receipt time. Lag cannot prove listening time. A delayed
  offline submission and retry are covered by synthetic tests only.
- The 18 December 15:57:47 container replacement preserved 123 of 123 previously
  observed UIDs. All 96 earlier sample records retained source, artist, title and
  played_ms under the same UID. This establishes persistence across replacement,
  without a new production restart. Long outages remain untested.
- On a copy with 22 December withheld, 41 eligible player records from the late
  evening snapshot imported using a simulated midnight boundary. Replay added
  zero. All the Way at 23:11:11 and 23:15:37 retained separate rows with track ID
  1789 despite ambiguous staging matches. This verifies downstream repeats only.
- Keep Last.fm ingestion active pending the upstream duplicate fix, a decision
  on Pano trust and testing recovery of delayed source data.
