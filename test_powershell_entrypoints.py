"""PowerShell loadability and bounded watchdog recovery."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import pytest

ROOT=Path(__file__).resolve().parent
pytestmark=pytest.mark.skipif(os.name != 'nt', reason='Windows diagnostic entry points')


def powershell():
    executable=shutil.which('pwsh')
    assert executable, 'qualified PowerShell runtime is required for this Windows project'
    return executable


def test_all_project_powershell_sources_parse():
    path=str(ROOT).replace("'","''")
    script="""
$ErrorActionPreference='Stop'
$failures=@()
$files=@(Get-ChildItem -LiteralPath '__ROOT__' -File -Filter '*.ps1')
foreach($file in $files){
    $tokens=$null;$errors=$null
    $null=[Management.Automation.Language.Parser]::ParseFile($file.FullName,[ref]$tokens,[ref]$errors)
    if(@($errors).Count){$failures+=@{file=$file.Name;errors=@($errors).Count}}
}
@{files=$files.Count;failures=$failures}|ConvertTo-Json -Depth 5 -Compress
""".replace('__ROOT__',path)
    result=subprocess.run([powershell(),'-NoProfile','-NonInteractive','-Command',script],capture_output=True,text=True,encoding='utf-8-sig',timeout=15,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    assert result.returncode==0
    report=json.loads(result.stdout)
    assert report['files']>0
    assert report['failures']==[]


def test_watchdog_timeouts_without_live_recovery():
    path=str(ROOT).replace("'","''")
    script=r"""
$ErrorActionPreference='Stop';[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$ast=[Management.Automation.Language.Parser]::ParseFile('__ROOT__/telemetry_watchdog.ps1',[ref]$null,[ref]$null)
$wanted=@('Test-IngesterRunning','Restart-Ingester','Restore-TimeAuditDependencies')
$ast.FindAll({param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -in $wanted},$true)|ForEach-Object {Invoke-Expression $_.Extent.Text}
$docker='mock';$compose='mock directory/compose.yml';$calls=@();$logs=@();$results=[Collections.Queue]::new()
function Invoke-DockerBounded([string]$Arguments,[int]$TimeoutSeconds=8){$script:calls+=@{command=$Arguments;timeout=$TimeoutSeconds};return $script:results.Dequeue()}
function Test-Path {return $true};function Start-Sleep {};function Test-HeartbeatFresh {return $true}
function Log($message){$script:logs+=,$message}
$timeout=@{Success=$false;Output='';TimedOut=$true};$bad=@{Success=$false;Output='';TimedOut=$false};$good=@{Success=$true;Output='true';TimedOut=$false}
$results.Enqueue($timeout);Restart-Ingester 'test'
if($calls.Count -ne 1 -or $calls[0].timeout -ne 30){throw 'restart timeout must defer without compose'}
$calls=@();$results.Enqueue($bad);$results.Enqueue($timeout);Restart-Ingester 'test'
if($calls.Count -ne 2 -or $calls[1].timeout -ne 30 -or $calls[1].command -ne 'compose -f "mock directory/compose.yml" up -d audit-ingest'){throw 'compose must stay bounded and quote its path'}
$results.Enqueue($good)
if(-not (Test-IngesterRunning) -or $calls[-1].timeout -ne 8){throw 'inspect must use the default bound'}
function Get-Process {return $true};function Get-DockerDesktopState {return 'running'};function Restore-UnavailableDocker {param([string]$Status) return $false}
$calls=@();$results.Enqueue($timeout);$null=Restore-TimeAuditDependencies
if($calls.Count -ne 1 -or $logs[-1] -notmatch '^Docker API probe timed out after \d+[.,]\d{2}s; desktop_status=running$'){throw 'timeout evidence missing or extra Docker commands issued'}
@{timeout_log=$logs[-1]}|ConvertTo-Json -Compress
""".replace('__ROOT__',path)
    result=subprocess.run([powershell(),'-NoProfile','-NonInteractive','-Command',script],capture_output=True,text=True,encoding='utf-8-sig',timeout=15,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    assert result.returncode==0, result.stderr
    assert 'desktop_status=running' in json.loads(result.stdout)['timeout_log']


def test_hidden_watchdog_deadline_lock_and_boot_cleanup(tmp_path):
    import sys
    import time
    import uuid
    import psutil

    log = tmp_path / "log"
    log.mkdir()
    old, writing, recent, current, other = [log / n for n in (
        "boot-rad111.tmp", "boot-rad222.tmp", "boot-rad333.tmp", "boot-rad444.tmp", "boot-other.tmp")]
    for path in (old, writing, recent, current, other):
        path.touch()
        if path != recent:
            os.utime(path, (time.time() - 900,) * 2)
    snapshot = log / "live.snapshot.json"
    snapshot.touch()
    source = (ROOT / "telemetry_watchdog.ps1").read_text(encoding="utf-8-sig")
    # Remove all live recovery and power actions before launching the real hidden entry.
    source = source[:source.index("function Invoke-TimeAuditWatchdog {")] + r"""
$pyConsole = $env:TEST_PYTHON
function Invoke-TimeAuditWatchdog {
    if ($env:TEST_MODE -eq 'blocked') {
        [IO.File]::WriteAllText("$PSScriptRoot\blocked.pid", $PID)
        Start-Sleep -Seconds 45
    }
    if ($env:TEST_MODE -eq 'health') {
        $p = Start-Process "$PSHOME\powershell.exe" -ArgumentList '-NoProfile -NonInteractive -Command "Start-Sleep 120"' -WindowStyle Hidden -PassThru
        [IO.File]::WriteAllText("$PSScriptRoot\collector.pid", $p.Id)
    }
}
function Write-PowerToday {}
""" + source[source.index("function Write-WatchdogOutcome {"):source.index("$powerReceipt = ")] + source[source.index("function Write-TimeAuditLiveSnapshot("):]
    source = source.replace("Global\\TimeAudit", "Local\\" + uuid.uuid4().hex)
    (tmp_path / "telemetry_watchdog.ps1").write_text(source, encoding="utf-8-sig")
    vbs = tmp_path / "telemetry_watchdog_hidden.vbs"
    launcher = (ROOT / vbs.name).read_text().replace("If InAiChildSession() Then WScript.Quit 0", "")
    vbs.write_text(launcher.replace("started = Now", 'started = DateAdd("s", -CInt(WScript.Arguments(0)), Now)'))
    (tmp_path / "collector.py").write_text("import time; time.sleep(60)")
    probe = """
import datetime, json, os, pathlib, subprocess, sys, time
mode = os.environ["TEST_MODE"]
stamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
if (mode == "snapshot" and "--live-output" in sys.argv) or mode == "health":
    child = subprocess.Popen([sys.executable, "collector.py"], creationflags=subprocess.CREATE_NO_WINDOW)
    print("database " + json.dumps(dict(status="healthy", at=stamp)), file=sys.stderr, flush=True)
    pathlib.Path(mode + ".pid").write_text(f"{os.getpid()} {child.pid}")
    time.sleep(45)
if "--live-output" in sys.argv:
    pathlib.Path(sys.argv[-1]).write_text("{}")
print(json.dumps(dict(schema="timeaudit.runtime-health.v1", generated_at_utc=stamp if mode != "stale" else "2000-01-01T00:00:00Z",
                      status="healthy", degraded_components=[], components={})))
"""
    for name in ("timeaudit_health.py", "timeaudit_diagnostic_summary.py"):
        (tmp_path / name).write_text(probe)

    def launch(mode):
        env = dict(os.environ, TEST_MODE=mode, TEST_PYTHON=sys.executable, TIMEAUDIT_BOOT_FILE=str(current))
        # Consume most of the 150 seconds before PowerShell starts.
        elapsed = "137" if mode in ("health", "blocked") else "141"
        return subprocess.Popen(["wscript.exe", "//B", str(vbs), elapsed], env=env, cwd=tmp_path, creationflags=subprocess.CREATE_NO_WINDOW)

    def outcome():
        return json.loads((log / "watchdog_outcome.json").read_bytes())

    def check_timeout(process, mode):
        assert process.wait(18) == 2
        assert outcome()["reason"] == mode + "_timeout"
        for pid in (tmp_path / (mode + ".pid")).read_text().split():
            assert not psutil.pid_exists(int(pid))
        assert collector.is_running()

    with writing.open("ab") as writer:
        writer.write(b"live")
        start = time.monotonic()
        first = launch("health")
        try:
            until = time.monotonic() + 8
            while not (tmp_path / "health.pid").exists() and time.monotonic() < until and first.poll() is None:
                time.sleep(.05)
            assert (tmp_path / "health.pid").exists(), first.poll()
            collector = psutil.Process(int((tmp_path / "collector.pid").read_text()))
            assert launch("busy").wait(10) == 2
            assert outcome()["reason"] == "recovery_lock_busy"
            check_timeout(first, "health")
            assert time.monotonic() - start < 20
            assert outcome()["database"]["status"] == "healthy"
            assert not old.exists() and all(p.exists() for p in (writing, recent, current, other))
            assert launch("good").wait(12) == 0 and outcome()["status"] == "healthy"
            assert launch("stale").wait(12) == 2 and outcome()["reason"] == "health_not_fresh"
            snapshot.unlink()
            check_timeout(launch("snapshot"), "snapshot")
            blocked = launch("blocked")
            until = time.monotonic() + 10
            while not (tmp_path / "blocked.pid").exists() and time.monotonic() < until:
                time.sleep(.05)
            owner = log / "watchdog_owner.json"
            record = json.loads(owner.read_bytes())
            record["deadline_ticks"] = record["start_ticks"] + 1
            owner.write_text(json.dumps(record))
            assert launch("busy").wait(10) == 2 and outcome()["reason"] == "recovery_lock_expired"
            assert blocked.wait(19) == 2 and outcome()["reason"] == "cycle_timeout"
            assert launch("good").wait(12) == 0 and outcome()["status"] == "healthy" and snapshot.exists()
        finally:
            if 'collector' in locals() and collector.is_running():
                collector.kill()
                collector.wait(3)
