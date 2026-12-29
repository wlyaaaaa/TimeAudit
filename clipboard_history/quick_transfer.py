"""One selected item per request. Never put clipboard text on a process command line."""
import io
import json
from contextlib import closing
from datetime import datetime
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from PIL import Image, ImageGrab, ImageOps

from . import win32_clipboard as clip

TOOLS = Path(r"E:\PCConfig\tools")
BRIDGE = Path(r"E:\Data\PCConfig\PhoneBridge\status.json")


def image_row(image, source):
    return dict(image=image, preview=f"图片 ({image.width} × {image.height})", source=source,
                thumbnail=ImageOps.contain(image, (111, 58)))


def current_image(check):
    image = ImageGrab.grabclipboard()
    if isinstance(image, Image.Image):
        check()
        return image_row(image, "本机剪贴板")


def copy_image(image, check):
    data = io.BytesIO()
    image.convert("RGB").save(data, "BMP")
    check()
    handle = clip._new_hglobal(data.getvalue()[14:])  # CF_DIB omits the BMP file header.
    try:
        if not clip.user32.OpenClipboard(None):
            raise OSError
        try:
            if not clip.user32.EmptyClipboard() or not clip.user32.SetClipboardData(8, handle):
                raise OSError
            handle = None
        finally:
            clip.user32.CloseClipboard()
    finally:
        if handle:
            clip.kernel32.GlobalFree(handle)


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
    photos = []
    for path in ("/sdcard/Pictures/Screenshots", "/sdcard/DCIM/Camera"):
        check()
        photos.extend(e for e in phone.ls(path)["entries"] if e["type"] == "file"
                      and Path(e["name"]).suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"})
    if not photos:
        return "手机里没有找到图片"
    entry = max(photos, key=lambda e: e["mtime"])
    check()
    path = entry.get("local_path") or phone.pull([entry["path"]], folder)["files"][0]["local"]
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
                return "已发给手机"
    except (ConnectionError, FileNotFoundError, ImportError):
        return device + "通道未连接"
    except (TimeoutError, subprocess.TimeoutExpired):
        return device + "连接超时"
    except Exception:
        return device + "传输失败，请重试"
