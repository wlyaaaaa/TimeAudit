import datetime as dt
import os
import subprocess
from unittest.mock import Mock

import pytest

import live_project_snapshot as live
from test_timeaudit_diagnostic_summary import aggregate_fixture


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "ROOT", tmp_path)
    live.write(tmp_path / "grafana_dashboards/board.json", dict(title="看板", uid="board", panels=[]))
    live.write(tmp_path / live.WEBSITE.replace("*", ""), {})
    viewer = tmp_path / live.VIEWER
    viewer.parent.mkdir()
    viewer.write_bytes(b"v1\n")

    def git(*args):
        subprocess.run([live.GIT, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "definitions")
    git("pack-refs", "--all")
    return git


def test_definition_cache_tracks_head_timestamp_and_dirty_content(repo, monkeypatch):
    viewer = live.ROOT / live.VIEWER
    processes = Mock(wraps=subprocess.Popen)
    monkeypatch.setattr(subprocess, "Popen", processes)

    def lookup():
        processes.reset_mock()
        return live.definition_dates(live.VIEWER, live.WEBSITE)

    dates = lookup()
    assert set(dates) == {live.VIEWER, live.WEBSITE, "grafana_dashboards/board.json"}
    assert processes.call_count == 1
    assert lookup() == dates and not processes.called
    repo("commit", "--allow-empty", "-qm", "new head")
    assert lookup() == dates and processes.call_count == 1
    stamp = viewer.stat().st_mtime_ns + 2_000_000_000
    os.utime(viewer, ns=(stamp, stamp))
    assert lookup() == dates and processes.call_count == 1
    viewer.write_bytes(b"v2\n")
    os.utime(viewer, ns=(stamp, stamp))
    assert lookup() == dates and processes.call_count == 1
    assert lookup() == dates and not processes.called


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("git", 4), subprocess.CalledProcessError(1, "git")])
def test_failed_history_leaves_only_dates_missing(repo, tmp_path, monkeypatch, error):
    cfg, out, owner = (tmp_path / name for name in ("cfg", "public", "owner"))
    live.write(cfg, dict(live_output=str(out), owner_output=str(owner), clipboard_db=str(tmp_path / "absent")))
    monkeypatch.setattr(live, "automatic_results", lambda: {})
    monkeypatch.setattr(live, "query", lambda sql, *a, **k: [[1, 2, None]]
                        if "json_build_array" in sql and "CollectionGap" not in sql else [])
    now = dt.datetime.now(dt.timezone.utc)
    with monkeypatch.context() as patch:
        history = Mock(side_effect=error)
        patch.setattr(subprocess, "check_output", history)
        live.export_snapshot(lambda _: aggregate_fixture(), now-dt.timedelta(days=1), now, out, config_path=cfg)
        history.assert_called_once()
    for path in (out, owner):
        result = live.read(path)
        for key in ("viewer", "dashboards", "website_dashboards"):
            assert result["event_times"][key] is None
            assert result["times"][key] and result["metrics"][key]
        assert result["dashboard_records"][0]["changed"] is None
        assert result["metrics"]["activity"] == 2
        assert result["metrics"]["dashboards"]["count"] == result["metrics"]["website_dashboards"] == 1
    assert live.definition_dates(live.VIEWER, live.WEBSITE)[live.VIEWER]
