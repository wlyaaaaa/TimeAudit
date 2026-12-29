"""Small payload-free project facts, exported by the existing diagnostic producer."""
from contextlib import closing
import datetime as dt
import hashlib
import json
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from urllib.parse import quote

if __package__:
    from .reader_pg import QueryFailure, local_rows
    from .automatic_results_lane3 import automatic_results
    from .personal_activity_reader import seconds
    from .timeaudit_diagnostic_summary import LIVE_PG_TIMEOUTS, parse_utc
else:
    from reader_pg import QueryFailure, local_rows
    from automatic_results_lane3 import automatic_results
    from personal_activity_reader import seconds
    from timeaudit_diagnostic_summary import LIVE_PG_TIMEOUTS, parse_utc

ROOT = Path(__file__).resolve().parent
ZONE = dt.timezone(dt.timedelta(hours=8))
GIT = shutil.which("git.exe") or r"C:\Program Files\Git\cmd\git.exe"
VIEWER = "clipboard_history/viewer.pyw"
WEBSITE = "grafana_provisioning/dashboards/website-computer-status*.json"


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)+"\n"
    # Each live publication already has a new measurement timestamp. Only
    # static snapshots need a read-back to preserve unchanged file times.
    if "automatic_results" not in value and path.exists() and path.read_text(encoding="utf-8") == payload:
        return
    temporary = path.with_suffix(".tmp")
    temporary.write_text(payload, encoding="utf-8")
    temporary.replace(path)


def _local_rows(sql, timeout, deadline, *, window=(), lock_ms=500):
    started = time.monotonic()
    try:
        return local_rows(sql, window, deadline, int(timeout*1000), lock_ms,
                          "timeaudit-live-"+uuid.uuid4().hex)
    except QueryFailure as error:
        if f"{error.sqlstate}: {error}" in LIVE_PG_TIMEOUTS:
            raise TimeoutError("pg_lock" if error.sqlstate == "55P03" else "pg_statement") from None
        raise RuntimeError("query_failed") from None
    except TimeoutError:
        raise TimeoutError("client_fetch", started) from None


def query(sql, timeout=12, *, direct=True, window=()):
    deadline = time.monotonic()+timeout+5
    if direct:
        rows = _local_rows(sql, timeout, deadline, window=window)
        if rows is not None:
            return [json.loads(row) for row in rows]
        if time.monotonic() >= deadline:
            raise TimeoutError
    docker = shutil.which("docker.exe") or r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"
    bounds = ["-v", "after_utc="+window[0].isoformat(), "-v", "until_utc="+window[1].isoformat()] if window else []
    result = subprocess.run([docker, "exec", "-i", "-e",
        f"PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout={timeout*1000} -c lock_timeout=500 -c timezone=Asia/Shanghai",
        "audit-postgres", "psql", "-XqAt", "-U", "leyang", "-d", "time_audit",
        "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=sqlstate", *bounds],
        input=sql, capture_output=True, text=True, encoding="utf-8", timeout=deadline-time.monotonic() if direct else timeout+5,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False)
    if result.returncode and {"57014", "55P03"}.intersection(result.stderr.split()):
        raise TimeoutError
    result.check_returncode()
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def retained_count(table):
    sql = f"SELECT count(*) FROM public.{table};"
    # These exact counts run once a day outside the two-minute live refresh.
    try:
        return query(sql, 300)[0]
    except subprocess.CalledProcessError as error:
        if error.returncode != 2:  # psql lost the connection in a noninteractive session.
            raise
        return query(sql, 300)[0]


def daily_records(rows, until):
    midnight = until.astimezone(ZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    intervals = [(parse_utc(start), parse_utc(end), gap) for start, end, gap in rows]
    result = []
    for offset in range(6, -1, -1):
        start = midnight-dt.timedelta(days=offset)
        end = min(start+dt.timedelta(days=1), until)
        parts = [(max(s, start), min(e, end), gap) for s, e, gap in intervals if s < end and e > start]
        uncovered = (end-start).total_seconds()-seconds([(s, e) for s, e, _ in parts])
        missed = round(uncovered+seconds([(s, e) for s, e, gap in parts if gap]), 6)
        result.append(dict(date=start.date().isoformat(), until=end.astimezone(ZONE).isoformat(),
            intervals=len(parts), missed_seconds=missed,
            text=f"{start:%m-%d}：{len(parts)} 段，没记上 {missed/60:.1f} 分钟",
            state_text="截至取数时刻" if offset == 0 else "已保存日记录"))
    return result


def _git_head():
    # Linked worktrees have a private HEAD but share branch refs.
    git = ROOT / ".git"
    if git.is_file():
        git = ROOT / git.read_text("utf-8").strip().removeprefix("gitdir: ")
    head = (git / "HEAD").read_text("utf-8").strip()
    if not head.startswith("ref: "):
        return head
    ref = head[5:]
    common = git / "commondir"
    if common.is_file():
        git = git / common.read_text("utf-8").strip()
    try:
        return (git / ref).read_text("utf-8").strip()
    except FileNotFoundError:
        for line in (git / "packed-refs").read_text("utf-8").splitlines():
            oid, _, name = line.partition(" ")
            if name == ref:
                return oid
        raise


def _definition_state(patterns):
    head = _git_head()
    files, working = {}, {}
    for pattern in patterns:
        for path in ROOT.glob(pattern):
            name = path.relative_to(ROOT).as_posix()
            stat = path.stat()
            files[name] = [stat.st_mtime_ns, stat.st_size]
            # These text definitions use LF in Git and CRLF on Windows. Detect
            # even same-size edits with a restored timestamp without git status.
            data = path.read_bytes().replace(b"\r\n", b"\n")
            working[name] = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
    return dict(head=head, patterns=list(patterns), files=files), working


def _dirty(working, committed):
    return {name: working.get(name) for name in working.keys() | committed.keys()
            if working.get(name) != committed.get(name)}


def definition_dates(*extra):
    patterns = ("grafana_dashboards/*.json", *extra)
    cache = ROOT / "log" / "definition_dates.json"
    try:
        state, working = _definition_state(patterns)
    except (OSError, ValueError):
        state = None
    if state:
        try:
            saved = read(cache)
            if (saved["state"] == state and saved["dirty"] == _dirty(working, saved["committed"])
                    and isinstance(saved["dates"], dict)):
                for stamp in saved["dates"].values():
                    parse_utc(stamp)
                return saved["dates"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass

    # A single history walk supplies both dates and committed blob IDs.
    dates, committed = {}, {}
    try:
        history = subprocess.check_output(
            [GIT, "-C", str(ROOT), "-c", "core.quotePath=false", "log", "--format=@%cI",
             "--no-renames", "--raw", "--no-abbrev", "--", *patterns],
            encoding="utf-8", timeout=4)
        stamp = None
        for line in history.splitlines():
            if line.startswith("@"):
                stamp = line[1:]
                parse_utc(stamp)
            elif stamp and line.startswith(":"):
                metadata, name = line.split("\t", 1)
                oid = metadata.split()[3]
                committed.setdefault(name, oid if oid.strip("0") else None)
                dates.setdefault(WEBSITE if name.startswith("grafana_provisioning/") else name, stamp)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return {}
    if state:
        try:
            write(cache, dict(state=state, dirty=_dirty(working, committed), committed=committed, dates=dates))
        except (OSError, ValueError):
            pass
    return dates


def dashboard_records(dates=None):
    def panels(items):
        return sum((p.get("type") != "row")+panels(p.get("panels", [])) for p in items)
    if dates is None:
        dates = definition_dates()
    records, artifacts = [], []
    for path in sorted((ROOT/"grafana_dashboards").glob("*.json")):
        value = read(path)
        if value["uid"].startswith("website-computer-status"):
            continue
        count = sum(p.get("kind") in {"Panel", "LibraryPanel"} for p in value["elements"].values()) if "elements" in value else panels(value.get("panels", []))
        relative = path.relative_to(ROOT).as_posix()
        changed = dates.get(relative)
        definition_href = "https://github.com/wlyaaaaa/TimeAudit/blob/main/"+quote(relative)
        changed_date = parse_utc(changed).astimezone(ZONE).date().isoformat() if changed else None
        records.append(dict(text=value["title"], title=value["title"], uid=value["uid"], panels=count,
            changed=changed, date=changed_date, definition_href=definition_href, state_text="已有看板定义",
            local_open=dict(value=None, visibility="owner", guard="owner", hidden_what="本机看板地址")))
        artifacts.append(dict(at=changed, kind="dashboard", title="看板定义 JSON · "+value["title"], status="completed", public="same",
            open=dict(source="timeaudit.dashboard."+value["uid"], href=definition_href)))
    return records, artifacts


def retain_failed(snapshot, path, *, previous=None):
    if previous is None:
        try:
            previous = read(path)
        except (OSError, ValueError):
            return
    failure_reasons = {"本次读取超时": "本次读取超时", "取数失败；未填零": "取数失败"}
    for key, scope in snapshot["scopes"].items():
        if reason := failure_reasons.get(scope):
            value = previous.get("metrics", {}).get(key)
            observed_at = previous.get("times", {}).get(key)
            if value is not None and observed_at:
                snapshot["metrics"][key], snapshot["times"][key] = value, observed_at
                snapshot["scopes"][key] = f"{reason}；沿用上次读数"
                if changed := previous.get("event_times", {}).get(key):
                    snapshot["event_times"][key] = changed
    if "dashboard_records" not in snapshot and snapshot["times"].get("dashboards") and "dashboard_records" in previous:
        snapshot.update(dashboard_records=previous["dashboard_records"], artifacts=previous.get("artifacts", []))


def format_headline(snapshot):
    if missed := snapshot["metrics"].get("missed"):
        short = f"{missed['seconds']/60:.1f} 分钟"
        explanation = f"采集中断 {missed['collection_gap_seconds']} 秒，另有 {missed['uncovered_seconds']} 秒完全没记录"
        missed.update(short_text=short, explanation_text=explanation, text=f"{short}（{explanation}）")


def local_grafana(config, service):
    if service.get("reason") == "paused_on_demand" or not config.get("grafana_url"):
        return None
    # A missing or stale watchdog result doesn't guarantee the Docker port is open.
    try:
        with socket.create_connection(("127.0.0.1", 43000), timeout=0.1):
            return config["grafana_url"].rstrip("/")
    except OSError:
        return None


def set_dashboard_links(owner, grafana):
    if "dashboard_records" not in owner:
        return
    state = "已有看板定义" if grafana else "Grafana 已平时停用，点此看恢复口令或让 AI 临时启动"
    records = [dict(row, state_text=state, local_open=dict(row["local_open"],
        value=f"{grafana}/d/{row['uid']}" if grafana else "https://grafana.wly0829.cn"))
        for row in owner["dashboard_records"]]
    owner["dashboard_records"] = records
    owner["dashboard_open"] = [dict(row, href=row["local_open"]["value"]) for row in records] if grafana else []
    owner["metrics"]["dashboard_open"] = owner["dashboard_open"]
    owner["times"]["dashboard_open"] = owner["times"]["dashboards"]
    owner["scopes"]["dashboard_open"] = owner["scopes"]["dashboards"]


def publish_available_core(snapshot, config, output, keys, grafana):
    if not any(snapshot["times"].get(key) for key in keys):
        return False
    # The site uses owner links only when both views share the same publication time.
    at = dt.datetime.now(dt.timezone.utc).isoformat()
    for key in ("owner_output", "live_output"):
        path = config[key]
        try:
            previous = read(path)
        except (OSError, ValueError):
            previous = {}
        if not isinstance(previous, dict):
            previous = {}
        current = dict(previous, v=snapshot["v"], scope=snapshot["scope"], at=at)
        current.setdefault("artifacts", [])
        current["automatic_results"] = snapshot["automatic_results"]
        for group in ("metrics", "times", "scopes", "event_times"):
            saved = previous.get(group)
            current[group] = dict(saved if isinstance(saved, dict) else {}, **snapshot[group])
        retain_failed(current, path, previous=previous)
        if key == "owner_output":
            set_dashboard_links(current, grafana)
        format_headline(current)
        write(path, current)
        if key == "live_output":
            write(output, current)
    return True


def source_size():
    files = subprocess.check_output([GIT, "-C", str(ROOT), "ls-files"], text=True).splitlines()
    docs = [ROOT/p for p in files if Path(p).suffix.lower() == ".md"]
    code = [ROOT/p for p in files if Path(p).suffix.lower() in {".py", ".pyw", ".ps1", ".ahk", ".vbs", ".bat", ".yml", ".sql"}]
    return dict(at=dt.datetime.now(dt.timezone.utc).isoformat(), docs_chars=sum(sum(not c.isspace() for c in p.read_text("utf-8-sig")) for p in docs),
        code_lines=sum(len(p.read_text("utf-8-sig").splitlines()) for p in code))


def clipboard_prefix(conn, owner, identity):
    # events is append-only. Historical rowids have holes, and timestamps
    # can repeat, so neither the previous count nor a date identifies a row.
    try:
        marker = owner["clipboard_cursor"]
        at = marker["at"]
        if not identity or marker["file"] != identity or not at or any(
                owner["times"][key] != at for key in ("clipboard", "clipboard_events", "clipboard_latest")):
            return None
        items, events = (owner["metrics"][key] for key in ("clipboard", "clipboard_events"))
        counts = [events["count"], items["count"], items["text_count"], items["url_count"],
                  items["file_list_count"], events["skipped"], events["gaps"], events["boundaries"]]
        if (not all(type(n) is int and n >= 0 for n in counts) or counts[0] != counts[1] + sum(counts[5:])
                or counts[1] != sum(counts[2:5])):
            return None
        position = marker["row"]
        if type(position) is int and conn.execute(
                "SELECT event_id FROM events WHERE rowid=?", (position,)).fetchone() == (marker["event"],):
            return position, counts
    except (KeyError, TypeError, OverflowError):
        pass
    return None


def export_snapshot(aggregate, after, until, output, *, static=False, config_path=None, land=False):
    name = "docs/live.snapshot.json"
    if land and (not static or Path(output).resolve() != ROOT / name):
        raise RuntimeError("argument_invalid")
    landing = None
    config = read(config_path or ROOT/"live.local.json")
    now = lambda: dt.datetime.now(dt.timezone.utc).isoformat()
    snapshot = dict(v=1, at=now(), scope="现有留存记录；不同单位不能相加", metrics={}, times={}, scopes={}, artifacts=[])
    log = ROOT/"telemetry_watchdog.log"
    trace = not static and config_path is None and Path(output) == ROOT/"log"/"live.snapshot.json" and log.is_file()
    def stage(name, started, ok):
        if trace:
            elapsed = round((time.monotonic()-started)*1000)
            try:
                with log.open("a", encoding="utf-8") as stream:
                    stream.write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  live stage={name} ms={elapsed} ok={int(ok)}\n")
            except OSError:
                pass
    def put(values, scope=None, at=None):
        for key, value in values.items():
            snapshot["metrics"][key] = value
            snapshot["times"][key] = (at or now()) if value is not None else None
            snapshot["scopes"][key] = scope or (snapshot["scope"] if value is not None else "源数据没有给出这个值")
    def attempt(keys, action):
        started, ok = time.monotonic(), False
        name = keys.split()[0]
        try:
            action()
            ok = True
        except (TimeoutError, subprocess.TimeoutExpired) as error:
            if error.args in (("pg_lock",), ("pg_statement",)):
                name += "_" + error.args[0]
            elif len(error.args) == 2 and error.args[0] in ("client_import", "client_connect", "client_fetch"):
                stage(error.args[0], error.args[1], False)
                name += "_client_deadline"
            if static:
                print(f"留存取数 {keys} {type(error).__name__}", file=sys.stderr)
            put(dict.fromkeys(keys.split()), "本次读取超时")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, sqlite3.Error) as error:
            if static:
                detail = getattr(error, "returncode", None)
                print(f"留存取数 {keys} {type(error).__name__} returncode={detail}", file=sys.stderr)
            put(dict.fromkeys(keys.split()), "取数失败；未填零")
        finally:
            stage(name, started, ok)
    if static:
        for key, table in (("hardware", "fact_system_hardware"), ("lifecycle", "fact_process_lifecycle_events"), ("registry", "dim_process_registry")):
            attempt(key, lambda key=key, table=table: put({key: retained_count(table)}))
        def earliest():
            row = query("SELECT json_build_array((SELECT to_char(min(start_time) AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD') FROM public.app_usage_logs),(SELECT to_char(min(timestamp) AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD') FROM public.fact_process_context WHERE is_foreground=1));")[0]
            activity, window = row
            parts = [f"{label} {date}" for label, date in (("活动", activity), ("窗口", window)) if date]
            put(dict(earliest=dict(text="；".join(parts), activity=activity, window=window) if parts else None))
        attempt("earliest", earliest)
        retain_failed(snapshot, config["retained_output"])
        write(config["retained_output"], snapshot)
        # Check the tracked file only after the slow runtime measurements are safe.
        if land:
            sys.path.append(r"E:\PCConfig\tools\remote-computer-mcp")
            try:
                from automation.stale_git import Generated
            except ImportError:
                print("实况快照未更新：PCConfig 提交工具不可用", file=sys.stderr)
                return
            landing = Generated(ROOT, "wlyaaaaa/TimeAudit", "main", (name,))
            if landing.blocked:
                print(landing.blocked, file=sys.stderr)
                return
        snapshot.update(metrics={}, times={}, scopes={})
        snapshot["size"] = source_size()
        previous = read(output) if Path(output).exists() else {}
        if previous.get("metrics") == snapshot["metrics"] and previous.get("scopes") == snapshot["scopes"] and all(
                previous.get("size", {}).get(k) == snapshot["size"][k] for k in ("docs_chars", "code_lines")):
            snapshot = previous
    else:
        started = time.monotonic()
        snapshot["automatic_results"] = automatic_results()
        grafana = local_grafana(config, snapshot["automatic_results"].get("23", {}))
        stage("automatic", started, True)
        snapshot["event_times"] = {}
        deadline = time.monotonic()+26  # Keep time for publishing within the watchdog's 35-second cap.
        def budget(maximum, minimum):
            remaining = min(maximum, int(deadline-time.monotonic()))
            if remaining < minimum:
                raise TimeoutError
            return remaining
        def read_live(sql, window=()):
            return query(sql, budget(17, 6)-5, direct=True, window=window)
        window = f"{after.astimezone(ZONE).isoformat()} 至 {until.astimezone(ZONE).isoformat()}"
        def read_aggregate():
            values = aggregate(budget(14, 6))
            missed = values["collection_gap_seconds"]+values["uncovered_seconds"]
            memory_mib = values.get("main_working_set_mib_max")
            memory_mb = memory_mib * 1_048_576 / 1_000_000 if memory_mib is not None else None
            put(dict(missed=dict(seconds=missed, collection_gap_seconds=values["collection_gap_seconds"],
                uncovered_seconds=values["uncovered_seconds"]),
                memory=memory_mb, samples24=values["hardware_sample_count"],
                covered24=values["distinct_sample_seconds"], empty24=values["requested_window_seconds"]-values["distinct_sample_seconds"],
                max_gap=values.get("max_gap_seconds")), window, until.isoformat())
            snapshot["scopes"]["missed"] = window + "。中间没有测量记录的时段，可能是睡眠、关机，也可能是采集断了"
        def activity():
            row = read_live("SELECT json_build_array((SELECT count(*) FROM public.fact_process_context),(SELECT count(*) FROM public.app_usage_logs),(SELECT max(start_time) FROM public.app_usage_logs));")[0]
            put(dict(context=row[0], activity=row[1], latest=parse_utc(row[2]).astimezone(ZONE).isoformat() if row[2] else None))
        def retention_start():
            rows = read_live("SELECT to_json(to_char(raw_since AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD')) FROM public.activity_retention_state WHERE singleton;")
            date = next(iter(rows), None)
            put(dict(raw_since=date), "此日起保留原始明细，更早仍有小时／日统计" if date else None)
        def days():
            start = until.astimezone(ZONE).replace(hour=0, minute=0, second=0, microsecond=0)-dt.timedelta(days=6)
            rows = read_live("SELECT json_build_array(start_time,start_time+duration_seconds*interval '1 second',process_name='System_CollectionGap') FROM public.app_usage_logs WHERE duration_seconds>0 AND start_time<:'until_utc'::timestamptz AND start_time+duration_seconds*interval '1 second'>:'after_utc'::timestamptz;", (start, until))
            put(dict(days=daily_records(rows, until)), "北京时间最近七日；跨日区间裁剪并求并集；段数为与当天相交的记录数，跨日会重复；今天截至取数时刻", until.isoformat())
        def publish(name, keys):
            started = time.monotonic()
            try:
                written = publish_available_core(snapshot, config, output, keys, grafana)
            except (OSError, ValueError):
                written = False
            stage(name, started, written)

        # Keep completed database reads even when later file reads hit the watchdog deadline.
        attempt("missed memory samples24 covered24 empty24 max_gap", read_aggregate)
        attempt("days", days)
        publish("core", ("missed", "days"))
        attempt("context activity latest", activity)
        attempt("db_bytes detail_bytes summary_bytes", lambda: put(dict(zip(("db_bytes", "detail_bytes", "summary_bytes"), read_live("SELECT json_build_array(pg_database_size(current_database()),(SELECT sum(pg_total_relation_size(relid)) FROM pg_partition_tree('public.fact_process_activity')),pg_total_relation_size('public.activity_app_hour')+pg_total_relation_size('public.activity_app_day')+pg_total_relation_size('public.activity_system_hour')+pg_total_relation_size('public.activity_system_day'));")[0]))))
        attempt("raw_since", retention_start)
        publish("database", ("context", "db_bytes", "raw_since"))
        clipboard_latest = clipboard_sampled_at = clipboard_cursor = None
        changes = {}
        def viewer():
            nonlocal changes
            put(dict(viewer=dict(text="还没接上", web_open=False)),
                "本机开始菜单 TimeAudit 剪贴板历史可打开；共享网页尚无本机启动入口")
            # Missing history leaves only the event dates unknown.
            changes = definition_dates(VIEWER, WEBSITE)
            snapshot["event_times"]["viewer"] = changes.get(VIEWER)
        attempt("viewer", viewer)
        try:
            previous_owner = read(config["owner_output"])
        except (OSError, ValueError):
            previous_owner = None
        def clipboard():
            nonlocal clipboard_latest, clipboard_sampled_at, clipboard_cursor
            database = Path(config["clipboard_db"])
            info = database.stat()
            identity = f"{info.st_dev}:{info.st_ino}" if info.st_ino else None
            with closing(sqlite3.connect(database.as_uri()+"?mode=ro", uri=True, timeout=1)) as conn:
                conn.execute("PRAGMA query_only=ON")
                conn.execute("BEGIN")
                prefix = clipboard_prefix(conn, previous_owner, identity)
                tail = conn.execute("SELECT rowid, event_id FROM events ORDER BY rowid DESC LIMIT 1").fetchone()
                sql = """
                    SELECT count(*), count(blob_id) FILTER (WHERE event_kind='observation'),
                           count(*) FILTER (WHERE event_kind='observation' AND payload_type='text'),
                           count(*) FILTER (WHERE event_kind='observation' AND payload_type='url'),
                           count(*) FILTER (WHERE event_kind='observation' AND payload_type='file_paths'),
                           (SELECT min(observed_at_utc) FROM events), (SELECT max(observed_at_utc) FROM events),
                           count(*) FILTER (WHERE event_kind='skip'), count(*) FILTER (WHERE event_kind='gap'),
                           count(*) FILTER (WHERE event_kind='boundary')
                    FROM events
                """
                if prefix:
                    position, counts = prefix
                    row = list(conn.execute(sql + " WHERE rowid>?", (position,)).fetchone())
                    for i, count in zip((0, 1, 2, 3, 4, 7, 8, 9), counts):
                        row[i] += count
                else:
                    row = conn.execute(sql).fetchone()
            at = now()
            earliest = parse_utc(row[5]).astimezone(ZONE).date().isoformat() if row[5] else None
            put(dict(clipboard=dict(text=f"{row[1] or 0} 条（文字 {row[2] or 0}、链接 {row[3] or 0}、文件列表 {row[4] or 0}），最早 {earliest}" if earliest else "0 条",
                    count=row[1] or 0, text_count=row[2] or 0, url_count=row[3] or 0,
                    file_list_count=row[4] or 0, earliest_date=earliest),
                clipboard_events=dict(text=f"{row[0]} 条（含跳过 {row[7] or 0}、缺口 {row[8] or 0}、边界 {row[9] or 0}）",
                    count=row[0], skipped=row[7] or 0, gaps=row[8] or 0, boundaries=row[9] or 0)),
                at=at)
            put(dict(
                clipboard_bytes=sum(p.stat().st_size for p in (database, Path(str(database)+"-wal"), Path(str(database)+"-shm")) if p.exists())))
            temporary = list(database.parent.glob("*.tmp"))
            temporary_bytes = sum(p.stat().st_size for p in temporary)
            put(dict(clipboard_temporary=dict(text=f"{len(temporary)} 个，{temporary_bytes} 字节",
                count=len(temporary), bytes=temporary_bytes)))
            if row[6]:
                clipboard_latest = parse_utc(row[6]).astimezone(ZONE).isoformat()
                clipboard_sampled_at = at
                if identity and tail:
                    clipboard_cursor = dict(file=identity, row=tail[0], event=tail[1], at=at)
        attempt("clipboard clipboard_events clipboard_bytes clipboard_temporary", clipboard)
        def dashboards():
            records, artifacts = dashboard_records(changes)
            dates = [parse_utc(row["changed"]) for row in records if row["changed"]]
            panels = sum(row["panels"] for row in records)
            put(dict(dashboards=dict(text=f"{len(records)} 份看板、{panels} 张图", count=len(records), panels=panels)))
            snapshot["event_times"]["dashboards"] = max(dates).isoformat() if dates else None
            snapshot.update(artifacts=artifacts, dashboard_records=records)
        def website_dashboards():
            put(dict(website_dashboards=len(list(ROOT.glob(WEBSITE)))))
            snapshot["event_times"]["website_dashboards"] = changes.get(WEBSITE)
        attempt("dashboards", dashboards)
        attempt("website_dashboards", website_dashboards)
        started = time.monotonic()
        snapshot["at"] = now()
        owner = dict(snapshot, metrics=dict(snapshot["metrics"], clipboard_latest=clipboard_latest),
            times=dict(snapshot["times"], clipboard_latest=clipboard_sampled_at),
            scopes=dict(snapshot["scopes"], clipboard_latest=snapshot["scopes"]["clipboard"]),
            event_times=dict(snapshot["event_times"]))
        retain_failed(snapshot, config["live_output"])
        retain_failed(owner, config["owner_output"], previous=previous_owner)
        if not clipboard_cursor and owner["times"].get("clipboard_latest") and previous_owner:
            clipboard_cursor = previous_owner.get("clipboard_cursor")
        if clipboard_cursor:
            owner["clipboard_cursor"] = clipboard_cursor
        for view in (snapshot, owner):
            format_headline(view)
        set_dashboard_links(owner, grafana)
        write(config["owner_output"], owner)
    write(config["static_output" if static else "live_output"], snapshot)
    write(output, snapshot)
    if not static: stage("publish", started, True)
    if landing is not None:
        print(landing.land(), file=sys.stderr)
