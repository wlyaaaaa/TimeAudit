#requires -Version 7.2
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Render,
    [string]$Python = (Join-Path (Split-Path $PSScriptRoot) '.venv\Scripts\python.exe')
)
$ErrorActionPreference = 'Stop'
$Render = [IO.Directory]::CreateDirectory($Render).FullName
$build = [IO.Directory]::CreateDirectory((Join-Path $Render ('.test-' + [guid]::NewGuid().ToString('N')))).FullName
Push-Location (Split-Path $PSScriptRoot)
try {
    & "$PSScriptRoot\Install-QuickClipboard.ps1" -InstallRoot $build | Out-Null
    [IO.File]::WriteAllText("$build\python.txt",(Resolve-Path $Python).Path)
    $source = Get-Content -LiteralPath .\TimeAudit.ahk -Raw
    $start = $source.IndexOf('QuickController() {')
    $functions = $source.Substring($start,$source.IndexOf('#UseHook',$start)-$start)
    [IO.File]::WriteAllText("$build\invoke.ahk",$functions)
    @'
import json, sys, time
from contextlib import closing
from pathlib import Path
from PIL import Image
from clipboard_history.storage import ClipboardStore
sys.path.insert(0, r"C:\ProgramData\PCConfig\AuthorityHost\tools")
import personal_environment as policy
state = policy.new_state()
folder = Path(sys.argv[1])
(folder / "locked.json").write_text(json.dumps(state))
now, tick = int(time.time()), time.monotonic_ns() // 1000000
boot = json.loads(Path(r"E:\Data\PCConfig\SecretBroker\personal-environment-state.json").read_text())["grant"]["boot_unix"]
if now-boot > 1801 and tick > 1801000:
    state.update(phase="unlocked", grant=dict(issued_unix=now-1801, expires_unix=now-1, boot_unix=boot,
        issued_tick_ms=tick-1801000, expires_tick_ms=tick-1000, verification_hash=""))
    (folder / "expired.json").write_text(json.dumps(policy.validate_state(state)))
with closing(ClipboardStore(Path(sys.argv[1]) / "clipboard_history.sqlite3")) as store:
    store.initialize()
    samples = ["if (x != y) {return y + 3;}", "x+y", "x 😁 y", "Égal != Ü"] + ["if (x == y) {return y + 3;}"] * 205
    samples += ["old a != b", "长" * 250 + " A != B", "a == b"]
    for i, text in enumerate(samples):
        store.record_capture(collector_instance_id="test", boot_id="test", session_id="test",
            source_instance_id="windows:test", clipboard_sequence=i+1, payload_type="text", text=text)
    for name in ["Screen/img100", "Screen/img101", "Screen/img103", "Screen/img104", "Wallpaper/Windows/img0"]:
        with Image.open(Path(r"C:\Windows\Web") / (name+".jpg")) as im:
            store.record_image(im)
    for i,(kind,text) in enumerate([
        ("text", "会议室预订已确认，周四 10:00 至 11:00"),
        ("text", "周三会议前，记得发一份项目进度表。"),
        ("file_paths", r"D:\项目\会议纪要\十二月总结.docx"),
        ("url", "https://example.org/会议/日程"),
        ("text", "会议材料：演示文稿、数据报表和项目计划（最新版）。"),
        ("text", "会议改到明天下午 3 点，在 A 栋 5 楼会议室，辛苦大家准时参加。")
    ]):
        store.record_capture(collector_instance_id="test", boot_id="test", session_id="test",
            source_instance_id="windows:test", clipboard_sequence=len(samples)+i+1, payload_type=kind, text=text)
'@ | & $Python -X utf8 -B - $build
    if ($LASTEXITCODE) { throw '测试样本创建失败' }
    $compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
    $sources = 'QuickClipboard.cs','QuickData.cs','QuickActions.cs','QuickClipboard.test.cs' | ForEach-Object { Join-Path $PSScriptRoot $_ }
    $runner = Join-Path $build 'Smoke.exe'
    & $compiler /nologo /optimize+ /platform:x64 /target:exe /main:Smoke /codepage:65001 /r:System.Web.Extensions.dll "/out:$runner" @sources
    if ($LASTEXITCODE) { throw '隔离测试编译失败' }
    & $runner
    if (Test-Path "$build\result.txt") { Get-Content "$build\result.txt" }
    if ($LASTEXITCODE) { throw '隔离测试失败' }
} finally {
    Pop-Location
    if ((Split-Path $build) -eq $Render -and (Split-Path $build -Leaf) -match '^\.test-[0-9a-f]{32}$') {
        Remove-Item -LiteralPath $build -Recurse -Force
    }
}
