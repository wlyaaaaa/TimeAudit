"""Read existing activity evidence without inferring human presence or productivity.

The public business entry checks the existing shared personal-data access state.
No collector, database, or authorization state is created or changed here.
Raw titles and command lines are never selected.
"""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import defaultdict
from contextlib import suppress
import ctypes
import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from threading import Lock, Thread
import time
import uuid

if __package__:
    from .reader_pg import QueryFailure, local_rows, prepare_driver
    from .timeaudit_diagnostic_summary import STATE_NAMES, parse_utc, format_utc
    from .timeaudit_backup import error_summary
else:
    from reader_pg import QueryFailure, local_rows, prepare_driver
    from timeaudit_diagnostic_summary import STATE_NAMES, parse_utc, format_utc
    from timeaudit_backup import error_summary

UTC = dt.timezone.utc
SCHEMA = "timeaudit.personal-activity.v1"
SUMMARY_SCHEMA = "timeaudit.personal-activity-summary.v1"
BEIJING = dt.timezone(dt.timedelta(hours=8))
MAX_QUERY_BYTES = 32 * 1024 * 1024
STATEMENT_LIMIT = re.compile(r"(?im)^\s*SET\s+statement_timeout\s*=\s*([1-9]\d*)\s*;")

SQL = r"""
WITH b AS (SELECT :'after_utc'::timestamptz AS s, :'until_utc'::timestamptz AS e)
SELECT json_build_array('foreground',c.timestamp,c.end_timestamp,r.process_name,
                        c.process_key,c.os_pid,c.duration_ms,c.window_mode)
FROM public.fact_process_context c LEFT JOIN public.dim_process_registry r USING(process_key), b
WHERE c.is_foreground=1 AND c.timestamp < b.e
  AND (c.end_timestamp > b.s OR (c.timestamp >= b.s AND
       (c.end_timestamp IS NULL OR c.end_timestamp <= c.timestamp)))
UNION ALL
SELECT json_build_array('ahk',a.start_time,a.start_time + a.duration_seconds * interval '1 second',
                        a.process_name,a.id)
FROM public.app_usage_logs a, b
WHERE a.start_time < b.e AND
  (a.start_time + a.duration_seconds * interval '1 second' > b.s OR
   (a.start_time >= b.s AND a.duration_seconds <= 0));
"""

RANGE_SQL = r"""
SELECT json_build_object(
 'foreground',json_build_object(
   'first_start',(SELECT min(timestamp) FROM public.fact_process_context WHERE is_foreground=1),
   'last_start',(SELECT max(timestamp) FROM public.fact_process_context WHERE is_foreground=1),
   'unclosed_before_window_count',(SELECT count(*) FROM public.fact_process_context
      WHERE is_foreground=1 AND end_timestamp IS NULL AND timestamp < :'after_utc'::timestamptz)),
 'ahk',json_build_object(
   'first_start',(SELECT min(start_time) FROM public.app_usage_logs),
   'last_start',(SELECT max(start_time) FROM public.app_usage_logs)));
"""

RANK_BOUNDS_SQL = """
state AS (
    SELECT :'after_utc'::timestamptz AS first, :'until_utc'::timestamptz AS last,
           raw_since AS cutoff, CASE WHEN summaries_ready THEN summarized_until ELSE raw_since END AS covered
    FROM public.activity_retention_state WHERE singleton
), bounds AS (
    SELECT *, date_trunc('hour', greatest(first, cutoff)) +
           CASE WHEN greatest(first, cutoff) > date_trunc('hour', greatest(first, cutoff))
           THEN interval '1 hour' ELSE interval '0' END AS full_from,
           least(date_trunc('hour', last), covered) AS full_to
    FROM state
)
"""
RANK_TAIL_START = "CASE WHEN full_to > full_from THEN greatest(cutoff, full_to) ELSE cutoff END"
DISK_TAIL_PARAM = ":'disk_rank_tail_start'::timestamptz"


class ActivityQueryError(RuntimeError):
    def __init__(self, reason, stage, exc, *, message=None, **details):
        super().__init__(reason)
        self.diagnostic = {"stage": stage, "exception_type": type(exc).__name__,
                           "message": error_summary(message if message is not None else exc), **details}


class _JobLimits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    _fields_ = [("times", ctypes.c_int64 * 2), ("flags", ctypes.c_ulong),
                ("working_set", ctypes.c_size_t * 2), ("active", ctypes.c_ulong),
                ("affinity", ctypes.c_size_t), ("priority", ctypes.c_ulong * 2),
                ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]


class _QueryTree:
    def __init__(self):
        self.lock = Lock()
        self.stopped, self.job, self.group = False, None, None

    def stop(self):
        with self.lock:
            self.stopped = True
            if self.job:
                self.job.Close()
            elif self.group and self.group.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(self.group.pid, signal.SIGKILL)

    def start(self, process, deadline, expired):
        self.group = process if os.name != "nt" else None
        if self.stopped or time.perf_counter() >= deadline:
            raise expired
        if self.group:
            return
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.restype = ctypes.c_void_p
        handle = kernel.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        job = subprocess.Handle(handle)
        limits = _JobLimits(flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        child = ctypes.c_void_p(int(process._handle))
        handle = ctypes.c_void_p(handle)
        if not (kernel.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits))
                and kernel.AssignProcessToJobObject(handle, child)):
            job.Close()
            raise ctypes.WinError(ctypes.get_last_error())
        with self.lock:
            if self.stopped or time.perf_counter() >= deadline:
                job.Close()
                raise expired
            self.job = job
            if ctypes.windll.ntdll.NtResumeProcess(child) < 0:
                raise OSError("Cannot resume query process")


def _query_process(command, sql, deadline, expired, tree=None):
    # Files avoid Windows communicate() waiting forever on inherited output pipes.
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        source.write(sql.encode("utf-8"))
        source.seek(0)
        if time.perf_counter() >= deadline:
            raise expired
        tree = tree or _QueryTree()
        # CREATE_SUSPENDED prevents the first child escaping before job assignment.
        process = subprocess.Popen(command, stdin=source, stdout=out, stderr=err,
            creationflags=(subprocess.CREATE_NO_WINDOW | 0x4) if os.name == "nt" else 0,
            start_new_session=os.name != "nt")
        try:
            tree.start(process, deadline, expired)
            process.wait(timeout=max(0, deadline - time.perf_counter()))
        except subprocess.TimeoutExpired:
            raise expired from None
        finally:
            tree.stop()
            if process.returncode is None:
                with suppress(OSError):
                    process.kill()
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=1)
        out.seek(0)
        err.seek(0)
        stdout = out.read(MAX_QUERY_BYTES + 1) if process.returncode == 0 else b""
        if len(stdout) > MAX_QUERY_BYTES:
            raise RuntimeError("query_output_too_large")
        return subprocess.CompletedProcess(command, process.returncode,
                                           stdout.decode("utf-8"), err.read(65536).decode("utf-8"))


def _run_query(command, sql, timeout):
    # Windows process creation can block before Popen returns a killable handle.
    deadline = time.perf_counter() + timeout
    outcome, tree = Queue(), _QueryTree()

    def run():
        try:
            outcome.put(_query_process(command, sql, deadline, subprocess.TimeoutExpired(command, timeout), tree))
        except Exception as exc:
            outcome.put(exc)

    Thread(target=run, daemon=True).start()
    try:
        result = outcome.get(timeout=max(0, deadline - time.perf_counter()))
    except Empty:
        raise subprocess.TimeoutExpired(command, timeout) from None
    finally:
        tree.stop()
    if isinstance(result, Exception):
        raise result
    return result


def _decode_rows(sql, lines):
    values = (json.loads(line) for line in lines if line.strip())
    if sql != SQL:
        return list(values)
    # Transport each native field only once, retaining the original evidence keys.
    rows = []
    for source, start, end, process, key, *extra in values:
        row = dict(source=source, start=start, end=end, process_name=process)
        if source == "foreground":
            pid, duration, mode = extra
            row.update(id=dict(timestamp=start, process_key=key, os_pid=pid),
                       duration_ms=duration, window_mode=mode)
        else:
            row["id"] = {"id": key}
        rows.append(row)
    return rows


def query(sql, after, until, *, timeout=25):
    timeout = min(25, timeout)
    if timeout <= 0:
        raise ActivityQueryError("reader_timeout", "query", TimeoutError())
    statement_ms = max(1, min(20000, int(timeout * 800)))
    # Keep a caller's shorter prelude limit inside the source deadline.
    statement_ms = min([statement_ms, *(int(cap) for cap in STATEMENT_LIMIT.findall(sql))])
    sql = STATEMENT_LIMIT.sub("", sql)
    query_id = "timeaudit-reader-" + uuid.uuid4().hex
    deadline = time.monotonic()+timeout
    try:
        rows = local_rows(sql, (after, until), deadline, statement_ms, 5000, query_id,
                          limit=MAX_QUERY_BYTES)
        if rows is not None:
            return _decode_rows(sql, rows)
        timeout = deadline-time.monotonic()
        if timeout <= 0:
            raise TimeoutError
    except QueryFailure as exc:
        stage = "lock_wait" if exc.sqlstate == "55P03" else "execute_sql"
        reason = "query_timeout" if exc.sqlstate == "57014" and "statement timeout" in str(exc) else "query_failed"
        raise ActivityQueryError(reason, stage, exc, sqlstate=exc.sqlstate,
            query_id=query_id, statement_timeout_ms=statement_ms,
            after_utc=format_utc(after), until_utc=format_utc(until),
            query_kind="retention_bounds" if sql == RANGE_SQL else "activity") from None
    except TimeoutError as exc:
        raise ActivityQueryError("reader_timeout", "query", exc, query_id=query_id,
                                 statement_timeout_ms=statement_ms) from None
    except ConnectionRefusedError as exc:
        raise ActivityQueryError("docker_unavailable", "connection", exc, query_id=query_id,
                                 statement_timeout_ms=statement_ms) from None
    except ValueError as exc:
        raise ActivityQueryError("query_failed", "serialization", exc) from None
    docker = shutil.which("docker.exe") or shutil.which("docker")
    if not docker:
        raise ActivityQueryError("docker_unavailable", "docker_exec", FileNotFoundError("Docker executable not found"))
    command = [docker, "exec", "-i", "-e",
               f"PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout={statement_ms} -c lock_timeout={min(5000, statement_ms)}",
               "-e", f"PGAPPNAME={query_id}", "audit-postgres",
               "timeout", "-s", "INT", "-k", "1", str(timeout), "psql", "-X", "-U", "leyang", "-d", "time_audit",
               "-At", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose", "-v", "SHOW_CONTEXT=never",
               "-v", f"after_utc={format_utc(after)}",
               "-v", f"until_utc={format_utc(until)}"]
    try:
        # Recompute after Docker attachment, reserving time for psql to return the error.
        deadline = time.time() + timeout
        reserve_ms = min(1000, int(timeout * 100))
        setup = (
            "SELECT set_config('statement_timeout', greatest(1, least("
            f"{statement_ms}, floor(({deadline:.6f} - extract(epoch FROM clock_timestamp())) * 1000)"
            f" - {reserve_ms}))::text, false) AS ta_timeout \\gset\n"
        )
        if DISK_TAIL_PARAM in sql:
            # Literal bounds let PostgreSQL plan parallel index scans. Read them in the
            # same snapshot as the rollup and charge the lookup to the statement budget.
            setup += f"""\\set QUIET 1
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
WITH {RANK_BOUNDS_SQL}
SELECT coalesce((SELECT cutoff FROM bounds), 'infinity') AS disk_rank_cutoff,
       coalesce((SELECT least(last, full_from) FROM bounds WHERE full_to > full_from), '-infinity') AS disk_rank_head_end,
       coalesce((SELECT {RANK_TAIL_START} FROM bounds), 'infinity') AS disk_rank_tail_start
\\gset
SELECT set_config('statement_timeout', greatest(1, least(
    {statement_ms} + floor(extract(epoch FROM (transaction_timestamp() - clock_timestamp())) * 1000),
    floor(({deadline:.6f} - extract(epoch FROM clock_timestamp())) * 1000) - {reserve_ms}))::text, true)
    AS ta_timeout \\gset
"""
        result = _run_query(command, setup + sql, timeout)
    except (subprocess.TimeoutExpired, OSError) as exc:
        message = f"Docker exec exceeded {exc.timeout}s" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
        if isinstance(exc, (subprocess.TimeoutExpired, TimeoutError)):
            reason = "reader_timeout"
        elif isinstance(exc, (FileNotFoundError, PermissionError, ConnectionRefusedError)):
            reason = "docker_unavailable"
        else:
            reason = "query_failed"
        raise ActivityQueryError(reason, "docker_exec", exc, message=message,
                                 query_id=query_id, statement_timeout_ms=statement_ms) from None
    except UnicodeError as exc:
        raise ActivityQueryError("query_failed", "serialization", exc) from None
    if result.returncode:
        lines = result.stderr.strip().splitlines()
        message = next((line for line in lines if re.search(r"(?:ERROR|FATAL|PANIC):", line)),
                       lines[0] if lines else f"Docker exec/psql exited {result.returncode} without stderr")
        code = re.search(r"(?:ERROR|FATAL|PANIC):\s+([0-9A-Z]{5}):", message)
        stage = "lock_wait" if "lock timeout" in message else "execute_sql"
        if result.returncode == 2 or "FATAL:" in message:
            stage = "connection"
        reason = "query_failed"
        if "statement timeout" in message:
            reason = "query_timeout"
        elif result.returncode == 124:
            reason, stage = "reader_timeout", "docker_exec"
        elif re.search(r"Cannot connect to the Docker daemon|error during connect|"
                       r"failed to connect to the docker (?:API|daemon)|no such container|"
                       r"container (?:.* )?(?:not running|stopped)", message, re.I):
            reason, stage = "docker_unavailable", "docker_exec"
        elif "connection refused" in message.lower():
            reason, stage = "docker_unavailable", "connection"
        elif "Error response from daemon" in message:
            stage = "docker_exec"
        raise ActivityQueryError(reason, stage,
            subprocess.CalledProcessError(result.returncode, command), message=message,
            sqlstate=code.group(1) if code else None, exit_code=result.returncode,
            query_id=query_id, statement_timeout_ms=statement_ms,
            after_utc=format_utc(after), until_utc=format_utc(until),
            query_kind="retention_bounds" if sql == RANGE_SQL else "activity") from None
    try:
        return _decode_rows(sql, result.stdout.splitlines())
    except ValueError as exc:
        raise ActivityQueryError("query_failed", "serialization", exc) from None


def rank_history_sql(sql, *, disk=False, network=False):
    """Fold only the statistics used by a 24-hour ranking before joining identities."""
    source = re.search(r"(?m)^FROM public\.activity_process_stats\([^\n]+\)$", sql)
    if not source:
        return sql
    if __package__:
        from .process_activity_retention import DISK_ACTIVE, IDENTITY_SQL, NETWORK_ACTIVE
    else:
        from process_activity_retention import DISK_ACTIVE, IDENTITY_SQL, NETWORK_ACTIVE

    columns = list(dict.fromkeys(re.findall(r"\b(?:sum|max)\((\w+)\)", sql)))
    aggregates = []
    for column in columns:
        if column in ('sample_count', 'disk_sample_count', 'network_sample_count'):
            expression = 'count(*)'
        else:
            field, operation = column.rsplit('_', 1)
            field = field.removeprefix('active_')
            expression = f'{operation}({field}{"::double precision" if operation != "count" else ""})'
        aggregates.append(f'{expression} AS {column}')
    projected = ', '.join(columns)
    active = DISK_ACTIVE if disk else NETWORK_ACTIVE if network else None
    active_filter = f' AND {active}' if active else ''
    # Same full hours and half-open raw intervals as activity_process_stats.
    raw_source = "public.fact_process_activity a"
    head_bounds = "timestamp >= cutoff AND timestamp < least(last, full_from) AND full_to > full_from"
    tail_bound = RANK_TAIL_START
    if disk:
        head_bounds = "timestamp >= :'disk_rank_cutoff'::timestamptz AND timestamp < :'disk_rank_head_end'::timestamptz"
        tail_bound = DISK_TAIL_PARAM
    else:
        raw_source += " CROSS JOIN bounds b"
    ranked = f"""FROM (
WITH {RANK_BOUNDS_SQL}, raw AS (
    SELECT process_key, {', '.join(aggregates)}
    FROM (
        SELECT a.* FROM {raw_source}
        WHERE timestamp >= :'after_utc'::timestamptz AND timestamp < :'until_utc'::timestamptz
          AND {head_bounds}{active_filter}
        UNION ALL
        SELECT a.* FROM {raw_source}
        WHERE timestamp >= :'after_utc'::timestamptz AND timestamp < :'until_utc'::timestamptz
          AND timestamp >= {tail_bound}{active_filter}
    ) samples GROUP BY process_key
)
SELECT {IDENTITY_SQL}, {projected} FROM raw a
LEFT JOIN LATERAL (SELECT process_name, executable_path FROM public.dim_process_registry r
    WHERE r.process_key=a.process_key OFFSET 0) r ON true
UNION ALL
SELECT process_name, executable_path, {projected}
FROM public.activity_app_hour CROSS JOIN bounds
WHERE bucket_start < covered AND bucket_start < last
  AND (bucket_start < cutoff OR (bucket_start >= first AND bucket_start + interval '1 hour' <= last))
  AND bucket_start >= date_trunc('hour', first)
) process_history"""
    return sql[:source.start()] + ranked + sql[source.end():]


def rank_network_history_sql(sql):
    return rank_history_sql(sql, network=True)


def read_thread_history(sql, read, after, until):
    """Rank the original window once, then read exact affinity for those rows."""
    totals, separator, _ = sql.partition('SELECT totals.*, (')
    if not separator:
        return read(sql, after, until)
    ranking = totals+'SELECT * FROM totals ORDER BY "平均线程数" DESC NULLS LAST'
    rows = read(rank_history_sql(ranking) if until-after == dt.timedelta(days=1) else ranking, after, until)
    if not rows:
        return rows
    selected = json.dumps([[r['进程'], r['程序路径']] for r in rows], ensure_ascii=False).replace("'", "''")
    affinity = f"""
WITH keys AS MATERIALIZED (
  SELECT q.name, q.path, r.process_key
  FROM (SELECT value->>0 AS name, value->>1 AS path FROM json_array_elements('{selected}'::json)) q
  CROSS JOIN LATERAL (SELECT process_key FROM public.dim_process_registry r
    WHERE r.process_name=q.name AND md5(r.executable_path)=md5(q.path)
      AND r.executable_path=q.path OFFSET 0) r
)
SELECT k.name, k.path, max(a.mask) AS mask
FROM keys k CROSS JOIN LATERAL (
    SELECT max(proc_cpu_affinity) AS mask FROM public.fact_process_activity
    WHERE process_key=k.process_key
      AND timestamp >= :'after_utc'::timestamptz AND timestamp < :'until_utc'::timestamptz
    OFFSET 0
) a
GROUP BY 1,2"""
    middle = after+(until-after)//2
    masks = {}
    for start, end in ((middle,until), (after,middle)):
        for sample in read(affinity, start, end):
            key, mask = (sample['name'], sample['path']), sample['mask']
            if mask is not None:
                masks[key] = max(mask, masks.get(key, mask))
    for row in rows:
        mask = masks.get((row['进程'], row['程序路径']))
        row['CPU 亲和性'] = '无可用明细（仅近60天）' if mask is None else '全核 (所有 CPU)' if mask == -1 else f'mask={mask}'
    return rows


def optimize_process_history(sql, panel_id):
    """Keep the dashboard's window and sampling rule while using the time indexes."""
    if panel_id == 6:
        actual = re.search(r"actual_stuck_events AS \(\n.*?\n\),", sql, re.S)
        if not actual:
            return sql
        sql = sql[:actual.start()] + sql[actual.end():]
        actual_minutes = actual[0].replace('SELECT\n', 'SELECT DISTINCT\n', 1)
        sql = re.sub(r"stuck_candidates AS \(\n.*?\n\),", lambda _: actual_minutes + """
stuck_candidates AS (SELECT DISTINCT process_key FROM actual_stuck_events),""", sql, count=1, flags=re.S)
        sql = re.sub(r"baseline_events AS \(\n.*?\n\),", """baseline_events AS (
  SELECT sampled.time_min, k.process_key, 0 AS is_stuck
  FROM stuck_candidates k CROSS JOIN LATERAL (
    SELECT DISTINCT date_trunc('minute', timestamp) AS time_min
    FROM public.fact_process_activity
    WHERE process_key=k.process_key AND timestamp BETWEEN :'after_utc'::timestamptz AND :'until_utc'::timestamptz
      AND (EXTRACT(second FROM timestamp)::int % 60) < 4
  ) sampled
),""", sql, count=1, flags=re.S)
        # One union of the existing inclusive away intervals, rather than
        # testing every usage row against every process minute.
        away = re.search(r"WHERE NOT EXISTS \(\n    SELECT 1 FROM public.app_usage_logs l\n"
                         r"    WHERE (?P<states>[^\n]+)\n"
                         r"      AND ce.time_min >= l.start_time - interval '1 minute'\n"
                         r"      AND ce.time_min <= (?P<end>[^\n]+) \+ interval '1 minute'\n"
                         r"      AND (?P<bounds>[^\n]+)\n  \)", sql)
        if away:
            low, high = "l.start_time - interval '1 minute'", away['end']+" + interval '1 minute'"
            filtered = f"""WHERE NOT COALESCE((
    SELECT range_agg(tstzrange({low}, {high}, '[]')) FROM public.app_usage_logs l
    WHERE {away['states']} AND {away['bounds']} AND {high} >= {low}
  ) @> ce.time_min, false)"""
            sql = sql[:away.start()] + filtered + sql[away.end():]
        return sql.replace("JOIN public.dim_process_registry r ON fe.process_key = r.process_key",
                           "JOIN LATERAL (SELECT process_name FROM public.dim_process_registry "
                           "WHERE process_key=fe.process_key OFFSET 0) r ON true")
    return re.sub(r"FROM public.fact_process_activity a\s+CROSS JOIN time_bounds b\s+WHERE a\.\"timestamp\" BETWEEN [^\n]+\n"
                  r"\s+AND \(EXTRACT\(second FROM a\.\"timestamp\"\)::int % 60\) < 4", """FROM time_bounds b
  CROSS JOIN LATERAL generate_series(date_trunc('minute', b.t_from),
    date_trunc('minute', b.t_to), interval '1 minute') g(minute)
  CROSS JOIN (VALUES (interval '0 seconds', interval '3.5 seconds'),
                     (interval '59.5 seconds', interval '1 minute')) sample(lo, hi)
  CROSS JOIN LATERAL (
    SELECT timestamp, process_key, proc_ram_mb, proc_vram_used_gb
    FROM public.fact_process_activity
    WHERE timestamp >= GREATEST(b.t_from, g.minute + sample.lo)
      AND timestamp < g.minute + sample.hi AND timestamp <= b.t_to
    OFFSET 0
  ) a""", sql)


def merge(intervals):
    result = []
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if result and start <= result[-1][1]:
            result[-1] = (result[-1][0], max(end, result[-1][1]))
        else:
            result.append((start, end))
    return result


def seconds(intervals):
    return _duration(merge(intervals))


def _duration(united):
    return round(sum((end - start).total_seconds() for start, end in united), 6)


def intersect(left, right):
    left, right = merge(left), merge(right)
    i = j = 0
    result = []
    while i < len(left) and j < len(right):
        start, end = max(left[i][0], right[j][0]), min(left[i][1], right[j][1])
        if end > start:
            result.append((start, end))
        if left[i][1] <= right[j][1]:
            i += 1
        else:
            j += 1
    return result


def missing(intervals, start, end):
    return _gaps(merge(intervals), start, end)


def _gaps(united, start, end):
    result, cursor = [], start
    for s, e in united:
        if s > cursor:
            result.append((cursor, s))
        cursor = max(cursor, e)
    if cursor < end:
        result.append((cursor, end))
    return result


def summarize(rows, after, until, automation=()):
    groups = {}
    all_intervals = defaultdict(list)
    states = defaultdict(list)
    counts = defaultdict(int)
    anomalies = defaultdict(int)
    for row in rows:
        source = row["source"]
        counts[source] += 1
        start = parse_utc(row["start"])
        process = row.get("process_name") or "[unresolved_process]"
        state = STATE_NAMES.get(process, "app_observed") if source == "ahk" else "foreground"
        key = (source, process, state)
        group = groups.setdefault(key, {"source": source, "process_name": process, "state": state,
                                       "row_count": 0, "open_row_count": 0,
                                       "intervals": [], "window_modes": set(), "refs": []})
        group["row_count"] += 1
        # Only two representative exact native keys; the complete selection is
        # reproducible from source, process and the requested half-open window.
        ref = {"table": "fact_process_context" if source == "foreground" else "app_usage_logs",
               "key": row["id"]}
        group["refs"].append((start, ref))
        if row.get("window_mode") is not None:
            group["window_modes"].add(row["window_mode"])
        if row.get("end") is None:
            group["open_row_count"] += 1
            anomalies["open_foreground_rows_not_extrapolated"] += 1
            continue
        end = parse_utc(row["end"])
        if end <= start:
            anomalies[f"{source}_nonpositive_intervals"] += 1
            continue
        if source == "foreground" and row.get("duration_ms") is not None:
            if abs((end-start).total_seconds()*1000-row["duration_ms"]) > 1000:
                anomalies["foreground_duration_mismatch_rows"] += 1
        s, e = max(start, after), min(end, until)
        if e <= s:
            continue
        group["intervals"].append((s, e))
        all_intervals[source].append((s, e))
        if source == "ahk":
            states[state].append((s, e))

    automation_intervals = [(max(after, parse_utc(a["after_utc"])),
                             min(until, parse_utc(a["until_utc"]))) for a in automation]
    output = []
    for group in groups.values():
        intervals = group.pop("intervals")
        refs = sorted(group.pop("refs"), key=lambda item: item[0])
        group["representative_refs"] = [refs[0][1]] + ([refs[-1][1]] if len(refs) > 1 else [])
        group["window_modes"] = sorted(group["window_modes"])
        group["observed_seconds"] = seconds(intervals)
        group["summed_row_seconds"] = round(sum((e-s).total_seconds() for s,e in intervals), 6)
        group["known_automation_overlap_seconds"] = seconds(intersect(intervals, automation_intervals))
        if group["source"] == "foreground":
            group["ahk_state_overlap_seconds"] = {
                state: seconds(intersect(intervals, parts)) for state, parts in sorted(states.items())}
        group["first_observed_utc"] = format_utc(min(s for s,e in intervals)) if intervals else None
        group["last_observed_utc"] = format_utc(max(e for s,e in intervals)) if intervals else None
        output.append(group)

    coverage = {}
    for source in ("foreground", "ahk"):
        parts = all_intervals[source]
        gaps = missing(parts, after, until)
        merged = merge(parts)
        coverage[source] = {
            "row_count": counts[source], "recorded_union_seconds": seconds(parts),
            "uncovered_seconds": seconds(gaps), "gap_count": len(gaps),
            "largest_gap_seconds": max(((e-s).total_seconds() for s,e in gaps), default=0),
            "first_interval_utc": format_utc(merged[0][0]) if merged else None,
            "last_interval_utc": format_utc(merged[-1][1]) if merged else None,
            "overlapping_row_seconds": round(sum((e-s).total_seconds() for s,e in parts)-seconds(parts), 6),
        }
    # Gap markers are persisted records, but they do not establish capture coverage.
    coverage["ahk"]["explicit_collection_gap_seconds"] = seconds(states["collection_gap"])
    coverage["ahk"]["non_gap_recorded_seconds"] = seconds(
        [part for state, parts in states.items() if state != "collection_gap" for part in parts])
    coverage["ahk"]["cross_state_overlap_seconds"] = round(
        sum(seconds(parts) for parts in states.values())-seconds(all_intervals["ahk"]), 6)
    return {"after_utc": format_utc(after), "until_utc": format_utc(until),
            "coverage": coverage, "anomalies": dict(anomalies),
            "groups": sorted(output, key=lambda g: (g["source"], g["process_name"]))}


class PersonalDataAccessBlocked(RuntimeError):
    """Carry the owner's closed result without retaining subprocess output."""
    def __init__(self, decision):
        super().__init__("personal_access_blocked:" + str(decision.get("reason", "unknown")))
        self.decision = decision


def check_personal_access():
    path = Path(r"C:\ProgramData\PCConfig\AuthorityHost\tools\personal_data_access.py")
    spec = importlib.util.spec_from_file_location("_timeaudit_personal_access", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("personal_access_adapter_unavailable")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    result = adapter.check_access("factor")
    if not isinstance(result, dict):
        raise RuntimeError("personal_access_blocked:invalid_result")
    if result.get("status") != "pass":
        raise PersonalDataAccessBlocked(result)
    return result.get("expires_at_unix")


def _access_revision():
    # The authority atomically replaces its state on lock. Metadata can invalidate
    # an existing decision, never grant access. No private state content is read.
    try:
        registry = Path(r"C:\ProgramData\PCConfig\AuthorityHost\registries\secret_broker.json")
        runtime = json.loads(registry.read_text(encoding="utf-8-sig"))["runtime"]
        path = runtime.get("personal_environment_state_path")
        state = (Path(os.path.expandvars(path)) if path else
                 Path(os.path.expandvars(runtime["authority_state_path"])).with_name("personal-environment-state.json"))
        stat = state.stat()
        return state, stat.st_ino, stat.st_mtime_ns, stat.st_size
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _summary_guard():
    prepare_driver()
    revision = _access_revision()
    expires = check_personal_access()

    def verify():
        # Keep the original checks on adapters without a usable revocation signal.
        if revision is None or type(expires) is not int or time.time() >= expires or _access_revision() != revision:
            check_personal_access()

    return verify


def read_activity(after, until, *, automation=(), query_fn=query):
    """Check access before reading, between chunks and before delivery.

    Uses the existing shared personal-data business check without a second lease.
    """
    if after.tzinfo is None or until.tzinfo is None or until <= after:
        raise ValueError("explicit_ordered_timezone_aware_window_required")
    after, until = after.astimezone(UTC), until.astimezone(UTC)
    if until > dt.datetime.now(UTC):
        raise ValueError("future_window_not_observed")
    if not isinstance(automation, (list, tuple)):
        raise ValueError("automation_context_array_required")
    for item in automation:
        if not isinstance(item, dict) or not all(item.get(k) for k in ("after_utc", "until_utc", "source_ref")):
            raise ValueError("automation_interval_and_source_ref_required")
        if parse_utc(item["until_utc"]) <= parse_utc(item["after_utc"]):
            raise ValueError("invalid_automation_window")
    started = time.monotonic()
    check_personal_access()
    query_started = time.monotonic()
    retention = query_fn(RANGE_SQL, after, until)[0]
    sql_seconds = time.monotonic()-query_started
    chunks = []
    chunk_started = False

    def read_chunk(start, end):
        nonlocal sql_seconds, chunk_started
        # The entry check just authorized the range query and first chunk.
        # Recheck before each later chunk, including retries after a timeout.
        if chunk_started:
            check_personal_access()
        chunk_started = True
        tick = time.monotonic()
        try:
            rows = query_fn(SQL, start, end)
        except RuntimeError as exc:
            sql_seconds += time.monotonic()-tick
            if str(exc) in {"query_timeout", "query_output_too_large"} and end-start > dt.timedelta(hours=1):
                middle = start+(end-start)/2
                read_chunk(start, middle)
                read_chunk(middle, end)
                return
            raise
        elapsed = time.monotonic()-tick
        sql_seconds += elapsed
        summary = summarize(rows, start, end, automation)
        summary["query_elapsed_seconds"] = round(elapsed, 3)
        chunks.append(summary)

    start = after
    while start < until:
        end = min(start+dt.timedelta(days=1), until)
        read_chunk(start, end)
        start = end
    check_personal_access()
    return {"schema": SCHEMA, "status": "ok", "after_utc": format_utc(after),
            "until_utc": format_utc(until), "observation": {
                "queried_at_utc": format_utc(dt.datetime.now(UTC)),
                "reader_elapsed_seconds": round(time.monotonic()-started, 3),
                "query_elapsed_seconds": round(sql_seconds, 3),
                "chunk_count": len(chunks), "retained_start_bounds": retention,
                "retention_completeness": "unknown; bounds do not prove continuous collection",
                "snapshot": "independent read-only queries; open sessions can later close"},
            "semantics": {
                "actor_role": "device_observation_not_person_presence",
                "foreground": "window focus intervals; end timestamp authoritative; open duration unknown",
                "ahk": "current collector: physical idle threshold 120s, suppressed when system audio plays; per-row audio exemption and historical collector version not stored",
                "no_foreground_response": "Idle denotes no responsive focused window, not physical idle",
                "automation": "only supplied known intervals annotated; absence does not establish human operation",
                "aggregation": "half-open intervals; union within groups; sources and apps must not be summed as person time",
                "content": "no titles or command lines selected; no attention, efficiency or personality scores",
            }, "known_automation": list(automation), "chunks": chunks}


def _coverage(parts, after, until, row_count):
    """Report recorded interval unions; absence is an uncovered source window."""
    united = merge(parts)
    gaps = _gaps(united, after, until)
    observed = _duration(united)
    return {
        "row_count": row_count,
        "recorded_union_seconds": observed,
        "uncovered_seconds": seconds(gaps),
        "gap_count": len(gaps),
        "largest_gap_seconds": round(max(((e-s).total_seconds() for s, e in gaps), default=0), 6),
        "first_interval_utc": format_utc(united[0][0]) if united else None,
        "last_interval_utc": format_utc(united[-1][1]) if united else None,
        "overlapping_row_seconds": round(sum((e-s).total_seconds() for s, e in parts)-observed, 6),
    }


def _beijing_days(after, until):
    cursor = after
    while cursor < until:
        local = cursor.astimezone(BEIJING)
        next_midnight = dt.datetime.combine(local.date()+dt.timedelta(days=1), dt.time(), BEIJING)
        end = min(until, next_midnight.astimezone(UTC))
        yield local.date().isoformat(), cursor, end
        cursor = end


def _state_totals(states, coverage):
    united = {state: merge(parts) for state, parts in sorted(states.items())}
    coverage["explicit_collection_gap_seconds"] = _duration(united.get("collection_gap", []))
    coverage["non_gap_recorded_seconds"] = seconds(
        [part for state, parts in united.items() if state != "collection_gap" for part in parts])
    return {state: {"recorded_union_seconds": _duration(parts), "interval_count": len(parts)}
            for state, parts in united.items()}


def _period_summary(rows, after, until, automation, top_n):
    sources = defaultdict(list)
    states = defaultdict(list)
    apps = defaultdict(lambda: {"parts": [], "row_count": 0})
    row_counts = defaultdict(int)
    anomalies = defaultdict(int)
    day_windows = list(_beijing_days(after, until))
    day_ends = [end for _, _, end in day_windows]
    daily = [{"date_beijing": date, "after_utc": format_utc(start),
              "until_utc": format_utc(end), "window_seconds": round((end-start).total_seconds(), 6),
              "source_parts": defaultdict(list), "state_parts": defaultdict(list),
              "row_counts": defaultdict(int)} for date, start, end in day_windows]
    automation_parts = [(max(after, parse_utc(a["after_utc"])),
                         min(until, parse_utc(a["until_utc"]))) for a in automation]

    for row in rows:
        source = row["source"]
        row_counts[source] += 1
        start = parse_utc(row["start"])
        process = row.get("process_name") or "[unresolved_process]"
        state = STATE_NAMES.get(process, "app_observed") if source == "ahk" else "foreground"
        if row.get("end") is None:
            anomalies["open_foreground_rows_not_extrapolated"] += 1
            continue
        end = parse_utc(row["end"])
        if end <= start:
            anomalies[f"{source}_nonpositive_intervals"] += 1
            continue
        if source == "foreground" and row.get("duration_ms") is not None:
            if abs((end-start).total_seconds()*1000-row["duration_ms"]) > 1000:
                anomalies["foreground_duration_mismatch_rows"] += 1
        part = max(start, after), min(end, until)
        if part[1] <= part[0]:
            continue
        sources[source].append(part)
        if source == "ahk":
            states[state].append(part)
        if source == "foreground" or state == "app_observed":
            app = apps[(source, process)]
            app["parts"].append(part)
            app["row_count"] += 1
        for index in range(bisect_right(day_ends, part[0]), len(daily)):
            item = daily[index]
            _, day_start, day_end = day_windows[index]
            if day_start >= part[1]:
                break
            s, e = max(part[0], day_start), min(part[1], day_end)
            if e > s:
                item["source_parts"][source].append((s, e))
                item["row_counts"][source] += 1
                if source == "ahk":
                    item["state_parts"][state].append((s, e))

    coverage = {source: _coverage(sources[source], after, until, row_counts[source])
                for source in ("foreground", "ahk")}
    totals = _state_totals(states, coverage["ahk"])
    coverage["ahk"]["cross_state_overlap_seconds"] = round(
        sum(totals[state]["recorded_union_seconds"] for state in states)-coverage["ahk"]["recorded_union_seconds"], 6)
    app_output = {}
    for source in ("foreground", "ahk"):
        ranked = []
        for (app_source, name), info in apps.items():
            if app_source == source:
                parts = info["parts"]
                observed = seconds(parts)
                ranked.append({"process_name": name, "row_count": info["row_count"],
                               "observed_union_seconds": observed,
                               "overlapping_row_seconds": round(sum((e-s).total_seconds() for s,e in parts)-observed, 6),
                               "known_automation_overlap_seconds": seconds(intersect(parts, automation_parts)) if automation_parts else 0})
        ranked.sort(key=lambda item: (-item["observed_union_seconds"], item["process_name"]))
        app_output[source] = {"total_application_count": len(ranked), "top_n": top_n,
                              "other_application_count": max(0, len(ranked)-top_n),
                              "top": ranked[:top_n]}
    days = []
    for item, (_, start, end) in zip(daily, day_windows):
        source_parts = item.pop("source_parts")
        state_parts = item.pop("state_parts")
        counts = item.pop("row_counts")
        item["coverage"] = {}
        for source in ("foreground", "ahk"):
            full = _coverage(source_parts[source], start, end, counts[source])
            item["coverage"][source] = {
                "intersecting_row_count": full["row_count"],
                "recorded_union_seconds": full["recorded_union_seconds"],
                "uncovered_seconds": full["uncovered_seconds"],
                "gap_count": full["gap_count"],
                "largest_gap_seconds": full["largest_gap_seconds"],
                "overlapping_row_seconds": full["overlapping_row_seconds"],
            }
        item["states"] = _state_totals(state_parts, item["coverage"]["ahk"])
        days.append(item)
    return {"period": {"window_seconds": round((until-after).total_seconds(), 6),
                       "coverage": coverage,
                       "states": totals,
                       "applications": app_output, "anomalies": dict(anomalies)},
            "days": days}


def read_activity_summary(after, until, *, automation=(), top_n=10, query_fn=query):
    """Compact complete-window observation, with Beijing calendar-day detail.

    Native rows are deduplicated across disjoint SQL windows before aggregation.
    The legacy read_activity API remains available for full group/source evidence.
    """
    if after.tzinfo is None or until.tzinfo is None or until <= after:
        raise ValueError("explicit_ordered_timezone_aware_window_required")
    after, until = after.astimezone(UTC), until.astimezone(UTC)
    if until > dt.datetime.now(UTC):
        raise ValueError("future_window_not_observed")
    if not isinstance(top_n, int) or isinstance(top_n, bool) or top_n < 1:
        raise ValueError("positive_top_n_required")
    if not isinstance(automation, (list, tuple)):
        raise ValueError("automation_context_array_required")
    for item in automation:
        if not isinstance(item, dict) or not all(item.get(k) for k in ("after_utc", "until_utc", "source_ref")):
            raise ValueError("automation_interval_and_source_ref_required")
        if parse_utc(item["until_utc"]) <= parse_utc(item["after_utc"]):
            raise ValueError("invalid_automation_window")
    started = time.monotonic()
    sql_seconds = 0.0
    verify = _summary_guard()
    tick = time.monotonic()
    retention = query_fn(RANGE_SQL, after, until)[0]
    sql_seconds += time.monotonic()-tick
    seen = set()
    pending = {}
    batch_count = 0

    def read_batch(start, end):
        nonlocal sql_seconds, batch_count
        verify()
        tick = time.monotonic()
        try:
            batch = query_fn(SQL, start, end)
        except RuntimeError as exc:
            sql_seconds += time.monotonic()-tick
            if str(exc) in {"query_timeout", "query_output_too_large"} and end-start > dt.timedelta(hours=1):
                middle = start+(end-start)/2
                yield from read_batch(start, middle)
                yield from read_batch(middle, end)
                return
            raise
        sql_seconds += time.monotonic()-tick
        batch_count += 1
        for row in batch:
            key = (row["source"], tuple(sorted(row["id"].items())))
            if key in seen:
                continue
            # A later batch can see the exact end replayed over an open row
            # or the zero-length placeholder left by a collector restart.
            if row["source"] == "foreground" and row.get("end") in (None, row["start"]):
                pending[key] = row
                continue
            pending.pop(key, None)
            seen.add(key)
            yield row

    def iter_rows():
        cursor = after
        while cursor < until:
            end = min(cursor+dt.timedelta(days=7), until)
            yield from read_batch(cursor, end)
            cursor = end
        yield from pending.values()

    summary = _period_summary(iter_rows(), after, until, automation, top_n)
    verify()
    return {"schema": SUMMARY_SCHEMA, "status": "ok", "after_utc": format_utc(after),
            "until_utc": format_utc(until),
            "observation": {"queried_at_utc": format_utc(dt.datetime.now(UTC)),
                            "reader_elapsed_seconds": round(time.monotonic()-started, 3),
                            "query_elapsed_seconds": round(sql_seconds, 3),
                            "sql_batch_count": batch_count, "native_row_count": len(seen) + len(pending),
                            "retained_start_bounds": retention,
                            "retention_completeness": "unknown; bounds do not prove continuous collection",
                            "snapshot": "independent read-only queries; open sessions can later close"},
            "semantics": {"actor_role": "device_observation_not_person_presence",
                          "coverage": "per-source union of recorded half-open intervals; uncovered means no interval from that source, not proof of device inactivity",
                          "states": "AHK collector categories remain distinct; state unions may overlap and must not be added",
                          "physical_idle": "120s threshold in current collector, suppressed while system audio plays; per-row exemption and historical version unknown",
                          "no_foreground_response": "Idle means no responsive focused window, not physical idle",
                          "foreground": "focus intervals; end timestamp authoritative; open duration unknown",
                          "days": "Asia/Shanghai UTC+08 calendar days; intervals clipped at local midnight; intersecting_row_count may repeat a row on adjacent days",
                          "applications": "separate source rankings by observed interval union; top N is partial, other_application_count names omitted groups; groups are not person time",
                          "automation": "only supplied known intervals annotated; absence does not establish human operation",
                          "detail": "read_activity(after, until) retains grouped source evidence on demand",
                          "content": "no titles or command lines selected; no attention, effective-work or personality scores"},
            "known_automation": list(automation), **summary}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--after", required=True, help="inclusive ISO timestamp with timezone")
    parser.add_argument("--until", required=True, help="exclusive ISO timestamp with timezone")
    parser.add_argument("--automation-context", type=Path,
                        help="optional JSON array of known after_utc/until_utc/source_ref intervals")
    parser.add_argument("--summary", action="store_true",
                        help="compact complete-window and Beijing calendar-day observation")
    parser.add_argument("--top-n", type=int, default=10,
                        help="applications per source in summary mode (default: 10)")
    parser.add_argument("--output", type=Path, help="private local result; otherwise JSON stdout")
    args = parser.parse_args(argv)
    try:
        automation = []
        if args.automation_context:
            check_personal_access()
            automation = json.loads(args.automation_context.read_text(encoding="utf-8"))
        if args.summary:
            result = read_activity_summary(parse_utc(args.after), parse_utc(args.until),
                                           automation=automation, top_n=args.top_n)
        else:
            result = read_activity(parse_utc(args.after), parse_utc(args.until), automation=automation)
        payload = json.dumps(result, ensure_ascii=False, indent=2)
        if args.output:
            args.output.write_text(payload + "\n", encoding="utf-8")
        else:
            print(payload)
        return 0
    except (RuntimeError, ValueError, OSError) as exc:
        # Diagnostics contain bounded stderr, never successful output or raw rows.
        reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        failure = {"schema": SUMMARY_SCHEMA if args.summary else SCHEMA,
                   "status": "error", "reason": reason}
        if isinstance(exc, ActivityQueryError):
            failure["diagnostic"] = exc.diagnostic
        if isinstance(exc, PersonalDataAccessBlocked) and isinstance(exc.decision.get("diagnostic"), dict):
            failure["diagnostic"] = exc.decision["diagnostic"]
        print(json.dumps(failure))
        return 1


if __name__ == "__main__":
    sys.exit(main())
