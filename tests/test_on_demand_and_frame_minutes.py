import datetime as dt
import json
from pathlib import Path
import subprocess
import threading
import time
from unittest.mock import MagicMock
import pytest

import automatic_results_lane3 as lane
import hardware_worker
import live_project_snapshot as live
import timeaudit_health as health
from test_timeaudit_diagnostic_summary import aggregate_fixture

ROOT = Path(__file__).resolve().parents[1]


def test_wallpaper_mark_preserves_rtss_counter():
    cls = hardware_worker.HardwareTelemetryWorker
    worker = cls.__new__(cls)
    worker.lock = threading.Lock()
    worker._presentmon_frames = None
    for name, game in (("Wallpaper64.exe", False), ("game.exe", True), ("desktop.exe", False)):
        worker.active_foreground_app = name
        src = dict(pid=9, exe=name, foreground_match=not name.startswith("Wallpaper"))
        key = (9, worker._normalize_presentmon_application(name))
        worker._rtss_frame_boundary = (key, dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=1),
                                       time.perf_counter()-1, (7, 0))
        quality = {}
        batch = worker._game_frame_histogram(src, {"frame_ring": (8, 1, [800000, 10000])}, False, quality, game)
        assert batch["frame_count"] == 1
        assert (quality.get("frame_peak_excluded") == "desktop_renderer") == name.startswith("Wallpaper")


def test_frame_policy_migration_insert_and_reread():
    install = (ROOT / "frame_minutes.sql").read_text(encoding="utf-8")
    sql = r"""
    CREATE TABLE fact_system_hardware(timestamp timestamptz, measurement_quality jsonb, current_fps real DEFAULT 100,
      average_fps real DEFAULT 90,one_percent_low_fps real DEFAULT 50,frametime_ms real DEFAULT 10,
      frametime_jitter real DEFAULT 1,fps_capture_status text DEFAULT 'active',fps_capture_detail text DEFAULT 'rtss_shared_memory_frame');
    CREATE TABLE fact_window_hang_probe(t int);
    SELECT date_trunc('minute',now()) - interval '29 days' AS a \gset
    INSERT INTO fact_system_hardware(timestamp,measurement_quality) VALUES
        (:'a','{"frame_source":{"exe":"Wallpaper32.exe"},"fps_average_frames":5}'),
        (:'a'::timestamptz+'1 minute','{"frame_source":{"exe":"wallpaper64.exe"},"game_frame_histogram":{"bins":[[1008000,1]]}}');
    """ + install + r"""
    SELECT 'backfill',count(*),count(ft),sum(cur_count),sum(av_count),min(lo),max(latest_fps),sum(window_sum),sum(measured_seconds)
      FROM hardware_frame_minute WHERE samples>0;
    INSERT INTO fact_system_hardware(timestamp,measurement_quality)
    SELECT :'a'::timestamptz + offset_s * interval '1 second',
      q || jsonb_build_object('game_frame_histogram',jsonb_build_object('bins',jsonb_build_array(jsonb_build_array(us,1)),
         'start',:'a'::timestamptz+(offset_s-1)*interval '1s','end',:'a'::timestamptz+offset_s*interval '1s',
         'frame_count',80,'seconds',1,'source','rtss'))
    FROM (VALUES (61,900000,'{"frame_source":{"exe":"wallpaper64.exe"},"frame_peak_excluded":"desktop_renderer"}'::jsonb),
        (62,120000,'{"frame_source":{"exe":"desktop.exe"}}'::jsonb),
        (121,620000,'{"frame_source":{"exe":"game.exe","foreground_match":true},"game_displayed_fps":80}'::jsonb),
        (181,700000,'{"frame_source":{"exe":"wallpaperui.exe","foreground_match":true},"game_displayed_fps":80}'::jsonb)
    ) x(offset_s,us,q);
    SELECT 'trigger',array_agg(ft ORDER BY m),array_agg(latest_fps ORDER BY m),sum(cur_count),sum(window_sum),sum(measured_seconds)
      FROM hardware_frame_minute WHERE samples>0;
    SELECT 'minutes_basis',array_agg(cur ORDER BY m),array_agg(av ORDER BY m),array_agg(lo ORDER BY m),array_agg(ft ORDER BY m)
      FROM public.frame_minutes(:'a'::timestamptz - interval '1 minute', :'a'::timestamptz + interval '4 minutes', true)
      WHERE m BETWEEN :'a'::timestamptz AND :'a'::timestamptz + interval '3 minutes';
    -- Simulate an existing installation on the old wallpaper policy (no v2 comment) with stale metrics and one pending slot.
    COMMENT ON FUNCTION public.frame_wallpaper(jsonb) IS NULL;
    UPDATE hardware_frame_minute SET ft=1008, latest_fps=450, cur_count=9, av_count=9, lo=12, window_sum=450, measured_seconds=1,
      ready=(m<>:'a'::timestamptz) WHERE samples>0;
    """ + install + r"""
    SELECT 'retry',array_agg(ft ORDER BY m),array_agg(latest_fps ORDER BY m),sum(cur_count),sum(window_sum),sum(measured_seconds)
      FROM hardware_frame_minute WHERE samples>0 AND ready;
    -- Rerunning when the v2 policy is already installed only fills pending slots and does not re-invalidate ready slots.
    UPDATE hardware_frame_minute SET ft=777 WHERE m=:'a'::timestamptz + interval '2 minutes';
    UPDATE hardware_frame_minute SET ready=false WHERE m=:'a'::timestamptz + interval '1 minute';
    """ + install + r"""
    SELECT 'idempotent',array_agg(ft ORDER BY m),count(*) FILTER (WHERE NOT ready)
      FROM hardware_frame_minute WHERE samples>0;
    -- A full half-hour must compute the counter window once, not once per joined row.
    SELECT :'a'::timestamptz + interval '1 day' AS b \gset
    INSERT INTO fact_system_hardware(timestamp,measurement_quality)
    SELECT t,jsonb_build_object('game_frame_histogram',jsonb_build_object(
        'start',t-interval '1s','end',t,'frame_count',60,'seconds',1,'source','rtss'))
    FROM generate_series(:'b'::timestamptz + interval '1s', :'b'::timestamptz + interval '1798s', interval '1s') t;
    ANALYZE fact_system_hardware;
    \echo slot_plan
    EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON)
    SELECT * FROM public.frame_slot_stats(:'b', :'b'::timestamptz + interval '30 minutes' - interval '1us',
                                          '-infinity', 'infinity');
    """
    run = subprocess.run(["docker", "run", "--rm", "--pull=never", "--network=none", "--user=postgres", "-i",
                          "postgres:15-alpine", "sh", "-ec", """
        d=$(mktemp -d)
        initdb -A trust --no-locale -D "$d" >/dev/null
        pg_ctl -D "$d" -o "-k /tmp -h ''" -l /tmp/log start >/dev/null
        psql -h /tmp -XAtq -v ON_ERROR_STOP=1
    """], input=sql, text=True, capture_output=True, timeout=90)
    assert run.returncode == 0, run.stderr
    assert "backfill|2|0|0|0|||0|0" in run.stdout
    for stage in ("trigger", "retry"):
        assert stage + "|{NULL,120,620,NULL}|{NULL,80,80,NULL}|2|160|2" in run.stdout
    assert "minutes_basis|{NULL,80,80,NULL}|{NULL,80,80,NULL}|{NULL,50,50,NULL}|{NULL,120,620,NULL}" in run.stdout
    assert "idempotent|{NULL,120,777,NULL}|0" in run.stdout
    nodes = [json.loads(run.stdout.split("slot_plan", 1)[1])[0]["Plan"]]
    for node in nodes:
        nodes.extend(node.get("Plans", []))
    assert any(n["Node Type"] == "CTE Scan" and n["CTE Name"] == "accepted" for n in nodes)
    assert [(n["Actual Loops"], n["Actual Rows"]) for n in nodes if n["Node Type"] == "WindowAgg"] == [(1, 1798)]


@pytest.mark.parametrize("state", [b"", b"created", b"exited\n"])
def test_paused_health_and_snapshot(tmp_path, monkeypatch, state):
    def probe(*args, **kwargs):
        return subprocess.CompletedProcess(args, 0, state)
    with monkeypatch.context() as m:
        m.setattr(health.subprocess, "run", probe)
        for name in ("database_health", "lhm_health", "heartbeat"):
            m.setattr(health, name, lambda *a: dict(status="healthy"))
        report = health.build_health(core_only=True)
        assert report["status"] == "healthy"
        service = report["components"]["grafana"]
        assert service["reason"] == "paused_on_demand"
        m.setattr(health, "_run", lambda *a, **k: {})
        assert health.docker_memory_health()["containers"]["audit-grafana"] == service
    now = dt.datetime.now(dt.timezone.utc)
    live.write(tmp_path / "watchdog_outcome.json", dict(grafana=dict(service, at=now.isoformat())))
    monkeypatch.setattr(live, "automatic_results", lambda: lane.automatic_results(tmp_path, tmp_path))
    monkeypatch.setattr(live, "query", lambda sql, *a, **k: [[1, 2, None]] if "json_build_array" in sql and "CollectionGap" not in sql else [])
    monkeypatch.setattr(live, "definition_dates", lambda *a: {})
    cfg, output, owner = (tmp_path / name for name in ("cfg", "out", "owner"))
    live.write(cfg, dict(live_output=str(tmp_path / "public"), owner_output=str(owner), clipboard_db=str(tmp_path / "absent")))
    live.export_snapshot(lambda _: aggregate_fixture(), now-dt.timedelta(days=1), now, output, config_path=cfg)
    assert live.read(output)["automatic_results"]["23"]["state"] == "ok"
    view = live.read(owner)
    assert view["dashboard_open"] == [] and view["metrics"]["dashboards"]["count"] >= 7
    assert "按需停用" in view["automatic_results"]["23"]["detail"]
    assert all("停用" in row["state_text"] and "恢复口令" in row["state_text"] for row in view["dashboard_records"])
    assert all(row["local_open"]["value"] == "https://grafana.wly0829.cn" for row in view["dashboard_records"])
    paths = subprocess.check_output(["git", "-C", str(ROOT), "ls-files", "-z", "grafana_dashboards/*.json"])
    for path in paths.decode().strip("\0").split("\0"):
        assert json.loads((ROOT / path).read_text(encoding="utf-8-sig"))["uid"]


def test_dashboard_links_follow_port_when_watchdog_lags(tmp_path, monkeypatch):
    root = "http://127.0.0.1:43000"
    cfg, output, owner = (tmp_path / name for name in ("cfg", "out", "owner"))
    live.write(cfg, dict(live_output=str(tmp_path / "public"), owner_output=str(owner),
                         clipboard_db=str(tmp_path / "absent"), grafana_url=root + "/"))
    monkeypatch.setattr(live, "automatic_results", lambda: {"23": {"state": "ok"}})
    monkeypatch.setattr(live, "query", lambda sql, *a, **k: [[1, 2, None]] if "json_build_array" in sql and "CollectionGap" not in sql else [])
    monkeypatch.setattr(live, "definition_dates", lambda *a: {})
    connect = MagicMock()
    monkeypatch.setattr(live.socket, "create_connection", connect)
    now = dt.datetime.now(dt.timezone.utc)
    write = live.write

    def check_write(path, view):
        if str(path) == str(owner) and "dashboard_records" in view:
            for row in view["dashboard_records"]:
                if running:
                    assert row["local_open"]["value"] == f"{root}/d/{row['uid']}"
                else:
                    assert row["local_open"]["value"] == "https://grafana.wly0829.cn"
                    assert "恢复口令" in row["state_text"] and "AI 临时启动" in row["state_text"]
        write(path, view)

    monkeypatch.setattr(live, "write", check_write)
    for running in (True, False):
        connect.reset_mock()
        connect.side_effect = None if running else ConnectionRefusedError
        live.export_snapshot(lambda _: aggregate_fixture(), now-dt.timedelta(days=1), now, output, config_path=cfg)
        connect.assert_called_once_with(("127.0.0.1", 43000), timeout=0.1)
        public, private = live.read(output), live.read(owner)
        assert public["at"] == private["at"]
        assert len(public["dashboard_records"]) == len(private["dashboard_records"]) >= 7
        assert all(row["local_open"]["guard"] == "owner" and row["local_open"]["value"] is None
                   for row in public["dashboard_records"])
        assert private["metrics"]["dashboard_open"] == private["dashboard_open"]
        assert bool(private["dashboard_open"]) == running


def test_no_false_pause_when_probe_fails(monkeypatch):
    monkeypatch.setattr(health.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, b""))
    assert not health.grafana_paused()


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_helper_only_switches_grafana(tmp_path, shell):
    helper = (ROOT / "tools/Start-GrafanaOnDemand.ps1").read_text(encoding="utf-8-sig")
    config = tmp_path / "config.yml"
    source = "ingress:\n  - hostname: mcp.wly0829.cn\n    service: http://127.0.0.1:18793\n  - hostname: grafana.wly0829.cn\n    service: http://127.0.0.1:43000\n  - service: http_status:404\n"
    config.write_bytes(source.encode())
    helper = helper.replace(r"E:\Data\RemoteComputerMCP\cloudflare-tunnel\config.yml", str(config))
    assert str(config) in helper
    (tmp_path / "helper.ps1").write_text(helper, encoding="utf-8-sig")
    fixture = tmp_path / "exercise.ps1"
    fixture.write_text(r"""
    $ErrorActionPreference='Stop'
    $global:state='running'
    $global:restarts=0
    function docker {
        $global:LASTEXITCODE=0
        switch ($args[0]) {
            'ps' { $global:state }
            'inspect' { 'always' }
            'update' { if ("$args" -ne 'update --restart=no audit-grafana') { throw "$args" } }
            'start' { $global:state='running' }
            'stop' { $global:state='exited' }
            default { throw "$args" }
        }
    }
    function Restart-Service { param($Name) if ($Name -ne 'cloudflared') { throw $Name }; $global:restarts++ }
    function Start-Service { $global:restored=$true }
    function Invoke-RestMethod { @{database='ok'} }
    $original=[IO.File]::ReadAllText("$PSScriptRoot/config.yml")
    if ((& .\helper.ps1 -Action Stop).Status -ne 'paused_on_demand') { throw 'stop' }
    if ([IO.File]::ReadAllText("$PSScriptRoot/config.yml") -cne $original.Replace('43000','18793')) { throw 'route' }
    & .\helper.ps1 -Action Stop
    if ((& .\helper.ps1 -Action Start).Status -ne 'running') { throw 'start' }
    & .\helper.ps1 -Action Stop -SkipTunnel
    if ((& .\helper.ps1 -Action Status).Status -ne 'paused_on_demand' -or $global:restarts -ne 2) { throw 'idempotence' }
    & .\helper.ps1 -Action Start -SkipTunnel
    function Restart-Service { throw 'restart failure' }
    try { & .\helper.ps1 -Action Stop } catch { if ("$_" -ne 'restart failure') { throw } }
    if (!$global:restored -or $global:state -ne 'running') { throw 'rollback' }
    """, encoding="utf-8-sig")
    run = subprocess.run([shell, "-NoProfile", "-File", str(fixture)], cwd=tmp_path, capture_output=True, timeout=20)
    assert run.returncode == 0, run.stderr
    assert config.read_bytes() == source.encode()
