"""One selected item per request. Never put clipboard text on a process command line."""
import io
import json
from contextlib import closing
from datetime import datetime
from pathlib import Path, PurePosixPath
import shlex
import subprocess
import sys
import tempfile
import time

from PIL import Image, ImageGrab, ImageOps

from . import win32_clipboard as clip
from .model import image_id, png_bytes

TOOLS = Path(r"E:\PCConfig\tools")
BRIDGE = Path(r"E:\Data\PCConfig\PhoneBridge\status.json")


def image_row(image, source):
    return dict(image=image, event_id=image_id(image), preview=f"图片 ({image.width} × {image.height})", source=source,
                thumbnail=ImageOps.contain(image, (111, 58)))


def current_image(check):
    # A current-only fallback can now be pinned, so honor the collector's source policy too.
    sequence = clip.user32.GetClipboardSequenceNumber()
    formats = clip.register_formats()
    if any(clip.user32.IsClipboardFormatAvailable(formats[key]) for key in ("exclude", "include_history")):
        if not clip.user32.OpenClipboard(None):
            return
        try:
            if clip.source_exclusion(formats):
                return
        finally:
            clip.user32.CloseClipboard()
    image = ImageGrab.grabclipboard()
    if isinstance(image, Image.Image) and sequence == clip.user32.GetClipboardSequenceNumber():
        check()
        return image_row(image, "本机剪贴板")


def copy_image(image, check, event_id=None, hwnd=None):
    data = io.BytesIO()
    image.convert("RGB").save(data, "BMP")
    # PNG keeps alpha. CF_DIB omits the BMP file header for older paste targets.
    return clip.restore_formats(event_id or image_id(image), [
        (clip.register_formats()["png"], png_bytes(image)), (clip.CF_DIB, data.getvalue()[14:])
    ], check, hwnd)


def laptop_count():
    if time.time() - BRIDGE.stat().st_mtime < 15:
        for peer in json.loads(BRIDGE.read_text("utf-8"))["peers"].values():
            if peer["name"] == "副驾" and peer["connected"]:
                return peer["sent"], peer.get("last_sync_at")
    raise ConnectionError


def sync_laptop(row, check):
    before, _ = laptop_count()
    check()
    started = int(time.time())
    _, sequence = clip.restore_text(row["event_id"], row["text"])
    for _ in range(32):  # Bridge publishes counters every five seconds.
        time.sleep(.2)
        check()
        if clip.sequence_number() != sequence:
            return "本机已换内容，未确认发送"
        count, at = laptop_count()
        if count > before and at and datetime.fromisoformat(at).timestamp() >= started:
            return "已同步到笔记本通道"
    return "已复制，未确认笔记本收到"


def latest_image(phone, folder, check):
    from phone_direct import MEDIA_DIRS

    # One live listing across all existing folders. A cached index can predate the last screenshot.
    folders = shlex.join(MEDIA_DIRS["screenshot"] + MEDIA_DIRS["camera"])
    check()
    raw = phone.shell(f'for d in {folders}; do [ -d "$d" ] || continue; '
                      'find "$d" -mindepth 1 -maxdepth 1 -type f -exec stat -c \'%F|%s|%Y|%n\' {} + || exit 1; done')
    check()
    supported = {".jpg", ".jpeg", ".png", ".webp"}
    formats = supported | {".heic", ".heif", ".avif", ".gif", ".bmp", ".tif", ".tiff", ".dng"}
    photos = (e for e in phone.media_entries(raw) if e["type"] == "file" and Path(e["name"]).suffix.lower() in formats)
    entry = max(photos, key=lambda e: e["mtime"], default=None)
    if entry is None:
        return "手机里没有找到图片"
    suffix = Path(entry["name"]).suffix.lower()
    if suffix not in supported:
        return f"最新图片是 {suffix[1:].upper()} 格式，暂不支持"
    if not entry["size"]:
        return "最新图片为空，请稍后重试"
    local = phone.received_screenshot(entry) if str(PurePosixPath(entry["path"]).parent) in MEDIA_DIRS["screenshot"] else None
    check()
    path = local or phone.pull([entry["path"]], folder)["files"][0]["local"]
    check()
    with Image.open(path) as image:
        return image_row(ImageOps.exif_transpose(image), "手机新图")


def transfer(target, row, check):
    """Return a short receipt or a temporary image card, never exception details."""
    if str(TOOLS) not in sys.path:
        sys.path.append(str(TOOLS))
    device = "笔记本" if target == "laptop" else "手机"
    try:
        check()
        if row and "text" in row:
            from clip_sync import validate_text
            if not validate_text(row["text"]):
                return "文字过长或格式不支持"
            if target == "laptop":
                return sync_laptop(row, check)
        with tempfile.TemporaryDirectory(prefix="TimeAudit-clip-") as folder:
            if row and "image" in row:
                path = Path(folder) / "image.png"
                row["image"].save(path)
                if target == "laptop":
                    check()
                    subprocess.run(["pwsh", "-NoProfile", "-File", TOOLS / "Copy-BetweenComputers.ps1",
                                    "-Push", "-Path", path], creationflags=subprocess.CREATE_NO_WINDOW,
                                   capture_output=True, timeout=90, check=True)
                    return "图片已发给笔记本"
            from phone_direct import PhoneDirect
            with closing(PhoneDirect(hurry=True)) as phone:
                phone.discover()
                if not phone.device:
                    return "手机未连接"
                check()
                if target == "fetch":
                    return latest_image(phone, folder, check)
                if "image" in row:
                    if phone.push(path)["status"] != "ok":
                        return "手机未确认接收图片"
                    return "已发到手机下载目录"
                from phone_bridge import Shell, broadcast
                with closing(Shell(phone.device)) as shell:
                    check()
                    shell.run(broadcast(row["text"]))  # Existing bridge's stdin pipe.
                return "已提交给手机"
    except (ConnectionError, FileNotFoundError, ImportError):
        return device + "通道未连接"
    except (TimeoutError, subprocess.TimeoutExpired):
        return device + "连接超时"
    except Exception:
        return device + "传输失败，请重试"


def main():
    """Native picker pipe. Private payloads travel only on stdin/stdout."""
    import base64
    import ctypes
    from .personal_access import BROKER, permitted

    sys.path.insert(0, str(BROKER.parent))
    import personal_environment as policy

    state = Path(r"E:\Data\PCConfig\SecretBroker\personal-environment-state.json")
    clock = (ctypes.c_int64 * 6)()
    if ctypes.WinDLL("ntdll").NtQuerySystemInformation(3, ctypes.byref(clock), 48, None) < 0:
        raise PermissionError
    boot = (clock[0] - clock[4] - 116444736000000000) // 10000000
    request = json.load(sys.stdin.buffer)

    def check():
        status = policy.public_status(json.loads(state.read_text("utf-8")), state_path=str(state), boot_unix=boot)
        if (not permitted(status) or status["lock_generation"] != request["generation"]
                or status["expires_at_unix"] != request["until"]):
            raise PermissionError

    check()
    target = request["target"]
    if target not in {"fetch", "phone", "laptop"}:
        raise ValueError
    row = None
    if target != "fetch":
        row = {"event_id": request["event_id"]}
        if request["png"]:
            with Image.open(io.BytesIO(base64.b64decode(request["png"]))) as image:
                row["image"] = image.copy()
        else:
            row["text"] = request["text"]
    result = transfer(target, row, check)
    check()
    if isinstance(result, dict):
        result = {"png": base64.b64encode(png_bytes(result["image"])).decode("ascii")}
    else:
        result = {"message": result}
    json.dump(result, sys.stdout)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit(1) from None
