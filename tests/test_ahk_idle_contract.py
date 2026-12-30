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
