import asyncio
import datetime as dt
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import time
from threading import Event, current_thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import personal_activity_reader as reader
import reader_pg

BASE = reader.parse_utc("2026-09-01T00:00:00Z")


def row(source, start, end, process="Example.exe", key=1):
    return {"source": source, "start": reader.format_utc(BASE+dt.timedelta(seconds=start)),
            "end": None if end is None else reader.format_utc(BASE+dt.timedelta(seconds=end)),
            "process_name": process, "id": {"id": key}}


class ActivityTests(unittest.TestCase):
    @patch.object(reader, "local_rows", return_value=None)
    def test_query_failures_keep_diagnostics_without_success_output(self, direct):
        cases = [(3, 'ERROR: 55P03: canceling statement due to lock timeout\nDETAIL: private-detail\nLINE 1: private-sql', 'private-stdout', 'lock_wait'),
                 (2, 'psql: FATAL: 53300: too many clients already', '', 'connection'),
                 (1, 'Error response from daemon: invalid exec options', '', 'docker_exec'),
                 (0, '', 'private-row-not-json', 'serialization')]
        for code, stderr, stdout, stage in cases:
            with self.subTest(stage=stage), patch.object(reader.shutil, 'which', return_value='docker'), \
                 patch.object(reader, '_run_query', return_value=reader.subprocess.CompletedProcess(
                     [], code, stdout, stderr + (' password=secret-value' if stderr else ''))):
                with self.assertRaises(reader.ActivityQueryError) as caught:
                    reader.query(reader.SQL, BASE, BASE+dt.timedelta(hours=1))
            error = caught.exception
            self.assertEqual(str(error), 'query_failed')
            self.assertEqual(error.diagnostic['stage'], stage)
            self.assertNotIn('secret-value', json.dumps(error.diagnostic))
            self.assertNotIn('private-row-not-json', json.dumps(error.diagnostic))
            self.assertFalse(any(x in json.dumps(error.diagnostic) for x in ('private-detail', 'private-sql', 'private-stdout')))
            if stage == 'lock_wait':
                self.assertEqual(error.diagnostic['sqlstate'], '55P03')
                self.assertEqual(error.diagnostic['exit_code'], 3)

    def test_query_diagnostic_survives_cli_error_output(self):
        error = reader.ActivityQueryError('query_failed', 'lock_wait', RuntimeError('lock timeout'))
        with patch.object(reader, 'read_activity', side_effect=error), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = reader.main(['--after', '2026-09-01T00:00:00Z', '--until', '2026-09-02T00:00:00Z'])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output.getvalue())['diagnostic'], error.diagnostic)

    @patch.object(reader, "local_rows", return_value=None)
    def test_query_distinguishes_docker_exec_timeout_from_sql_timeout(self, direct):
        with patch.object(reader.shutil, "which", return_value="docker"), \
             patch.object(reader, "_run_query") as run:
            run.side_effect = reader.subprocess.TimeoutExpired("docker", 25)
            with self.assertRaisesRegex(reader.ActivityQueryError, "^reader_timeout$") as timed_out:
                reader.query(reader.SQL, BASE, BASE+dt.timedelta(hours=1))
            self.assertEqual(timed_out.exception.diagnostic['exception_type'], 'TimeoutExpired')
            run.side_effect = None
            run.return_value = reader.subprocess.CompletedProcess(
                [], 1, "", "ERROR: canceling statement due to statement timeout")
            with self.assertRaisesRegex(RuntimeError, "^query_timeout$"):
                reader.query(reader.SQL, BASE, BASE+dt.timedelta(hours=1))

    @patch.object(reader, "local_rows", side_effect=TimeoutError())
    def test_pool_deadline_is_not_a_docker_failure_or_replayed(self, direct):
        with patch.object(reader, "_run_query") as docker:
            with self.assertRaisesRegex(reader.ActivityQueryError, "^reader_timeout$") as caught:
                reader.query("SELECT 1", BASE, BASE)
            detail = caught.exception.diagnostic
            self.assertEqual((detail["stage"], detail["exception_type"]), ("query", "TimeoutError"))
            self.assertTrue(detail["query_id"].startswith("timeaudit-reader-"))
            direct.side_effect = None
            direct.return_value = None
            with patch.object(reader.time, "monotonic", side_effect=[0, 26]), \
                 self.assertRaisesRegex(reader.ActivityQueryError, "^reader_timeout$"):
                reader.query("SELECT 1", BASE, BASE)
            docker.assert_not_called()

    @patch.object(reader, "local_rows", return_value=None)
    def test_unreachable_docker_still_has_its_own_error(self, direct):
        with patch.object(reader.shutil, "which", return_value=None), \
             self.assertRaisesRegex(reader.ActivityQueryError, "^docker_unavailable$"):
            reader.query("SELECT 1", BASE, BASE)
        for message in ("Cannot connect to the Docker daemon", "Error response from daemon: container stopped"):
            with self.subTest(message=message), patch.object(reader.shutil, "which", return_value="docker"), \
                 patch.object(reader, "_run_query", return_value=reader.subprocess.CompletedProcess([], 1, "", message)), \
                 self.assertRaisesRegex(reader.ActivityQueryError, "^docker_unavailable$") as caught:
                reader.query("SELECT 1", BASE, BASE)
            self.assertEqual(caught.exception.diagnostic["stage"], "docker_exec")
        direct.side_effect = ConnectionRefusedError()
        with self.assertRaisesRegex(reader.ActivityQueryError, "^docker_unavailable$") as caught:
            reader.query("SELECT 1", BASE, BASE)
        self.assertEqual(caught.exception.diagnostic["stage"], "connection")

    @patch.object(reader, "local_rows", return_value=None)
    def test_client_deadline_and_local_io_error_do_not_imply_daemon_failure(self, direct):
        with patch.object(reader.shutil, "which", return_value="docker"), patch.object(reader, "_run_query") as run:
            run.return_value = reader.subprocess.CompletedProcess([], 124, "", "")
            with self.assertRaisesRegex(reader.ActivityQueryError, "^reader_timeout$"):
                reader.query("SELECT 1", BASE, BASE)
            run.side_effect = OSError("temporary storage unavailable")
            with self.assertRaisesRegex(reader.ActivityQueryError, "^query_failed$"):
                reader.query("SELECT 1", BASE, BASE)

    @patch.object(reader, "local_rows", return_value=None)
    def test_query_budget_caps_client_server_and_skips_exhausted_budget(self, direct):
        with patch.object(reader.shutil, 'which', return_value='docker'), \
             patch.object(reader, '_run_query', return_value=reader.subprocess.CompletedProcess([], 0, '{}', '')) as run:
            for budget, expected, statement_ms in ((25, 25, 20000), (100, 25, 20000), (0.125, 0.125, 100)):
                reader.query('SELECT 1', BASE, BASE, timeout=budget)
                command, sql, actual = run.call_args.args
                self.assertGreater(actual, 0)
                self.assertLessEqual(actual, expected)
                self.assertTrue(any(f'statement_timeout={statement_ms}' in x for x in command))
                self.assertIn('timeout', command)
                self.assertTrue(any(x.startswith('PGAPPNAME=timeaudit-reader-') for x in command))
            run.reset_mock()
            for budget in (0, -1):
                with self.assertRaisesRegex(reader.ActivityQueryError, "^reader_timeout$"):
                    reader.query('SELECT 1', BASE, BASE, timeout=budget)
            run.assert_not_called()

    @patch.object(reader, "local_rows", return_value=None)
    def test_disk_rank_reads_boundary_and_data_in_one_read_only_snapshot(self, direct):
        source = "SELECT sum(disk_sample_count)\nFROM public.activity_process_stats(1, 2, 3600)"
        completed = reader.subprocess.CompletedProcess([], 0, '{"samples": 3}', '')
        with patch.object(reader.shutil, 'which', return_value='docker'), \
             patch.object(reader, '_run_query', return_value=completed) as run:
            for disk in (True, False):
                sql = reader.rank_history_sql(source, disk=disk)
                self.assertEqual(reader.query("SET statement_timeout=10000;\n"+sql, BASE, BASE), [{"samples": 3}])
                command, script, timeout = run.call_args.args
                self.assertLessEqual(timeout, 25)
                self.assertIn("PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=10000 -c lock_timeout=5000", command)
                if disk:
                    self.assertLess(script.index("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"),
                                    script.index("AS disk_rank_tail_start"))
                    self.assertLess(script.index("AS disk_rank_tail_start"), script.index(reader.DISK_TAIL_PARAM))
                    self.assertIn("transaction_timestamp() - clock_timestamp()", script)
                else:
                    self.assertNotIn("AS disk_rank_tail_start", script)

    def test_process_timeout_has_bounded_cleanup_without_output_pipes(self):
        with patch.object(reader.subprocess, 'Popen') as popen:
            process = popen.return_value
            process.returncode = None
            process.wait.side_effect = reader.subprocess.TimeoutExpired('docker', 0.01)
            tree = unittest.mock.Mock()
            with self.assertRaises(reader.subprocess.TimeoutExpired):
                reader._query_process(['docker'], 'SELECT 1', reader.time.perf_counter() + 1,
                                      reader.subprocess.TimeoutExpired('docker', 1), tree)
            tree.stop.assert_called_once_with()
            process.kill.assert_called_once_with()
            self.assertEqual(process.wait.call_count, 2)
            self.assertLessEqual(process.wait.call_args_list[0].kwargs['timeout'], 1)
            self.assertGreater(process.wait.call_args_list[1].kwargs['timeout'], 0)
            self.assertLessEqual(process.wait.call_args_list[1].kwargs['timeout'], 1)
            process.communicate.assert_not_called()
            for name in ('stdin', 'stdout', 'stderr'):
                self.assertNotEqual(popen.call_args.kwargs[name], reader.subprocess.PIPE)

    def test_caller_deadline_covers_blocked_process_creation(self):
        released, finished = Event(), Event()

        def delayed(*args):
            released.wait(2)
            finished.set()

        with patch.object(reader, '_query_process', side_effect=delayed):
            try:
                with self.assertRaises(reader.subprocess.TimeoutExpired):
                    reader._run_query(['docker'], 'SELECT 1', 0.1)
                self.assertFalse(finished.is_set())
            finally:
                released.set()
            self.assertTrue(finished.wait(2))

    def test_process_deadline_kills_query_and_descendant(self):
        import psutil
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / 'started'
            script = (
                "import os, subprocess, sys, time\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)'], "
                "creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))\n"
                "with open(sys.argv[1], 'w') as f: print(os.getpid(), child.pid, file=f)\n"
                "time.sleep(15)"
            )
            command = [sys.executable, '-c', script, str(marker)]
            expired = reader.subprocess.TimeoutExpired(command, 2)
            with self.assertRaises(reader.subprocess.TimeoutExpired) as caught:
                reader._query_process(command, '', reader.time.perf_counter() + 2, expired)
            self.assertIs(caught.exception, expired)
            parent, child = map(int, marker.read_text().split())
            for pid in (parent, child):
                with contextlib.suppress(psutil.NoSuchProcess):
                    process = psutil.Process(pid)
                    try:
                        process.wait(timeout=1)
                    finally:
                        if process.is_running():
                            process.kill()

    def test_caller_timeout_during_popen_or_wait(self):
        popen = reader.subprocess.Popen
        for stage in ('popen', 'wait'):
            ready, release = Event(), Event()
            started = []

            def pause():
                ready.set()
                release.wait(5)

            def launch(*args, **kwargs):
                process = popen(*args, **kwargs)
                started.append((process, current_thread()))
                if stage == 'popen':
                    pause()
                else:
                    def blocked_wait(timeout):
                        pause()
                        return popen.wait(process, timeout)
                    process.wait = blocked_wait
                return process

            def expire_caller(timeout):
                self.assertTrue(ready.wait(3))
                raise reader.Empty

            with self.subTest(stage=stage), patch.object(reader.subprocess, 'Popen', side_effect=launch), \
                    patch.object(reader.Queue, 'get', side_effect=expire_caller):
                try:
                    with self.assertRaises(reader.subprocess.TimeoutExpired) as caught:
                        reader._run_query([sys.executable, '-c', 'import time; time.sleep(15)'], '', 10)
                    self.assertEqual(caught.exception.timeout, 10)
                    if stage == 'popen':
                        release.set()
                    # Closing the job can yield exit code 0. Check actual exit before unblocking wait.
                    self.assertIsNotNone(popen.wait(started[0][0], timeout=2))
                finally:
                    release.set()
                    for process, worker in started:
                        if process.poll() is None:
                            process.kill()
                        worker.join(3)
                        self.assertFalse(worker.is_alive())

    def test_process_success_returns_stdout_and_stderr(self):
        command = [sys.executable, '-c',
                   'import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stderr.write("ok")']
        result = reader._run_query(command, 'SELECT 你好', 5)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, 'SELECT 你好', 'ok'))

    @patch.object(reader, "check_personal_access")
    def test_docker_exec_timeout_does_not_split_either_reader(self, access):
        for entry in (reader.read_activity, reader.read_activity_summary):
            with self.subTest(entry=entry.__name__):
                query = unittest.mock.Mock(side_effect=[[{}], RuntimeError("docker_unavailable")])
                with self.assertRaisesRegex(RuntimeError, "^docker_unavailable$"):
                    entry(BASE, BASE+dt.timedelta(days=7), query_fn=query)
                self.assertEqual(query.call_count, 2)
                self.assertEqual([call.args[0] for call in query.call_args_list],
                                 [reader.RANGE_SQL, reader.SQL])

    def test_access_failure_retains_owner_diagnostic_without_query_or_retry(self):
        decision = {"status": "blocked", "reason": "personal_access_adapter_unavailable",
                    "business_data_read": False, "diagnostic": {"stage": "broker", "code": "broker_timeout",
                    "elapsed_ms": 30001, "timeout_seconds": 30}}
        adapter = unittest.mock.Mock()
        adapter.check_access.return_value = decision
        with patch.object(reader.importlib.util, "module_from_spec", return_value=adapter), \
             patch.object(reader.importlib.util, "spec_from_file_location") as spec, \
             patch.object(reader, "query") as query, contextlib.redirect_stdout(io.StringIO()) as output:
            spec.return_value.loader.exec_module.return_value = None
            code = reader.main(["--after", "2026-09-01T00:00:00Z", "--until", "2026-09-02T00:00:00Z"])
        result = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(result["reason"], "personal_access_blocked:" + decision["reason"])
        self.assertEqual(result["diagnostic"], decision["diagnostic"])
        adapter.check_access.assert_called_once_with("factor")
        query.assert_not_called()

    def test_clipping_overlap_and_gap(self):
        rows = [row("foreground", -30, 20), row("foreground", 10, 40),
                row("foreground", 60, 140), row("ahk", 0, 50, "System_Idle"),
                row("ahk", 40, 70, "System_CollectionGap"), row("ahk", 70, 100)]
        result = reader.summarize(rows, BASE, BASE+dt.timedelta(seconds=100))
        fg = result["coverage"]["foreground"]
        self.assertEqual((fg["recorded_union_seconds"], fg["uncovered_seconds"],
                          fg["overlapping_row_seconds"]), (80, 20, 10))
        app = next(g for g in result["groups"] if g["source"] == "foreground")
        self.assertEqual(app["ahk_state_overlap_seconds"]["physical_idle"], 40)
        self.assertEqual(result["coverage"]["ahk"]["cross_state_overlap_seconds"], 10)
        self.assertEqual(result["coverage"]["ahk"]["explicit_collection_gap_seconds"], 30)

    def test_open_and_invalid_do_not_create_duration(self):
        result = reader.summarize([row("foreground", 0, None), row("foreground", 30, 10)],
                                  BASE, BASE+dt.timedelta(seconds=100))
        self.assertEqual(result["coverage"]["foreground"]["recorded_union_seconds"], 0)
        self.assertEqual(result["anomalies"]["open_foreground_rows_not_extrapolated"], 1)
        self.assertEqual(result["anomalies"]["foreground_nonpositive_intervals"], 1)

    def test_no_foreground_is_not_physical_idle_and_automation_does_not_subtract(self):
        result = reader.summarize([row("ahk", 0, 100, "Idle"), row("foreground", 0, 100)], BASE,
                                  BASE+dt.timedelta(seconds=100), [{"after_utc": reader.format_utc(BASE),
                                  "until_utc": reader.format_utc(BASE+dt.timedelta(seconds=30)),
                                  "source_ref": "test automation"}])
        self.assertEqual(result["groups"][0]["state"], "no_foreground_response")
        self.assertEqual(result["groups"][1]["observed_seconds"], 100)
        self.assertEqual(result["groups"][1]["known_automation_overlap_seconds"], 30)

    @patch.object(reader, "check_personal_access")
    def test_month_not_limited_to_diagnostic_168_hours(self, access):
        calls = []
        def query(sql, start, end):
            calls.append((sql, start, end))
            return [{}] if sql == reader.RANGE_SQL else []
        result = reader.read_activity(BASE-dt.timedelta(days=31), BASE, query_fn=query)
        self.assertEqual(len(result["chunks"]), 31)
        self.assertEqual(access.call_count, 32)
        self.assertTrue(all(end-start <= dt.timedelta(days=1) for sql,start,end in calls[1:]))

    @patch.object(reader, "check_personal_access", side_effect=RuntimeError("locked"))
    def test_denial_reads_no_database(self, access):
        with patch.object(reader, "query") as query:
            with self.assertRaisesRegex(RuntimeError, "locked"):
                reader.read_activity(BASE, BASE+dt.timedelta(days=1), query_fn=query)
            query.assert_not_called()

    @patch.object(reader, "check_personal_access", side_effect=[None, RuntimeError("locked")])
    def test_denial_before_delivery_discards_read_result(self, access):
        calls = []
        def query(sql, start, end):
            calls.append(sql)
            return [{}] if sql == reader.RANGE_SQL else []
        with self.assertRaisesRegex(RuntimeError, "locked"):
            reader.read_activity(BASE, BASE+dt.timedelta(hours=1), query_fn=query)
        self.assertEqual(calls, [reader.RANGE_SQL, reader.SQL])
        self.assertEqual(access.call_count, 2)

    @patch.object(reader, "check_personal_access")
    def test_load_splits_without_truncation(self, access):
        def query(sql, start, end):
            if sql == reader.RANGE_SQL:
                return [{}]
            if end-start > dt.timedelta(hours=12):
                raise RuntimeError("query_timeout")
            return []
        result = reader.read_activity(BASE, BASE+dt.timedelta(days=1), query_fn=query)
        self.assertEqual(len(result["chunks"]), 2)
        self.assertEqual(result["chunks"][0]["until_utc"], result["chunks"][1]["after_utc"])
        self.assertEqual(access.call_count, 4)

    @patch.object(reader, "_access_revision", return_value=1)
    @patch.object(reader, "check_personal_access", return_value=4102444800)
    def test_summary_reuses_only_its_own_grant(self, access, revision):
        def query(sql, start, end):
            return [{}] if sql == reader.RANGE_SQL else []
        reader.read_activity_summary(BASE, BASE+dt.timedelta(days=9), query_fn=query)
        access.assert_called_once_with()
        access.side_effect = reader.PersonalDataAccessBlocked({"reason": "locked"})
        with self.assertRaisesRegex(reader.PersonalDataAccessBlocked, "locked"):
            reader.read_activity_summary(BASE, BASE+dt.timedelta(days=1), query_fn=self.fail)

    @patch.object(reader, "_access_revision", side_effect=[1, 1, 2])
    @patch.object(reader, "check_personal_access", side_effect=[4102444800, RuntimeError("locked")])
    def test_summary_lock_during_query_discards_result(self, access, revision):
        with self.assertRaisesRegex(RuntimeError, "locked"):
            reader.read_activity_summary(BASE, BASE+dt.timedelta(days=1),
                query_fn=lambda sql, *_: [{}] if sql == reader.RANGE_SQL else [])
        self.assertEqual(access.call_count, 2)

    @patch.object(reader, "_access_revision", return_value=1)
    @patch.object(reader, "check_personal_access", side_effect=[1, RuntimeError("expired")])
    def test_summary_expiry_stops_next_batch(self, access, revision):
        query = unittest.mock.Mock(return_value=[{}])
        with self.assertRaisesRegex(RuntimeError, "expired"):
            reader.read_activity_summary(BASE, BASE+dt.timedelta(days=1), query_fn=query)
        query.assert_called_once_with(reader.RANGE_SQL, BASE, BASE+dt.timedelta(days=1))

    @patch.object(reader, "local_rows")
    def test_direct_activity_rows_and_timeout_are_not_replayed(self, direct):
        direct.return_value = ['["foreground","start",null,"test",7,8,null,2]',
                               '["ahk","start","end","test",9]']
        with patch.object(reader, "_run_query") as docker:
            rows = reader.query(reader.SQL, BASE, BASE)
            self.assertEqual(rows[0]["id"], dict(timestamp="start", process_key=7, os_pid=8))
            self.assertEqual(rows[0]["window_mode"], 2)
            self.assertEqual(rows[1]["id"], {"id": 9})
            direct.side_effect = reader.QueryFailure("57014", "canceling statement due to statement timeout")
            with self.assertRaisesRegex(reader.ActivityQueryError, "query_timeout"):
                reader.query(reader.SQL, BASE, BASE)
            docker.assert_not_called()

    def test_reader_pg_splits_readonly_multistatement_and_blocks_unsafe(self):
        stmts = reader_pg._split_statements(
            "SELECT json_build_object('panel','a','s',E'x\\';y');\n(SELECT 1) UNION ALL (SELECT 2);\nWITH t AS (SELECT 1) SELECT json_build_object('panel','b'); -- trailing note"
        )
        self.assertEqual(len(stmts), 3)
        self.assertIn("E'x\\';y'", stmts[0])
        self.assertTrue(stmts[1].startswith("(SELECT 1)"))
        self.assertTrue(stmts[2].startswith("WITH t"))
        self.assertIsNone(reader_pg._split_statements("SELECT 1 \\gset"))
        self.assertIsNone(reader_pg._split_statements("SELECT :'disk_rank_cutoff'"))
        self.assertIsNone(reader_pg._split_statements("SELECT 1; SET work_mem='1MB'; SELECT 2"))
        self.assertIsNone(reader_pg._split_statements("BEGIN; SELECT 1"))
        # Nested callers (e.g. budgeted wrapper + read_panel) can stack \set QUIET 1 and SET options.
        captured = {}
        async def fake_fetch(stmts, deadline, statement_ms, lock_ms, name, limit, options):
            captured.update(stmts=stmts, options=options)
            return ["1"]
        with patch.object(reader_pg, "_fetch", side_effect=fake_fetch):
            rows = reader_pg.local_rows(
                "\\set QUIET 1\n\\set QUIET 1\nSET jit=off;\nSET work_mem='128MB';\n(SELECT 1);",
                (BASE, BASE), time.monotonic() + 5, 5000, 1000, "test",
            )
        self.assertEqual(rows, ["1"])
        self.assertEqual(captured["stmts"], ["(SELECT 1)"])
        self.assertIn("SET LOCAL jit=off;", captured["options"])
        self.assertIn("SET LOCAL work_mem='128MB';", captured["options"])

    def test_reader_limits_direct_and_fallback_sessions_separately(self):
        async def exercise():
            started = []
            hold = asyncio.Event()

            async def connect(dsn, **kwargs):
                if dsn == "refused":
                    raise ConnectionRefusedError
                started.append("direct")
                await hold.wait()

            async def launch(*args, **kwargs):
                started.append("psql")
                await hold.wait()

            driver = SimpleNamespace(connect=connect, PostgresError=RuntimeError)
            with patch.object(reader_pg, "_driver", return_value=driver), \
                 patch.object(reader_pg, "local_dsn") as config, \
                 patch.object(reader_pg, "_idle", {}), patch.object(reader_pg.shutil, "which", return_value="docker"), \
                 patch.object(reader_pg.asyncio, "create_subprocess_exec", launch):
                for dsn in ("refused", None, "local"):
                    config.side_effect = RuntimeError("missing") if dsn is None else None
                    config.return_value = dsn
                    jobs = [asyncio.create_task(reader_pg._fetch(
                        ["SELECT 1"], time.monotonic()+5, 4000, 500, "test", 1024, "")) for _ in range(13)]
                    try:
                        await asyncio.sleep(0)
                        self.assertEqual(started, ["direct"]*12 if dsn == "local" else ["psql"]*6)
                    finally:
                        for task in jobs:
                            task.cancel()
                        await asyncio.gather(*jobs, return_exceptions=True)
                        started.clear()

        reader_pg._slots.cache_clear()
        self.addCleanup(reader_pg._slots.cache_clear)
        asyncio.run(exercise())

    def test_power_calendar_planner_option_is_local_to_its_query(self):
        path = next(Path(__file__).with_name("grafana_dashboards").glob("addpc9x*.json"))
        panel = json.loads(path.read_text(encoding="utf-8-sig"))["elements"]["panel-3"]["spec"]
        sql = panel["data"]["spec"]["queries"][0]["spec"]["query"]["spec"]["rawSql"].rstrip(";")
        with patch.object(reader_pg, "_fetch", return_value=[]) as fetch:
            for statement in (f"SELECT row_to_json(p) FROM ({sql}) p;", "SELECT 1"):
                reader_pg.local_rows(statement, (BASE, BASE), time.monotonic()+5, 4000, 500, "test")
        power, ordinary = fetch.call_args_list
        self.assertIn("SET LOCAL cpu_tuple_cost=", power.args[-1])
        self.assertEqual(ordinary.args[-1], "")

    @patch.object(reader, "check_personal_access")
    def test_week_summary_crosses_beijing_midnight_without_losing_days(self, access):
        after = reader.parse_utc("2026-09-01T15:00:00Z")
        until = after+dt.timedelta(days=7)
        crossing = {"source": "foreground", "start": "2026-09-01T15:30:00Z",
                    "end": "2026-09-01T16:30:00Z", "process_name": "Work.exe",
                    "id": {"id": 1}}
        idle = {**crossing, "source": "ahk", "process_name": "System_Idle", "id": {"id": 2}}
        lock = {**crossing, "source": "ahk", "process_name": "System_LockScreen", "id": {"id": 3}}
        calls = []
        def query(sql, start, end):
            calls.append((sql, start, end))
            return [{}] if sql == reader.RANGE_SQL else [crossing, idle, lock]
        result = reader.read_activity_summary(after, until, query_fn=query)
        self.assertEqual([x["date_beijing"] for x in result["days"]],
                         [f"2026-09-{day:02d}" for day in range(1, 9)])
        self.assertEqual(result["days"][0]["coverage"]["foreground"]["recorded_union_seconds"], 1800)
        self.assertEqual(result["days"][1]["coverage"]["foreground"]["recorded_union_seconds"], 1800)
        self.assertEqual(result["period"]["coverage"]["foreground"]["recorded_union_seconds"], 3600)
        self.assertEqual(result["period"]["states"]["physical_idle"]["recorded_union_seconds"], 3600)
        self.assertEqual(result["period"]["states"]["lock"]["recorded_union_seconds"], 3600)
        self.assertEqual(result["period"]["coverage"]["ahk"]["cross_state_overlap_seconds"], 3600)
        self.assertEqual(len(calls), 2)
        self.assertEqual(access.call_count, 3)

    @patch.object(reader, "check_personal_access")
    def test_summary_deduplicates_cross_batch_rows_and_reports_all_apps(self, access):
        after = reader.parse_utc("2026-09-01T00:00:00Z")
        until = after+dt.timedelta(days=8)
        crossing = {"source": "foreground", "start": "2026-09-07T23:00:00Z",
                    "end": "2026-09-08T01:00:00Z", "process_name": "Alpha.exe", "id": {"id": 1}}
        other = {"source": "foreground", "start": "2026-09-08T01:00:00Z",
                 "end": "2026-09-08T02:00:00Z", "process_name": "Beta.exe", "id": {"id": 2}}
        gap = {"source": "ahk", "start": "2026-09-08T00:00:00Z",
               "end": "2026-09-08T00:30:00Z", "process_name": "System_CollectionGap",
               "id": {"id": 3}}
        def query(sql, start, end):
            if sql == reader.RANGE_SQL:
                return [{}]
            return [crossing] if start == after else [crossing, other, gap]
        result = reader.read_activity_summary(after, until, top_n=1, query_fn=query)
        self.assertEqual(result["observation"]["native_row_count"], 3)
        self.assertEqual(result["period"]["coverage"]["foreground"]["row_count"], 2)
        self.assertEqual(result["period"]["coverage"]["foreground"]["recorded_union_seconds"], 10800)
        apps = result["period"]["applications"]["foreground"]
        self.assertEqual((apps["total_application_count"], apps["other_application_count"]), (2, 1))
        self.assertEqual(apps["top"][0]["process_name"], "Alpha.exe")
        self.assertEqual(result["period"]["coverage"]["ahk"]["explicit_collection_gap_seconds"], 1800)
        self.assertEqual(result["period"]["coverage"]["ahk"]["non_gap_recorded_seconds"], 0)
        self.assertEqual(access.call_count, 4)

    @patch.object(reader, "check_personal_access")
    def test_summary_preserves_overlap_open_and_nonpositive_anomalies(self, access):
        after = reader.parse_utc("2026-09-01T00:00:00Z")
        until = after+dt.timedelta(hours=1)
        rows = [row("foreground", -30, 20), row("foreground", 10, 40, key=2),
                row("foreground", 50, None, key=3), row("foreground", 60, 40, key=4),
                row("ahk", 0, 30, "Idle", key=5), row("ahk", 0, 30, "System_Idle", key=6)]
        def query(sql, start, end):
            return [{}] if sql == reader.RANGE_SQL else rows
        result = reader.read_activity_summary(after, until, query_fn=query)
        fg = result["period"]["coverage"]["foreground"]
        self.assertEqual((fg["recorded_union_seconds"], fg["overlapping_row_seconds"]), (40, 10))
        self.assertEqual(result["period"]["anomalies"],
                         {"open_foreground_rows_not_extrapolated": 1,
                          "foreground_nonpositive_intervals": 1})
        self.assertEqual(result["period"]["states"]["physical_idle"]["recorded_union_seconds"], 30)
        self.assertEqual(result["period"]["states"]["no_foreground_response"]["recorded_union_seconds"], 30)

    @patch.object(reader, "check_personal_access", side_effect=[None, None, RuntimeError("locked")])
    def test_summary_split_rechecks_before_retry_and_stops_on_lock(self, access):
        after = reader.parse_utc("2026-09-01T00:00:00Z")
        calls = []
        def query(sql, start, end):
            calls.append(sql)
            if sql == reader.SQL:
                raise RuntimeError("query_timeout")
            return [{}]
        with self.assertRaisesRegex(RuntimeError, "locked"):
            reader.read_activity_summary(after, after+dt.timedelta(days=1), query_fn=query)
        self.assertEqual(calls, [reader.RANGE_SQL, reader.SQL])
        self.assertEqual(access.call_count, 3)

    @patch.object(reader, "check_personal_access")
    def test_summary_successful_retry_preserves_whole_window(self, access):
        after = reader.parse_utc("2026-09-01T00:00:00Z")
        calls = []
        crossing = row("ahk", 11*3600, 13*3600, "System_Sleep")
        def query(sql, start, end):
            calls.append((sql, start, end))
            if sql == reader.RANGE_SQL:
                return [{}]
            if end-start > dt.timedelta(hours=12):
                raise RuntimeError("query_output_too_large")
            return [crossing]
        result = reader.read_activity_summary(after, after+dt.timedelta(days=1), query_fn=query)
        self.assertEqual(result["observation"]["sql_batch_count"], 2)
        self.assertEqual(result["observation"]["native_row_count"], 1)
        self.assertEqual(result["period"]["states"]["sleep"]["recorded_union_seconds"], 7200)
        self.assertEqual(access.call_count, 5)
        self.assertEqual([end-start for sql,start,end in calls if sql == reader.SQL],
                         [dt.timedelta(days=1), dt.timedelta(hours=12), dt.timedelta(hours=12)])

    @patch.object(reader, "check_personal_access", side_effect=[None, None, RuntimeError("locked")])
    def test_summary_denial_before_delivery_discards_aggregated_result(self, access):
        after = reader.parse_utc("2026-09-01T00:00:00Z")
        calls = []
        def query(sql, start, end):
            calls.append(sql)
            return [{}] if sql == reader.RANGE_SQL else [row("foreground", 0, 60)]
        with self.assertRaisesRegex(RuntimeError, "locked"):
            reader.read_activity_summary(after, after+dt.timedelta(hours=1), query_fn=query)
        self.assertEqual(calls, [reader.RANGE_SQL, reader.SQL])
        self.assertEqual(access.call_count, 3)


if __name__ == "__main__":
    unittest.main()
