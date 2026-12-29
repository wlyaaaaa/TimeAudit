"""Only synthetic history, withdrawn Tk windows and substituted device endpoints."""
from concurrent.futures import Future
from contextlib import closing
from importlib.machinery import SourceFileLoader
import io
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from . import quick_popover as ui, quick_transfer as remote
from . import model, storage
from .personal_access import STATUS_SCHEMA
from .storage import ClipboardStore


def grant(generation=1):
    return dict(schema=STATUS_SCHEMA, status="pass", data_state="unlocked", lock_generation=generation,
                privacy_access=dict(status="pass", expires_at_unix=2000000000))


class ImageHistoryTests(unittest.TestCase):
    def setUp(self):
        self.path = ui.database_path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = self.enterContext(closing(ClipboardStore(self.path)))
        self.store.initialize()
        self.reader = self.enterContext(closing(storage.ReadOnlyClipboardStore(self.path)))
        self.identity = dict(collector_instance_id="fixture", boot_id="b", session_id="s",
                             source_instance_id="windows:test")

    def test_v1_upgrade_old_pins_fts_and_unchanged_export(self):
        db = self.store.connection
        db.executescript("DROP TABLE clipboard_images; DROP TABLE clipboard_pins;")
        first = self.store.record_capture(**self.identity, text="project agenda", payload_type="text",
                                          clipboard_sequence=1)
        self.assertEqual(self.reader.quick_search("proj")[0]["event_id"], first)
        self.store.initialize()
        self.store.initialize()
        self.assertEqual(self.store.schema_version(), 1)
        for i in range(201):
            self.store.record_capture(**self.identity, text=f"project {i}", payload_type="text",
                                      clipboard_sequence=i+2)
        export = dict(checkpoint_observed_at_utc=None, checkpoint_event_id=None, limit=500)
        before = self.reader.export_after(**export)
        self.assertTrue(storage.toggle_pin(self.path, dict(event_id=first), Mock()))
        self.store.record_image(Image.new("RGB", (32, 15)))
        self.assertEqual(self.reader.quick_search("pro")[0]["event_id"], first)
        self.assertEqual(self.reader.quick_search()[0]["event_id"], first)
        self.assertFalse(self.reader.quick_search("absent"))
        self.assertEqual(self.reader.export_after(**export), before)
        self.assertEqual(self.reader.connection.execute("PRAGMA query_only").fetchone()[0], 1)
        self.assertFalse(storage.toggle_pin(self.path, dict(event_id=first), Mock()))
        self.assertNotEqual(self.reader.quick_search()[0]["event_id"], first)

    def test_rolling_count_and_bytes_keep_pins_and_reject_oversized(self):
        keep = self.store.record_image(Image.new("RGB", (40, 30), "red"))
        storage.toggle_pin(self.path, dict(event_id=keep), Mock())
        with patch.object(storage, "MAX_IMAGES", 2):
            old = self.store.record_image(Image.new("RGB", (40, 30), "blue"))
            new = self.store.record_image(Image.new("RGB", (40, 30), "green"))
            self.assertEqual([r["event_id"] for r in self.reader.quick_search()], [keep, new])
            self.assertNotEqual(old, new)
        budget = self.store.connection.execute(
            "SELECT sum(length(png)+length(thumbnail)) FROM clipboard_images").fetchone()[0]
        with patch.object(storage, "MAX_IMAGE_STORAGE", budget + 20):
            next_key = self.store.record_image(Image.new("RGB", (40, 30), "black"))
            self.assertEqual([r["event_id"] for r in self.reader.quick_search()], [keep, next_key])
        with patch.object(model, "IMAGE_LIMIT", 20), self.assertRaises(ValueError):
            self.store.record_image(Image.new("RGB", (80, 80)))
        self.assertEqual(len(self.reader.quick_search()), 2)

    def test_collector_png_dib_v5_restore_dedup_and_exclusion(self):
        module = ModuleType("synthetic_collector")
        module.__package__ = "clipboard_history"
        SourceFileLoader(module.__name__, str(Path(__file__).with_name("collector.pyw"))).exec_module(module)
        collector = module.Collector.__new__(module.Collector)
        collector.control, collector.capture_suspended = SimpleNamespace(paused=False), False
        collector.hwnd, collector.store, collector.heartbeat = 12, self.store, Mock()
        collector.event_identity = Mock(return_value=self.identity)
        win = self.enterContext(patch.object(remote.clip, "user32"))
        win.RegisterClipboardFormatW.side_effect = lambda name: name
        win.GetClipboardSequenceNumber.return_value = 42
        formats = collector.formats = remote.clip.register_formats()
        image = Image.new("RGB", (16, 8), "#0055bb")
        bmp = io.BytesIO()
        image.save(bmp, "BMP")
        dib = bmp.getvalue()[14:]
        v5 = bytearray(124)
        struct.pack_into("<IiiHHII", v5, 0, 124, 16, 8, 1, 32, 3, 16*8*4)
        struct.pack_into("<4I", v5, 40, 0xff0000, 0xff00, 0xff, 0xff000000)
        data = {}
        win.IsClipboardFormatAvailable.side_effect = data.__contains__
        self.enterContext(patch.object(remote.clip, "_copy_hglobal_bytes", side_effect=lambda fmt, cap: data[fmt]))
        for fmt, payload in [(8, dib), (17, bytes(v5)+image.convert("RGBA").tobytes("raw","BGRA")),
                             (formats["png"], model.png_bytes(image))]:
            data = {fmt:payload}
            win.IsClipboardFormatAvailable.side_effect = data.__contains__
            collector.on_clipboard_update()
            row, = self.reader.quick_search()
            self.assertEqual(row["event_id"], model.image_id(image))
        data[formats["restore"]] = json.dumps(dict(schema="timeaudit.clipboard-restore.v1",
            event_id=row["event_id"], request_id="req_test")).encode()
        collector.on_clipboard_update()
        self.assertEqual(self.reader.quick_search(), [row])
        data[formats["exclude"]] = b""
        data[formats["png"]] = model.png_bytes(Image.new("RGB", (22, 11)))
        collector.on_clipboard_update()
        self.assertEqual(self.reader.quick_search(), [row])
        self.assertEqual(self.store.connection.execute("SELECT reason FROM events").fetchone()[0],
                         "excluded_by_source")
        self.assertEqual(self.reader.quick_detail(row["event_id"])["image"].getpixel((0, 0))[:3], (0,85,187))


class PopoverTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.original = "会议改期 明天下午 " + "只显示两行。" * 80
        with closing(ClipboardStore(ui.database_path(folder))) as store:
            store.initialize()
            for i, text in enumerate((self.original, "https://example.invalid/guide")):
                event = store.record_capture(collector_instance_id="fixture", boot_id="fixture",
                    session_id="fixture", source_instance_id="windows:test", clipboard_sequence=i+1,
                    text=text, payload_type="url" if i else "text")
                if not i:
                    self.first = event
        self.access = self.enterContext(patch.object(ui, "SharedPersonalAccess")).return_value
        self.access.status.return_value = {}
        self.grab = self.enterContext(patch.object(remote.ImageGrab, "grabclipboard", return_value=None))
        self.win = self.enterContext(patch.object(remote.clip, "user32"))
        self.win.IsClipboardFormatAvailable.return_value = False
        self.enterContext(patch.object(remote.clip, "_new_hglobal", side_effect=lambda data: data))
        self.app = ui.Popover(folder)
        self.addCleanup(self.app.close)
        self.app.auth.result(timeout=2)
        self.app.poll()

    def open(self):
        self.access.status.return_value = grant()
        self.app.poll()
        self.finish()

    def finish(self):
        for job in self.app.jobs.values():
            job.result(timeout=3)
        self.app.poll()

    def test_fts_prefix_and_two_measured_lines(self):
        self.open()
        self.app.query.set("会议")
        self.finish()
        row, = self.app.items()
        self.assertEqual(row["event_id"], self.first)
        lines = ui.preview_lines(row["preview"], self.app.body.measure)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[-1].endswith("…"))
        self.assertTrue(all(self.app.body.measure(line) <= 310 for line in lines))
        self.app.query.set('example.invalid/gu')
        self.finish()
        self.assertEqual(self.app.items()[0]["payload_type"], "url")

    def test_keyboard_copy_full_text_and_registered_restore_marker(self):
        self.open()
        for key, index in (("Down", 1), ("Up", 0), ("Down", 1)):
            self.assertTrue(self.app.bind(f"<{key}>"))
            self.app.move(1 if key == "Down" else -1)
            self.assertEqual(self.app.index, index)
        self.win.RegisterClipboardFormatW.side_effect = lambda name: name
        self.win.GetClipboardSequenceNumber.return_value = 97
        with patch.object(self.app, "close") as close:
            self.assertTrue(self.app.bind("<Return>"))
            self.app.act("copy")
            self.finish()
            close.assert_called_once()
        text, marker = self.win.SetClipboardData.call_args_list
        self.assertEqual(text.args[1].decode("utf-16-le"), self.original + "\0")
        self.assertEqual(marker.args[0], "PersonalOS.ClipboardHistory.RestoreV1")
        self.assertEqual(json.loads(marker.args[1][:-1])["event_id"], self.first)

    def test_lock_erases_search_thumbnail_and_late_job_even_after_reopen(self):
        self.assertFalse(self.app.items())
        self.grab.assert_not_called()
        self.assertFalse(self.app.entry.winfo_manager())
        self.grab.return_value = Image.new("RGB", (85, 45))
        self.open()
        self.assertIsNotNone(self.app.photo)
        self.app.query.set("会议")
        self.finish()
        old = self.app.rows[0]
        late = Future()
        late.set_running_or_notify_cancel()
        self.app.jobs["search"] = late
        self.access.status.return_value = {"data_state": "locked"}
        self.app.poll()
        self.assertFalse(self.app.query.get())
        self.assertFalse(self.app.entry.get())
        self.assertEqual(self.app.entry["state"], "disabled")
        self.assertFalse(self.app.items())
        self.assertIsNone(self.app.photo)
        self.assertFalse(self.app.entry.winfo_manager())
        self.assertEqual(self.app.unlock.winfo_manager(), "place")
        self.app.act("copy")
        self.win.OpenClipboard.assert_not_called()
        self.access.status.return_value = grant(2)
        self.app.poll()
        late.set_result([old])
        self.finish()
        self.assertEqual(len(self.app.rows), 2)

    def test_expiry_before_return_and_changed_lease_before_display(self):
        self.open()
        self.app.query.set("会议")
        self.app.jobs["search"].result(timeout=3)
        self.access.status.return_value = grant(3)
        self.app.poll()
        self.assertEqual(self.app.query.get(), "")
        self.finish()
        self.assertEqual(len(self.app.rows), 2)
        self.access.status.return_value = dict(grant(3), privacy_access={"status": "expired"})
        self.app.act("copy")
        self.assertFalse(self.app.items())
        self.win.OpenClipboard.assert_not_called()

    def test_late_current_image_does_not_change_selected_text(self):
        self.open()
        self.app.move(1)
        event = self.app.items()[1]["event_id"]
        image = Image.new("RGB", (100, 60))
        self.app.jobs["image"] = Future()
        self.app.jobs["image"].set_result(remote.image_row(image, "本机剪贴板"))
        self.app.poll()
        self.assertEqual(self.app.items()[self.app.index]["event_id"], event)
        self.app.move(1)
        self.app.act("copy")
        self.assertEqual(self.app.jobs["action"].result(timeout=3), "copied")
        fmt, dib = self.win.SetClipboardData.call_args.args
        self.assertEqual(fmt, 8)
        self.assertEqual(int.from_bytes(dib[4:8], "little"), 100)

    def test_lock_during_detail_read_blocks_send(self):
        self.open()
        def lock(*args):
            self.access.status.return_value = {}
            return {"event_id": self.first, "text": self.original}
        with patch.object(self.app, "read", side_effect=lock), patch.object(ui, "transfer") as send:
            self.app.act("phone")
            with self.assertRaises(PermissionError):
                self.app.jobs["action"].result(timeout=2)
            self.app.poll()
            send.assert_not_called()
            self.assertFalse(self.app.items())

    def test_history_thumbs_pin_click_and_lock_during_query(self):
        with closing(ClipboardStore(ui.database_path(self.app.root))) as db:
            db.initialize()
            db.record_image(Image.new("RGB", (60, 90), "red"))
            db.record_image(Image.new("RGB", (80, 40), "blue"))
        self.open()
        self.assertEqual(len(self.app.thumbs), 2)
        selected = self.app.rows[1]["event_id"]
        self.app.click(SimpleNamespace(num=1, x=358, y=201))
        self.finish()
        self.finish()
        self.assertEqual(self.app.rows[0]["event_id"], selected)
        self.assertTrue(self.app.rows[0]["pinned_at"])
        self.win.OpenClipboard.assert_not_called()
        late = Future()
        late.set_running_or_notify_cancel()
        self.app.jobs["search"] = late
        old = list(self.app.rows)
        self.access.status.return_value = {}
        self.app.poll()
        late.set_result(old)
        self.app.poll()
        self.assertFalse(self.app.thumbs)
        self.assertFalse(self.app.rows)
        self.assertFalse(any(self.app.c.type(item) == "image" for item in self.app.c.find_all()))

    def test_original_window_one_paste_or_no_keystrokes_on_change(self):
        self.win.GetForegroundWindow.return_value = 704
        self.win.GetWindowThreadProcessId.return_value = 123
        target = ui.PasteTarget()
        self.assertEqual(target.hwnd, 704)
        self.win.GetForegroundWindow.return_value = 99
        self.win.GetAsyncKeyState.return_value = 0
        self.win.GetClipboardSequenceNumber.return_value = 17
        self.win.SendInput.return_value = 4
        target.activate()
        self.win.SetForegroundWindow.assert_called_once_with(704)
        self.assertFalse(target.send(17))
        self.win.GetForegroundWindow.return_value = 704
        self.assertFalse(target.send(18))
        self.assertTrue(target.send(17))
        count, keys, size = self.win.SendInput.call_args.args
        self.assertEqual(count, 4)
        self.assertEqual(size, 40 if sys.maxsize > 2**32 else 28)
        self.assertEqual([(k.data.keyboard.vk, k.data.keyboard.flags) for k in keys],
                         [(17,0),(86,0),(86,2),(17,2)])
        self.win.GetWindowThreadProcessId.return_value = 0
        self.assertFalse(target.send(17))
        self.win.SendInput.assert_called_once()

    def test_body_pastes_image_with_marker_and_copy_icon_never_pastes(self):
        with closing(ClipboardStore(ui.database_path(self.app.root))) as db:
            db.initialize()
            key = db.record_image(Image.new("RGBA", (90, 60), (1,2,3,110)))
        self.open()
        self.win.GetClipboardSequenceNumber.return_value = 21
        self.win.RegisterClipboardFormatW.side_effect = lambda name: name
        with patch.object(self.app, "paste") as paste, patch.object(self.app, "close") as close:
            self.app.click(SimpleNamespace(num=1, x=62, y=100))
            self.finish()
            paste.assert_called_once_with(21)
            outputs = dict(call.args for call in self.win.SetClipboardData.call_args_list)
            self.assertEqual(json.loads(outputs[remote.clip.RESTORE_FORMAT][:-1])["event_id"], key)
            self.assertEqual(Image.open(io.BytesIO(outputs["PNG"])).getpixel((0,0)), (1,2,3,110))
            self.app.click(SimpleNamespace(num=1, x=395, y=100))
            self.finish()
            close.assert_called_once()
            paste.assert_called_once()


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.phone, self.bridge, self.sync = Mock(), Mock(), Mock()
        self.enterContext(patch.dict(sys.modules, phone_direct=self.phone, phone_bridge=self.bridge,
                                     clip_sync=self.sync))
        self.client = self.phone.PhoneDirect.return_value
        self.client.device = "mock"
        self.phone.MEDIA_DIRS = {"camera": ["/sdcard/DCIM/Camera"], "screenshot": [
            f"/sdcard/{base}/{name}" for base in ("Pictures", "DCIM")
            for name in ("Screenshots", "Screenshot", "截屏", "截图")]}
        self.row = {"text": "模拟文字 ' \" $test\n多行", "event_id": "evt_sample"}
        self.check = Mock()

    def test_phone_stdin_bridge_and_sanitized_failure(self):
        shell = self.bridge.Shell.return_value
        shell.run.return_value = "Broadcast completed: result=0"
        self.assertEqual(remote.transfer("phone", self.row, self.check), "已提交给手机")
        self.bridge.Shell.assert_called_once_with("mock")
        self.bridge.broadcast.assert_called_once_with(self.row["text"])
        shell.run.assert_called_once_with(self.bridge.broadcast.return_value)
        shell.run.side_effect = RuntimeError(self.row["text"])
        self.assertEqual(remote.transfer("phone", self.row, self.check), "手机传输失败，请重试")
        self.client.device = None
        self.assertEqual(remote.transfer("phone", self.row, self.check), "手机未连接")

    def test_laptop_restore_and_confirmation_or_offline(self):
        receipts = [(4, None), (5, 7), (5, None), (6, 8), ConnectionError]
        with patch.object(remote, "laptop_count", side_effect=receipts) as count, \
             patch.object(remote.clip, "restore_text", return_value=("req", 8)) as restore, \
             patch.object(remote.clip, "sequence_number", return_value=8):
            self.assertIn("已同步", remote.transfer("laptop", self.row, self.check))
            self.assertEqual(count.call_count, 4)
            self.assertEqual(remote.transfer("laptop", self.row, self.check), "笔记本通道未连接")
            restore.assert_called_once_with("evt_sample", self.row["text"])
        with patch.object(remote, "laptop_count", return_value=(5, None)), \
             patch.object(remote.time, "sleep"), \
             patch.object(remote.clip, "restore_text", return_value=("req", 9)), \
             patch.object(remote.clip, "sequence_number", return_value=9):
            self.assertEqual(remote.transfer("laptop", self.row, self.check), "已复制，未确认笔记本收到")

    def test_phone_latest_image_and_both_image_targets(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "sample.png")
            Image.new("RGB", (100, 70)).save(path)
            self.client.media_entries.return_value = [
                dict(type="file", size=10, mtime="2026-12-01", name="old.jpg", path="/sdcard/DCIM/Camera/old.jpg"),
                dict(type="file", size=15, mtime="2026-12-02", name="new.png", path="/sdcard/DCIM/截图/new.png")]
            self.client.received_screenshot.return_value = path
            row = remote.transfer("fetch", None, self.check)
            self.assertEqual(row["image"].size, (100, 70))
            for directory in self.phone.MEDIA_DIRS["screenshot"] + self.phone.MEDIA_DIRS["camera"]:
                self.assertIn(directory, self.client.shell.call_args.args[0])
            self.client.received_screenshot.assert_called_once_with(self.client.media_entries.return_value[1])
            self.client.pull.assert_not_called()
            self.client.media_entries.return_value[0].update(mtime="2026-12-03")
            self.client.pull.return_value = {"files": [{"local": path}]}
            self.assertEqual(remote.transfer("fetch", None, self.check)["image"].size, (100, 70))
            self.assertEqual(self.client.pull.call_args.args[0], ["/sdcard/DCIM/Camera/old.jpg"])
        self.client.push.return_value = {"status": "ok"}
        self.assertIn("手机下载目录", remote.transfer("phone", row, self.check))
        self.assertFalse(self.client.push.call_args.args[0].exists())
        with patch.object(remote.subprocess, "run") as run:
            self.assertIn("已发给笔记本", remote.transfer("laptop", row, self.check))
            self.assertIn("-Path", run.call_args.args[0])
            self.assertNotIn(self.row["text"], str(run.call_args))

    def test_unsupported_newest_never_fetches_an_older_picture(self):
        photos = self.client.media_entries.return_value = []
        self.assertIn("没有找到图片", remote.transfer("fetch", None, self.check))
        photos.append(dict(type="file", name="new.HEIC", size=12, mtime="2026-12-02"))
        self.assertRegex(remote.transfer("fetch", None, self.check), "HEIC.*不支持")
        photos.append(dict(type="file", name="old.jpg", size=10, mtime="2026-12-01"))
        self.assertRegex(remote.transfer("fetch", None, self.check), "HEIC.*不支持")
        self.client.pull.assert_not_called()


class HotkeyTests(unittest.TestCase):
    def test_ctrl_alt_v_leaves_win_v_to_windows_and_script_validates(self):
        script = Path(__file__).resolve().parents[1] / "TimeAudit.ahk"
        source = script.read_text("utf-8-sig")
        # QuickClipboard.exe (EcoPaste thin fork) natively registers Ctrl+Alt+V,
        # while TimeAudit.ahk launches & watches it and leaves Win+V untouched.
        self.assertIn("QuickClipboard.exe", source)
        self.assertIn("SetTimer(EnsureQuickClipboard, 30000)", source)
        self.assertRegex(source, r"(?im)^[ \t]*\^#b::")
        self.assertNotRegex(source, r"(?im)^[ \t]*\^!v::")
        self.assertNotRegex(source, r"(?im)^[ \t]*\^#v::")
        self.assertNotRegex(source, r"(?im)^[ \t]*#v::")
        exe = Path(r"C:\Program Files\AutoHotkey\v2\AutoHotkey64.exe")
        if not exe.exists():
            self.skipTest("AutoHotkey v2 not installed")
        result = subprocess.run([exe, "/ErrorStdOut=UTF-8", "/Validate", script],
                                capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
