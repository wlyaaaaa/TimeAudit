import datetime as dt
import json
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import game_live_reader as games
import smooth_history_reader as reader


class SmoothHistoryTest(unittest.TestCase):
    def test_frame_spacing_density_and_switch(self):
        def curve(times, spans):
            gaps = []
            rows = {t: [t, 0 if t == 0 else 60, None, None, None, None] for t in times}
            points = reader.frame_series(rows, spans, gaps)
            self.assertEqual([p for p in points if p[1] is not None], list(rows.values()))
            return [p[0] for p in points if p[1] is None], gaps
        self.assertEqual(curve([0, 1.6, 4.1], [(0, 5)]), ([], []))
        self.assertEqual(curve([0, 2.500001], [(0, 3)]), ([1], []))
        self.assertEqual(curve([0, 1.8], [(0, 1), (1.5, 2)]), ([1], []))
        self.assertEqual(curve([0, 1, 2], [(0, 1), (1.5, 2)]), ([1.5], []))
        self.assertIn("0 个", curve([], [(0, 60)])[1][0][1])
        times = [t for t in range(60) if t not in (5, 15, 25, 35, 45)]
        self.assertEqual(curve(times, [(0, 60)]), ([], []))
        times.remove(55)
        breaks, notes = curve(times, [(0, 60)])
        self.assertEqual(len(breaks), 1)
        self.assertIn("54", notes[0][1])
        self.assertEqual(curve(times, [(0, 59.9)]), ([], []))

    def test_live_switch_does_not_reuse_batch_or_call_pending_game_desktop(self):
        now = dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc)
        early = now - dt.timedelta(seconds=3)
        focus = dict(pid=7, name="game.exe", path=r"C:\Games\game.exe",
                     at=(now-dt.timedelta(seconds=1)).isoformat())
        health = dict(focus_pid=7, focus_active=True, focus_process="game.exe")
        source = dict(pid=7, exe="game.exe", foreground_match=True)
        def read(**data):
            return games.read_live_game_status(now, shared=(now.timestamp(), dict(focus=focus, **data)))
        def classify(path, parent=None, displayed=False):
            return ("game", "Game") if displayed else ("non_game", None)
        with patch.object(games, "read_focus", return_value=(health, now, early)), patch.object(games, "classify", classify):
            startup = read(fps_capture_detail="startup_counters", fps_capture_status="source_unavailable")
            self.assertEqual((startup["foreground"]["classification"], startup["fps_reason"]), ("unknown", "starting"))
            with patch.object(games, "read_focus", return_value=({}, None, None)):
                self.assertEqual(read(fps_capture_detail="startup_counters")["fps_reason"], "starting")
            for extra in (dict(fps_identity_pending=True), dict(game_frame_reject_reason="foreground_changed"),
                          dict(game_frame_histogram=dict(start=early.isoformat(), end=now.isoformat()))):
                result = read(frame_source=source, game_displayed_fps=78, **extra)
                self.assertEqual((result["frame"], result["game_fps"], result["fps_reason"]), (None, None, "identity_pending"))
                self.assertEqual(result["foreground"]["classification"], "unknown")
            for reason in ("rtss_baseline", "presentmon_baseline", "waiting_frames"):
                row = read(frame_source=source, game_displayed_fps=None, game_frame_reject_reason=reason)
                self.assertEqual((row["history"]["played"], row["game_fps"], row["fps_reason"]), (True, None, reason))
            self.assertEqual(read(frame_source=source, game_displayed_fps=0)["game_fps"], 0)

    def test_bands_in_disposable_offline_postgres(self):
        # Only the local image, no network, volumes or connection to the installed database.
        sql = """WITH b AS (SELECT to_timestamp(300) AS e), readings AS (
          SELECT to_timestamp(t) AS at,'game.exe' AS name,pid,60::float8 AS fps,
                 60::bigint AS frame_count,1::float8 AS duration,'displayed' AS basis
          FROM (SELECT t,7 AS pid FROM generate_series(0,119) t
                WHERE t NOT IN (5,15,25,35,45,65,75,85,95,105,115)
                UNION ALL VALUES (120,8),(122.5,8),(125.000001,8)) x(t,pid)
        """ + reader.SQL[reader.SQL.index("), frames AS ("):reader.SQL.index(", durations AS (")] + """
        SELECT json_agg(json_build_array(pid,sample_count,sparse) ORDER BY s) FROM bands;"""
        sql += """
        CREATE TABLE fact_system_hardware(timestamp timestamptz, fps_capture_detail text, measurement_quality jsonb);
        INSERT INTO fact_system_hardware VALUES
          (to_timestamp(0),'startup_counters','{}'),
          (to_timestamp(1),NULL,'{"fps_identity_pending":true}'),
          (to_timestamp(2),NULL,'{"game_frame_reject_reason":"foreground_changed"}'),
          (to_timestamp(3),NULL,'{"game_displayed_fps":null,"frame_source":{"pid":7,"exe":"game.exe","foreground_match":true}}');
        """ + games.FOCUS_PROBE.format(spans=json.dumps([dict(seq=9, os_pid=7, name="game.exe",
            s="1970-01-01T00:00:00Z", e="1970-01-01T00:00:04Z")])).replace(
            ":'after_utc'", "to_timestamp(0)").replace(":'until_utc'", "to_timestamp(4)")
        sql += """
        ALTER TABLE fact_system_hardware ADD COLUMN collector_instance_id text DEFAULT 'collector',
            ADD COLUMN fps_capture_status text DEFAULT 'source_unavailable';
        INSERT INTO fact_system_hardware(timestamp,fps_capture_detail,measurement_quality)
            VALUES (to_timestamp(4),'startup_counters','{}');
        CREATE TABLE fact_process_context(timestamp timestamptz,end_timestamp timestamptz,
            os_pid int,process_key int,is_foreground int);
        CREATE TABLE dim_process_registry(process_key int,process_name text,executable_path text,parent_process text);
        """
        for end in (0, 4):
            sql += games.CURRENT_SQL.replace(games.FRAME_RATE_SQL, "NULL").replace(
                ":'after_utc'", "to_timestamp(-10)").replace(":'until_utc'", f"to_timestamp({end})")
        hang_cte = reader.SQL[reader.SQL.index("), away AS ("):reader.SQL.index("\nSELECT jsonb_build_object(")]
        hang_away = json.dumps([dict(s="2026-12-31T10:00:00Z", e="2026-12-31T10:00:04Z"),
                                dict(s="2026-12-31T10:00:10Z", e="2026-12-31T10:00:12Z"),
                                dict(s="2026-12-31T10:00:18Z", e="2026-12-31T10:00:21Z")])
        hang_sql = """
        CREATE TABLE fact_process_activity(timestamp timestamptz, is_not_responding int);
        CREATE TABLE fact_window_hang_probe(slot_at timestamptz PRIMARY KEY, sample_at timestamptz NOT NULL,
            finished_at timestamptz NOT NULL, reason text);
        INSERT INTO fact_window_hang_probe VALUES
          ('2026-12-31T10:00:00Z','2026-12-31T10:00:00.7Z','2026-12-31T10:00:00.8Z',NULL),
          ('2026-12-31T10:00:03Z','2026-12-31T10:00:03.7Z','2026-12-31T10:00:03.8Z',NULL),
          ('2026-12-31T10:00:09Z','2026-12-31T10:00:10.7Z','2026-12-31T10:00:10.8Z',NULL),
          ('2026-12-31T10:00:12Z','2026-12-31T10:00:12.7Z','2026-12-31T10:00:12.8Z','window_scan_failed'),
          ('2026-12-31T10:00:18Z','2026-12-31T10:00:18.7Z','2026-12-31T10:00:18.8Z',NULL);
        """
        hang_query = ("""
        WITH b AS (SELECT '2026-12-30T10:00:21Z'::timestamptz AS s, '2026-12-31T10:00:21Z'::timestamptz AS e),
        windows AS (SELECT '2026-12-31T10:00:00Z'::timestamptz AS s, '2026-12-31T10:00:21Z'::timestamptz AS e"""
                      + hang_cte.replace("{away}", hang_away).replace(
                          "w.s=w.upper_bound-interval '24 hours'", "true")
                      + "\nSELECT jsonb_build_object('at', at, 'complete', complete, 'gaps', gaps) FROM sampled;")
        sql += hang_sql
        sql += hang_query.replace(":ta_hang_probe_source",
                                  "SELECT slot_at,sample_at,finished_at,reason FROM fact_window_hang_probe")
        sql += hang_query.replace(":ta_hang_probe_source", reader.NO_HANG_PROBES).replace(
            "'probe_not_committed'", "'probe_read_failed'")
        run = subprocess.run(["docker","run","--rm","--pull=never","--network=none","--user=postgres","-i",
                              "postgres:15-alpine","sh","-ec", """
            d=$(mktemp -d)
            initdb -A trust --no-locale -D "$d" >/dev/null
            pg_ctl -D "$d" -o "-k /tmp -h ''" -l /tmp/log start >/dev/null
            psql -h /tmp -XAtq -v ON_ERROR_STOP=1
        """], input=sql, text=True, capture_output=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        bands, hits, initial, later, hang_ok, hang_fallback = map(json.loads, run.stdout.splitlines())
        self.assertTrue(initial["frame"]["startup"])
        self.assertFalse(later["frame"]["startup"])
        self.assertEqual(bands, [[7,55,False],[7,54,True],[8,2,False],[8,1,False]])
        self.assertEqual(hits, [9])
        t0 = dt.datetime(2026, 12, 31, 10, 0, tzinfo=dt.timezone.utc).timestamp()
        self.assertEqual(hang_ok["at"], "2026-12-31T10:00:10.8+00:00")
        self.assertFalse(hang_ok["complete"])
        self.assertEqual([(round(g["start"]-t0), round(g["end"]-t0), g["reason"]) for g in hang_ok["gaps"]],
                         [(6, 9, "probe_not_committed"), (12, 15, "window_scan_failed"), (15, 18, "probe_not_committed")])
        self.assertIsNone(hang_fallback["at"])
        self.assertEqual([(round(g["start"]-t0), round(g["end"]-t0), g["reason"]) for g in hang_fallback["gaps"]],
                         [(4, 10, "probe_read_failed"), (12, 18, "probe_read_failed")])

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
                   sampled=None, bands=[[t,t+6,None,60.0,"displayed",8,6,False]], apps=None, last_frame=start.isoformat(), recorded=None)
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
        source = result["fps"]["sources"][0]
        self.assertEqual((source["pid"],source["sample_count"],source["coverage_gap"]), (8,6,False))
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

    def test_hang_samples_straddling_away_boundary_match_probe_slot(self):
        # 2026-12-31 10:45:00Z .. 10:46:00Z
        now = dt.datetime(2026, 12, 31, 10, 46, tzinfo=dt.timezone.utc)
        base = now - dt.timedelta(seconds=60)
        t = lambda s: (base + dt.timedelta(seconds=s)).timestamp()
        # Away covers [0, 14) (straddling slot [12, 15) sampled at 12.7)
        # and [22, 30) (straddling slot [21, 24) sampled at 22.7).
        # Slot [18, 21) sampled at 18.7 precedes [22, 30) cleanly.
        evidence = [
            (base, base + dt.timedelta(seconds=14), None, "", "away", None),
            (base + dt.timedelta(seconds=22), base + dt.timedelta(seconds=30), None, "", "away", None),
        ]
        hung = [
            [t(6.7), 1, 100, "fully_away.exe"],
            [t(12.7), 2, 200, "forward.exe"],
            [t(15.7), 2, 200, "forward.exe"],
            [t(18.7), 3, 300, "backward.exe"],
            [t(22.7), 3, 300, "backward.exe"],
            [t(40.7), 4, 400, "only_backward.exe"],
        ]
        evidence.append((base + dt.timedelta(seconds=40), base + dt.timedelta(seconds=50), None, "", "away", None))
        row = dict(games=None, hung=hung, sampled=[[now.timestamp() - 86400, None, True, []]],
                   bands=None, apps=None, last_frame=None, recorded=None)
        with (patch.object(reader, "read_game_evidence", return_value=evidence),
              patch.object(reader, "query", return_value=[row]),
              patch.object(games, "read_archive_game_sessions", return_value=[])):
            events = [e for e in reader.read_smooth_history(now)["stutters"]["events"] if e["kind"] == "hang"]
        self.assertEqual(
            [(e["process_name"], e["start"], e["end"], e["samples"]) for e in events],
            [
                ("forward.exe", t(14), t(18.7), 2),
                ("backward.exe", t(18.7), t(22), 2),
                ("only_backward.exe", t(39), t(40), 1),
            ],
        )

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

    def test_archive_retries_only_unmeasured_sessions_before_caching_hour(self):
        now = dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc)
        cutoff = now - 30 * reader.DAY
        first = cutoff - dt.timedelta(seconds=1)
        second = first - reader.DAY
        evidence = [(s, s+dt.timedelta(seconds=3), 7, "game.exe", "game", "Game")
                    for s in (first, second)]
        anchors = [(reader.format_utc(second-reader.DAY), None, "game.exe", 7, "game.exe", None, True)]
        bucket = int((now-7*reader.DAY).timestamp()) // games.ARCHIVE_BUCKET_SECONDS
        batch = [int(cutoff.timestamp()*1e6), int((cutoff.timestamp()+1)*1e6), 72, 1]
        data = dict(games=[[0, cutoff.timestamp(), 10, cutoff.isoformat(), 72, 1]],
                    frame_readings=[["0", cutoff.timestamp()+1, [72, None, 10, None, "displayed", None], batch]])
        timeout = reader.ActivityQueryError("query_timeout", "query", TimeoutError())
        history = dict(at=reader.format_utc(now))

        def read():
            return games.read_archive_game_sessions(bucket, timeout=20, measure=lambda rows, spans:
                reader.measure_archive(rows, spans, time.monotonic()+20, history))

        with (TemporaryDirectory() as cache, patch.object(reader, "FRAME_CACHE", Path(cache)),
              patch.object(games, "_archive_cache", (None, ())),
              patch.object(games, "catalogs", return_value=(None, {}, {}, {})),
              patch.object(games, "query", return_value=anchors) as query,
              patch.object(games, "read_game_evidence", return_value=evidence),
              patch.object(reader, "read_game_batches", side_effect=[data, timeout, dict(games=[])]) as batches):
            measured, failed = read()
            self.assertEqual((measured["avg_fps"], measured["frame_points"][0][1]), (72, 72))
            self.assertEqual(failed["fps_reason"], "frame_history_read_failed")
            self.assertIn("frame_evidence", failed)
            self.assertNotIn("frame_verified_at", failed)
            self.assertEqual(len(list(Path(cache).glob("*.json"))), 1)
            self.assertTrue(history["_archive_timeout"])
            self.assertIsNone(games._archive_cache[0])
            complete = read()
            self.assertEqual(complete[0], measured)
            self.assertEqual(complete[0]["_cutoff_batches"], [batch])
            self.assertEqual(complete[1]["fps_reason"], "no_frame_samples")
            self.assertEqual(complete[1]["frame_evidence"], failed["frame_evidence"])
            self.assertIsNone(complete[1]["avg_fps"])
            self.assertIs(read(), complete)
            self.assertEqual(query.call_count, 2)
            self.assertEqual([(call.args[2], call.args[3]) for call in batches.call_args_list],
                             [(s, s+dt.timedelta(seconds=5)) for s in (first, second, second)])

    def test_incomplete_archive_never_claims_success(self):
        now = dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc)
        archive = [dict(game_name="A", end=reader.format_utc(now-i*reader.DAY), fps_reason=reason)
                   for i, reason in enumerate((None, "no_frame_samples", "frame_history_read_failed"), 10)]
        for timeout, rows, failures in ((False, archive, 1), (True, archive[:2], 0)):
            history = dict(_archive_timeout=timeout)
            with patch.object(games, "read_archive_game_sessions", return_value=rows):
                games.fill_archive_game_sessions(history, now-7*reader.DAY, time.monotonic()+5)
            self.assertEqual((history["archive_state"], history["failed_count"], history["completed_count"]),
                             ("budget", failures, 2))

    def test_archive_proof_survives_process_restart_and_changes_with_pid(self):
        script = """
import datetime as dt, json, sys, time
from pathlib import Path
from unittest.mock import patch
import smooth_history_reader as s
from game_live_reader import summarize_game_history
s.FRAME_CACHE = Path(sys.argv[1])
now = dt.datetime(2026,12,20,tzinfo=dt.timezone.utc)
start = now-10*s.DAY
spans = [(start, start+dt.timedelta(seconds=2), int(sys.argv[2]), "a.exe", "game", "A")]
h = summarize_game_history(spans, now, sessions_from=now-11*s.DAY)
with patch.object(s, "read_game_batches", return_value={"games":[]}) as query:
    s.measure_archive(h["sessions"], spans, time.monotonic()+5, h)
row, = h["sessions"]
print(json.dumps([query.call_count, row["frame_evidence"], row["frame_verified_at"], row["fps_reason"]]))
"""
        with TemporaryDirectory() as cache:
            def read(pid):
                return json.loads(subprocess.check_output([sys.executable, "-B", "-c", script, cache, str(pid)],
                                                           cwd=Path(__file__).parent))
            cold, hot, changed = read(1), read(1), read(2)
            self.assertEqual([cold[0], hot[0], changed[0]], [1, 0, 1])
            self.assertEqual(cold[1:], hot[1:])
            self.assertEqual(hot[-1], "no_frame_samples")
            self.assertNotEqual(hot[1], changed[1])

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
