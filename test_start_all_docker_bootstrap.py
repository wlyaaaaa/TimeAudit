from pathlib import Path
import os
import subprocess


ROOT = Path(__file__).resolve().parent
START_SCRIPT = ROOT / "start_all.bat"


def test_start_all_waits_for_docker_daemon_before_compose():
    source = START_SCRIPT.read_text(encoding="utf-8-sig").lower()

    assert "docker desktop.exe" in source
    assert ":wait_docker" in source
    assert 'docker version --format "{{.server.version}}"' in source
    assert source.index(r'start "" /normal "%pythonw%" "%project_dir%\main.py"') < source.index(":wait_docker")
    assert source.index('docker version --format "{{.server.version}}"') < source.index("docker compose up -d")
    assert "db_wait_seconds" in source
    assert "db_wait_remaining" in source
    assert 'timeaudit_db_host_port=45432' in source
    assert "tcpclient" in source
    assert "netstat -ano" not in source
    assert "exit /b 0" in source
    assert "timeout /t" not in source


def test_start_all_uses_crlf_line_endings_for_cmd_exe():
    content = START_SCRIPT.read_bytes()
    assert b"\r\n" in content
    assert b"\n" not in content.replace(b"\r\n", b"")


def test_logon_without_sessionname_only_skips_wmi_for_the_current_console(tmp_path):
    import pytest
    if os.name != "nt":
        pytest.skip("Windows script host")
    source = (ROOT / "start_all_hidden.vbs").read_text(encoding="ascii")
    # Run the session check alone. The fallback marker stops before any WMI lookup.
    check = source[source.index("Function InAiChildSession()"):]
    check = check.replace("For Each process In GetObject", "WScript.Quit 17\n    For Each process In GetObject")
    check = check.replace(r"%SystemRoot%\System32\qwinsta.exe", "type sessions.txt")
    script = tmp_path / "check.vbs"
    script.write_text('Set shell = CreateObject("WScript.Shell")\n'
                      'If InAiChildSession() Then WScript.Quit 9\nWScript.Quit 0\n' + check, encoding="ascii")
    for name, listing, expected in (
        ("", ">console        local", 0),
        ("", " console        local\n>rdp-tcp#1     remote", 17),
        ("", "", 17),
        ("RDP-Tcp#1", ">console        local", 17),
        ("Console", "", 0),
    ):
        (tmp_path / "sessions.txt").write_text(listing + "\n", encoding="ascii")
        env = dict(os.environ)
        env.pop("SESSIONNAME", None)
        if name:
            env["SESSIONNAME"] = name
        result = subprocess.run(["cscript.exe", "//NoLogo", str(script)], cwd=tmp_path, env=env,
                                capture_output=True, timeout=12, creationflags=subprocess.CREATE_NO_WINDOW)
        assert result.returncode == expected, (name, listing, result.stderr)


def test_postgres_host_port_stays_outside_windows_dynamic_pool():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    db_config = (ROOT / "db_config.py").read_text(encoding="utf-8")

    db_service = compose.split("  audit-db:", 1)[1].split("  audit-ingest:", 1)[0]
    db_ports = db_service.split("    ports:", 1)[1].split("    volumes:", 1)[0]
    assert [line.strip() for line in db_ports.splitlines() if line.strip()] == ['- "${TIMEAUDIT_DB_HOST_PORT:-45432}:5432"']
    assert "DEFAULT_DB_HOST_PORT = 45432" in db_config
    assert "55432" not in compose
    assert "55432" not in db_config


def test_recovery_bootstrap_preserves_existing_containers_and_exact_ahk():
    source = START_SCRIPT.read_text(encoding="utf-8-sig")
    assert "docker compose up -d --no-recreate" in source
    line = next(line for line in source.splitlines() if "$target=Join-Path" in line)
    command = line.split('-Command "', 1)[1].rsplit('" >nul', 1)[0].replace('\\"', '"')
    environment = dict(os.environ, PROJECT_DIR=str(ROOT))
    for path, session_id, expected in ((str(ROOT / "TimeAudit.ahk"), 1, 0),
                                       (str(ROOT / "TimeAudit.ahk"), 0, 1),
                                       (str(ROOT / "TimeAudit.ahk.backup"), 1, 1),
                                       (str(ROOT.parent / "Other" / "TimeAudit.ahk"), 1, 1)):
        commandline = '"C:\\Program Files\\AutoHotkey\\v2\\AutoHotkey64.exe" "' + path + '"'
        fixture = (
            "function Get-CimInstance { param($Filter,$ErrorAction) "
            "[pscustomobject]@{CommandLine='" + commandline.replace("'", "''") + "';SessionId=" + str(session_id) + "} }; "
        )
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", fixture + command],
                                env=environment, capture_output=True, timeout=15)
        assert result.returncode == expected, result.stderr.decode(errors="replace")
    probe_position = source.index(line)
    launch_position = source.index('if %errorlevel% neq 0 start "" "%PROJECT_DIR%\\TimeAudit.ahk"')
    assert probe_position < launch_position


def test_grafana_defaults_agree_and_stay_outside_dynamic_pool():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    grafana_service = compose.split("  audit-dashboard:", 1)[1]
    grafana_ports = grafana_service.split("    ports:", 1)[1].split("    environment:", 1)[0]
    assert [line.strip() for line in grafana_ports.splitlines() if line.strip()] == ['- "127.0.0.1:43000:3000"']
    assert "GF_LIVE_ALLOWED_ORIGINS=http://localhost:43000" in compose
    for filename in ("timeaudit_health.py", "telemetry_watchdog.ps1", "backup_grafana.py", "restore_grafana.py"):
        source = (ROOT / filename).read_text(encoding="utf-8-sig")
        assert "127.0.0.1:43000" in source
        assert "53000" not in source


if __name__ == "__main__":
    test_start_all_waits_for_docker_daemon_before_compose()
    test_start_all_uses_crlf_line_endings_for_cmd_exe()
    test_postgres_host_port_stays_outside_windows_dynamic_pool()
    test_grafana_defaults_agree_and_stay_outside_dynamic_pool()


def test_engine_elevates_before_runtime_imports_and_preserves_arguments():
    import ctypes
    import sys
    from types import SimpleNamespace
    from unittest.mock import patch
    import pytest
    prefix = (ROOT / "main.py").read_text(encoding="utf-8").split("import warnings", 1)[0]
    for admin in (False, True):
        shell = SimpleNamespace(shell32=SimpleNamespace(IsUserAnAdmin=lambda: admin))
        with patch.object(sys, "platform", "win32"), patch.object(sys, "argv", [str(ROOT / "main.py"), "a b", "c'd"]), \
             patch.object(ctypes, "windll", shell, create=True), patch("subprocess.call", return_value=11) as launch:
            namespace = {"__name__": "__main__", "__file__": str(ROOT / "main.py")}
            if admin:
                with patch("threading.Thread.start"):
                    exec(prefix, namespace)
                launch.assert_not_called()
            else:
                with pytest.raises(SystemExit) as result:
                    exec(prefix, namespace)
                assert result.value.code == 11
                args = launch.call_args.args[0]
                assert args[:3] == ["pwsh.exe", "-NoProfile", "-NonInteractive"]
                assert "Elevation.ps1" in args[-1] and "Invoke-ProjectElevated" in args[-1]
                assert "a b" in args[-1] and "c" in args[-1]
                assert launch.call_args.kwargs["creationflags"] == subprocess.CREATE_NO_WINDOW
