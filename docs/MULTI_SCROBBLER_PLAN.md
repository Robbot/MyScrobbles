# Multi-Scrobbler integration plan

**18 December 2026 · Isolated trial passed · Next milestone: automated staging**

The goal is to make Multi-Scrobbler the primary source of Spotify and Plex listening history while preserving historical scrobbles, canonical entities, aliases and metadata corrections. Last.fm can eventually become an optional destination and metadata provider.

**Production remains unchanged.** The trial used a disposable SQLite copy. Last.fm synchronisation is still enabled. No timer has been installed and neither missing play has been imported into production.

## Current architecture

| Component | Location and role |
| --- | --- |
| Docker VM | Multi-Scrobbler stores plays in `~/multi-scrobbler/config/ms.db`. The remote `ms_preview.py` exporter still needs review. |
| Lab VM | Run the Flask project commands from `~/New-Last.FM-Project`. |
| Export | `/tmp/ms_export.jsonl` contains the 96-record sample used in this trial. |
| Production | `files/lastfmstats.sqlite` is the read-only reference for staging and trials. |
| Staging | `files/ms_stage.sqlite` stores each UID, payload, classification and matching history rows. |

The initial comparison scripts, `ms_compare.py` and `ms_audit.py`, predate the current Plex rules. Use `ms_sync.py` for current classifications and `ms_trial.py` for isolated ingestion.

## Matching and eligibility

- Convert Unix milliseconds to whole seconds with `played_ms // 1000`. Verify the exported `uts` agrees. Preserve playback start for new scrobbles.
- Accept player records from Spotify and Plex with a UID, artist, album and track. Reject duplicate UIDs within an export. Hold all backlog records until their timestamps are validated.
- Require duration greater than 30 seconds and listened time of at least `min(duration / 2, 240)` seconds.
- Normalise Unicode apostrophes, whitespace and case. Recognise equivalent version punctuation. Flag remaster differences for separate review.
- Search history within 300 seconds of playback start. Treat multiple hits or competing claims on one historical play as ambiguous. Flag hits from other sources separately.
- For Spotify, allow a Last.fm timestamp within 5 seconds of playback start. For Plex, allow 10 seconds either side of playback start plus `min(duration / 2, 240)` seconds. These offsets apply only to matching.
- With no hit, keep the record pending until the latest Last.fm timestamp reaches at least 300 seconds beyond playback start. This temporary dependency must be removed before cutover.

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

### 1. Automate staging only

- [ ] Review the remote exporter’s UID stability, timestamp semantics, export window and backlog handling. Confirm an overlap window covers interrupted runs.
- [ ] Fetch JSONL over restricted SSH into a private temporary file. Verify successful transfer and validate the complete export before atomically replacing the last good file.
- [ ] Add a systemd oneshot service and a five-minute timer. Prevent overlapping runs, set a timeout and log counts, failures and the last successful export time to the journal.
- [ ] Run `ms_sync.py` with `--stage` only. Keep production read-only and exclude `--commit` from the service.
- [ ] Test failed SSH transfers, truncated exports, duplicate UIDs, restarts and replay. Verify the last good export survives failures and production remains unchanged.

### 2. Observe both sources in parallel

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

The integration scripts and tests were untracked at trial time. Include the relevant source files and tests when publishing the implementation. Keep database files, listening-history exports, backups, credentials and SSH keys out of Git.
