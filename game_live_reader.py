"""Foreground and frame evidence for trusted local live consumers."""
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
import datetime as dt
from functools import lru_cache
import json
import logging
from pathlib import Path, PureWindowsPath
from queue import Empty, Queue
import subprocess
from threading import Thread
import time

if __package__:
    from .game_catalog import NON_GAME_STEMS, catalogs, classify
    from .personal_activity_reader import ActivityQueryError, intersect, merge, missing, query, seconds
    from .timeaudit_diagnostic_summary import FRAME_RATE_SQL, format_utc, parse_utc
else:
    from game_catalog import NON_GAME_STEMS, catalogs, classify
    from personal_activity_reader import ActivityQueryError, intersect, merge, missing, query, seconds
    from timeaudit_diagnostic_summary import FRAME_RATE_SQL, format_utc, parse_utc

ROOT = Path(__file__).resolve().parent
FRESH = dt.timedelta(seconds=15)
DAY = dt.timedelta(days=1)
SESSION_GAP = dt.timedelta(hours=1)
LOCKED_OR_OFF = {"system_lockscreen", "system_displayoff", "system_sleep", "lockapp.exe"}
AWAY = LOCKED_OR_OFF | {"system_idle"}
ARCHIVE_SETUP = r"\set QUIET 1" + "\nSET jit=off;\n"
ARCHIVE_BUCKET_SECONDS = 3600
_archive_cache = (None, ())
_history_queries = ContextVar("history_queries", default=None)
_single_query = query
logger = logging.getLogger(__name__)


@contextmanager
def history_connection(timeout):
    """One read-only psql attachment for this refresh, including its many small index probes."""
    requests, replies = Queue(), Queue()

    def serve():
        command = ["docker", "exec", "-i", "-e", "PGOPTIONS=-c default_transaction_read_only=on",
                   "audit-postgres", "timeout", "-s", "INT", "-k", "1", str(timeout),
                   "psql", "-XAtq", "-U", "leyang", "-d", "time_audit", "-v", "ON_ERROR_STOP=1"]
        try:
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as client:
                while (request := requests.get()) is not None:
                    sql, after, until, deadline = request
                    ms = max(1, int((deadline-time.monotonic())*800))
                    prefix = (f"\\set after_utc {format_utc(after)}\n\\set until_utc {format_utc(until)}\n"
                              f"SET statement_timeout={ms}; SET lock_timeout={min(ms,5000)};\n")
                    client.stdin.write((prefix + sql + "\n\\echo TA_DONE\n").encode())
                    client.stdin.flush()
                    rows, size = [], 0
                    for line in client.stdout:
                        if line.strip() == b"TA_DONE":
                            replies.put(rows)
                            break
                        size += len(line)
                        if size > 32*1024*1024:
                            raise ActivityQueryError("query_output_too_large", "serialization", ValueError())
                        if line.strip():
                            try:
                                rows.append(json.loads(line))
                            except ValueError as exc:
                                reason = "query_timeout" if b"statement timeout" in line else "query_failed"
                                raise ActivityQueryError(reason, "execute_sql", exc, message=line.decode(errors="replace"))
                    else:
                        raise ActivityQueryError("query_failed", "connection", EOFError())
        except Exception as error:
            replies.put(error)

    worker = Thread(target=serve, daemon=True)
    token = _history_queries.set((requests, replies, worker))
    try:
        yield
    finally:
        requests.put(None)
        _history_queries.reset(token)
        if worker.ident is not None:
            worker.join(.3)


def query(sql, after, until, *, timeout=25):
    session = _history_queries.get()
    if not session:
        return _single_query(sql, after, until, timeout=timeout)
    requests, replies, thread = session
    timeout = min(timeout, 25)
    if thread.ident is None:
        thread.start()
    requests.put((sql, after, until, time.monotonic()+timeout))
    try:
        result = replies.get(timeout=max(0, timeout))
    except Empty:
        result = ActivityQueryError("query_timeout", "execute_sql", TimeoutError())
    if isinstance(result, Exception):
        requests.put(None)
        _history_queries.set(None)
        if isinstance(result, ActivityQueryError):
            raise result
        raise ActivityQueryError("docker_unavailable", "docker_exec", result)
    return result

CURRENT_SQL = """
WITH b AS NOT MATERIALIZED (SELECT :'after_utc'::timestamptz AS s, :'until_utc'::timestamptz AS e),
  c AS MATERIALIZED (SELECT timestamp, end_timestamp, os_pid, process_key
    FROM public.fact_process_context, b
    WHERE timestamp >= b.e - interval '1 day' AND timestamp <= b.e AND is_foreground=1
    ORDER BY timestamp DESC LIMIT 1)
SELECT json_build_object('focus', (SELECT row_to_json(f) FROM (
    SELECT c.timestamp AS at, c.end_timestamp AS stop, c.os_pid AS pid, r.process_name AS name,
           r.executable_path AS path, r.parent_process FROM c LEFT JOIN public.dim_process_registry r USING(process_key)) f),
  'frame', (SELECT row_to_json(f) FROM (
    SELECT coalesce(h.measurement_quality->'game_frame_histogram'->>'end', h.timestamp::text) AS at,
           h.measurement_quality->'game_frame_histogram'->>'start' AS start,
           {frame_rate} AS fps, h.measurement_quality->'frame_source' AS source,
           h.measurement_quality ? 'fps_identity_pending' AS pending,
           h.measurement_quality->>'game_frame_reject_reason' AS reject,
           -- The ten-minute startup sampler also fills isolated later hardware gaps.
           CASE WHEN h.fps_capture_detail='startup_counters' THEN NOT EXISTS (
             SELECT 1 FROM public.fact_system_hardware prev
             WHERE prev.timestamp>=b.s-interval '10 minutes' AND prev.timestamp<h.timestamp
               AND prev.collector_instance_id=h.collector_instance_id
               AND prev.fps_capture_detail IS DISTINCT FROM 'startup_counters'
           ) ELSE false END AS startup, h.fps_capture_status AS status,
           h.measurement_quality ? 'game_displayed_fps' AS displayed
    FROM public.fact_system_hardware h, b WHERE h.timestamp >= b.s AND h.timestamp <= b.e
    ORDER BY h.timestamp DESC LIMIT 1) f));
""".replace("{frame_rate}", FRAME_RATE_SQL)

# The overlay classifies on a foreground change. Probe once per span, skipping its pending samples.
DISPLAY_PROBE = """(SELECT h.measurement_quality ? 'game_displayed_fps'
      AND h.measurement_quality->'frame_source'->>'foreground_match'='true'
      AND lower(h.measurement_quality->'frame_source'->>'exe')={name} {pid}
    FROM public.fact_system_hardware h WHERE h.timestamp>={span}.s AND h.timestamp<{span}.e {bounds}
      AND NOT coalesce(h.measurement_quality ? 'fps_identity_pending',false)
      AND h.fps_capture_detail IS DISTINCT FROM 'startup_counters'
      AND h.measurement_quality->>'game_frame_reject_reason' IS DISTINCT FROM 'foreground_changed'
    ORDER BY h.timestamp LIMIT 1)"""

HISTORY_SQL = """
WITH RECURSIVE b AS NOT MATERIALIZED (SELECT :'after_utc'::timestamptz AS s, :'until_utc'::timestamptz AS e),
{registry}focus AS (
    SELECT greatest(c.timestamp,b.s) AS s, least(c.end_timestamp,b.e) AS e,
           c.os_pid,{identity}
    FROM public.fact_process_context c {registry_join}, b
    WHERE c.timestamp >= b.s - interval '1 day' AND c.timestamp < b.e AND c.end_timestamp > b.s AND c.is_foreground=1 {key_filter}
),
usage AS (
    SELECT greatest(a.start_time,b.s) AS s, least(a.start_time + a.duration_seconds * interval '1 second',b.e) AS e,
           lower(a.process_name) AS name FROM public.app_usage_logs a, b
    WHERE a.start_time >= b.s - interval '1 day' AND a.start_time < b.e AND a.duration_seconds > 0
      AND a.start_time + a.duration_seconds * interval '1 second' > b.s {usage_filter}
)
SELECT json_build_array(s,e,name,NULL,NULL,NULL) FROM usage WHERE e>s {focus_filter}
UNION ALL SELECT json_build_array(s,e,name,os_pid,executable_path,parent_process) FROM focus WHERE e>s
{revisions};
"""

# The existing insert trigger advances the minute row even for late samples.
PROBE_REVISIONS = """UNION ALL SELECT json_build_array(json_object_agg(
    extract(epoch FROM m)::bigint / 60, xmin::text))
    FROM public.hardware_frame_minute
    WHERE m>=date_trunc('minute', :'after_utc'::timestamptz) AND m<:'until_utc'::timestamptz"""

FOCUS_PROBE = """SELECT json_build_array(seq) FROM json_to_recordset('{spans}'::json)
    AS focus(seq int, s timestamptz, e timestamptz, name text, os_pid int)
    WHERE {displayed};""".replace("{displayed}", DISPLAY_PROBE.format(span="focus", name="focus.name",
    pid="AND h.measurement_quality->'frame_source'->>'pid'=focus.os_pid::text",
    bounds="AND h.timestamp>=:'after_utc'::timestamptz AND h.timestamp<:'until_utc'::timestamptz"))

ARCHIVE_NAMES = """names(name) AS (
  (SELECT process_name FROM public.app_usage_logs ORDER BY process_name LIMIT 1)
  UNION ALL
  SELECT (SELECT a.process_name FROM public.app_usage_logs a WHERE a.process_name>n.name
          ORDER BY a.process_name LIMIT 1) FROM names n WHERE n.name IS NOT NULL
)"""

ARCHIVE_ANCHORS_SQL = ARCHIVE_SETUP + "WITH RECURSIVE " + ARCHIVE_NAMES + """, b AS NOT MATERIALIZED (
  SELECT :'until_utc'::timestamptz AS e, greatest((SELECT min(start_time) FROM public.app_usage_logs),
         (SELECT min(timestamp) FROM public.fact_process_context WHERE is_foreground=1)) AS first_at
), anchors AS MATERIALIZED (
  SELECT n.name,u.s,u.e,{displayed} AS displayed FROM names n CROSS JOIN b CROSS JOIN LATERAL (
    SELECT * FROM (
      SELECT a.start_time AS s,least(b.e,a.start_time+a.duration_seconds*interval '1 second') AS e
      FROM public.app_usage_logs a
      WHERE a.process_name=n.name AND a.start_time<b.e AND a.duration_seconds>0 OFFSET 0
    ) recorded ORDER BY s DESC LIMIT 12
  ) u WHERE lower(n.name) <> ALL(ARRAY(SELECT jsonb_array_elements_text('{excluded}'::jsonb)))
)
SELECT DISTINCT jsonb_build_array(b.first_at,b.e,matched.process_name,matched.os_pid,
                                  matched.executable_path,matched.parent_process,a.displayed)
FROM anchors a CROSS JOIN b CROSS JOIN LATERAL (
  SELECT r.process_name,c.os_pid,r.executable_path,r.parent_process FROM public.fact_process_context c
  JOIN public.dim_process_registry r USING(process_key)
  WHERE c.timestamp>=b.first_at-interval '1 day' AND c.timestamp<b.e
    AND c.timestamp>=a.s-interval '1 day' AND c.timestamp<a.e AND c.end_timestamp>a.s
    AND c.is_foreground=1 AND lower(r.process_name)=lower(a.name)
  ORDER BY c.timestamp DESC LIMIT 2
) matched WHERE a.displayed OR lower(a.name) = ANY(ARRAY(SELECT jsonb_array_elements_text('{hints}'::jsonb)));
""".replace("{displayed}", DISPLAY_PROBE.format(span="u", name="lower(n.name)", pid="", bounds="")
    ).replace("{excluded}", json.dumps(sorted(stem + ".exe" for stem in NON_GAME_STEMS)))


def read_focus(until, *, later=dt.timedelta()):
    try:
        health = json.loads((ROOT / "log/ahk_health.json").read_text(encoding="utf-8"))
        sampled, since = (dt.datetime.strptime(health[key], "%Y%m%d%H%M%S.%f").replace(tzinfo=dt.timezone.utc)
                          for key in ("focus_sample_utc", "focus_since_utc"))
        if sampled <= until - FRESH:
            return {"focus_stale": True}, None, None
        if sampled <= until + later and since <= sampled:
            return health, sampled, since
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}, None, None


def _resolve_focus(rows, parts, after, until, deadline):
    """Read only the indexed foreground columns. Process keys identify immutable registry attributes."""
    identities = parts.setdefault('identities', {})
    keys = {key for s,e,key,pid,*_ in rows if pid is not None}
    for key in identities.keys() - keys:
        del identities[key]
    missing_keys = sorted(keys - identities.keys())
    for pos in range(0, len(missing_keys), 256):
        ids = missing_keys[pos:pos+256]
        sql = f"""SELECT json_build_array(k,lower(r.process_name),r.executable_path,r.parent_process)
            FROM unnest(ARRAY{ids}) k CROSS JOIN LATERAL (
                SELECT process_name, executable_path, parent_process
                FROM public.dim_process_registry WHERE process_key=k OFFSET 0
            ) r;"""
        for key, *attributes in query(ARCHIVE_SETUP + sql, after, until, timeout=deadline-time.monotonic()):
            identities[key] = attributes
    result = []
    for row in rows:
        s,e,key,pid,*_ = row
        if pid is None:
            result.append(row)
        elif key in identities:  # same inner join as the direct read
            name,path,parent = identities[key]
            result.append((s,e,name,pid,path,parent))
    return result


def _probe_focus(probes, after, until, deadline, parts, revisions):
    displayed, pending, keys = set(), [], {}
    saved = parts.setdefault('probes', {}) if parts is not None else {}
    for probe in probes:
        if parts is not None:
            start = int(parse_utc(probe['s']).timestamp()) // 60
            last = parse_utc(probe['e']) - dt.timedelta(microseconds=1)
            versions = ("focus-v2",) + tuple(revisions.get(str(m)) for m in range(start, int(last.timestamp())//60+1))
            key = (probe['s'], probe['e'], probe['name'], probe['os_pid'], versions)
            keys[probe['seq']] = key
            if key in saved:
                if saved[key]:
                    displayed.add(probe['seq'])
                continue
        pending.append(probe)
    for key in saved.keys() - set(keys.values()):
        del saved[key]
    # Preserve complete batches on timeout, but never return partial evidence.
    size = 256 if parts is not None else max(len(pending), 1)
    for pos in range(0, len(pending), size):
        batch = pending[pos:pos+size]
        sql = FOCUS_PROBE.format(spans=json.dumps(batch).replace("'", "''"))
        hits = {seq for seq, in query(ARCHIVE_SETUP + sql, after, until, timeout=deadline-time.monotonic())}
        if parts is not None:
            for p in batch:
                saved[keys[p['seq']]] = p['seq'] in hits
        displayed.update(hits)
    return displayed


def read_game_evidence(after, until, *, timeout, archive_names=(), parts=None):
    """Join recorded foreground and activity spans by executable name and time."""
    registry = usage_filter = focus_filter = key_filter = ""
    deadline = time.monotonic() + timeout
    registry_table = "public.dim_process_registry"
    if archive_names:
        names = json.dumps(sorted(archive_names), ensure_ascii=False).replace("'", "''")
        filters = json.dumps(sorted(AWAY | {"system_hung"} | {n.lower() for n in archive_names})).replace("'", "''")
        registry_table = "registry"
        registry = f"""{ARCHIVE_NAMES}, registry AS MATERIALIZED (
    SELECT r.* FROM jsonb_array_elements_text('{names}'::jsonb) n(name) CROSS JOIN LATERAL (
      SELECT process_key,process_name,executable_path,parent_process
      FROM public.dim_process_registry WHERE process_name=n.name OFFSET 0
    ) r
), """
        key_filter = "AND c.process_key = ANY(ARRAY(SELECT process_key FROM registry))"
        # Match case variants once, then use the ordinary process_name index for their rows.
        usage_filter = f"""AND a.process_name = ANY(ARRAY(
            SELECT name FROM names WHERE lower(name) IN (SELECT jsonb_array_elements_text('{filters}'::jsonb))))"""
        focus_filter = "AND tstzrange(s,e) && (SELECT range_agg(tstzrange(s,e)) FROM focus WHERE e>s)"
    identity = "lower(r.process_name) AS name,r.executable_path,r.parent_process"
    join = f"JOIN {registry_table} r USING(process_key)"
    if parts is not None:
        identity = "c.process_key AS name,NULL AS executable_path,NULL AS parent_process"
        join = ""
    sql = HISTORY_SQL.format(registry=registry, registry_join=join, identity=identity,
                             revisions=PROBE_REVISIONS if parts is not None else "",
                             usage_filter=usage_filter, focus_filter=focus_filter, key_filter=key_filter)
    rows = query(ARCHIVE_SETUP + sql, after, until, timeout=deadline-time.monotonic())
    revisions = {}
    if parts is not None:
        revisions = next(row[0] or {} for row in rows if len(row) == 1)
        rows = _resolve_focus([row for row in rows if len(row) == 6], parts, after, until, deadline)
    usage, focus, probes, verdicts = defaultdict(list), defaultdict(list), [], {}
    # Skip probes only when the verdict cannot change and there is no game
    # boundary to preserve. Always check the original, unmerged game spans.
    for seq,(s,e,name,pid,path,parent) in enumerate(rows):
        if pid is None:
            usage[name].append((parse_utc(s),parse_utc(e)))
        elif name not in AWAY:
            if (path,parent) not in verdicts:
                verdicts[path,parent] = tuple(classify(path,parent,displayed=d) for d in (False,True))
            normal, rendered = verdicts[path,parent]
            if normal != rendered or normal[0] == "game":
                probes.append(dict(seq=seq,s=s,e=e,name=name,os_pid=pid))
    displayed = _probe_focus(probes, after, until, deadline, parts, revisions)
    for seq,(s,e,name,pid,path,parent) in enumerate(rows):
        if pid is not None and name not in AWAY:
            focus[name,pid,path,parent,seq in displayed].append((parse_utc(s),parse_utc(e)))
    idle = usage["system_idle"]
    # AHK replaces the foreground executable with System_Hung while Windows reports
    # an unresponsive window. Only the independent foreground trace can identify it.
    unnamed = merge(idle + usage["system_hung"])
    locked_or_off = merge(span for name in LOCKED_OR_OFF for span in usage[name])
    evidence = []
    for (name,pid,path,parent,displayed),spans in focus.items():
        joined = intersect(usage.get(name, ()), spans)
        unnamed_focus = intersect(unnamed, spans)
        if not joined and not unnamed_focus:
            continue
        kind,title = verdicts[path,parent][displayed]
        if kind == "game":
            title = title or PureWindowsPath(path).name
            # Input idle can coexist with an observed game window. Lock and power states cannot.
            joined = [(a,b) for s,e in merge(joined + unnamed_focus)
                      for a,b in missing(intersect(locked_or_off, [(s,e)]),s,e)]
        evidence.extend((s,e,pid,path,kind,title) for s,e in joined)
    if archive_names:
        return [row for row in evidence if row[4] == "game"]
    played = merge((s,e) for s,e,_,_,kind,_ in evidence if kind == "game")
    idle_without_game = [part for s,e in idle for part in missing(intersect(played, [(s,e)]),s,e)]
    away = merge(locked_or_off + idle_without_game)
    return [(s,e,None,"","away",None) for s,e in away] + evidence


def game_sessions(games, lower):
    sessions = []
    for name, intervals in games.items():
        groups = []
        for s,e in merge(intervals):
            if not groups or s - groups[-1][-1][1] > SESSION_GAP:
                groups.append([])
            groups[-1].append((s,e))
        for spans in groups:
            start = spans[0][0]
            sessions.append(dict(game_name=name, start=format_utc(start) if start > lower else None,
                                 end=format_utc(spans[-1][1]), seconds=seconds(spans),
                                 active_spans=[[s.timestamp(),e.timestamp()] for s,e in spans]))
    return sorted(sessions, key=lambda row: row["end"], reverse=True)


def summarize_game_history(evidence, until, *, sessions_from=None):
    after = until - DAY
    sessions_from = sessions_from or after
    covered = [(max(s,after),e) for s,e,_,_,kind,_ in evidence if e > after and kind != "unknown"]
    complete = not missing(covered, after, until)
    games = defaultdict(list)
    for s,e,_,_,kind,title in evidence:
        if kind == "game":
            games[title].append((s,e))
    recent = {name: [(max(s,after),e) for s,e in spans if e > after] for name,spans in games.items()}
    totals = {name: seconds(spans) for name,spans in recent.items() if spans}
    sessions = game_sessions(games, sessions_from)
    return dict(at=format_utc(until), played=True if totals else False if complete else None, complete=complete,
        game_name=next(iter(totals)) if len(totals) == 1 else None,
        seconds=seconds(span for spans in recent.values() for span in spans) if totals else 0 if complete else None,
        games=[dict(game_name=name,seconds=value) for name,value in totals.items()],sessions_from=format_utc(sessions_from),
        sessions=sessions, latest_session=sessions[0] if sessions else None,
        previous_session=sessions[1] if len(sessions) > 1 else None)


def read_archive_game_sessions(bucket, *, timeout, measure, index=None):
    """Find older sessions from indexed usage anchors and the ordinary identity evidence."""
    global _archive_cache
    cached_bucket, cached = _archive_cache
    if bucket == cached_bucket:
        return cached
    if timeout < 3:
        return None
    until = dt.datetime.fromtimestamp(bucket * ARCHIVE_BUCKET_SECONDS, tz=dt.timezone.utc)
    deadline = time.monotonic() + timeout
    _, steam, windows, nvidia = catalogs(time.monotonic() // 60)
    hints = {exe.name.lower() for _, kind, _, direct in steam.values() if kind == "game" for exe in direct}
    hints.update(name for name in windows if name.endswith(".exe"))
    hints.update(nvidia)
    values = json.dumps(sorted(hints), ensure_ascii=False).replace("'", "''")
    # Share the existing deadline with the evidence and measurement queries.
    anchors = index.get("anchors") if index and index.get("bucket") == bucket and index.get("hints") == values else None
    if anchors is None:
        anchors = query(ARCHIVE_ANCHORS_SQL.replace("{hints}", values), until - DAY, until,
                        timeout=(deadline-time.monotonic()) / 2)
        if index is not None:
            index.update(bucket=bucket, hints=values, anchors=anchors)
    # The indexed anchors identify executables, not the dates or number of sessions to return.
    names = {name for _, _, name, _, path, parent, displayed in anchors
             if displayed or classify(path, parent)[0] == "game"}
    result = []
    if names and (lower := parse_utc(anchors[0][0])) < until:
        evidence = read_game_evidence(lower, until, archive_names=names,
                                      timeout=(deadline-time.monotonic()) / 2)
        result = summarize_game_history(evidence, until, sessions_from=lower)["sessions"]
        if result:
            measured = measure and measure(result, evidence)
            for row in result:
                row["sessions_from"] = format_utc(lower)
                # This hourly cache can overlap the rolling cutoff by up to one
                # hour. Keep only the slices that could join a newer session.
                if parse_utc(row["end"]) >= until - 2 * SESSION_GAP:
                    a,b = row["active_spans"][0][0],row["active_spans"][-1][1]
                    row["_edge"] = [(s,e,pid,PureWindowsPath(path).name)
                                    for s,e,pid,path,_,title in evidence if title == row["game_name"]
                                    and a <= s.timestamp() < e.timestamp() <= b]
            if not measured:
                return result
    _archive_cache = (bucket, result)
    return result


def note_archive_timeout(history, error):
    if error.args[0] == "query_timeout" or (error.diagnostic.get("query_id")
            and error.diagnostic.get("exception_type") == "TimeoutExpired"):
        history["_archive_timeout"] = True


def archive_before(lower, deadline, measure, index=None):
    bucket = int(lower.timestamp()) // ARCHIVE_BUCKET_SECONDS + 1
    return read_archive_game_sessions(bucket, timeout=deadline-time.monotonic(), measure=measure, index=index)


def fill_archive_game_sessions(history, lower, deadline, *, measure=None, recent=(), pending=None):
    history.update(completed_count=len(history.get("sessions", ())), failed_count=0)
    try:
        archive = pending.result() if pending else archive_before(lower, deadline, measure)
    except ActivityQueryError as error:
        note_archive_timeout(history, error)
        history["archive_state"] = "budget" if history.get("_archive_timeout") else "failed"
        logger.warning("archive_lookup_failed reason=%s stage=%s remaining=%.3f", error,
                       error.diagnostic.get("stage"), deadline-time.monotonic())
        return
    if archive is None:
        history["_archive_timeout"] = True
        history["archive_state"] = "budget"
        return
    sessions = history.setdefault("sessions", [])
    first = {row["game_name"]: row for row in sessions}
    joined, slices = [], []
    for archived in archive:
        row = dict(archived)
        if "sessions_from" in row:
            history["sessions_from"] = row.pop("sessions_from")
        edge = row.pop("_edge", ())
        name = row["game_name"]
        current = first.get(name)
        past = [(s,min(e,lower),pid,exe) for s,e,pid,exe in edge if s < lower]
        if (past and current and current["active_spans"][0][0]
                <= (max(e for _,e,_,_ in past) + SESSION_GAP).timestamp()):
            # A crossing session must be measured from its original spans, not
            # from two averages or percentiles. Rejoin a cut inside one span.
            by_process = defaultdict(list)
            for s,e,pid,exe in past:
                by_process[pid,exe].append((s,e))
            end = parse_utc(current["end"])
            for s,e,pid,path,kind,title in recent:
                if kind == "game" and title == name and e <= end:
                    by_process[pid,PureWindowsPath(path).name].append((s,e))
            spans = [(s,e,pid,exe,"game",name) for (pid,exe),parts in by_process.items()
                     for s,e in merge(parts)]
            merged, = game_sessions({name:[(s,e) for s,e,*_ in spans]}, parse_utc(history["sessions_from"]))
            current.clear()
            current.update(merged)
            joined.append(current)
            slices.extend(spans)
            first.pop(name)
        elif parse_utc(row["end"]) <= lower:
            sessions.append(row)
    if joined and measure:
        measure(joined, slices)
    failed = sum(row.get("fps_reason") == "frame_history_read_failed" for row in sessions)
    history.update(failed_count=failed, completed_count=len(sessions)-failed)
    if failed or history.get("_archive_timeout"):
        history["archive_state"] = "budget"
        logger.warning("archive_incomplete failed_count=%d completed_count=%d timeout=%s",
                       failed, len(sessions)-failed, bool(history.get("_archive_timeout")))
    else:
        history["archive_state"] = "ok"
    sessions.sort(key=lambda row: row["end"], reverse=True)
    for key, row in zip(("latest_session", "previous_session"), sessions):
        history[key] = row


@lru_cache(maxsize=2)
def read_history(bucket, timeout):
    until = dt.datetime.fromtimestamp(bucket * 15, tz=dt.timezone.utc)
    history = summarize_game_history(read_game_evidence(until - DAY, until, timeout=timeout), until)
    history.pop("sessions")
    return history


def shared_current(stamp, evidence):
    """Project one collector sample into the same fields as CURRENT_SQL."""
    batch = evidence.get("game_frame_histogram") or {}
    displayed = "game_displayed_fps" in evidence
    pending = evidence.get("fps_identity_pending")
    status = evidence.get("fps_capture_status")
    fps = evidence.get("game_displayed_fps")
    if not displayed and status == "active":
        # The global renderer may be the desktop. Never substitute this for game FPS.
        if batch and 0.5 <= batch["seconds"] <= 2:
            fps = batch["frame_count"] / batch["seconds"]
        elif (evidence.get("fps_average_frames") or 0) >= 2:
            fps = evidence.get("average_fps")
    observed = batch.get("end") or format_utc(dt.datetime.fromtimestamp(stamp, dt.timezone.utc))
    return dict(focus=evidence.get("focus"), frame=dict(at=observed, start=batch.get("start"),
        source=evidence.get("frame_source"), displayed=displayed, fps=None if pending else fps,
        pending=pending, status=status, startup=evidence.get("fps_capture_detail") == "startup_counters",
        reject=evidence.get("game_frame_reject_reason")))


def read_game_status(until=None, *, timeout=5, include_history=True, shared=None):
    """Read source clocks with at most 15 seconds of live age; callers gate access."""
    until = until or dt.datetime.now(dt.timezone.utc)
    if until.utcoffset() is None:
        raise ValueError("until must include a timezone")
    deadline = time.monotonic() + timeout
    health, sampled, since = read_focus(until)
    foreground = frame = game_fps = None
    if shared:
        current = shared_current(*shared)
    else:
        try:
            current, = query(CURRENT_SQL, until - FRESH, until, timeout=min(3, timeout))
        except ActivityQueryError:
            current = {}
    observation = current.get("frame") or {}
    waiting = bool(observation.get("pending")) or observation.get("reject") == "foreground_changed"
    if sampled:
        focus = current.get("focus") or {}
        pid = health.get("focus_pid")
        matches = bool(pid and pid == focus.get("pid") and not focus.get("stop"))
        name = health.get("focus_process") or (focus.get("name") if matches else None)
        locked_or_off = health.get("locked") or health.get("screen_off")
        active = False if locked_or_off else health.get("focus_active")
        same_name = name and name.casefold() == (focus.get("name") or "").casefold()
        waiting |= bool(current and pid and not (matches and same_name))
        category, title = (classify(focus.get("path"), focus.get("parent_process"))
                           if matches and same_name else classify(None))
        if not locked_or_off and active is False and category == "game":
            active = True
        if name or active is not None:
            foreground = dict(at=format_utc(sampled), process_name=PureWindowsPath(name).name if name else None,
                              classification=category, game_name=title, active=active)
    # Inspect only the latest sample. A missing or warming display must not revive a previous frame.
    observed = parse_utc(observation["at"]) if observation else None
    if (source := observation.get("source")) and source.get("exe") and type(source.get("pid")) is int:
        displayed = observation.get("displayed") is True
        process = PureWindowsPath(source["exe"]).name
        same_game = (displayed and not waiting and foreground and matches and same_name and not locked_or_off
                     and source.get("foreground_match") is True and source["pid"] == pid
                     and process.casefold() == foreground["process_name"].casefold()
                     and observed >= max(since, parse_utc(focus["at"]))
                     and (not observation.get("start") or
                          parse_utc(observation["start"]) >= max(since, parse_utc(focus["at"]))))
        if displayed and not same_game:
            waiting = True
        elif not waiting and until - FRESH < observed <= until:
            frame = dict(at=observation["at"], fps=observation["fps"], process_name=process,
                         fps_basis="displayed" if displayed else "mixed_estimate")
        if same_game and frame:
            if foreground["classification"] != "game":
                kind,title = classify(focus.get("path"),focus.get("parent_process"),displayed=True)
                if kind == "game":
                    foreground.update(classification=kind,game_name=title,active=True)
            if foreground["classification"] == "game" and foreground["active"] is True:
                game_fps = frame["fps"]
    # An unlisted game may need the overlay verdict. A switch or startup sample
    # cannot settle that question, even when the executable path is known.
    if (foreground and not locked_or_off and foreground["classification"] == "non_game"
            and (waiting or observation.get("startup"))
            and classify(focus.get("path"), focus.get("parent_process"), displayed=True)[0] == "game"):
        foreground.update(classification="unknown", game_name=None)
    history = {"at": None, "played": None, "complete": False}
    if include_history:
        try:
            history = read_history(int(until.timestamp()) // 15, min(3, max(0, int(deadline - time.monotonic()))))
        except ActivityQueryError:
            pass
    if foreground and foreground["active"] is True and foreground["classification"] == "game":
        history = dict(history, played=True)
    reason = observation.get("reject") or observation.get("status")
    if observation.get("startup") and until - FRESH < observed <= until and not (
            foreground and (locked_or_off or foreground["classification"] == "non_game")):
        reason = "starting"
    elif not foreground:
        reason = "stale" if health.get("focus_stale") else "focus_unavailable"
    elif locked_or_off or foreground["classification"] == "non_game":
        reason = "non_game"
    elif not current:
        reason = "read_failed"
    elif not observed or observed <= until - FRESH:
        reason = "stale"
    elif waiting:
        reason = "identity_pending"
    return dict(at=format_utc(until), foreground=foreground, frame=frame, game_fps=game_fps,
                fps_basis="displayed", fps_reason=reason if game_fps is None else None, history=history)


def read_live_game_status(until=None, *, timeout=5, shared=None):
    """Read current foreground and frame evidence without the history query."""
    return read_game_status(until, timeout=timeout, include_history=False, shared=shared)
