"""Only synthetic history, withdrawn Tk windows and substituted device endpoints."""
from concurrent.futures import Future
from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from . import quick_popover as ui, quick_transfer as remote
from .personal_access import STATUS_SCHEMA
from .storage import ClipboardStore


def grant(generation=1):
    return dict(schema=STATUS_SCHEMA, status="pass", data_state="unlocked", lock_generation=generation,
                privacy_access=dict(status="pass", expires_at_unix=2000000000))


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


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.phone, self.bridge, self.sync = Mock(), Mock(), Mock()
        self.enterContext(patch.dict(sys.modules, phone_direct=self.phone, phone_bridge=self.bridge,
                                     clip_sync=self.sync))
        self.client = self.phone.PhoneDirect.return_value
        self.client.device = "mock"
        self.row = {"text": "模拟文字 ' \" $test\n多行", "event_id": "evt_sample"}
        self.check = Mock()

    def test_phone_stdin_bridge_and_sanitized_failure(self):
        shell = self.bridge.Shell.return_value
        self.assertEqual(remote.transfer("phone", self.row, self.check), "已发给手机")
        self.bridge.Shell.assert_called_once_with("mock")
        self.bridge.broadcast.assert_called_once_with(self.row["text"])
        shell.run.assert_called_once_with(self.bridge.broadcast.return_value)
        shell.run.side_effect = RuntimeError(self.row["text"])
        self.assertEqual(remote.transfer("phone", self.row, self.check), "手机传输失败，请重试")
        self.client.device = None
        self.assertEqual(remote.transfer("phone", self.row, self.check), "手机未连接")

    def test_laptop_restore_and_confirmation_or_offline(self):
        receipts = [(4, None), (5, "2025-01-01T08:00:00+08:00"), (6, "2035-01-01T08:00:00+08:00"), ConnectionError]
        with patch.object(remote, "laptop_count", side_effect=receipts) as count, \
             patch.object(remote.time, "time", return_value=1800000000), \
             patch.object(remote.clip, "restore_text", return_value=("req", 8)) as restore, \
             patch.object(remote.clip, "sequence_number", return_value=8):
            self.assertIn("已同步", remote.transfer("laptop", self.row, self.check))
            self.assertEqual(count.call_count, 3)
            self.assertEqual(remote.transfer("laptop", self.row, self.check), "笔记本通道未连接")
            restore.assert_called_once_with("evt_sample", self.row["text"])

    def test_phone_latest_image_and_both_image_targets(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "sample.png")
            Image.new("RGB", (100, 70)).save(path)
            self.client.ls.side_effect = [
                dict(entries=[dict(type="file", mtime="2026-12-01", name="old.jpg", path="/old.jpg")]),
                dict(entries=[dict(type="file", mtime="2026-12-02", name="new.png", local_path=path)])]
            row = remote.transfer("fetch", None, self.check)
            self.assertEqual(row["image"].size, (100, 70))
            self.client.pull.assert_not_called()
        self.client.push.return_value = {"status": "ok"}
        self.assertIn("手机下载目录", remote.transfer("phone", row, self.check))
        self.assertFalse(self.client.push.call_args.args[0].exists())
        with patch.object(remote.subprocess, "run") as run:
            self.assertIn("已发给笔记本", remote.transfer("laptop", row, self.check))
            self.assertIn("-Path", run.call_args.args[0])
            self.assertNotIn(self.row["text"], str(run.call_args))
