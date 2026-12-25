import sqlite3

import pytest

from app.services.migrations.reindex_scrobble_identity import ensure_scrobble_identity_index
from ms_sync import approve, classify, eligibility, read_export


def play(**changes):
    return dict(dict(uid="a", source="spotify", method="player", status="candidate",
                     artist="The Beatles", album="Help! (Remastered 2009)",
                     track="Ticket To Ride - Remastered 2009", uts=1700000000,
                     played_ms=1700000000999, duration=190, listened=95), **changes)


@pytest.fixture
def db(app):
    conn = sqlite3.connect(app.config["DATABASE_PATH"])
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    ensure_scrobble_identity_index(conn)
    conn.execute("""INSERT INTO scrobble(artist,album,track,uts)
                    VALUES ('Other','Album','Song',1700001000)""")
    conn.commit()
    yield conn
    conn.close()


@pytest.mark.parametrize("changes,status", [
    ({"method": "backlog"}, "hold-backlog"),
    ({"duration": 30}, "below-threshold"),
    ({"listened": 94.99}, "below-threshold"),
    ({"duration": 600, "listened": 240}, "candidate"),
    ({"uts": 1700000001}, "invalid"),
    ({"listened": float("nan")}, "invalid"),
    ({"status": "unmatched"}, "invalid"),
])
def test_export_guards(changes, status):
    assert eligibility(play(**changes)) == status


@pytest.mark.parametrize("source,delta,status", [
    ("spotify", -5, "likely-match"), ("spotify", 5, "likely-match"),
    ("spotify", 6, "review-time"), ("plex", 230, "likely-match"),
    ("plex", 250, "likely-match"), ("plex", 251, "review-time"),
])
def test_offsets_and_punctuation(db, source, delta, status):
    r = play(source=source, duration=600, listened=240, track="It’s  Me (Live)")
    db.execute("INSERT INTO scrobble(artist,album,track,uts) VALUES (?,?,?,?)",
               ("the beatles", "Help!", "It's Me - LIVE", r["uts"] + delta))
    assert next(classify(db, {"a": r}))[1] == status


def test_remaster_and_competing_claims(db):
    db.execute("""INSERT INTO scrobble(artist,album,track,uts)
                  VALUES ('The Beatles','Help!','Ticket to Ride',1700000000)""")
    assert next(classify(db, {"a": play()}))[1] == "review-remaster"
    assert [s for _, s, _ in classify(db, {"a": play(), "b": play(uid="b")})] == [
        "ambiguous", "ambiguous"]


def test_repeat_and_entity_reuse(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        ident = approve(db, {"a": play()}, "a")
    row = db.execute("SELECT * FROM scrobble WHERE id=?", (ident,)).fetchone()
    assert (row["track"], row["album"], row["source"], row["uts"]) == (
        "Ticket to Ride", "Help!", "spotify", 1700000000)
    later = play(uts=1699999000, played_ms=1699999000123)
    with db:
        db.execute("BEGIN IMMEDIATE")
        assert approve(db, {"a": later}, "a") is None
        second = approve(db, {"b": dict(later, uid="b")}, "b")
    other = db.execute("SELECT * FROM scrobble WHERE id=?", (second,)).fetchone()
    for key in ("artist_id", "album_id", "track_id"):
        assert row[key] == other[key] is not None
    assert db.execute("SELECT count(*) FROM ms_receipt").fetchone()[0] == 2


def test_receipt_failure_rolls_back_play_and_entities(db):
    db.executescript("""
        CREATE TABLE ms_receipt(uid TEXT PRIMARY KEY, scrobble_id INTEGER UNIQUE);
        CREATE TRIGGER reject BEFORE INSERT ON ms_receipt
        BEGIN SELECT RAISE(ABORT, 'receipt failed'); END;
    """)
    with pytest.raises(sqlite3.IntegrityError, match="receipt failed"), db:
        db.execute("BEGIN IMMEDIATE")
        approve(db, {"a": play()}, "a")
    assert db.execute("SELECT count(*) FROM scrobble").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM artist").fetchone()[0] == 0


def test_duplicate_export(tmp_path):
    path = tmp_path / "export"
    path.write_text('{"uid":"same"}\n' * 2)
    with pytest.raises(ValueError, match="repeated UID"):
        read_export(path)


def test_staged_cli_requires_unchanged_payload(db, tmp_path, monkeypatch):
    import json
    import sys
    from ms_sync import main

    export = tmp_path / "plays.jsonl"
    export.write_text(json.dumps(play()))
    path = str(tmp_path / "trial.sqlite")
    with sqlite3.connect(path) as trial_db:
        db.backup(trial_db)
    args = ["ms_sync.py", str(export), "--db", path]
    monkeypatch.setattr(sys, "argv", args + ["--stage"])
    main()
    monkeypatch.setattr(sys, "argv", args + ["--commit", "a"])
    export.write_text(json.dumps(play(album="Changed")))
    with pytest.raises(SystemExit):
        main()
    export.write_text(json.dumps(play()))
    main()
    main()
    assert trial_db.execute("SELECT count(*) FROM scrobble").fetchone()[0] == 2
    assert len(list(tmp_path.glob("*.bak"))) == 1
    trial_db.close()


def test_mangled_polish_title_is_held_before_approval(db):
    r = play(artist="Armia", track="W Kamieñ Zaklêci")
    db.execute("INSERT INTO scrobble(artist,album,track,uts) VALUES (?,?,?,?)",
               ("Armia", "Album", "W kamień zaklęci", r["uts"]))
    assert next(classify(db, {"a": r}))[1] == "review-nearby"
    with pytest.raises(ValueError, match="review-nearby"):
        approve(db, {"a": r}, "a")


@pytest.mark.parametrize("failure", ["ssh", "truncated", "skipped", "bad-json"])
def test_failed_pull_preserves_last_export(tmp_path, monkeypatch, failure):
    import json
    import subprocess
    from ms_stage_pull import pull

    latest = tmp_path / "latest.jsonl"
    latest.write_text("previous")
    def fake_run(command, stdout, **kwargs):
        stdout.write(b"{" if failure == "bad-json" else json.dumps(play()).encode())
        if failure == "ssh":
            raise subprocess.CalledProcessError(255, command)
        summary = "spotify candidate 2" if failure == "truncated" else "spotify invalid 1"
        return subprocess.CompletedProcess(command, 0, stderr=summary)

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        pull(tmp_path / "history.sqlite", tmp_path)
    assert latest.read_text() == "previous"
    assert not (tmp_path / "ms_stage.sqlite").exists()


def test_missing_plex_play_preserves_start_and_replays_once(db):
    records = {"a": play(source="plex", duration=600, listened=240)}
    with db:
        db.execute("BEGIN IMMEDIATE")
        ident = approve(db, records, "a")
    row = db.execute("SELECT source,uts FROM scrobble WHERE id=?", (ident,)).fetchone()
    assert tuple(row) == ("plex", records["a"]["played_ms"] // 1000)
    with db:
        db.execute("BEGIN IMMEDIATE")
        assert approve(db, records, "a") is None
    assert db.execute("SELECT count(*) FROM scrobble WHERE source='plex'").fetchone()[0] == 1


def test_independent_batch(db):
    from ms_batch import import_batch
    t = play()["uts"]
    def shifted(uid, offset, **kwargs):
        return play(uid=uid, uts=t+offset, played_ms=(t+offset)*1000, **kwargs)
    records = {r["uid"]: r for r in [
        shifted("old", -1), play(), shifted("alias", 20, track="Ticket to Ride"),
        shifted("next", 100, track="Help!"), shifted("repeat", 250),
        shifted("later", 450), shifted("back", 50, method="backlog")]}
    def run(limit=50):
        return import_batch(db, records, since=t, observed=t+800, limit=limit)
    assert run(1)["inserted"] == 1
    assert run() == {"historical": 1, "replayed": 1, "review-repeat": 1,
                     "inserted": 2, "pending": 1, "hold-backlog": 1}
    assert run()["replayed"] == 3
    assert db.execute("SELECT count(*) FROM ms_receipt").fetchone()[0] == 3


def test_interrupted_batch(db, monkeypatch):
    import ms_batch
    t = play()["uts"]
    records = {"a": play(), "b": play(uid="b", uts=t+200, played_ms=(t+200)*1000)}
    original = ms_batch.insert_play

    def interrupt(conn, record):
        ident = original(conn, record)
        if record["uid"] == "b":
            raise RuntimeError("interrupted")
        return ident

    monkeypatch.setattr(ms_batch, "insert_play", interrupt)
    with pytest.raises(RuntimeError, match="interrupted"):
        ms_batch.import_batch(db, records, since=t, observed=t+900)
    assert db.execute("SELECT count(*) FROM scrobble").fetchone()[0] == 1
    monkeypatch.setattr(ms_batch, "insert_play", original)
    assert ms_batch.import_batch(db, records, since=t, observed=t+900)["inserted"] == 2


def test_jellyfin_hybrid_sync(db):
    from app.db.entities import Resolver
    from app.services.ingest import RawScrobble, ingest_scrobble
    from app.services.sync_lastfm import get_last_uts
    from ms_batch import import_batch

    t = play()["uts"]
    records = {"j": play(uid="j", source="jellyfin"), "a": play(),
               "p": play(uid="p", source="plex"), "phone": play(uid="phone", source="pano")}
    db.execute("UPDATE scrobble SET source='lastfm',uts=?", (t-1000,))
    db.commit()

    def run():
        return import_batch(db, records, since=t, observed=t+800, jellyfin_only=True)

    assert run() == {"inserted": 1}
    assert get_last_uts(db) == t-1000
    for offset in (0, -10, 30, 200):
        raw = RawScrobble(artist_name="The Beatles", track_name="Ticket to Ride",
                          album_name="Help!", uts=t+offset, source="lastfm")
        result = ingest_scrobble(db, Resolver(db), raw, commit=True,
                                 run_album_autocorrect=False, run_track_validation=False)
        assert result.inserted == (offset == 200)
    assert run() == {"replayed": 1}
    assert db.execute("SELECT count(*) FROM scrobble WHERE source='jellyfin'").fetchone()[0] == 1
