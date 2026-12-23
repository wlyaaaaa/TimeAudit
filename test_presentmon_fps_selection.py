# -*- coding: utf-8 -*-
import ast
import datetime as dt
import threading
import unittest
from collections import defaultdict
from pathlib import Path
from unittest import mock

import hardware_worker


class PresentMonFpsSelectionTest(unittest.TestCase):
    def test_overlay_keeps_identity_through_jitter_but_never_replays_fps(self):
        import game_overlay
        worker = self.make_worker()
        worker._overlay_probe = (100, 77, "game.exe")
        worker._overlay_sample = None
        worker._overlay_ready = mock.Mock()
        worker.stop_event = mock.Mock()
        worker.stop_event.is_set.side_effect = [False, False, False, True]
        worker._read_foreground_pid = lambda: 77
        with (mock.patch.object(game_overlay.mmap, "mmap"), mock.patch.object(game_overlay, "publish"),
              mock.patch.object(game_overlay, "GameOverlayWindow") as window,
              mock.patch.object(game_overlay, "is_game", return_value=True),
              mock.patch.object(game_overlay.time, "monotonic", side_effect=[100, 102.5, 102.501])):
            game_overlay.run(worker)
        self.assertEqual(window.return_value.update.call_args_list, [mock.call(77, None)] * 2)
        window.return_value.close.assert_called_once()

    def make_worker(self):
        worker = hardware_worker.HardwareTelemetryWorker.__new__(
            hardware_worker.HardwareTelemetryWorker
        )
        worker.app_windows = defaultdict(list)
        worker.app_last_update = {}
        worker.lock = threading.Lock()
        worker.active_foreground_app = ""
        worker.active_foreground_pid = None
        worker._rtss_frame_boundary = worker._presentmon_frames = None
        return worker

    def test_qpc_rows_keep_frame_ownership_and_drain_once(self):
        worker = self.make_worker()
        worker.active_foreground_app = "game.exe"
        worker._presentmon_qpc_frequency = 1000
        source = dict(pid=42, exe="game.exe", foreground_match=True)
        header = dict(application=0, processid=1, swapchainaddress=2, timeinqpc=3, msbetweenpresents=4)
        with mock.patch.object(hardware_worker.time, "perf_counter", side_effect=[10, 10.2, 10.3, 10.4]), \
                mock.patch.object(hardware_worker.datetime, "datetime", wraps=dt.datetime) as clock:
            epoch = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
            clock.now.side_effect = [epoch + dt.timedelta(seconds=i) for i in (0, .2, .3, .4)]
            self.assertIsNone(worker._game_frame_histogram(source, None, True))
            for pid, chain, at, ms in ((42, "A", 10010, 10), (99, "A", 10080, 70), (42, "A", 10080, 70)):
                worker._record_presentmon_sample(["game.exe", str(pid), chain, str(at), str(ms)], header, ft_idx=4)
            batch = worker._game_frame_histogram(source, None, True)
            self.assertEqual(batch["bins"], [(10000, 1), (70000, 1)])
            self.assertEqual(batch["long_frames"], [(epoch.timestamp()+0.08, 70000)])
            self.assertIsNone(worker._game_frame_histogram(source, None, True))
            worker._record_presentmon_sample(["game.exe", "42", "B", "10090", "10"], header, ft_idx=4)
            self.assertIsNone(worker._game_frame_histogram(source, None, True))

    def test_expired_process_windows_do_not_accumulate_or_cross_switches(self):
        worker = self.make_worker()
        header = {"application": 0, "processid": 1, "msbetweenpresents": 2}
        for pid in range(1, 1001):
            self.assertTrue(worker._record_presentmon_sample(["game.exe", str(pid), "10"],
                            header, ft_idx=2, observed_monotonic=pid))
        self.assertEqual(set(worker.app_windows), set(worker.app_last_update))
        self.assertLessEqual(len(worker.app_windows), 10)
        self.assertEqual(worker._select_presentmon_window("game.exe", 1000, 1000), [10])
        worker._game_rates = hardware_worker.GameRates()
        worker._game_segment = worker._overlay_observation = ((1000, "game"), True)
        worker.active_foreground_app = "game.exe"
        worker.active_foreground_pid = 999
        quality = {}
        self.assertFalse(worker._foreground_game(quality, 1000))
        self.assertTrue(quality["fps_identity_pending"])
        worker.active_foreground_pid = 1000
        self.assertTrue(worker._foreground_game({}, 1001))
        self.assertIsNone(worker._select_presentmon_window("game.exe", 1000, 1001))

    def test_samples_are_owned_by_exact_pid_and_application(self):
        worker = self.make_worker()
        header_map = {
            "application": 0,
            "processid": 1,
            "msbetweenpresents": 2,
        }

        self.assertTrue(
            worker._record_presentmon_sample(
                ["game.exe", "1001", "3.0"],
                header_map,
                app_col_name="application",
                ft_idx=2,
                observed_monotonic=100.0,
            )
        )
        self.assertTrue(
            worker._record_presentmon_sample(
                ["game.exe", "2002", "4.0"],
                header_map,
                app_col_name="application",
                ft_idx=2,
                observed_monotonic=100.0,
            )
        )

        self.assertEqual([3.0], worker.app_windows[(1001, "game")])
        self.assertEqual([4.0], worker.app_windows[(2002, "game")])

    def test_non_positive_and_obviously_invalid_frame_times_are_dropped(self):
        worker = self.make_worker()
        header_map = {
            "application": 0,
            "processid": 1,
            "msbetweenpresents": 2,
        }

        for raw_frame_time in ("0", "-1", "nan", "inf", "100000"):
            self.assertFalse(
                worker._record_presentmon_sample(
                    ["game.exe", "1001", raw_frame_time],
                    header_map,
                    app_col_name="application",
                    ft_idx=2,
                    observed_monotonic=100.0,
                )
            )

        self.assertEqual([], worker.app_windows[(1001, "game")])

    def test_monotonic_record_gap_clears_the_previous_window(self):
        worker = self.make_worker()
        header_map = {
            "application": 0,
            "processid": 1,
            "msbetweenpresents": 2,
        }

        for frame_time, observed_monotonic in (("10.0", 100.0), ("20.0", 106.0)):
            self.assertTrue(
                worker._record_presentmon_sample(
                    ["game.exe", "1001", frame_time],
                    header_map,
                    app_col_name="application",
                    ft_idx=2,
                    observed_monotonic=observed_monotonic,
                )
            )

        self.assertEqual([20.0], worker.app_windows[(1001, "game")])

    def test_missing_fresh_foreground_pid_does_not_fall_back_to_other_app(self):
        worker = self.make_worker()
        now = 200.0
        worker.app_windows[(1001, "game")] = [3.57]
        worker.app_last_update[(1001, "game")] = now - 6.0
        worker.app_windows[(2002, "other")] = [3.03]
        worker.app_last_update[(2002, "other")] = now - 1.0

        selected = worker._select_presentmon_window(
            "game.exe", foreground_pid=1001, now_monotonic=now
        )

        self.assertIsNone(selected)

    def test_fresh_foreground_pid_selects_only_its_window(self):
        worker = self.make_worker()
        now = 200.0
        worker.app_windows[(1001, "game")] = [3.57]
        worker.app_last_update[(1001, "game")] = now - 1.0
        worker.app_windows[(2002, "game")] = [3.03]
        worker.app_last_update[(2002, "game")] = now - 1.0

        selected = worker._select_presentmon_window(
            "game.exe", foreground_pid=1001, now_monotonic=now
        )

        self.assertEqual([3.57], selected)

    def test_wall_clock_rollback_cannot_keep_a_stale_window_fresh(self):
        worker = self.make_worker()
        header_map = {
            "application": 0,
            "processid": 1,
            "msbetweenpresents": 2,
        }

        with (
            mock.patch(
                "hardware_worker.time.monotonic",
                side_effect=[100.0, 106.0],
            ),
            mock.patch("hardware_worker.time.time", side_effect=[200.0, 100.0]),
        ):
            self.assertTrue(
                worker._record_presentmon_sample(
                    ["game.exe", "1001", "10.0"],
                    header_map,
                    app_col_name="application",
                    ft_idx=2,
                )
            )
            selected = worker._select_presentmon_window(
                "game.exe",
                foreground_pid=1001,
            )

        self.assertIsNone(selected)


class PresentMonForegroundWiringTest(unittest.TestCase):
    def test_main_passes_tracker_pid_with_foreground_application(self):
        source = Path(__file__).with_name("main.py").read_text(encoding="utf-8-sig")
        tree = ast.parse(source)
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "collect_hardware_snapshot"
        ]

        self.assertEqual(1, len(calls))
        self.assertEqual(2, len(calls[0].args))
        self.assertIsInstance(calls[0].args[1], ast.Name)
        self.assertEqual("hardware_pid", calls[0].args[1].id)

        identity_assignments = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Tuple) for target in node.targets)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "_sample_current_foreground_identity"
        ]
        self.assertEqual(1, len(identity_assignments))
        target_names = {
            element.id
            for target in identity_assignments[0].targets
            for element in target.elts
            if isinstance(element, ast.Name)
        }
        self.assertIn("hardware_pid", target_names)
        self.assertLess(identity_assignments[0].lineno, calls[0].lineno)


if __name__ == "__main__":
    unittest.main()
