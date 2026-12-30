import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
AHK_SCRIPT = ROOT / "TimeAudit.ahk"


def _strip_ahk_comments(source: str) -> str:
    cleaned = []
    for line in source.splitlines():
        if line.lstrip().startswith(";"):
            continue
        cleaned.append(re.sub(r"\s+;.*$", "", line))
    return "\n".join(cleaned)


def test_ahk_uses_a_time_idle_for_mouse_and_streaming_with_use_hook():
    source = AHK_SCRIPT.read_text(encoding="utf-8-sig")
    code = _strip_ahk_comments(source)

    assert "#UseHook" in code
    # With #UseHook installing the keyboard hook without a mouse hook, A_TimeIdlePhysical
    # ignores both mouse activity and Sunshine/Moonlight injected streaming input.
    for forbidden in ("A_TimeIdlePhysical", "A_TimeIdleKeyboard", "A_TimeIdleMouse"):
        assert forbidden not in code, f"{forbidden} breaks mouse/streaming idle detection under #UseHook"

    assert re.search(r"isIdleState\s*:=\s*\(\s*A_TimeIdle\s*>=\s*maxIdleTime\b", code)
    assert re.search(r'"idle_physical_ms":\'\s*\.\s*A_TimeIdle\b', code)
    # Keep XInput/ViGEm gamepad activity wired into idle detection for streaming gameplay.
    assert "XInputGetState" in code
    assert "lastGamepadInput" in code


def test_ahk_and_launchers_reject_session_zero():
    ahk_code = _strip_ahk_comments(AHK_SCRIPT.read_text(encoding="utf-8-sig"))
    guard_match = re.search(
        r'DllCall\(\s*"kernel32\\ProcessIdToSessionId"\s*,\s*"UInt"\s*,\s*'
        r'DllCall\(\s*"kernel32\\GetCurrentProcessId"\s*,\s*"UInt"\s*\)\s*,\s*'
        r'"UInt\*"\s*,\s*&sessionId\s*:=\s*0\s*\)',
        ahk_code,
    )
    assert guard_match, "TimeAudit.ahk must query ProcessIdToSessionId at startup"
    exit_match = re.search(r"sessionId\s*==?\s*0[\s\S]{0,300}?ExitApp\(\s*2\s*\)", ahk_code[guard_match.start():])
    assert exit_match, "TimeAudit.ahk must exit immediately with code 2 in Session 0"

    guard_end = guard_match.start() + exit_match.end()
    for startup_marker in ("TimeAuditSpool(", "OnExit(", "SetTimer(", "EnsureQuickClipboard(", "WriteAhkHeartbeat", "WriteAhkHealth"):
        assert guard_end < ahk_code.index(startup_marker), (
            f"Session 0 guard must run before {startup_marker}"
        )

    watchdog_source = (ROOT / "telemetry_watchdog.ps1").read_text(encoding="utf-8-sig")
    assert "function Find-AhkProcs" in watchdog_source
    assert "$_.SessionId -eq 0" in watchdog_source
    assert "$_.SessionId -gt 0" in watchdog_source
    assert "Restart-Ahk 'running in Session 0 (non-interactive)'" in watchdog_source

    start_all_source = (ROOT / "start_all.bat").read_text(encoding="utf-8-sig")
    assert "$_.CommandLine -match $pattern -and $_.SessionId -gt 0" in start_all_source
