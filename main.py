# -*- coding: utf-8 -*-
import os
import sys
if __name__ == "__main__" and sys.platform == "win32":
    import ctypes
    if not ctypes.windll.shell32.IsUserAnAdmin():
        import subprocess
        from pathlib import Path
        def ps_quote(value):
            return "'" + str(value).replace("'", "''") + "'"
        command = ". " + ps_quote(Path(__file__).with_name("Elevation.ps1")) + "; Invoke-ProjectElevated "
        invocation = "& " + ps_quote(sys.executable) + " " + " ".join(ps_quote(v) for v in [Path(__file__).resolve(), *sys.argv[1:]])
        command += ps_quote(invocation) + "; exit $LASTEXITCODE"
        raise SystemExit(subprocess.call(["pwsh.exe", "-NoProfile", "-NonInteractive", "-Command", command], creationflags=subprocess.CREATE_NO_WINDOW))
# Collect actual Windows counters while database and sensor imports are still loading.
import datetime
import threading
import time
from collections import deque

_startup_samples = deque()


def _boot_samples(path, total_ram, first):
    # typeperf CSV timestamps use local wall time. Ignore its header, partial lines and overlap.
    try:
        with open(path, encoding="ascii", errors="ignore") as source:
            for line in source:
                if not line.endswith('"\n'):
                    continue
                try:
                    stamp, free, cpu = line.strip().strip('"').split('","')
                    date, clock = stamp.split()
                    month, day, year = date.split("/")
                    at = datetime.datetime.fromisoformat(f"{year}-{month}-{day}T{clock}").astimezone(datetime.timezone.utc)
                    ram = round(100 * (1 - float(free) / total_ram), 1)
                    usage = float(cpu) if cpu.strip() else None
                except ValueError:
                    continue
                if (first-at).total_seconds() >= .75 and 0 <= ram <= 100:
                    yield at, usage if usage is not None and 0 <= usage <= 100 else None, ram
    except OSError:
        pass


def _sample_startup(seconds=600):
    kernel = ctypes.windll.kernel32
    idle, system, user = (ctypes.c_ulonglong() for _ in range(3))
    memory = (ctypes.c_ulonglong * 8)()  # MEMORYSTATUSEX: length/load, total and available physical bytes.
    memory[0] = ctypes.sizeof(memory)
    previous = None
    boot = os.environ.pop("TIMEAUDIT_BOOT_FILE", None)
    first_sample = True
    cleanup = time.monotonic() + 130
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        at = datetime.datetime.now(datetime.timezone.utc)
        cpu = ram = None
        if kernel.GetSystemTimes(ctypes.byref(idle), ctypes.byref(system), ctypes.byref(user)):
            total = system.value + user.value
            if previous and total > previous[0]:
                cpu = max(0., min(100., 100 * (1 - (idle.value - previous[1]) / (total - previous[0]))))
            previous = total, idle.value
        if kernel.GlobalMemoryStatusEx(ctypes.byref(memory)) and memory[1]:
            ram = round(100 * (1 - memory[2] / memory[1]), 1)
            if boot and first_sample:
                _startup_samples.extend(_boot_samples(boot, memory[1], at))
        if boot and time.monotonic() >= cleanup:
            try:
                os.remove(boot)
                boot = None
            except OSError:
                cleanup = time.monotonic() + 130
        if cpu is not None or ram is not None:
            first_sample = False
            _startup_samples.append((at, cpu, ram))
        time.sleep(1)


if __name__ == "__main__" and sys.platform == "win32" and "--multiprocessing-fork" not in sys.argv:
    threading.Thread(target=_sample_startup, daemon=True, name="startup-counters").start()

import warnings
warnings.filterwarnings("ignore", category=FutureWarning)

import asyncio
import faulthandler
import multiprocessing
import sys
import os
import asyncpg
import psutil
import ctypes
import re
from db_config import local_dsn

# ==========================================
# 【保留】：全局日志路径定义
# ==========================================
LOG_FILE = r"E:\Projects\Tools\TimeAudit\telemetry.log"
NATIVE_CRASH_LOG = r"E:\Projects\Tools\TimeAudit\log\python_fatal.log"

_native_crash_log_handle = None
try:
    os.makedirs(os.path.dirname(NATIVE_CRASH_LOG), exist_ok=True)
    start_at = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    rotation_note = ""
    if __name__ == "__main__":
        try:
            if os.path.getsize(NATIVE_CRASH_LOG) > 5 * 1024 * 1024:
                preserved = f"{NATIVE_CRASH_LOG}.{start_at:%Y%m%d-%H%M%S-%f}.{os.getpid()}"
                # Preserve unique crash evidence instead of truncating it.
                os.rename(NATIVE_CRASH_LOG, preserved)
                rotation_note = f" preserved={os.path.basename(preserved)}"
        except FileNotFoundError:
            pass
        except OSError as exc:
            rotation_note = f" rotation_failed={exc!r}"
    _native_crash_log_handle = open(
        NATIVE_CRASH_LOG, "a", encoding="utf-8", buffering=1
    )
    if __name__ == "__main__":
        _native_crash_log_handle.write(
            f"\n=== START {start_at.isoformat()} pid={os.getpid()}{rotation_note} ===\n"
        )
        _native_crash_log_handle.flush()
    faulthandler.enable(_native_crash_log_handle, all_threads=True)
except Exception:
    _native_crash_log_handle = None

# ==========================================
# 线程安全日志代理（支持盘符自愈与屏幕+文件双工同步输出）
# ==========================================
class SafeStdoutWrapper:
    def __init__(self, filepath):
        self.filepath = filepath
        self.lock = threading.Lock()
        self.terminal = sys.__stdout__  # 备份原始标准控制台输出句柄
        
        # 盘符自愈回退逻辑。若 E:\ 盘由于物理硬件原因不存在，自动回退到当前代码运行目录下创建 telemetry.log
        try:
            os.makedirs(os.path.dirname(filepath), exist_ok=True)
            self.file = open(filepath, "a", encoding="utf-8", buffering=1)
        except Exception:
            fallback_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "telemetry.log")
            self.filepath = fallback_path
            self.file = open(fallback_path, "a", encoding="utf-8", buffering=1)
    
    def write(self, data):
        with self.lock:
            try:
                self.file.write(data)
            except Exception:
                pass
            try:
                self.terminal.write(data)  # 同步双写输出到物理终端屏幕
            except Exception:
                pass
    
    def flush(self):
        with self.lock:
            try:
                self.file.flush()
            except Exception:
                pass
            try:
                self.terminal.flush()
            except Exception:
                pass
                
    def truncate_log(self, max_size_mb):
        with self.lock:
            try:
                if os.path.exists(self.filepath) and os.path.getsize(self.filepath) > max_size_mb * 1024 * 1024:
                    self.file.close()
                    with open(self.filepath, "w", encoding="utf-8") as f:
                        f.write(f"[{datetime.datetime.now().strftime('%Y-%m-%d %X')}] ✨ 日志超过 {max_size_mb}MB，已自动安全清空截断。\n")
                    self.file = open(self.filepath, "a", encoding="utf-8", buffering=1)
            except Exception:
                pass

# 启动安全双工流代理，仅全局实例化
safe_logger = SafeStdoutWrapper(LOG_FILE)

from hardware_worker import HardwareTelemetryWorker
from context_worker import WindowStateTracker
from activity_worker import ProcessActivityWorker, ensure_window_hang_probe_schema
from lifecycle_worker import ProcessLifecycleWorker
from live_metrics import LiveMetrics, realtime_thread_priority
from runtime_health import BACKFILL_HEARTBEAT_FILE, write_lifecycle_health, write_telemetry_heartbeat, write_telemetry_result
from process_activity_retention import maintain as maintain_activity_retention
from telemetry_pending import MissingSampleField, PendingTelemetry

WARMUP_INTERVAL_SEC = 43200
TELEMETRY_INTERVAL_SEC = 1.0
ACTIVITY_INTERVAL_SEC = 3.0
# A PostgreSQL TCP/SSL handshake can complete while an asyncpg authentication
# or query attempt does not. Keep pool construction bounded so that condition
# cannot make recovery look like a live-but-stuck collector for the default
# connection timeout.
DB_CONNECT_TIMEOUT_SEC = 5.0
DB_CLOSE_TIMEOUT_SEC = 5.0
DB_STEP_TIMEOUT_SEC = 15.0
DB_RETRY_INTERVAL_SEC = 1.0
PENDING_TELEMETRY_ROOT = r"E:\Data\TimeAudit\PendingTelemetry"
# Partition warmup/retention is maintenance work, not part of the 1 Hz fast
# lane.  A transient DDL/DB failure must therefore retry on a bounded backoff
# instead of re-entering both maintenance paths on every telemetry slot.
WARMUP_RETRY_INITIAL_SEC = 30.0
WARMUP_RETRY_MAX_SEC = 300.0
# The external watchdog first requires a 90-second stale heartbeat and then a
# 45-second resume grace. Stop renewing the aggregate heartbeat well before
# that boundary when an internal lane has made no successful progress.
ACTIVITY_HEALTH_INITIAL_GRACE_SEC = 30.0
ACTIVITY_HEALTH_MAX_AGE_SEC = 30.0
CONTEXT_HEALTH_INITIAL_GRACE_SEC = 15.0
CONTEXT_HEALTH_MAX_AGE_SEC = 15.0
# Other telemetry keeps its existing 1200-day policy. Activity samples have
# an independent 60-day policy with durable hour/day summaries (DU3).
RETENTION_DAYS = 1200
# 用墙钟捕捉睡眠期间单调时钟可能漏掉的间隔。高负载也能造成同样的空档。
SLEEP_RESUME_THRESHOLD_SEC = 60


def _advance_periodic_deadline(previous_deadline, interval, now):
    """Advance an anchored cadence past ``now`` without replaying missed slots."""
    if interval <= 0:
        raise ValueError("interval must be positive")
    if now < previous_deadline:
        return previous_deadline
    elapsed_slots = int((now - previous_deadline) // interval) + 1
    return previous_deadline + elapsed_slots * interval


def _next_activity_slot(monotonic_at, wall_at):
    # A short offset keeps ordinary clock slew away from the UTC slot boundary.
    return monotonic_at + ACTIVITY_INTERVAL_SEC - wall_at % ACTIVITY_INTERVAL_SEC + 0.35


def _warmup_due(last_success_wall, retry_deadline_wall, now_wall, interval):
    """Return whether maintenance is due without spinning after a failure."""
    if retry_deadline_wall > 0:
        return now_wall >= retry_deadline_wall
    return last_success_wall == 0 or now_wall - last_success_wall >= interval


def _schedule_warmup_retry(now_wall, current_delay, initial_delay, max_delay):
    """Return the next bounded retry deadline and exponential delay."""
    delay = min(max(float(current_delay), float(initial_delay)), float(max_delay))
    next_delay = min(delay * 2.0, float(max_delay))
    return now_wall + delay, next_delay


async def _run_maintenance_cycle(pool, warmup_runner, retention_runner):
    """Run one serialized warmup/retention cycle in the maintenance lane."""
    warmup_ok = False
    try:
        await warmup_runner(pool)
        warmup_ok = True
    except Exception as exc:
        print(f"❌ 警告: 自动分区预热失败, 详情: {exc}")

    if retention_runner is None:
        return warmup_ok
    # Keep retention in the same single-flight task: it may issue DROP/DELETE
    # and must never overlap a second maintenance cycle after a slow warmup.
    retention_ok = await retention_runner(pool)
    return warmup_ok and retention_ok


def _start_maintenance_task_if_due(
    maintenance_task,
    maintenance_due,
    lane_available,
    task_factory,
):
    """Start at most one slow maintenance task for an eligible slot."""
    if not maintenance_due or maintenance_task is not None or not lane_available:
        return maintenance_task
    return task_factory()


def _reap_finished_maintenance_task(maintenance_task):
    """Consume a finished maintenance task without waiting on a slow one."""
    if maintenance_task is None or not maintenance_task.done():
        return maintenance_task, None, False, False
    try:
        succeeded = bool(maintenance_task.result())
    except asyncio.CancelledError:
        return None, None, False, True
    except Exception as exc:
        return None, exc, False, True
    return None, None, succeeded, True


async def _cancel_and_reap_maintenance_task(maintenance_task):
    """Cancel one maintenance task and consume its terminal state."""
    if maintenance_task is None:
        return
    if not maintenance_task.done():
        maintenance_task.cancel()
    await asyncio.gather(maintenance_task, return_exceptions=True)


def _observe_sleep_resume(
    last_observed_wall,
    on_resume,
    *,
    wall_clock=time.time,
    sleep_threshold=SLEEP_RESUME_THRESHOLD_SEC,
):
    """Advance the wall-clock anchor and synchronously report a suspend-sized gap."""
    observed_wall = wall_clock()
    detected = observed_wall - last_observed_wall > sleep_threshold
    if detected:
        on_resume(last_observed_wall, observed_wall)
    return observed_wall, detected


def _health_lease_is_current(
    started_at,
    last_success_at,
    now,
    initial_grace,
    max_age,
):
    """Return whether a lane has made recent successful progress."""
    anchor = started_at if last_success_at is None else last_success_at
    allowed_age = initial_grace if last_success_at is None else max_age
    return max(0.0, now - anchor) <= allowed_age


def _should_refresh_telemetry_heartbeat(
    hardware_succeeded,
    context_lease_healthy,
    activity_lease_healthy,
    lifecycle_lease_healthy,
):
    """Only advertise whole-pipeline health when every required lane is healthy."""
    return bool(
        hardware_succeeded
        and context_lease_healthy
        and activity_lease_healthy
        and lifecycle_lease_healthy
    )


def _update_health_warning(lane_label, lease_healthy, warning_active):
    """Log one payload-free message per health transition."""
    if lease_healthy:
        if warning_active:
            print(f"✅ [运行健康] {lane_label}健康租约已恢复。")
        return False
    if not warning_active:
        print(f"⚠️ [运行健康] {lane_label}健康租约已过期，暂停总心跳。")
    return True


def _sample_current_foreground_identity(tracker, process_name_resolver):
    """Read the foreground PID/name immediately before hardware sampling."""
    fast_info = tracker.check_foreground_window_fast()
    if not fast_info:
        return None, ""
    hardware_pid = fast_info.get("os_pid")
    if hardware_pid is None:
        return None, ""
    try:
        return hardware_pid, process_name_resolver(hardware_pid)
    except Exception:
        return hardware_pid, ""


async def _collect_and_write_activity_snapshot(
    activity_worker,
    pending_telemetry,
    sample_timestamp,
    *,
    hang_slot=None,
    wall_clock=time.time,
    sleep_threshold=SLEEP_RESUME_THRESHOLD_SEC,
):
    """Run one expensive process snapshot in the non-overlapping slow lane."""
    collection_started_wall = wall_clock()
    active_procs = await asyncio.to_thread(activity_worker.collect_active_processes, hang_slot)
    if wall_clock() - collection_started_wall > sleep_threshold:
        # The native scan crossed a suspend/resume boundary (or became so stale
        # that its delta baselines are no longer meaningful). Never persist that
        # mixed snapshot; the main loop will reset baselines on its next turn.
        return False
    await pending_telemetry.record("activity", sample_timestamp, active_procs)
    return True


def _start_activity_task_if_due(
    activity_task,
    activity_due,
    lane_available,
    task_factory,
):
    """Start one slow-lane task only when its anchored slot is due and free."""
    if not activity_due or activity_task is not None or not lane_available:
        return activity_task
    return task_factory()


def _reap_finished_activity_task(activity_task):
    """Consume a finished task without ever waiting on a running slow lane."""
    if activity_task is None or not activity_task.done():
        return activity_task, None, False
    try:
        activity_succeeded = bool(activity_task.result())
    except asyncio.CancelledError:
        return None, None, False
    except Exception as exc:
        return None, exc, False
    return None, None, activity_succeeded


async def _cancel_and_reap_activity_task(activity_task):
    """Cancel the single slow-lane task and consume its terminal state."""
    if activity_task is None:
        return
    if not activity_task.done():
        activity_task.cancel()
    await asyncio.gather(activity_task, return_exceptions=True)

def enforce_singleton():
    """Claim the collector owner slot without ever evicting its live owner.

    Deliberate replacement belongs to the external watchdog, which first stops
    the exact stale process and only then launches a new collector.  A second
    launcher here is therefore a race/orphan and must yield rather than turn a
    transient stale heartbeat into a restart storm.
    """
    mutex_name = "Global\\TimeAuditTelemetryEngineMutex"
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    mutex = kernel32.CreateMutexW(None, False, mutex_name)
    last_error = kernel32.GetLastError()
    if not mutex:
        print(f"[singleton] mutex_creation_failed winerror={last_error}; collector not started")
        return None

    if last_error == 183:
        print(
            f"[{datetime.datetime.now().strftime('%X')} ℹ️ 单例] "
            "检测到 live owner；duplicate collector launcher 安全退出。"
        )
        kernel32.CloseHandle(mutex)
        return None

    return mutex

# 【关键】分区边界必须对齐北京时区(UTC+8)本地午夜，与 DDL 既有分区(边界 = 本地午夜 = 16:00 UTC)
# 严格一致。否则自动建表会生成 UTC 午夜(= 北京 08:00)边界，与既有分区错位 8 小时，产生重叠/缝隙，
# 导致预建分区用完后 CREATE 失败、写入丢数据。边界串带 +08 偏移，PostgreSQL 会正确存为 timestamptz。
CN_TZ = datetime.timezone(datetime.timedelta(hours=8))

def get_week_bounds(delta_weeks=0, at=None):
    today = (at or datetime.datetime.now(CN_TZ)).astimezone(CN_TZ).date() + datetime.timedelta(weeks=delta_weeks)
    monday = today - datetime.timedelta(days=today.weekday())
    next_monday = monday + datetime.timedelta(days=7)
    iso_year, iso_week, _ = monday.isocalendar()
    return iso_year, iso_week, f"{monday} 00:00:00+08", f"{next_monday} 00:00:00+08"

def get_month_bounds(delta_months=0, at=None):
    today = (at or datetime.datetime.now(CN_TZ)).astimezone(CN_TZ).date()
    year = today.year
    month = today.month + delta_months
    while month > 12:
        month -= 12
        year += 1
    start_date = datetime.date(year, month, 1)
    end_date = datetime.date(year + 1, 1, 1) if month == 12 else datetime.date(year, month + 1, 1)
    return year, month, f"{start_date} 00:00:00+08", f"{end_date} 00:00:00+08"

async def ensure_fps_capture_schema(pool):
    """Migrate older hardware tables without locking an up-to-date table."""
    columns = {
        "fps_capture_status": "text",
        "fps_capture_detail": "text",
        "measurement_quality": "jsonb",
        "collector_instance_id": "text",
        "collector_sample_seq": "bigint",
        "disk_busy_pct": "real",
        "disk_temperature_c": "real",
        "pagefile_usage_pct": "real",
        "disk_read_mb_s": "real",
        "disk_write_mb_s": "real",
    }
    async with pool.acquire() as conn:
        needs_migration = await conn.fetchval("""
            SELECT EXISTS (
                SELECT FROM pg_class c WHERE c.oid = to_regclass('public.fact_system_hardware')
                  AND (SELECT count(*) FROM pg_attribute WHERE attrelid = c.oid
                       AND NOT attisdropped AND attname::text = ANY($1::text[])) < $2
            )
        """, list(columns), len(columns))
        if needs_migration:
            additions = ", ".join(f"ADD COLUMN IF NOT EXISTS {name} {kind}" for name, kind in columns.items())
            async with conn.transaction():
                await conn.execute("LOCK TABLE public.fact_system_hardware IN ACCESS EXCLUSIVE MODE NOWAIT")
                await conn.execute(f"ALTER TABLE public.fact_system_hardware {additions}")


async def create_partition_if_missing(conn, parent_table, sub_table, start, end):
    if await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{sub_table}"):
        return
    async with conn.transaction():
        await conn.execute(f"LOCK TABLE ONLY public.{parent_table} IN ACCESS EXCLUSIVE MODE NOWAIT")
        await conn.execute(f"""
            CREATE TABLE IF NOT EXISTS public.{sub_table}
            PARTITION OF public.{parent_table}
            FOR VALUES FROM ('{start}') TO ('{end}')
        """)

async def auto_warmup_partitions(pool, at=None, kind=None):
    async with pool.acquire() as conn:
        print(f"[{datetime.datetime.now().strftime('%X')} 🔧 预热引擎] 开始对齐时序物理分区桶...")
        deltas = (0,) if at else (0, 1)
        for delta in deltas if kind != "hardware" else ():
            year, week, start, end = get_week_bounds(delta, at)
            suffix = f"y{year}w{week:02d}"
            tables = {
                "activity": ("fact_process_activity",),
                "context": ("fact_process_context",),
            }.get(kind, ("fact_process_context", "fact_process_activity"))
            for parent_table in tables:
                sub_table = f"{parent_table}_{suffix}"
                await create_partition_if_missing(conn, parent_table, sub_table, start, end)
                
        for delta in deltas if kind not in ("activity", "context") else ():
            year, month, start, end = get_month_bounds(delta, at)
            sub_table = f"fact_system_hardware_y{year}m{month:02d}"
            await create_partition_if_missing(conn, "fact_system_hardware", sub_table, start, end)
        if at:
            print(f"[数据库] 已补建样本 {at.isoformat()} 所需的分区。")
        else:
            print("[✅ 预热引擎] 当期及未来分区舱室绑定完毕！")

async def auto_retention_cleanup(pool):
    """Maintain activity summaries/60-day detail; preserve all other policies."""
    try:
        async with pool.acquire() as conn:
            await maintain_activity_retention(conn)
            await conn.execute("DELETE FROM public.fact_window_hang_probe WHERE slot_at < now() - interval '14 days'")
    except Exception as exc:
        print(f"[进程汇总/保留策略] 本轮未完成，稍后重试: {exc}")
        return False
    if RETENTION_DAYS <= 0:
        return True
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=RETENTION_DAYS)
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT child.relname AS name, parent.relname AS parent,
                       pg_get_expr(child.relpartbound, child.oid) AS bound
                FROM pg_inherits i
                JOIN pg_class child ON child.oid = i.inhrelid
                JOIN pg_class parent ON parent.oid = i.inhparent
                WHERE parent.relname IN ('fact_process_context','fact_system_hardware')
            """)
            dropped = 0
            for r in rows:
                m = re.search(r"TO \('([^']+)'\)", r["bound"] or "")
                if not m:
                    continue
                try:
                    upper = datetime.datetime.fromisoformat(m.group(1))
                except ValueError:
                    continue
                if upper <= cutoff:
                    table = f'public."{r["name"]}"'
                    async with conn.transaction():
                        await conn.execute(f'LOCK TABLE ONLY public."{r["parent"]}", {table} IN ACCESS EXCLUSIVE MODE NOWAIT')
                        await conn.execute(f"DROP TABLE IF EXISTS {table}")
                    dropped += 1
                    print(f"[{datetime.datetime.now().strftime('%X')} 🗑️ 保留策略] 已删除超 {RETENTION_DAYS} 天保留期的旧分区 {r['name']} (上界 {upper})")
            await conn.execute("DELETE FROM public.fact_process_lifecycle_events WHERE event_timestamp < $1", cutoff)
            await conn.execute("DELETE FROM public.app_usage_logs WHERE start_time < $1", cutoff)
            if dropped:
                print(f"[✅ 保留策略] 本轮共回收 {dropped} 个超期分区。")
        return True
    except Exception as e:
        print(f"[保留策略] 清理跳过(非致命): {e}")
        return False

async def cleanup_orphan_context_sessions(pool):
    """【Bug4 修复】启动时闭合上次"关机/崩溃被强杀"遗留的前台 slice：这些行 end_timestamp 永久为 NULL，
    在 Grafana 里会变成"永不结束"的幽灵会话并不断堆积(开机当下库内已实测有 5 条)。无从得知真实结束时刻，
    故保守地以其自身起始时刻闭合(duration_ms=0)——既消除幽灵、又绝不伪造时长。限定近 90 天以利分区裁剪、
    避免全历史顺序扫描。"""
    try:
        async with pool.acquire() as conn:
            n = await conn.fetchval("""
                WITH upd AS (
                    UPDATE public.fact_process_context
                    SET end_timestamp = "timestamp", duration_ms = 0
                    WHERE end_timestamp IS NULL
                      AND "timestamp" >= now() - interval '90 days'
                    RETURNING 1
                )
                SELECT count(*) FROM upd;
            """)
        if n:
            print(f"[{datetime.datetime.now().strftime('%X')} 🧹 冷启清理] 闭合上轮关机遗留的 {n} 条未结束前台会话(幽灵 NULL)。")
    except Exception as e:
        print(f"[启动清理] 幽灵会话闭合跳过: {e}")

async def _close_database_pool(pool):
    # Failed schema bootstrap must not leave recovery waiting on borrowed connections.
    if pool is None:
        return
    try:
        async with asyncio.timeout(DB_CLOSE_TIMEOUT_SEC):
            await pool.close()
    except Exception:
        try:
            pool.terminate()
        except Exception:
            pass


async def _register_initial_processes(lifecycle_worker):
    """Backfill the startup snapshot without gating the hardware cadence."""
    pids = await asyncio.to_thread(psutil.pids)
    print(f"[主控] 后台补登记 {len(pids)} 个进程；硬件采集不等待登记完成。")
    for pid in pids:
        while True:
            try:
                if lifecycle_worker.pool is None:
                    await asyncio.sleep(1.0)
                    continue
                async with lifecycle_worker.pool.acquire() as conn:
                    await lifecycle_worker.register_live_pid(conn, pid)
                break
            except Exception as exc:
                print(f"[启动登记] PID {pid} 暂时失败，稍后重试: {exc}")
                await asyncio.sleep(1.0)
    print(f"[主控] 初次活体映射扫描完毕，共计登记了 {len(lifecycle_worker.shared_pid_key_map)} 个存活进程。")


async def _await_database_step(pool, operation):
    # asyncpg's command timeout can leave rollback or pool release waiting
    # for cancellation from a server that is no longer responsive.
    step = asyncio.create_task(operation)
    try:
        # A simultaneous DB reply must not consume the publisher's shutdown
        # cancellation (Python 3.11 wait_for can return the reply instead).
        async with asyncio.timeout(DB_STEP_TIMEOUT_SEC):
            return await asyncio.shield(step)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        pool.terminate()
        step.cancel()
        await asyncio.gather(step, return_exceptions=True)
        raise


async def _sample_pending_foreground(pending, tracker, progress):
    """Capture native foreground changes independently of PostgreSQL."""
    while True:
        timestamp = datetime.datetime.now(datetime.timezone.utc)
        try:
            await tracker.sample_foreground(timestamp)
            await tracker.stage_pending(pending, timestamp)
            progress["context_sample"] = asyncio.get_running_loop().time()
        except OSError as exc:
            print(f"[本机采样] 保存待确认切窗失败 ({type(exc).__name__})。")
        await asyncio.sleep(TELEMETRY_INTERVAL_SEC)


async def _publish_pending_telemetry(pending, tracker, hardware, activity, lifecycle, progress, started_at):
    """Reuse the database writers without making Windows sampling wait for them."""
    loop = asyncio.get_running_loop()
    writers = {
        "hardware": hardware.write_to_db,
        "activity": activity.write_batch_to_db,
        "context": lambda pool, rows, _sample_at: tracker.write_pending(
            pool, rows, collector_started_at=started_at,
        ),
    }
    fresh_for = {"hardware": 15.0, "activity": ACTIVITY_HEALTH_MAX_AGE_SEC, "context": CONTEXT_HEALTH_MAX_AGE_SEC}
    initial_registration = None
    last_connection_error = last_failure = None
    next_backfill_heartbeat = 0.0
    retry_one = False
    catch_up = False
    # Capture process transitions even if the first connection is unavailable.
    lifecycle.start_kernel_listener(None)
    try:
        while True:
            pool = None
            stage, backfill = "connect", False
            try:
                pool = await asyncpg.create_pool(
                    dsn=local_dsn(), min_size=1, max_size=12,
                    timeout=DB_CONNECT_TIMEOUT_SEC, command_timeout=5.0,
                )
                if initial_registration is None:
                    await _await_database_step(pool, ensure_fps_capture_schema(pool))
                    await _await_database_step(pool, ensure_window_hang_probe_schema(pool))
                    await _await_database_step(pool, cleanup_orphan_context_sessions(pool))
                    initial_registration = asyncio.create_task(_register_initial_processes(lifecycle))
                lifecycle.update_pool(pool)
                hardware_run = pending.hardware_catchup() if catch_up else None
                catch_up = False
                while True:
                    if not pending.pending:
                        if progress.get("context_sample", 0) > progress.get("context", 0):
                            progress["context"] = progress["context_sample"]
                        pending.allow_direct()
                        await asyncio.sleep(0.25)
                        continue
                    stage, backfill = "pending_read", not isinstance(pending.pending[0].value, tuple)
                    ahead = await anext(hardware_run, None) if hardware_run is not None else None
                    if ahead is None:
                        hardware_run = None
                        slot, sample = None, await pending.first()
                    else:
                        slot, sample = ahead
                    if sample is None:  # Failed local save or quarantined file.
                        continue
                    kind, sample_at, rows = sample
                    stage, backfill = kind, time.time() - sample_at.timestamp() > fresh_for[kind]
                    following = ()
                    if (slot is None and kind == "hardware" and backfill and not retry_one
                            and len(pending.pending) > pending.MAX_DIRECT_PENDING):
                        following = await pending.following_hardware(
                            sample_at, rows, time.time() - fresh_for[kind], CN_TZ,
                        )
                    confirmed = 1
                    try:
                        if following:
                            # On a failed batch, retry the original head alone
                            # even if recovery has to replace the connection.
                            retry_one = True
                            confirmed = await _await_database_step(
                                pool, hardware.write_to_db(pool, rows, sample_at, following=following),
                            )
                        else:
                            await _await_database_step(pool, writers[kind](pool, rows, sample_at))
                    except MissingSampleField as exc:
                        await pending.quarantine(slot, exc)
                        retry_one = False
                        continue
                    except asyncpg.CheckViolationError as exc:
                        if not str(exc).startswith("no partition of relation"):
                            raise
                        await _await_database_step(pool, auto_warmup_partitions(pool, sample_at, kind))
                        await _await_database_step(pool, writers[kind](pool, rows, sample_at))
                    for _ in range(confirmed):
                        await pending.acknowledge(slot)
                    retry_one = False
                    # A successful hardware write does not resolve the failed head.
                    if slot is None and last_connection_error is not None:
                        await asyncio.to_thread(write_telemetry_result, *last_connection_error, failed=last_failure)
                        print("[数据库] 已恢复写入，按时间补回本机待写样本。")
                        last_connection_error = last_failure = None
                    age = time.time() - sample_at.timestamp()
                    if 0 <= age <= fresh_for[kind]:
                        progress[kind] = sample_at if kind == "hardware" else loop.time()
                    elif age > fresh_for[kind] and loop.time() >= next_backfill_heartbeat:
                        await asyncio.to_thread(write_telemetry_heartbeat, BACKFILL_HEARTBEAT_FILE,
                                                sample_at=datetime.datetime.now(datetime.timezone.utc))
                        next_backfill_heartbeat = loop.time() + 10.0
            except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, RuntimeError, asyncio.TimeoutError) as exc:
                if stage in ("activity", "context") and isinstance(exc, asyncio.TimeoutError):
                    catch_up = True
                reason = type(exc).__name__
                failure = (stage, reason, backfill)
                if failure != last_connection_error:
                    last_failure = await asyncio.to_thread(write_telemetry_result, *failure)
                    print(f"[数据库] 待补写暂缓 ({reason})，本机继续采集。")
                last_connection_error = failure
            finally:
                lifecycle.update_pool(None)
                for kind in writers:
                    progress.pop(kind, None)
                try:
                    await pending.defer()
                finally:
                    await _close_database_pool(pool)
            await asyncio.sleep(DB_RETRY_INTERVAL_SEC)
    finally:
        if initial_registration is not None:
            initial_registration.cancel()
            await asyncio.gather(initial_registration, return_exceptions=True)


def _startup_gap_samples(before, after):
    # Exclude either full observation's slot. Never interpolate a missed tick.
    while _startup_samples and _startup_samples[0][0] <= after:
        at, cpu, ram = _startup_samples.popleft()
        if (before is None or (at-before).total_seconds() >= .75) and (after-at).total_seconds() >= .75:
            yield at, dict(cpu_total_usage=cpu, system_ram_usage_pct=ram,
                           measurement_quality={"source": "windows_startup_counters"})


def _restore_collector_priority():
    # Scheduled starts can leave disk I/O at Low even after CPU priority is Normal.
    process = psutil.Process()
    try:
        process.nice(psutil.NORMAL_PRIORITY_CLASS)
    except (psutil.Error, OSError) as exc:
        print(f"[主控] Normal 优先级设置失败: {exc!r}")
    try:
        if process.ionice() < psutil.IOPRIO_NORMAL:
            process.ionice(psutil.IOPRIO_NORMAL)
    except (psutil.Error, OSError) as exc:
        print(f"[主控] 磁盘读写优先级设置失败: {exc!r}")


async def _run_collector():
    _restore_collector_priority()
    # 写入自身真实 PID 到 time_audit.pid，供外部运维/状态检查脚本读取当前采集进程号(单例由内核互斥体
    # 保证唯一，此文件仅作信息记录)。此前该文件无人维护、内容长期是过期 PID；写失败不影响采集。
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "time_audit.pid"), "w") as _pf:
            _pf.write(str(os.getpid()))
    except Exception:
        pass

    print("====================================================")
    print(f"🚀 Windows 11 Native Telemetry Engine 正在拉起... [PID: {os.getpid()}]")
    print("====================================================")
    
    pending_telemetry = PendingTelemetry(PENDING_TELEMETRY_ROOT)
    progress = {}

    warmup_last_success_wall = 0.0
    warmup_retry_deadline_wall = 0.0
    warmup_retry_delay = WARMUP_RETRY_INITIAL_SEC
    partition_check_wall = None
    partition_retry_delay = WARMUP_RETRY_INITIAL_SEC
    maintenance_with_retention = False
    maintenance_task = None
    maintenance_resume_reset_pending = False
    global_pid_key_map = {}
    
    started_at = datetime.datetime.now(datetime.timezone.utc)
    tracker = WindowStateTracker()
    hardware_worker = HardwareTelemetryWorker()
    activity_worker = ProcessActivityWorker(hardware_worker)
    lifecycle_worker = ProcessLifecycleWorker(
        global_pid_key_map, PendingTelemetry(pending_telemetry.root / "lifecycle"),
    )
    try:
        live_metrics = LiveMetrics()
    except OSError as exc:
        print(f"⚠️ 无法打开 TrafficMonitor 实时共享内存: {exc}")
        live_metrics = None

    wall_anchor = time.time()   # 最近一次墙钟观测；每个潜在长等待后复核，避免漏掉本轮内睡眠
    loop = asyncio.get_running_loop()
    next_telemetry_deadline = loop.time()
    activity_wall_offset = wall_anchor - next_telemetry_deadline
    # Use the same 3-second slots across restarts so a late probe never fills a skipped slot.
    next_activity_deadline = _next_activity_slot(next_telemetry_deadline, wall_anchor)
    activity_task = None
    activity_resume_reset_pending = False
    health_started_at = loop.time()
    last_hardware_at = None
    last_heartbeat_sample = None
    heartbeat_write = lifecycle_write = None
    activity_health_warning_active = False
    context_health_warning_active = False
    lifecycle_report_due_at = 0.0
    lifecycle_last_reported_issue = None
    backlog_task = None
    latest_cpu_usage = None

    async def _retention_when_cpu_available(pool):
        # Let cold process registration finish before the two-day rollup
        # competes with the first activity write for disk and WAL. Partition
        # warmup has already run, and a failed lane cannot stall maintenance.
        try:
            async with asyncio.timeout_at(health_started_at + ACTIVITY_HEALTH_INITIAL_GRACE_SEC):
                await activity_worker.first_activity_commit.wait()
        except TimeoutError:
            pass
        while latest_cpu_usage is not None and latest_cpu_usage >= 95:
            await asyncio.sleep(30)
        print(f"[{datetime.datetime.now():%X} 维护] 开始汇总进程活动")
        return await auto_retention_cleanup(pool)

    def _handle_sleep_resume(pre_sleep_wall, observed_wall):
        nonlocal activity_task
        nonlocal activity_wall_offset, next_activity_deadline
        nonlocal activity_resume_reset_pending
        nonlocal health_started_at
        nonlocal partition_check_wall, partition_retry_delay
        nonlocal maintenance_task
        nonlocal maintenance_resume_reset_pending

        resumed_at = loop.time()
        activity_wall_offset = observed_wall - resumed_at
        next_activity_deadline = _next_activity_slot(resumed_at, observed_wall)
        gap = observed_wall - pre_sleep_wall
        pre_sleep_dt = datetime.datetime.fromtimestamp(
            pre_sleep_wall,
            datetime.timezone.utc,
        )
        print(
            f"[{datetime.datetime.now().strftime('%X')} 🔄 采样恢复] "
            f"墙钟间隔 {gap:.0f}s，正在截断会话并重置速率基线..."
        )
        if activity_task is not None and not activity_task.done():
            # asyncio.to_thread itself is not cancellable. Cancel the coroutine
            # immediately; the collection-state lock prevents replacement work
            # from racing its residual native thread.
            activity_task.cancel()
        if maintenance_task is not None and not maintenance_task.done():
            # Maintenance uses asyncpg awaits, so cancellation is cooperative;
            # the next slot reaps it before allowing a replacement cycle.
            maintenance_task.cancel()
        maintenance_resume_reset_pending = True
        health_started_at = loop.time()
        progress.clear()
        activity_worker.first_activity_commit.clear()
        activity_resume_reset_pending = True
        try:
            tracker.mark_sleep_boundary(pre_sleep_dt)
        except Exception as resume_err:
            print(f"[采样恢复] 前台会话截断失败: {resume_err}")
        try:
            hardware_worker.last_ctx_switches = None
            reset_disk_io = getattr(hardware_worker, "reset_disk_io_baseline", None)
            if callable(reset_disk_io):
                reset_disk_io()
        except Exception as resume_err:
            print(f"[采样恢复] 硬件速率基线重置失败: {resume_err}")
        # 跨周/月要立即复查分区，保留原有汇总到期时间和失败重试。
        partition_check_wall = 0.0
        partition_retry_delay = WARMUP_RETRY_INITIAL_SEC

    foreground = asyncio.create_task(_sample_pending_foreground(pending_telemetry, tracker, progress))
    publisher = asyncio.create_task(
        _publish_pending_telemetry(
            pending_telemetry, tracker, hardware_worker, activity_worker, lifecycle_worker, progress, started_at,
        )
    )
    try:
        while True:
            # Timers may wake one clock-resolution early. Never consume a
            # slot until due; each retry yields for at least one clock quantum.
            now_monotonic = loop.time()
            if now_monotonic < next_telemetry_deadline:
                await asyncio.sleep(max(
                    next_telemetry_deadline - now_monotonic,
                    time.get_clock_info("monotonic").resolution,
                ))
                continue

            slot_started = loop.time()
            resume_detected_this_slot = False
            wall_anchor, detected_at_slot_start = _observe_sleep_resume(
                wall_anchor,
                _handle_sleep_resume,
            )
            resume_detected_this_slot |= detected_at_slot_start
            if not detected_at_slot_start and abs(wall_anchor - slot_started - activity_wall_offset) > 0.25:
                activity_wall_offset = wall_anchor - slot_started
                next_activity_deadline = _next_activity_slot(slot_started, wall_anchor)
            # Capture the first process snapshot in the first real hardware slot.
            # Later scans stay aligned to the usual three-second UTC boundaries.
            activity_due = last_hardware_at is None or slot_started >= next_activity_deadline
            now_wall = wall_anchor
            if publisher.done():
                publisher.result()
            pool = lifecycle_worker.pool
            if pool is None and maintenance_task is not None and not maintenance_task.done():
                maintenance_task.cancel()

            # 【Bug2 修复】分区预热按"墙钟"调度：旧版用睡眠中暂停的 monotonic，会把 12h 真实间隔拖成
            # 12 天纯活跃时长，极可能跨过自然周/月物理边界 → PostgreSQL "no partition of relation found"
            # 丢数。预热建"当期+下一档"，墙钟 12h 复检即可长期保证当期与下一档始终就绪。
            # Maintenance runs as a single-flight background task.  A slow DDL,
            # retention DELETE, or a bounded retry must never occupy this 1 Hz
            # collector slot or create a backlog of overlapping maintenance jobs.
            (
                maintenance_task,
                maintenance_error,
                maintenance_succeeded,
                maintenance_finished,
            ) = _reap_finished_maintenance_task(maintenance_task)
            if maintenance_resume_reset_pending and maintenance_task is None:
                # A task that completed concurrently with resume is discarded;
                # its pre-sleep result must not renew the post-resume schedule.
                maintenance_resume_reset_pending = False
                maintenance_error = None
                maintenance_succeeded = False
                maintenance_finished = False

            if maintenance_finished and maintenance_error is not None:
                print(f"⚠️ 维护车道异常，进入退避重试: {maintenance_error}")
                maintenance_succeeded = False
            if maintenance_finished:
                if maintenance_succeeded and maintenance_with_retention:
                    warmup_last_success_wall = now_wall
                    warmup_retry_deadline_wall = 0.0
                    warmup_retry_delay = WARMUP_RETRY_INITIAL_SEC
                elif not maintenance_succeeded:
                    retry = _schedule_warmup_retry(
                        now_wall,
                        warmup_retry_delay if maintenance_with_retention else partition_retry_delay,
                        WARMUP_RETRY_INITIAL_SEC,
                        WARMUP_RETRY_MAX_SEC,
                    )
                    if maintenance_with_retention:
                        warmup_retry_deadline_wall, warmup_retry_delay = retry
                    else:
                        partition_check_wall, partition_retry_delay = retry

            retention_due = _warmup_due(
                warmup_last_success_wall, warmup_retry_deadline_wall, now_wall, WARMUP_INTERVAL_SEC,
            )
            if (
                maintenance_task is None
                and not maintenance_resume_reset_pending
                and pool is not None
                and len(pending_telemetry.pending) <= 2
                and (retention_due or (partition_check_wall is not None and now_wall >= partition_check_wall))
            ):
                maintenance_with_retention = retention_due
                partition_check_wall = None  # 两种任务都先查分区。
                maintenance_task = _start_maintenance_task_if_due(
                    maintenance_task,
                    True,
                    True,
                    lambda: asyncio.create_task(
                        _run_maintenance_cycle(
                            pool,
                            auto_warmup_partitions,
                            _retention_when_cpu_available if retention_due else None,
                        )
                    ),
                )

            if maintenance_finished:
                try:
                    safe_logger.truncate_log(50)
                except Exception:
                    pass

            try:
                (
                    activity_task,
                    activity_error,
                    _,
                ) = _reap_finished_activity_task(activity_task)
                collection_state_idle = activity_worker.is_collection_state_idle()
                if (
                    activity_resume_reset_pending
                    and activity_task is None
                    and collection_state_idle
                ):
                    activity_worker.reset_on_resume()
                    activity_resume_reset_pending = False

                # A paged-out RTSS mapping must not stall the hardware or activity clock.
                rtss_pid = hardware_worker._read_foreground_pid()
                rtss = await hardware_worker.rtss_for_tick(rtss_pid)
                # Raise only the synchronous live sample, never the database/queue writes.
                with realtime_thread_priority():
                    hardware_pid, fg_app_name = _sample_current_foreground_identity(
                        tracker,
                        lambda pid: psutil.Process(pid).name(),
                    )
                    hardware_worker.dpc_checker.sample_started = time.monotonic()
                    sample_timestamp = datetime.datetime.now(datetime.timezone.utc)
                    if rtss is not None and rtss_pid != hardware_pid:
                        # Only the frame belongs to the previous foreground.
                        rtss = (None, rtss[1])
                    hw_data = hardware_worker.collect_hardware_snapshot(fg_app_name, hardware_pid, rtss=rtss)
                    wall_anchor, detected_after_hardware = _observe_sleep_resume(
                        wall_anchor,
                        _handle_sleep_resume,
                    )
                    resume_detected_this_slot |= detected_after_hardware
                    if not detected_after_hardware:
                        network_rates = ((None, None) if activity_resume_reset_pending
                                         else activity_worker.sample_public_network())
                        if live_metrics is not None:
                            focus = tracker.active_slice
                            if focus and (focus["os_pid"] != hardware_pid or
                                    focus["metadata"]["process_name"].casefold() != fg_app_name.casefold()):
                                focus = None
                            live_metrics.publish(network_rates, hw_data, sample_timestamp.timestamp(), focus)
                latest_cpu_usage = hw_data.get("cpu_total_usage")
                if not detected_after_hardware:
                    for observed, partial in _startup_gap_samples(last_hardware_at, sample_timestamp):
                        hardware_worker.stamp_sample(partial)
                        pending_telemetry.record_startup(observed, partial)
                    last_hardware_at = sample_timestamp
                    hardware_worker.stamp_sample(hw_data)
                    if not activity_resume_reset_pending:
                        # After a pause the due deadline can still belong to a missed slot.
                        hang_slot = sample_timestamp.timestamp() // ACTIVITY_INTERVAL_SEC * ACTIVITY_INTERVAL_SEC
                        previous_activity = activity_task
                        activity_task = _start_activity_task_if_due(
                            activity_task,
                            activity_due,
                            activity_worker.is_collection_state_idle(),
                            lambda: asyncio.create_task(
                                _collect_and_write_activity_snapshot(
                                    activity_worker, pending_telemetry, sample_timestamp,
                                    hang_slot=hang_slot,
                                )
                            ),
                        )

                        # A busy lane may free up on the next hardware tick in this same UTC slot.
                        # Consume a deadline only for a scan we actually launched.
                        if activity_task is not previous_activity:
                            next_activity_deadline = _advance_periodic_deadline(
                                next_activity_deadline, ACTIVITY_INTERVAL_SEC,
                                max(slot_started, hang_slot + ACTIVITY_INTERVAL_SEC / 2 - activity_wall_offset),
                            )

                    # record reserves this hardware slot before yielding to the scan.
                    await pending_telemetry.record("hardware", sample_timestamp, hw_data)

                health_now = loop.time()
                context_lease_healthy = _health_lease_is_current(
                    health_started_at,
                    progress.get("context"),
                    health_now,
                    CONTEXT_HEALTH_INITIAL_GRACE_SEC,
                    CONTEXT_HEALTH_MAX_AGE_SEC,
                )
                activity_lease_healthy = _health_lease_is_current(
                    health_started_at,
                    progress.get("activity"),
                    health_now,
                    ACTIVITY_HEALTH_INITIAL_GRACE_SEC,
                    ACTIVITY_HEALTH_MAX_AGE_SEC,
                )
                if backlog_task is None or backlog_task.done():
                    previous = backlog_task
                    backlog_task = asyncio.create_task(lifecycle_worker.protect_backlog(health_now))
                    if previous is not None:
                        previous.result()
                lifecycle_issue = lifecycle_worker.health_issue(health_now)
                # Each file has one in-flight replacement. While it is slow,
                # sample normally, then publish only the newest observation.
                if lifecycle_write is not None and lifecycle_write.done():
                    if not lifecycle_write.result():
                        lifecycle_report_due_at = 0.0
                    lifecycle_write = None
                if lifecycle_write is None and (
                    health_now >= lifecycle_report_due_at or lifecycle_issue != lifecycle_last_reported_issue
                ):
                    lifecycle_write = loop.run_in_executor(
                        None, lambda issue=lifecycle_issue, at=sample_timestamp:
                            write_lifecycle_health(issue, observed=at)
                    )
                    lifecycle_last_reported_issue = lifecycle_issue
                    lifecycle_report_due_at = health_now + 10.0
                context_health_warning_active = _update_health_warning(
                    "上下文车道",
                    context_lease_healthy,
                    context_health_warning_active,
                )
                activity_health_warning_active = _update_health_warning(
                    "活动慢车道",
                    activity_lease_healthy,
                    activity_health_warning_active,
                )
                latest_commit = progress.get("hardware")
                if heartbeat_write is not None and heartbeat_write.done():
                    if not heartbeat_write.result():
                        last_heartbeat_sample = None
                    heartbeat_write = None
                if (
                    not resume_detected_this_slot
                    and heartbeat_write is None
                    and _should_refresh_telemetry_heartbeat(
                        latest_commit is not None and latest_commit != last_heartbeat_sample,
                        context_lease_healthy,
                        activity_lease_healthy,
                        lifecycle_issue is None,
                    )
                ):
                    heartbeat_write = loop.run_in_executor(
                        None, lambda at=latest_commit: write_telemetry_heartbeat(sample_at=at)
                    )
                    last_heartbeat_sample = latest_commit

                if activity_error is not None:
                    print(f"⚠️ 本机进程采样异常: {type(activity_error).__name__}")
            except Exception as loop_err:
                print(f"⚠️ 本机硬件采样或保存异常: {type(loop_err).__name__}")
                
            finished = loop.time()
            next_telemetry_deadline = _advance_periodic_deadline(
                next_telemetry_deadline,
                TELEMETRY_INTERVAL_SEC,
                finished,
            )
            wall_anchor, detected_at_slot_end = _observe_sleep_resume(
                wall_anchor,
                _handle_sleep_resume,
            )
            resume_detected_this_slot |= detected_at_slot_end
            await asyncio.sleep(max(0.0, next_telemetry_deadline - loop.time()))

    except asyncio.CancelledError:
        print("[主控] 捕获终止信号，停机...")
    finally:
        hardware_worker.dpc_checker.sample_started = None
        await _cancel_and_reap_activity_task(activity_task)
        await _cancel_and_reap_maintenance_task(maintenance_task)
        foreground.cancel()
        publisher.cancel()
        await asyncio.gather(foreground, publisher, return_exceptions=True)
        await pending_telemetry.defer()
        if backlog_task is not None:
            await asyncio.gather(backlog_task, return_exceptions=True)
        await asyncio.gather(*(job for job in (heartbeat_write, lifecycle_write) if job is not None),
                             return_exceptions=True)
        if live_metrics is not None:
            live_metrics.close()
        activity_worker.terminate()
        lifecycle_worker.terminate()
        hardware_worker.terminate()
        print("[主控] 遥测管线释放，闭舱。")


async def main():
    _singleton_mutex = enforce_singleton()
    if _singleton_mutex is None:
        return
    try:
        await _run_collector()
    finally:
        try:
            ctypes.windll.kernel32.CloseHandle(_singleton_mutex)
        except Exception:
            pass

if __name__ == "__main__":
    multiprocessing.freeze_support()
    # 【修复】：只有当作为主程序直接运行时，才安全接管控制台标准流。
    # 这样可以防止单元测试导入 main 时，控制台输出流被强行劫持导致屏幕没有日志
    sys.stdout = safe_logger
    sys.stderr = safe_logger
    
    if sys.platform == 'win32':
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    
    while True:
        try:
            asyncio.run(main())
            break
        except KeyboardInterrupt:
            break
        except Exception as watchdog_err:
            print(f"\n[{datetime.datetime.now().strftime('%Y-%m-%d %X')}] 🚨 [守护外壳] 监测到主引擎异常!")
            print(f"堆栈异常原因: {watchdog_err}")
            time.sleep(5)
