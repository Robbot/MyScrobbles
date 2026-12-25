import json
import sqlite3

from app.admin.multi_scrobbler import report
from ms_batch import import_batch
from ms_stage_pull import stage_records, validate
from scripts.ms_preview import classify


def test_jellyfin_stages_without_import(tmp_path):
    payload = {"data": {"artists": [{"name": "Artist"}], "album": {"name": "Album"},
                        "track": {"name": "Song"}, "duration": 210, "listenedFor": 190,
                        "playDate": "2026-12-17T15:55:20.000Z"},
               "meta": {"parsedFrom": "player"}}
    play = classify(("j", "jellyfin", 1797522920000, json.dumps(payload)))
    export = tmp_path / "input"
    export.write_text(json.dumps(play))
    records = validate(export, "jellyfin candidate 1")
    path = tmp_path / "history.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE scrobble(id,artist,track,uts,source)")
        counts = import_batch(db, records, since=1, observed=play["uts"] + 600)
        assert counts["hold-jellyfin"] == 1
        assert not db.execute("SELECT * FROM scrobble").fetchall()
    stage_records(path, records)
    data = report(tmp_path / "ms_stage.sqlite", "jellyfin", "", 1)
    assert data["cards"]["Jellyfin"]["held"] == 1
    assert data["rows"][0]["state"] == "hold-jellyfin"
