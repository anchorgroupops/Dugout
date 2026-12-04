"""Game-day freshness on /api/health, separate from the 48h ops check."""
import json
from datetime import datetime, timedelta

import pytest

import sync_daemon as sd


@pytest.fixture
def flask_app():
    sd.app.config["TESTING"] = True
    return sd.app


def _client(flask_app, monkeypatch, sharks):
    monkeypatch.setattr(sd, "SHARKS_DIR", sharks)
    return flask_app.test_client()


def _health(flask_app, monkeypatch, sharks):
    return _client(flask_app, monkeypatch, sharks).get("/api/health").get_json()


def test_content_stamp_not_enriched_mtime(flask_app, monkeypatch, tmp_path):
    """A cycle rewrites team_enriched.json without new GameChanger data."""
    changed = datetime.now(sd.ET) - timedelta(hours=30)
    (tmp_path / "team_enriched.json").write_text("{}")
    (tmp_path / "swot_analysis.json").write_text("{}")
    (tmp_path / "lineups.json").write_text("{}")
    (tmp_path / "team.json").write_text(json.dumps({
        "roster": [{"first": "Ada"}],
        "last_updated": changed.isoformat(),
    }))
    data = _health(flask_app, monkeypatch, tmp_path)
    assert data["sources"]["team"]["stale"] is False
    assert "team" not in data["stale_sources"]
    assert data["gc_data_changed_at"] == changed.isoformat()
    assert data["sources"]["team"]["content_updated"] == changed.isoformat()
    assert data["gc_data_age_hours"] > sd.GAME_DAY_STALE_HOURS
    assert data["gc_data_age_hours"] < sd.OPS_STALE_HOURS
    assert data["game_day_stale"] is True
    assert data["game_day_stale_hours"] == 24


def test_recent_ingest_is_fresh_for_game_day(flask_app, monkeypatch, tmp_path):
    changed = datetime.now(sd.ET) - timedelta(hours=6)
    (tmp_path / "team.json").write_text(json.dumps({"last_updated": changed.isoformat()}))
    (tmp_path / "team_enriched.json").write_text("{}")
    data = _health(flask_app, monkeypatch, tmp_path)
    assert data["game_day_stale"] is False
    assert data["sources"]["team"]["stale"] is False
    assert data["sync"] == {"ok": None, "at": None}
    assert data["swot"] == {"ok": None, "at": None}


def test_missing_or_bad_team_json_is_not_current(flask_app, monkeypatch, tmp_path):
    data = _health(flask_app, monkeypatch, tmp_path)
    assert data["gc_data_changed_at"] is None
    assert data["game_day_stale"] is True
    assert "team" in data["stale_sources"]

    (tmp_path / "team.json").write_text("{not json")
    data = _health(flask_app, monkeypatch, tmp_path)
    assert data["gc_data_changed_at"] is None
    assert data["game_day_stale"] is True

    (tmp_path / "team.json").write_text(json.dumps({"last_updated": 12}))
    data = _health(flask_app, monkeypatch, tmp_path)
    assert data["gc_data_changed_at"] is None
    assert data["game_day_stale"] is True


def test_old_mtime_still_fails_the_48h_ops_check(flask_app, monkeypatch, tmp_path):
    import os
    path = tmp_path / "team_enriched.json"
    path.write_text("{}")
    old = path.stat().st_mtime - (3 * 24 * 3600)
    os.utime(path, (old, old))
    (tmp_path / "team.json").write_text(json.dumps({
        "last_updated": datetime.now(sd.ET).isoformat(),
    }))
    data = _health(flask_app, monkeypatch, tmp_path)
    assert data["sources"]["team"]["stale"] is True
    assert "team" in data["stale_sources"]
    assert data["game_day_stale"] is False


def test_run_status_reports_sync_and_swot(flask_app, monkeypatch, tmp_path):
    monkeypatch.setattr(sd, "SHARKS_DIR", tmp_path)
    sd._record_run_result("swot", False)
    sd._record_run_result("sync", True)
    saved = json.loads((tmp_path / "run_status.json").read_text())
    assert saved["swot"]["ok"] is False
    assert saved["sync"]["ok"] is True
    assert "T" in saved["sync"]["at"]
    data = _health(flask_app, monkeypatch, tmp_path)
    assert data["sync"]["ok"] is True
    assert data["swot"]["ok"] is False
    assert data["swot"]["at"] == saved["swot"]["at"]


def test_malformed_run_status_does_not_break_health(flask_app, monkeypatch, tmp_path):
    (tmp_path / "run_status.json").write_text('{"sync": "nope", "swot": []}')
    data = _health(flask_app, monkeypatch, tmp_path)
    assert data["sync"] == {"ok": None, "at": None}
    assert data["swot"] == {"ok": None, "at": None}


def test_record_ignores_unknown_kind(monkeypatch, tmp_path):
    monkeypatch.setattr(sd, "SHARKS_DIR", tmp_path)
    sd._record_run_result("deploy", True)
    assert not (tmp_path / "run_status.json").exists()
