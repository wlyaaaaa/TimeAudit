import datetime as dt
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import game_live_reader as games
import smooth_history_reader as reader


class SmoothHistoryTest(unittest.TestCase):
    def test_game_focus_survives_idle_but_not_lock_or_background(self):
        now = dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc)
        at = [(now + dt.timedelta(seconds=i)).isoformat() for i in range(7)]
        path = r"C:\Games\Game.exe"
        rows = [[at[0], at[6], "system_idle", None, None, None],
                [at[1], at[2], "system_lockscreen", None, None, None],
                [at[0], at[4], "game.exe", 8, path, None]]
        with (patch.object(games, "query", side_effect=[rows, []]),
              patch.object(games, "classify", return_value=("game", "Game"))):
            evidence = games.read_game_evidence(now, now + dt.timedelta(seconds=6), timeout=1)
        game_spans = [(s, e) for s, e, _, _, kind, _ in evidence if kind == "game"]
        self.assertEqual(game_spans, [(games.parse_utc(at[s]), games.parse_utc(at[e]))
                                      for s, e in ((0, 1), (2, 4))])

    def test_live_game_focus_survives_input_idle_but_not_lock(self):
        now = dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc)
        health = dict(focus_pid=8, focus_active=False)
        focus = dict(pid=8, path=r"C:\Games\Game.exe", name="game.exe", at=now.isoformat())
        with (patch.object(games, "read_focus", return_value=(health, now, now)),
              patch.object(games, "query", return_value=[dict(focus=focus)]),
              patch.object(games, "classify", return_value=("game", "Game"))):
            self.assertTrue(games.read_live_game_status(now)["foreground"]["active"])
            health["locked"] = True
            self.assertFalse(games.read_live_game_status(now)["foreground"]["active"])

    def test_measured_spikes_and_simultaneous_program_hangs_keep_evidence(self):
        now = dt.datetime(2026, 11, 28, tzinfo=dt.timezone.utc)
        game_path = r"C:\Games\Game.exe"
        start = now - dt.timedelta(minutes=1)
        old = now - dt.timedelta(days=2)
        focus = [[s.isoformat(), (s+d).isoformat(), "game.exe", pid, game_path, None]
                 for s,d,pid in [(start,dt.timedelta(seconds=6),8),(old,dt.timedelta(minutes=1),7)]]
        usage = [entry[:3]+[None,None,None] for entry in focus]
        usage.append([start.isoformat(), (start+dt.timedelta(seconds=4)).isoformat(), "idle", None, None, None])
        t = start.timestamp()
        last_spike = start + dt.timedelta(seconds=4, milliseconds=300)
        row = dict(games=[[0,t,20,start.isoformat(),26,2],[0,t+3,125,last_spike.isoformat(),8,1]],
                   game_batches=[[0,t,t+1,70,"rtss",None],[0,t+1,t+2.5,0,"rtss",None],
                                 [0,t+2.5,t+6,125,"presentmon",[[t+2.9,68000],[last_spike.timestamp(),125000]]]],
                   hung=[[t,1,3,"first.exe"],[t,2,4,"second.exe"],[t+3,1,3,"first.exe"]],
                   sampled=None, bands=[[t,t+6,None,60.0]], apps=None, last_frame=start.isoformat(), recorded=None)
        with (patch.object(games,"query",side_effect=[usage+focus, []]),
              patch.object(games,"classify",return_value=("game","Game")),
              patch.object(games,"read_archive_game_sessions",return_value=[]),
              patch.object(reader,"query",return_value=[row])):
            result = reader.read_smooth_history(now)
        game, first, second = result["stutters"]["events"]
        self.assertEqual((game["kind"], game["max_frame_ms"], game["start"], game["end"]),
                         ("game",125,t,t+6))
        self.assertEqual(game["last_observed"], last_spike.timestamp())
        self.assertEqual((first["samples"],second["samples"]), (2,1))
        self.assertEqual(first["last_observed"], t+3)
        self.assertNotEqual(first["id"],second["id"])
        self.assertEqual(result["summary"]["program_hangs"],2)
        self.assertFalse(result["summary"]["hang_complete"])
        self.assertIsNone(result["fps"]["sources"][0]["process_name"])
        history = result["game_history"]
        self.assertEqual((history["game_name"],history["seconds"]), ("Game",6))
        latest, previous = history["latest_session"], history["previous_session"]
        self.assertAlmostEqual(latest["avg_fps"], 34 / 3)
        self.assertEqual(latest["game_events"], 1)
        self.assertIsNone(latest["game_events_reason"])
        self.assertIsNone(latest["low_fps"])
        self.assertEqual(latest["low_fps_reason"], "raw_frame_times_unavailable")
        self.assertEqual(previous["start"], reader.format_utc(old))
        for field in ("fps_reason", "low_fps_reason", "game_events_reason"):
            self.assertEqual(previous[field], "no_frame_samples")
        self.assertFalse(history["complete"])

    def test_session_zero_requires_continuous_game_frame_receipts(self):
        now = dt.datetime(2026, 11, 28, tzinfo=dt.timezone.utc)
        recent, earlier = (now - dt.timedelta(seconds=n) for n in (60, 3720))
        evidence = [(s, s+dt.timedelta(seconds=6), pid, r"C:\Games\Game.exe", "game", "Game")
                    for s, pid in ((recent, 8), (earlier, 7))]
        t, e = recent.timestamp(), earlier.timestamp()
        samples = [[0,t,20,recent.isoformat(),50,1], [0,t+3,20,recent.isoformat(),50,1],
                   [1,e,20,earlier.isoformat(),50,1],[1,e+3,20,earlier.isoformat(),50,1]]
        row = dict(games=samples, game_batches=[[0,t,t+6,0,"rtss",None],
                                                [1,e,e+6,75,"rtss",None]],
                   hung=None, sampled=None, bands=None, apps=None, last_frame=None,
                   recorded=[(e,e+6),(t,t+6)])
        with (patch.object(reader, "read_game_evidence", return_value=evidence),
              patch.object(games, "read_archive_game_sessions", return_value=[]),
              patch.object(reader, "query", return_value=[row])):
            result = reader.read_smooth_history(now)
        self.assertIn(dict(start=e,end=e+6,reason="rtss_frame_timing_unavailable"),
                      result["summary"]["game_event_gaps"])
        self.assertFalse(result["summary"]["game_complete"])
        history = result["game_history"]
        latest, previous = history["latest_session"], history["previous_session"]
        self.assertEqual(latest["game_events"], 0)
        self.assertEqual(previous["avg_fps"], 50)
        self.assertIsNone(previous["game_events"])
        self.assertEqual(previous["game_events_reason"], "frame_coverage_gap")
        unknown = reader.session_performance(dict(previous, start=None), [], {}, {})
        self.assertIsNone(unknown["avg_fps"])
        self.assertIsNone(unknown["game_events"])
        self.assertEqual(unknown["fps_reason"], "session_start_unknown")

    def test_window_start_may_continue_a_game_event_from_an_unmeasured_cell(self):
        now = dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc)
        a = now - reader.DAY
        game_start, game_end = a - dt.timedelta(seconds=3), a + dt.timedelta(seconds=6)
        evidence = [(game_start, game_end, 8, "game.exe", "game", "Game"),
                    (game_end, now, None, "", "away", None)]
        t = a.timestamp()
        row = dict(games=None, game_batches=[[0,t,t+6,80,"presentmon",[[t+0.1,80000]]]],
                   hung=None, sampled=None, bands=None, apps=None, last_frame=None,
                   recorded=[(t-3,now.timestamp())])
        with (patch.object(reader, "read_game_evidence", return_value=evidence),
              patch.object(reader, "fill_archive_game_sessions"),
              patch.object(games, "read_archive_game_sessions", return_value=[]),
              patch.object(reader, "query", return_value=[row])):
            summary = reader.read_smooth_history(now)["summary"]
        self.assertFalse(summary["game_complete"])
        self.assertEqual(summary["game_event_gaps"],
                         [dict(start=t,end=t+3,reason="game_count_boundary_unconfirmed")])

    def test_unobserved_ranges_remain_unknown(self):
        now = dt.datetime(2026, 11, 28, tzinfo=dt.timezone.utc)
        row = dict(games=None, hung=None, sampled=None, bands=None, apps=None, last_frame=None, recorded=None)
        with (patch.object(reader,"read_game_evidence",return_value=[]),
              patch.object(reader,"query",return_value=[row]),
              patch.object(games,"read_archive_game_sessions",return_value=[])):
            result = reader.read_smooth_history(now)
        self.assertIsNone(result["summary"]["game_events"])
        self.assertIsNone(result["summary"]["program_hangs"])
        self.assertFalse(result["summary"]["hang_complete"])
        self.assertIsNone(result["summary"]["program_sampled_at"])
        self.assertIsNone(result["game_history"]["played"])
        self.assertEqual(result["summary"]["game_uncovered_seconds"],86400)
        self.assertEqual(result["summary"]["game_uncovered_spans"],
                         [((now-reader.DAY).timestamp(), now.timestamp())])

    def test_game_coverage_separates_missing_identity_and_frames(self):
        now = dt.datetime(2026, 11, 28, tzinfo=dt.timezone.utc)
        start = now - reader.DAY
        at = lambda seconds: start + dt.timedelta(seconds=seconds)
        evidence = [
            (start, at(10), 1, r"C:\Program Files\App.exe", "unknown", None),
            (at(20), at(30), 2, r"C:\Games\Game.exe", "game", "Game"),
            (at(30), now, 3, r"C:\Program Files\Editor.exe", "non_game", None),
        ]
        row = dict(games=None, hung=None, sampled=None, bands=None, apps=None, last_frame=None,
                   recorded=[(start.timestamp(), at(17).timestamp()), (at(20).timestamp(), now.timestamp())])
        with (patch.object(reader, "read_game_evidence", return_value=evidence),
              patch.object(reader, "query", return_value=[row]),
              patch.object(games, "read_archive_game_sessions", return_value=[])):
            result = reader.read_smooth_history(now)
        summary = result["summary"]
        self.assertEqual(summary["game_uncovered_spans"], [(at(17).timestamp(), at(20).timestamp())])
        self.assertEqual([(x["start"]-start.timestamp(), x["end"]-start.timestamp(), x["reason"])
                          for x in summary["game_event_gaps"]],
                         [(0,10,"foreground_identity_unconfirmed"), (10,17,"foreground_evidence_discontinuous"),
                          (17,20,"foreground_recording_missing"), (20,30,"frame_coverage_missing")])
        self.assertEqual((summary["game_uncovered_seconds"], summary["game_unrecognized_seconds"]), (3, 10))
        self.assertEqual(summary["game_recording_basis"], "foreground_or_usage")
        self.assertFalse(summary["game_complete"])
        self.assertIsNone(result["game_history"]["latest_session"]["game_events"])

    def test_hang_counts_distinguish_sampled_zero_excluded_day_and_empty_day(self):
        now = dt.datetime(2026, 11, 28, 16, tzinfo=dt.timezone.utc)  # Beijing midnight
        yesterday = now - reader.DAY
        excluded = yesterday - reader.DAY
        sample_at = reader.format_utc(now - dt.timedelta(seconds=3))
        evidence = [(excluded, yesterday, None, "", "away", None)]
        gap = dict(start=yesterday.timestamp(), end=now.timestamp(), reason="window_scan_failed")
        samples = [[yesterday.timestamp(), sample_at, False, [gap]],
                   [excluded.timestamp(), None, True, []], [now.timestamp(), None, False, []]]
        row = dict(games=None, hung=None, sampled=samples, bands=None, apps=None, last_frame=None, recorded=None)
        with (patch.object(reader, "read_game_evidence", return_value=evidence),
              patch.object(reader, "query", return_value=[row]),
              patch.object(games, "read_archive_game_sessions", return_value=[])):
            result = reader.read_smooth_history(now)
        summary = result["summary"]
        self.assertEqual((summary["program_hangs"], summary["hang_complete"]), (0, False))
        self.assertEqual(summary["program_sampled_at"], sample_at)
        self.assertEqual(summary["hang_event_gaps"], [gap])
        self.assertEqual(result["stutters"]["observed_at"]["hang"], sample_at)
        self.assertEqual([(d["day"], d["program_hangs"], d["hang_complete"], d["program_sampled_at"])
                          for d in result["daily_stutters"][-3:]],
                         [("2026-11-27", 0, True, None), ("2026-11-28", 0, False, sample_at),
                          ("2026-11-29", None, False, None)])

    def test_archive_populates_sessions_without_changing_recent_coverage(self):
        now = dt.datetime(2026, 11, 28, tzinfo=dt.timezone.utc)
        recent = [(now-dt.timedelta(days=1), now, None, "", "away", None)]
        archived = [dict(game_name="Archived game", start=reader.format_utc(now-dt.timedelta(days=n,hours=1)),
                         end=reader.format_utc(now-dt.timedelta(days=n))) for n in (1, 10, 12)]
        row = dict(games=None, hung=None, sampled=None, bands=None, apps=None, last_frame=None, recorded=None)
        with (patch.object(reader,"read_game_evidence",return_value=recent),
              patch.object(reader,"query",side_effect=([row], [None])),
              patch.object(games,"read_archive_game_sessions",return_value=archived)):
            result = reader.read_smooth_history(now)
        history = result["game_history"]
        for key, expected in zip(("latest_session", "previous_session"), archived[1:]):
            self.assertEqual(history[key], dict(expected, low_fps=None, low_fps_reason="raw_frame_times_unavailable"))
        self.assertTrue(history["complete"])
        self.assertFalse(history["played"])
        self.assertEqual(history["seconds"],0)
        self.assertEqual(result["summary"]["game_events"],0)

    def test_verified_archive_cache_survives_an_exhausted_refresh_budget(self):
        cutoff = dt.datetime(2026, 11, 21, tzinfo=dt.timezone.utc)
        bucket = int(cutoff.timestamp()) // games.ARCHIVE_BUCKET_SECONDS + 1
        previous = dict(game_name="Old game", start="2026-09-04T09:04:55Z", end="2026-09-04T09:05:39Z")
        history = dict(latest_session=None, previous_session=None)
        with (patch.object(games, "_archive_cache", (bucket, (previous,))),
              patch.object(games, "query", side_effect=AssertionError("warm history must skip SQL"))):
            games.fill_archive_game_sessions(history, cutoff, deadline=0)
        self.assertEqual(history["latest_session"], previous)

    def test_first_successful_histogram_keeps_its_beijing_date(self):
        now = dt.datetime(2026, 12, 1, 18, tzinfo=dt.timezone.utc)
        spans = [(now - dt.timedelta(days=i, minutes=2), pid) for i, pid in enumerate((8, 7))]
        evidence = [(start, start + dt.timedelta(seconds=3), pid, r"C:\Games\Game.exe", "game", "Game")
                    for start, pid in spans]
        start = spans[0][0]
        raw = dict(games=[[0, start.timestamp(), 10, start.isoformat(), 100, 1]],
                   session_lows={"latest_session": None, "previous_session": None},
                   hung=None, sampled=None, bands=None, apps=None, last_frame=None, recorded=None)
        with (TemporaryDirectory(dir=Path.cwd()) as temp,
              patch.object(reader, "LOW_FPS_DATES", Path(temp) / "dates"),
              patch.object(reader, "read_game_evidence", return_value=evidence),
              patch.object(games, "read_archive_game_sessions", return_value=[]),
              patch.object(reader, "query", return_value=[raw])):
            self.assertIsNone(reader.read_smooth_history(now)["game_history"]["low_fps_since"])
            raw["session_lows"]["latest_session"] = 75
            result = reader.read_smooth_history(now)["game_history"]
            self.assertEqual(result["low_fps_since"], "2026-12-02")
            self.assertEqual(reader.remember_low_fps_date(dict.fromkeys(reader.SESSION_KEYS)), "2026-12-02")
        latest, prior = (result[key] for key in reader.SESSION_KEYS)
        self.assertEqual((latest["low_fps"], latest["low_fps_reason"]), (75, None))
        self.assertEqual((prior["low_fps"], prior["low_fps_reason"], prior["fps_reason"]),
                         (None, "frame_histogram_coverage_gap", "no_frame_samples"))

    def test_recording_gaps_exclude_normal_cadence_and_a_confirmed_tail(self):
        observed = [(0,12), (14,22), (29,40), (70,80)]
        self.assertEqual(reader.recording_gaps(observed, 10, 60, pending=(40,61)), [(22,29)])
        self.assertEqual(reader.recording_gaps(observed, 10, 60), [(22,29), (40,60)])
        self.assertEqual(reader.recording_gaps(observed, 41, 45, pending=(40,45)), [(41,45)])
        cutoff = dt.datetime.fromisoformat("2026-12-10T10:20:00.061272+08:00")
        end = cutoff.timestamp()
        gap_start = (cutoff.replace(microsecond=0) - dt.timedelta(seconds=20)).timestamp()
        with TemporaryDirectory() as temp, patch.object(games, "ROOT", Path(temp)):
            path = Path(temp) / "log/ahk_health.json"
            path.parent.mkdir()
            health = dict(state="healthy", focus_sample_utc="20261210022001.100", focus_since_utc="20261210021939.000")
            for extra in ({}, {"focus_since_utc": "20261210021949.000"}, {"state": "degraded"},
                          {"focus_sample_utc": "20261210022050.000"}):
                path.write_text(json.dumps(dict(health, **extra)), encoding="utf-8")
                self.assertIsNone(games.read_focus(cutoff)[1])
                self.assertEqual(reader.recording_gaps([(end-60,gap_start)], end-60, end,
                                                       pending=reader.recording_tail(cutoff)), [(gap_start,end)] if extra else [])
            heartbeat = path.with_name("telemetry_heartbeat")
            heartbeat.write_text(cutoff.isoformat(), encoding="ascii")
            cases = [(8, cutoff, [(gap_start,gap_start+3)]),
                     (7, cutoff, []), (8, cutoff-dt.timedelta(minutes=1), [])]
            with patch.object(reader, "HEARTBEAT_FILE", heartbeat):
                for pid, published, expected in cases:
                    heartbeat.write_text(published.isoformat(), encoding="ascii")
                    path.write_text(json.dumps(dict(health, focus_pid=pid)), encoding="utf-8")
                    opened = reader.open_recording_span((end-600, 8), cutoff)
                    gaps = [(gap_start-30,gap_start-25), (gap_start,gap_start+3)]
                    missing, pending = reader.split_open_recording_gaps(gaps, opened, end-600, end)
                    self.assertEqual((missing, pending), ([span for span in gaps if span not in expected], expected))
