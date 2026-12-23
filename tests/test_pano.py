import json
import sqlite3

import pytest

from app.admin.multi_scrobbler import report
from ms_stage_pull import validate, stage_records
from ms_sync import approve, classify, eligibility
from scripts.ms_preview import classify as preview


def phone(uid="phone"):
    payload = {"data": {"artists": [{"name": "Flight trial"}],
                        "track": {"name": "Test 0"}, "duration": 210,
                        "playDate": "2026-12-17T15:55:20.000Z"},
               "meta": {"parsedFrom": "ingress", "seenAt": "2026-12-18T15:55:20.831Z"}}
    return preview((uid, "pano", 1797522920000, json.dumps(payload)))


def test_delayed_phone_export_and_repeat(tmp_path):
    r = phone()
    assert r["uts"] == 1797522920 and r["listened"] is None
    export = tmp_path / "input"
    export.write_text("\n".join(map(json.dumps, [r, phone("retry")])))
    records = validate(export, "pano hold-pano 2")
    path = tmp_path / "history.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE scrobble(id,artist,track,uts,source)")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError, match="hold-pano"):
            approve(db, records, "phone")
        assert db.execute("SELECT count(*) FROM scrobble").fetchone()[0] == 0
    for _ in range(2):
        stage_records(path, records)
    data = report(tmp_path / "ms_stage.sqlite", "pano", "", 1)
    assert data["total"] == 2
    assert data["cards"]["Pano"]["held"] == data["cards"]["Pano"]["retries"] == 1
    assert data["cards"]["All"]["compared"] == 0
    assert data["rows"][0]["play"]["received"] == r["received"]


def test_phone_cannot_claim_spotify_match():
    r = phone()
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE scrobble(id,artist,track,uts,source)")
        db.execute("INSERT INTO scrobble VALUES(1,'Flight trial','Test 0',?,'lastfm')", (r["uts"],))
        spotify = dict(r, uid="s", source="spotify", status="candidate", method="player",
                       listened=200, album="Offline")
        result = list(classify(db, {"phone": r, "s": spotify}))
        assert [state for _, state, _ in result] == ["hold-pano", "likely-match"]
        assert json.loads(result[0][2])[0][1] == 0
    assert eligibility(dict(r, status="candidate", method="player", listened=200)) == "invalid"
