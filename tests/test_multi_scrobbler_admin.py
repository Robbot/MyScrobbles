from collections import Counter
import sqlite3

import pytest

from ms_stage_pull import record_success
from ms_sync import stage_results

URL = "/admin/multi-scrobbler"


@pytest.fixture
def stage(app, tmp_path, monkeypatch):
    history = tmp_path / "history.sqlite"
    history.touch()
    app.config["DATABASE_PATH"] = str(history)
    monkeypatch.setattr("app.admin.routes.get_unread_count", lambda: 0)
    monkeypatch.setattr("app.admin.multi_scrobbler.timer_state", lambda: "active")
    return tmp_path / "ms_stage.sqlite"


def test_restricted_and_read_only(client, stage):
    assert client.get(URL, environ_base={"REMOTE_ADDR": "203.0.113.1"}).status_code == 403
    assert client.post(URL).status_code == 405
    assert b"unavailable" in client.get(URL).data
    assert not stage.exists()


def test_daily_snapshot_and_details(client, stage, monkeypatch):
    play = dict(source="plex", artist="<band>", track="Song", duration=600,
                listened=280, uts=1700000000, played_ms=1700000000000)
    records = {"a": play, "b": dict(play, source="spotify", track="Other"),
               "c": dict(play, uts=None, method="backlog")}
    stage_results(stage.with_name("history.sqlite"), records,
                  [("a", "likely-match", '[[1,245,"Song","lastfm"]]'),
                   ("b", "unmatched", "[]"), ("c", "hold-backlog", "[]")])
    assert b"Waiting for the first" in client.get(URL).data
    counts = Counter({("plex", "likely-match"): 1})
    monkeypatch.setattr("ms_stage_pull.time.time", lambda: 1700000000)
    record_success(stage, counts)
    counts["spotify", "unmatched"] = 1
    record_success(stage, counts)
    monkeypatch.setattr("ms_stage_pull.time.time", lambda: 1700086400)
    record_success(stage, counts)
    with sqlite3.connect(stage) as db:
        assert db.execute("SELECT runs FROM ms_daily ORDER BY day").fetchall() == [(2,), (1,)]
    before = stage.read_bytes()
    page = client.get(URL + "?source=plex&status=likely-match").get_data(as_text=True)
    assert "50.0%" in page and "100.0%" in page
    assert "&lt;band&gt;" in page and "Other" not in page
    assert "+5.0 s from expected" in page and "Timer active" in page
    monkeypatch.setattr("ms_stage_pull.time.time", lambda: 1700087400)
    assert b"Staging is overdue" in client.get(URL).data
    assert stage.read_bytes() == before


def test_pagination_and_filters(client, stage):
    records = {str(i): dict(source="spotify", artist="Artist", track=f"Song{i}",
                            uts=None, played_ms=i, method="backlog") for i in range(51)}
    stage_results(stage.with_name("history.sqlite"), records,
                  [(uid, "hold-backlog", "[]") for uid in records])
    page = client.get(URL + "?page=2&status=hold-backlog").data
    assert b"Song0" in page and b"Song1" not in page and b"Page 2 of 2" in page
    assert b"No recordings" in client.get(URL + "?source=plex").data


def test_status_history_counts_only_first_later_match(stage, client):
    from app.admin.multi_scrobbler import report

    records = {u: dict(source="spotify", artist="Artist", track=u, uts=1700000000,
                       played_ms=1700000000000) for u in ("a", "b", "c")}

    def observe(*states):
        stage_results(stage.with_name("history.sqlite"), records,
                      [(uid, status, "[]") for uid, status in zip(records, states)])

    observe("pending", "unmatched", "likely-match")
    observe("pending", "unmatched", "likely-match")
    assert report(stage, "", "", 1)["observations"]["oldest"] == 1700000000
    observe("likely-match", "likely-match", "pending")
    observe("unmatched", "likely-match", "likely-match")
    observe("likely-match", "likely-match", "likely-match")
    result = report(stage, "", "", 1)
    assert result["observations"]["later"] == 2
    assert result["observations"]["missing"] == 1
    assert result["observations"]["oldest"] is None
    assert len(result["rows"][0]["history"]) == 4
    assert b"Observed classifications" in client.get(URL).data


def test_pre_observation_stage_remains_readable(stage, client):
    with sqlite3.connect(stage) as db:
        db.execute("CREATE TABLE ms_stage(uid TEXT,payload TEXT,status TEXT,hits TEXT)")
    assert b"Staged recordings" in client.get(URL).data
