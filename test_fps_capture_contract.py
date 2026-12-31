# -*- coding: utf-8 -*-
import ast
import asyncio
import datetime
import struct
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import hardware_worker


ROOT = Path(__file__).resolve().parent


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _Connection:
    def __init__(self):
        self.calls = []

    async def execute(self, *args):
        self.calls.append(args)


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


class FpsCaptureContractTest(unittest.TestCase):
    def test_invalid_nvml_sample_uses_real_fallback_and_recovers_after_reinit(self):
        worker = hardware_worker.HardwareTelemetryWorker.__new__(
            hardware_worker.HardwareTelemetryWorker
        )
        worker.nvml_initialized = True
        worker.gpu_handle = object()
        worker._read_gpu_throttle_reasons = lambda: 0
        worker._read_gpu_pcie_util = lambda: 0.0
        lhm = {"gpu_usage": 31.0, "gpu_core_temp": 54.0, "gpu_board_power": 112.0}
        with patch.multiple(
            hardware_worker.pynvml,
            nvmlInit=unittest.mock.DEFAULT,
            nvmlShutdown=unittest.mock.DEFAULT,
            nvmlDeviceGetHandleByIndex=unittest.mock.DEFAULT,
            nvmlDeviceGetUtilizationRates=unittest.mock.DEFAULT,
            nvmlDeviceGetTemperature=unittest.mock.DEFAULT,
            nvmlDeviceGetPowerUsage=unittest.mock.DEFAULT,
            nvmlDeviceGetClockInfo=unittest.mock.DEFAULT,
        ) as nvml:
            nvml["nvmlDeviceGetUtilizationRates"].return_value = SimpleNamespace(gpu=47435)
            nvml["nvmlDeviceGetTemperature"].return_value = 293
            nvml["nvmlDeviceGetPowerUsage"].return_value = 47435
            nvml["nvmlDeviceGetClockInfo"].return_value = 2500
            invalid = worker._sample_nvml_gpu_metrics()
            self.assertFalse(invalid["source_available"])
            self.assertFalse(worker.nvml_initialized)
            self.assertIsNone(worker.gpu_handle)
            nvml["nvmlShutdown"].assert_called_once()
            source, fallback = worker._merge_gpu_metrics(invalid, lhm)
            self.assertEqual("lhm", source)
            self.assertEqual(54.0, fallback["gpu_core_temp"])
            self.assertEqual(112.0, fallback["gpu_board_power"])
            self.assertEqual(31.0, fallback["gpu_usage"])
            source, unavailable = worker._merge_gpu_metrics(invalid, {})
            self.assertIsNone(source)
            self.assertTrue(all(value is None for value in unavailable.values()))

            nvml["nvmlDeviceGetUtilizationRates"].return_value = SimpleNamespace(gpu=30)
            nvml["nvmlDeviceGetTemperature"].return_value = 54
            nvml["nvmlDeviceGetPowerUsage"].return_value = 112000
            worker._init_nvml()
            valid = worker._sample_nvml_gpu_metrics()
            self.assertTrue(valid["source_available"])
            self.assertTrue(worker.nvml_initialized)
            self.assertEqual(30.0, valid["gpu_usage"])
            self.assertEqual(54.0, valid["gpu_core_temp"])
            self.assertEqual(112.0, valid["gpu_board_power"])

    def test_nvml_invalid_values_leave_only_the_affected_metric_unavailable(self):
        worker = hardware_worker.HardwareTelemetryWorker.__new__(
            hardware_worker.HardwareTelemetryWorker
        )
        worker._read_gpu_throttle_reasons = lambda: 0
        worker._read_gpu_pcie_util = lambda: 0.0
        cases = (
            ("gpu_usage", -1), ("gpu_usage", 101), ("gpu_usage", float("nan")),
            ("gpu_core_temp", 293), ("gpu_core_temp", float("inf")),
            ("gpu_board_power", -1), ("gpu_board_power", 2000001), ("gpu_board_power", float("nan")),
            ("gpu_core_clock", -1), ("gpu_core_clock", 100001), ("gpu_core_clock", float("inf")),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value), patch.multiple(
                hardware_worker.pynvml,
                nvmlShutdown=unittest.mock.DEFAULT,
                nvmlDeviceGetUtilizationRates=unittest.mock.DEFAULT,
                nvmlDeviceGetTemperature=unittest.mock.DEFAULT,
                nvmlDeviceGetPowerUsage=unittest.mock.DEFAULT,
                nvmlDeviceGetClockInfo=unittest.mock.DEFAULT,
            ) as nvml:
                worker.nvml_initialized = True
                worker.gpu_handle = object()
                nvml["nvmlDeviceGetUtilizationRates"].return_value = SimpleNamespace(
                    gpu=value if field == "gpu_usage" else 30
                )
                nvml["nvmlDeviceGetTemperature"].return_value = value if field == "gpu_core_temp" else 54
                nvml["nvmlDeviceGetPowerUsage"].return_value = value if field == "gpu_board_power" else 112000
                nvml["nvmlDeviceGetClockInfo"].side_effect = [value if field == "gpu_core_clock" else 2500, 14001]
                sample = worker._sample_nvml_gpu_metrics()
                self.assertIsNone(sample[field])
                self.assertEqual(sample["gpu_mem_clock"], 14001)
                self.assertEqual(sample["source_available"], field != "gpu_usage")
                reset_handle = field in {"gpu_usage", "gpu_core_temp"}
                self.assertEqual(worker.nvml_initialized, not reset_handle)
                self.assertEqual(nvml["nvmlShutdown"].call_count, int(reset_handle))

    def test_unavailable_nvml_clock_keeps_the_other_sensor_readings(self):
        worker = hardware_worker.HardwareTelemetryWorker.__new__(hardware_worker.HardwareTelemetryWorker)
        worker.nvml_initialized = True
        worker.gpu_handle = object()
        worker._read_gpu_throttle_reasons = lambda: 0
        worker._read_gpu_pcie_util = lambda: 0.0
        with patch.multiple(
            hardware_worker.pynvml,
            nvmlShutdown=unittest.mock.DEFAULT,
            nvmlDeviceGetUtilizationRates=unittest.mock.DEFAULT,
            nvmlDeviceGetTemperature=unittest.mock.DEFAULT,
            nvmlDeviceGetPowerUsage=unittest.mock.DEFAULT,
            nvmlDeviceGetClockInfo=unittest.mock.DEFAULT,
        ) as nvml:
            nvml['nvmlDeviceGetUtilizationRates'].return_value = SimpleNamespace(gpu=5)
            nvml['nvmlDeviceGetTemperature'].return_value = 48
            nvml['nvmlDeviceGetPowerUsage'].return_value = 83000
            nvml['nvmlDeviceGetClockInfo'].side_effect = [OSError('clock unavailable'), 14001]
            source, sample = worker._merge_gpu_metrics(worker._sample_nvml_gpu_metrics(), {})
        self.assertEqual((source, sample['gpu_usage'], sample['gpu_board_power']), ('nvml', 5.0, 83.0))
        self.assertIsNone(sample['gpu_core_clock'])
        self.assertEqual(sample['gpu_mem_clock'], 14001)
        nvml['nvmlShutdown'].assert_not_called()

    def test_lhm_gpu_core_load_recovers_nvml_failure_without_zero(self):
        lhm = hardware_worker.HardwareTelemetryWorker._extract_lhm_gpu_metrics({
            "/NVIDIA/Load/GPU Core": "54.0 %",
            "/NVIDIA/Temperatures/GPU Core": "59.0 °C",
            "/NVIDIA/Powers/GPU Power": "188.0 W",
            "/NVIDIA/Load/GPU D3D Usage": "99.0 %",
        })
        source, metrics = hardware_worker.HardwareTelemetryWorker._merge_gpu_metrics(
            {"source_available": False}, lhm
        )

        self.assertEqual("lhm", source)
        self.assertEqual(54.0, metrics["gpu_usage"])
        self.assertEqual(59.0, metrics["gpu_core_temp"])
        self.assertEqual(188.0, metrics["gpu_board_power"])

        unavailable_source, unavailable = hardware_worker.HardwareTelemetryWorker._merge_gpu_metrics(
            {"source_available": False}, {}
        )
        self.assertIsNone(unavailable_source)
        self.assertIsNone(unavailable["gpu_usage"])
        self.assertIsNone(unavailable["gpu_core_temp"])
        self.assertIsNone(unavailable["gpu_board_power"])

    def test_lhm_memory_junction_is_not_core_hotspot(self):
        parse = hardware_worker.HardwareTelemetryWorker._extract_lhm_hotspot_metrics
        value, supported = parse({
            "/nvidia/temperatures/gpu core": "51.9 °C",
            "/nvidia/temperatures/gpu memory junction": "62.0 °C",
        })
        self.assertIsNone(value)
        self.assertIs(supported, False)
        self.assertEqual(parse({"/nvidia/temperatures/gpu hot spot": "69.0 °C"}), (69.0, True))
        self.assertEqual(parse({}), (None, None))

    def test_status_mapping_has_six_safe_states_and_bounded_starting(self):
        map_state = hardware_worker.HardwareTelemetryWorker._map_fps_capture_state
        cases = [
            ((False, False, False, None, 0.0), "source_unavailable"),
            ((True, False, False, None, 0.0), "gated_idle"),
            ((True, True, False, 100.0, 109.9), "starting"),
            ((True, True, False, 100.0, 110.0), "waiting_frames"),
            ((True, True, True, 100.0, 110.0), "active"),
            ((True, True, False, 100.0, 100.0, "presentmon_start_failed"), "error"),
        ]

        observed = set()
        for args, expected in cases:
            observed.add(map_state(*args)[0])
            self.assertEqual(expected, map_state(*args)[0])
        self.assertEqual(
            {
                "source_unavailable", "gated_idle", "starting",
                "waiting_frames", "active", "error",
            },
            observed,
        )

    def test_named_etw_cleanup_runs_once_per_inactive_boundary(self):
        worker = hardware_worker.HardwareTelemetryWorker.__new__(
            hardware_worker.HardwareTelemetryWorker
        )
        worker._fps_state_lock = threading.Lock()
        worker._presentmon_path = "PresentMonConsole.exe"
        worker._presentmon_session_cleanup_done = False
        worker._presentmon_error = None

        with patch.object(
            hardware_worker.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=0),
        ) as run:
            self.assertTrue(worker._cleanup_presentmon_session_once())
            self.assertTrue(worker._cleanup_presentmon_session_once())

        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertIn("TimeAuditPresentMon", command)
        self.assertIn("--terminate_existing_session", command)

    def test_clean_boot_is_idle_and_real_cleanup_errors_remain_visible(self):
        worker = hardware_worker.HardwareTelemetryWorker.__new__(hardware_worker.HardwareTelemetryWorker)
        worker._fps_state_lock = threading.Lock()
        worker._presentmon_path = "PresentMonConsole.exe"
        worker._presentmon_session_cleanup_done = False
        worker._presentmon_error = None
        missing = b"error: no existing sessions found: TimeAuditPresentMon\r\n"
        with patch.object(hardware_worker.subprocess, "run") as run:
            run.return_value = SimpleNamespace(returncode=7, stderr=b"warning: ignored\r\n" + missing)
            for _ in range(22):
                self.assertTrue(worker._cleanup_presentmon_session_once())
                self.assertIsNone(worker._presentmon_error)
            run.assert_called_once()
            self.assertEqual(run.call_args.kwargs["stderr"], hardware_worker.subprocess.PIPE)
            for code, message in [(7, b"error: access denied"), (7, missing.replace(b"TimeAudit", b"Other")),
                                  (1, missing), (7, b"error: unexpected\n" + missing)]:
                worker._begin_presentmon_active_boundary()
                run.return_value = SimpleNamespace(returncode=code, stderr=message)
                with self.assertLogs("PresentMon_Debugger", level="WARNING") as logs:
                    self.assertFalse(worker._cleanup_presentmon_session_once())
                    self.assertFalse(worker._cleanup_presentmon_session_once())
                self.assertEqual(len(logs.output), 1)
                self.assertEqual(worker._presentmon_error, "presentmon_session_cleanup_failed")

    def test_render_gate_wakes_idle_listener_at_first_busy_sample(self):
        worker = hardware_worker.HardwareTelemetryWorker.__new__(hardware_worker.HardwareTelemetryWorker)
        worker._fps_state_lock = threading.Lock()
        worker._presentmon_process_condition = unittest.mock.MagicMock()
        worker._gpu_render_source_available = False
        worker._last_render_ts = 0
        worker._update_gpu_render_gate("nvml", 18, 100)
        worker._presentmon_process_condition.notify_all.assert_not_called()
        worker._update_gpu_render_gate("nvml", 38, 101)
        worker._update_gpu_render_gate("nvml", 40, 102)
        worker._presentmon_process_condition.notify_all.assert_called_once()

    def test_rtss_entry_parser_returns_fps_and_rejects_stale_samples(self):
        entry = bytearray(12304)
        struct.pack_into("<I", entry, 0, 1234)
        struct.pack_into("<5I", entry, 268, 9000, 10000, 60, 16667, 0)
        struct.pack_into("<I", entry, 920, 4)
        struct.pack_into("<4I", entry, 924, 16000, 17000, 18000, 20000)
        struct.pack_into("<I", entry, 5020, 4)
        struct.pack_into("<I", entry, 5024, 600)
        struct.pack_into("<I", entry, 9176, 500)

        sample = hardware_worker.HardwareTelemetryWorker._parse_rtss_app_entry(
            bytes(entry),
            10500,
        )

        self.assertAlmostEqual(1000.0 / sample["frametime_ms"], sample["current_fps"])
        self.assertEqual(60.0, sample["average_fps"])
        self.assertEqual(50.0, sample["one_percent_low_fps"])
        self.assertAlmostEqual(16.667, sample["frametime_ms"], places=3)
        self.assertEqual(2.0, sample["frametime_jitter"])
        self.assertIsNone(
            hardware_worker.HardwareTelemetryWorker._parse_rtss_app_entry(
                bytes(entry),
                13001,
            )
        )

    def test_rtss_session_uses_only_new_frames_and_detects_ring_overwrite(self):
        worker = hardware_worker.HardwareTelemetryWorker.__new__(hardware_worker.HardwareTelemetryWorker)
        worker.active_foreground_app = "Game.exe"
        worker._rtss_frame_boundary = worker._presentmon_frames = None
        worker.lock = threading.Lock()
        entry = bytearray(5028)
        struct.pack_into("<4I", entry, 268, 9000, 10000, 60, 10000)
        struct.pack_into("<I", entry, 924 + 1023 * 4, 10000)
        struct.pack_into("<I", entry, 924, 50000)
        source = dict(pid=1234, exe="game.exe", foreground_match=True)
        start = datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)
        with patch.object(hardware_worker.datetime, "datetime", wraps=datetime.datetime) as wall, \
                patch.object(hardware_worker.time, "perf_counter", side_effect=[1, 2, 3, 4]):
            wall.now.side_effect = [start + datetime.timedelta(seconds=i) for i in range(4)]
            for count, position, expected in ((1023, 1023, None), (1025, 1, [(10000, 1), (50000, 1)]),
                                              (1025, 1, []), (2050, 2, None)):
                struct.pack_into("<I", entry, 920, count)
                struct.pack_into("<I", entry, 5020, position)
                snapshot = worker._parse_rtss_app_entry(entry, 10200)
                batch = worker._game_frame_histogram(source, snapshot, False)
                self.assertEqual(batch.get("bins") if batch else None, expected)
            self.assertEqual(batch["frame_count"], 1025)
            self.assertEqual(batch["timing_reject_reason"], "rtss_ring_overwritten")

    def test_recent_rtss_frame_suppresses_presentmon_only_temporarily(self):
        worker = hardware_worker.HardwareTelemetryWorker.__new__(
            hardware_worker.HardwareTelemetryWorker
        )
        worker._fps_state_lock = threading.Lock()
        worker._rtss_frame_seen_monotonic = 100.0
        worker._rtss_frame_seen_pid = 1234
        worker._rtss_mapping_available = False
        with (
            patch.object(worker, "_render_active", return_value=True),
            patch.object(worker, "_read_foreground_pid", return_value=1234) as foreground,
            patch.object(hardware_worker.time, "monotonic", return_value=101.0),
        ):
            self.assertFalse(worker._presentmon_needed())
            foreground.return_value = 4321
            self.assertTrue(worker._presentmon_needed())
        with (
            patch.object(worker, "_render_active", return_value=True),
            patch.object(worker, "_read_foreground_pid", return_value=1234),
            patch.object(hardware_worker.time, "monotonic", return_value=104.0),
        ):
            self.assertTrue(worker._presentmon_needed())

    def test_available_rtss_mapping_without_frames_allows_existing_render_gate(self):
        worker = hardware_worker.HardwareTelemetryWorker.__new__(
            hardware_worker.HardwareTelemetryWorker
        )
        worker._fps_state_lock = threading.Lock()
        worker._rtss_frame_seen_monotonic = 0.0
        worker._rtss_frame_seen_pid = None
        worker._rtss_mapping_available = True
        with patch.object(hardware_worker.time, "monotonic", return_value=100.0):
            with patch.object(worker, "_render_active", return_value=True):
                self.assertTrue(worker._presentmon_needed())
            with patch.object(worker, "_render_active", return_value=False):
                self.assertFalse(worker._presentmon_needed())

    def test_rtss_mapping_without_a_frame_uses_presentmon_capture_state(self):
        status, detail = hardware_worker.HardwareTelemetryWorker._resolve_fps_capture_state(
            rtss_mapping_available=True,
            rtss_has_frame=False,
            source_available=True,
            render_active=True,
            presentmon_has_frame=False,
            started_monotonic=100.0,
            now_monotonic=120.0,
            error_detail=None,
        )
        self.assertEqual("waiting_frames", status)
        self.assertEqual("no_fresh_foreground_frame", detail)

    def test_rtss_pid_selection_prefers_os_focus_then_fresh_header_fallback(self):
        header = bytearray(96)
        struct.pack_into("<I", header, 4, 0x00020014)
        struct.pack_into("<I", header, 68, 4321)

        self.assertEqual(
            [1234, 4321],
            hardware_worker.HardwareTelemetryWorker._rtss_candidate_pids(
                bytes(header),
                1234,
            ),
        )
        self.assertEqual(
            [4321],
            hardware_worker.HardwareTelemetryWorker._rtss_candidate_pids(
                bytes(header),
                4321,
            ),
        )
        self.assertEqual(
            [4321],
            hardware_worker.HardwareTelemetryWorker._rtss_candidate_pids(
                bytes(header),
                None,
            ),
        )

    def test_rtss_desktop_renderer_match_is_exact_and_path_safe(self):
        entry = bytearray(264)
        path = b"E:\\Steam\\wallpaper64.exe"
        entry[4:4 + len(path)] = path
        self.assertEqual(hardware_worker.HardwareTelemetryWorker._rtss_entry_executable(entry), "wallpaper64.exe")
        self.assertTrue(
            hardware_worker.HardwareTelemetryWorker._rtss_entry_is_desktop_renderer(entry)
        )
        other = bytearray(264)
        other_name = b"not-wallpaper64.exe"
        other[4:4 + len(other_name)] = other_name
        self.assertFalse(
            hardware_worker.HardwareTelemetryWorker._rtss_entry_is_desktop_renderer(other)
        )

    def test_rtss_ignored_overlay_skips_transient_desktop_utilities_only(self):
        for path in (
            b"E:\\Tools\\QuickClipboard\\quickclipboard.exe",
            b"C:\\Tools\\ClickShow\\ClickShow.exe",
            b"E:\\Program Files\\PixPin\\PixPin.exe",
            b"C:\\Windows\\System32\\dwm.exe",
        ):
            entry = bytearray(264)
            entry[4:4 + len(path)] = path
            self.assertTrue(
                hardware_worker.HardwareTelemetryWorker._rtss_entry_is_ignored_overlay(entry),
                msg=path,
            )
        for path in (b"E:\\Steam\\wallpaper64.exe", b"E:\\Games\\Frostpunk2.exe", b"C:\\Bench\\3DMark.exe"):
            entry = bytearray(264)
            entry[4:4 + len(path)] = path
            self.assertFalse(
                hardware_worker.HardwareTelemetryWorker._rtss_entry_is_ignored_overlay(entry),
                msg=path,
            )

    def test_schema_bootstrap_runs_once_without_ddl_on_reconnect(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8-sig")
        schema = (ROOT / "schema.sql").read_text(encoding="utf-8-sig")
        tree = ast.parse(source)
        helper = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "ensure_fps_capture_schema"
        )
        publisher = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "_publish_pending_telemetry"
        )
        helper_source = ast.unparse(helper)
        self.assertIn("fps_capture_status", helper_source)
        self.assertIn("fps_capture_detail", helper_source)
        self.assertIn("disk_read_mb_s", helper_source)
        self.assertIn("disk_write_mb_s", helper_source)
        self.assertEqual(1, sum(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "ensure_fps_capture_schema"
            for node in ast.walk(publisher)
        ))
        self.assertIn("fps_capture_status", schema)
        self.assertIn("fps_capture_detail", schema)
        self.assertIn("disk_read_mb_s", schema)
        self.assertIn("disk_write_mb_s", schema)

    def test_insert_carries_status_and_detail_as_two_new_parameters(self):
        worker = hardware_worker.HardwareTelemetryWorker.__new__(
            hardware_worker.HardwareTelemetryWorker
        )
        conn = _Connection()
        data = {
            "current_fps": 0.0, "average_fps": 0.0,
            "one_percent_low_fps": 0.0, "frametime_ms": 0.0,
            "frametime_jitter": 0.0, "fps_capture_status": "waiting_frames",
            "fps_capture_detail": "no_fresh_foreground_frame",
            "cpu_total_usage": 1.0, "cpu_vcore_voltage": None,
            "cpu_clock_mhz": 1, "cpu_package_temp": 1.0,
            "cpu_package_power": 1.0, "system_dpc_latency": 1.0,
            "system_context_switches": 1, "gpu_usage": None,
            "gpu_core_voltage": None, "gpu_core_clock": None,
            "gpu_mem_clock": None, "gpu_core_temp": None,
            "gpu_hotspot_temp": None, "gpu_board_power": None,
            "gpu_throttling_reasons": None, "pcie_bus_utilization": None,
            "system_ram_usage_pct": 1.0, "system_commit_size_gb": 1.0,
            "system_hard_page_faults": 0, "disk_max_latency_ms": 0.0,
            "disk_busy_pct": 0.0, "disk_temperature_c": 49.0, "pagefile_usage_pct": 4.5,
            "disk_read_mb_s": 128.5, "disk_write_mb_s": 24.25,
            "network_ping_ms": None, "is_packet_loss": False,
            "network_jitter": 0.0, "cpu_ccd0_usage": 0.0,
            "cpu_ccd1_usage": 0.0,
        }

        asyncio.run(worker.write_to_db(_Pool(conn), data, datetime.datetime.now(datetime.timezone.utc)))

        self.assertEqual(1, len(conn.calls))
        call = conn.calls[0]
        self.assertIn("fps_capture_status, fps_capture_detail", call[0])
        self.assertIn("disk_read_mb_s, disk_write_mb_s", call[0])
        self.assertIn("$41", call[0])
        self.assertEqual(42, len(call))  # SQL plus 41 fact values, including provenance and disk IO.
        self.assertEqual("waiting_frames", call[7])
        self.assertEqual("no_fresh_foreground_frame", call[8])
        self.assertEqual((0.0, 49.0, 4.5, 128.5, 24.25), call[-5:])

        legacy_data = {k: v for k, v in data.items() if k not in ("disk_read_mb_s", "disk_write_mb_s")}
        asyncio.run(worker.write_to_db(_Pool(conn), legacy_data, datetime.datetime.now(datetime.timezone.utc)))
        self.assertEqual((None, None), conn.calls[1][-2:])

    def test_physical_disk_io_delta_guards_and_error_isolation(self):
        worker = hardware_worker.HardwareTelemetryWorker.__new__(
            hardware_worker.HardwareTelemetryWorker
        )
        mib = 1048576

        # 1. First sample establishes baseline and returns (None, None).
        with patch.object(
            hardware_worker.psutil,
            "disk_io_counters",
            return_value=SimpleNamespace(read_bytes=10 * mib, write_bytes=5 * mib),
        ) as mock_io:
            self.assertEqual((None, None), worker._sample_physical_disk_io(100.0))
            mock_io.assert_called_once_with(perdisk=False, nowrap=False)

        # 2. Normal delta calculation (including exact zero transfer).
        with patch.object(
            hardware_worker.psutil,
            "disk_io_counters",
            return_value=SimpleNamespace(read_bytes=30 * mib, write_bytes=10 * mib),
        ):
            r, w = worker._sample_physical_disk_io(102.0)
            self.assertAlmostEqual(10.0, r)
            self.assertAlmostEqual(2.5, w)

        with patch.object(
            hardware_worker.psutil,
            "disk_io_counters",
            return_value=SimpleNamespace(read_bytes=30 * mib, write_bytes=10 * mib),
        ):
            self.assertEqual((0.0, 0.0), worker._sample_physical_disk_io(103.0))

        # 3. Counter wrap / hot-unplug decrease produces (None, None) and re-anchors cleanly.
        with patch.object(
            hardware_worker.psutil,
            "disk_io_counters",
            return_value=SimpleNamespace(read_bytes=4 * mib, write_bytes=12 * mib),
        ):
            self.assertEqual((None, None), worker._sample_physical_disk_io(104.0))

        with patch.object(
            hardware_worker.psutil,
            "disk_io_counters",
            return_value=SimpleNamespace(read_bytes=6 * mib, write_bytes=13 * mib),
        ):
            r, w = worker._sample_physical_disk_io(105.0)
            self.assertAlmostEqual(2.0, r)
            self.assertAlmostEqual(1.0, w)

        # Write-side drop alone is also rejected cleanly.
        with patch.object(
            hardware_worker.psutil,
            "disk_io_counters",
            return_value=SimpleNamespace(read_bytes=8 * mib, write_bytes=1 * mib),
        ):
            self.assertEqual((None, None), worker._sample_physical_disk_io(106.0))

        # 4. dt anomalies (<= 0, > 30, NaN) return (None, None) without spikes; dt == 30 is allowed.
        with patch.object(
            hardware_worker.psutil,
            "disk_io_counters",
            return_value=SimpleNamespace(read_bytes=18 * mib, write_bytes=4 * mib),
        ):
            self.assertEqual((None, None), worker._sample_physical_disk_io(106.0))
            self.assertEqual((None, None), worker._sample_physical_disk_io(105.5))
            self.assertEqual((None, None), worker._sample_physical_disk_io(float("nan")))
            self.assertEqual((None, None), worker._sample_physical_disk_io(105.5))
            self.assertEqual((None, None), worker._sample_physical_disk_io(136.0))

        with patch.object(
            hardware_worker.psutil,
            "disk_io_counters",
            return_value=SimpleNamespace(read_bytes=48 * mib, write_bytes=19 * mib),
        ):
            r, w = worker._sample_physical_disk_io(166.0)
            self.assertAlmostEqual(1.0, r)
            self.assertAlmostEqual(0.5, w)

        # 5. Exception / None / negative raw counter fallback resets baseline cleanly.
        with patch.object(
            hardware_worker.psutil,
            "disk_io_counters",
            side_effect=OSError("diskperf unavailable"),
        ):
            self.assertEqual((None, None), worker._sample_physical_disk_io(167.0))
        self.assertIsNone(worker._disk_io_prev)

        with patch.object(hardware_worker.psutil, "disk_io_counters", return_value=None):
            self.assertEqual((None, None), worker._sample_physical_disk_io(168.0))

        with patch.object(
            hardware_worker.psutil,
            "disk_io_counters",
            return_value=SimpleNamespace(read_bytes=-1, write_bytes=0),
        ):
            self.assertEqual((None, None), worker._sample_physical_disk_io(169.0))

        # Recovery after failure starts with a fresh baseline, then emits clean delta.
        with patch.object(
            hardware_worker.psutil,
            "disk_io_counters",
            return_value=SimpleNamespace(read_bytes=100 * mib, write_bytes=50 * mib),
        ):
            self.assertEqual((None, None), worker._sample_physical_disk_io(170.0))

        worker.reset_disk_io_baseline()
        self.assertIsNone(worker._disk_io_prev)

    def test_storage_temperature_uses_actual_disk_sensor_and_its_main_reading(self):
        read = hardware_worker.HardwareTelemetryWorker.disk_temperature
        self.assertEqual(read({
            "/nvme/0/temperature/0": ("Composite Temperature", "49.0 °C"),
            "/nvme/0/temperature/1": ("Temperature #1", "62.1 °C"),
            "/nvme/1/temperature/0": ("Temperature", "35.0 °C"),
            "/nvme/1/temperature/10": ("Warning Temperature", "89.0 °C"),
            "/ssd/0/temperature/1": ("Temperature #1", "-239.2 °C"),
            "/gpu-nvidia/0/temperature/0": ("Temperature", "70.0 °C"),
        }), 49.0)
        self.assertIsNone(read({"/nvme/1/temperature/10": ("Critical Temperature", "99.0 °C")}))


if __name__ == "__main__":
    unittest.main()
