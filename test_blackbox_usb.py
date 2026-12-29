from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch
from tempfile import TemporaryDirectory

import hardware_worker
from diagnostics import stutter_blackbox as box, usb_topology_diag as usb


class BlackboxTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        pending = patch.object(box, "PENDING", Path(directory.name))
        pending.start()
        self.addCleanup(pending.stop)

    def test_pending_evidence_during_backlog(self):
        end = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)
        for age in (0, 119, 120, 121):
            at = end - timedelta(seconds=age)
            p = box.PENDING / at.strftime("%Y%m%dT%H%M%S%f-batch.json")
            p.write_text(json.dumps(["activity", at.isoformat(), [{"name": "app", "cmdline": "ignored", "cpu": 0}]]))
        rows = list(box.pending_evidence(end-timedelta(seconds=120), end))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1]["data"], [{"name": "app", "cpu": 0}])
        self.assertEqual(len(list(box.PENDING.glob("*"))), 4)

    def test_window_sampling_hang_and_missing_data(self):
        end = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)
        start = end - timedelta(seconds=120)
        at = lambda seconds: (start + timedelta(seconds=seconds)).isoformat()

        def query(sql, *window):
            self.assertEqual(window, (start, end))
            self.assertIn("$1::timestamptz", sql)
            self.assertIn("$2::timestamptz", sql)
            if "fact_system_hardware" in sql:
                return [json.dumps(dict(timestamp=at(t), fps=fps, gpu_vram_mb=None, frametime_ms=None,
                                        frame_reject_reason=None, fps_capture_status="waiting_frames",
                                        fps_capture_detail="no_fresh_foreground_frame"))
                        for t, fps in [(1, 0), (2, None)]]
            if "fact_process_activity" in sql:
                return [json.dumps(dict(os_pid=42, timestamp=at(5), is_not_responding=1, proc_cpu_usage=0))]
            if "fact_window_hang_probe" in sql:
                return [json.dumps(dict(slot_at=at(3), sample_at=at(5), reason=None))]
            raise TimeoutError

        db = AsyncMock()
        db.fetch.side_effect = lambda *args: [(row,) for row in query(*args)]
        with patch("asyncpg.connect", return_value=db), patch.object(box, "local_dsn", return_value=""):
            result = box.capture(end, 120, "Ctrl+Win+B")
        self.assertEqual(result["coverage"]["hardware"]["tail_seconds"], 118)
        self.assertEqual(result["hardware"][0]["fps"], 0)
        self.assertIsNone(result["hardware"][1]["fps"])
        self.assertEqual(result["unresponsive"][0]["os_pid"], 42)
        self.assertEqual(len(result["unverified_slots_utc"]), 39)
        self.assertIsNone(result["windows"])
        self.assertEqual(result["missing"]["windows"], "TimeoutError")

    def test_failed_queries_do_not_prove_no_hangs(self):
        with patch.object(box, "local_dsn", side_effect=OSError):
            result = box.capture(datetime.now(timezone.utc), 120, "cli")
        self.assertIsNone(result["unresponsive"])
        self.assertIsNone(result["hardware"])
        self.assertEqual(result["missing"]["hardware"], "OSError")

    def test_command_stores_failure_but_does_not_report_success(self):
        with TemporaryDirectory() as folder, patch.object(box, "local_dsn", side_effect=OSError), \
                patch.object(box.sys, "argv", ["box", "--output-dir", folder]), patch("builtins.print"):
            with self.assertRaises(SystemExit) as exc:
                box.main()
            self.assertEqual(exc.exception.code, 1)
            self.assertEqual(len(box.snapshots(Path(folder))), 1)

    def test_hotkey_late_commit_reuses_original_trigger_and_file(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "telemetry_heartbeat").write_text("2026-12-29T10:00:01+00:00")
            timestamp = "2026-12-29T10:00:00+00:00"
            epoch = datetime(1601, 1, 1, tzinfo=timezone.utc)
            stamp = int((datetime.fromisoformat(timestamp) - epoch).total_seconds()) * 10_000_000
            first = dict.fromkeys(box.QUERIES)
            first.update(triggered_at=timestamp, coverage={"hardware": None}, pending=[])
            second = dict(first, hardware=[{"gpu_usage": 0}])
            with patch.object(box, "OUTPUT", root / "snapshots"), patch.object(box.time, "sleep"), \
                    patch.object(box.sys, "argv", ["box", "--filetime", str(stamp)]), \
                    patch.object(box, "capture", side_effect=[first | {"source": "Ctrl+Win+B"}, second]) as collect:
                box.main()
                self.assertEqual(collect.call_args_list[0], collect.call_args_list[1])
                self.assertEqual(collect.call_args.args, (datetime.fromisoformat(timestamp), 120, "Ctrl+Win+B"))
                files = box.snapshots(box.OUTPUT)
                self.assertEqual(len(files), 1)
                self.assertEqual(json.loads(files[0].read_text()), second)

    def test_rotation_only_touches_own_snapshots(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            other = root / "other.json"
            other.touch()
            start = datetime.now(timezone.utc)
            for i in range(32):
                box.save({"triggered_at": (start + timedelta(seconds=i)).isoformat(), "i": i}, root)
            files = box.snapshots(root)
            self.assertEqual(len(files), 30)
            self.assertEqual([json.loads(p.read_text())["i"] for p in files], list(range(31, 1, -1)))
            self.assertTrue(other.exists())

    def test_hotkey_runs_hidden_once_per_press(self):
        script = Path(__file__).with_name("TimeAudit.ahk").read_text(encoding="utf-8-sig")
        self.assertEqual(script.count("^#b::"), 1)
        binding = script.split("^#b::")[1].split("#UseHook False")[0]
        for part in ('KeyWait("b")', "3000", "pythonw.exe", "try Run(", '"Hide"',
                     "-m diagnostics.stutter_blackbox --filetime"):
            self.assertIn(part, binding)
        self.assertNotRegex(binding, r"(?i)RunWait|MsgBox|ToolTip|TrayTip|WinActivate")

    def test_pcie_failure_isolated_and_zero_preserved(self):
        cls = hardware_worker.HardwareTelemetryWorker
        worker = cls.__new__(cls)
        worker.gpu_handle, worker.nvml_initialized = object(), True
        worker._read_gpu_throttle_reasons = lambda: None
        fake = SimpleNamespace(nvmlDeviceGetUtilizationRates=lambda h: SimpleNamespace(gpu=55),
                               nvmlDeviceGetTemperature=lambda h, i: 64, nvmlDeviceGetPowerUsage=lambda h: 250000,
                               nvmlDeviceGetClockInfo=lambda h, i: 3000)
        with patch.object(hardware_worker, "pynvml", fake), patch.object(
                fake, "nvmlDeviceGetPcieThroughput", create=True) as read:
            read.side_effect = [OSError(), 42, OSError(), 0, 0]
            for _ in range(2):
                sample = worker._sample_nvml_gpu_metrics()
                self.assertIsNone(sample["pcie_bus_utilization"])
                self.assertEqual(sample["pcie_reason"], "nvml_throughput_failed")
                self.assertEqual(sample["gpu_usage"], 55)
            self.assertEqual(worker._read_gpu_pcie_util(), 0)
        metrics = cls._extract_lhm_gpu_metrics({"/NVIDIA/Data/GPU Memory Used": "7750.0 MB"})
        self.assertEqual(metrics["gpu_vram_mb"], 7750)


class UsbTest(TestCase):
    def test_speed_and_power_from_hub(self):
        info = bytearray(35)
        info[22], info[23], info[31] = 1, 2, 1
        header = bytes(12) + bytes([9, 2, 9, 0, 1, 1, 0, 128, 250])
        def read(function, request, size):
            return {274: info, 279: bytes(12) + bytes([2, 0, 0, 0]), 260: header}[function]
        result = usb.port_info(read, 1)
        self.assertTrue(result["speed_limited"])
        self.assertEqual(result["max_ma"], 500)
        self.assertFalse(result["self_powered"])
        self.assertIn("query_error", usb.port_info(lambda *_: b"", 1))

    def test_shared_controller_and_error_not_duplicate_functions(self):
        nodes = {
            "host": dict(name="xHCI", kind="controller", parent="pci"),
            "hub": dict(name="Root Hub", kind="hub", parent="host"),
            "cam": dict(name="Camera", kind="device", parent="hub", port=3),
            "audio": dict(name="Camera Audio", kind="device", parent="cam"),
            "lcd": dict(name="LCD", kind="device", parent="hub", port=2, ConfigManagerErrorCode=43,
                        speed_limited=True, connection_status=3),
        }
        tree = usb.topology(nodes)
        self.assertEqual(tree[0]["children"][0]["children"][0]["name"], "LCD")
        warnings = tree[0]["warnings"]
        self.assertTrue(any("43" in s for s in warnings))
        self.assertTrue(any("端口状态异常 3" in s for s in warnings))
        self.assertTrue(any("速率低于" in s for s in warnings))
        self.assertIn("共用主控", warnings[-1])
        self.assertNotIn("Audio", warnings[-1])
