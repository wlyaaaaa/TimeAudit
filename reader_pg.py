"""Bounded, read-only local sessions shared by synchronous TimeAudit readers."""
import asyncio
from contextlib import suppress
from functools import lru_cache
import re
import shutil
import subprocess
import threading
import time

if __package__:
    from .db_config import local_dsn
else:
    from db_config import local_dsn


class QueryFailure(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.sqlstate = code


_lock = threading.Lock()
_loop = None
_idle = {}
IDLE_TTL_SECONDS = 90
_options = re.compile(r"(?i)^\s*SET\s+(jit\s*=\s*off|work_mem\s*=\s*'\d+MB')\s*;")
_safe_head = re.compile(r"(?is)^(?:\s|--[^\n]*(?:\n|$)|/\*.*?\*/|\()*(?:SELECT|WITH)\b")
_comment_only = re.compile(r"(?is)^(?:\s|--[^\n]*(?:\n|$)|/\*.*?\*/)*\Z")


def _split_statements(sql):
    """Split top-level semicolon-separated read-only queries, returning None if unsupported."""
    if ":'disk_rank_" in sql or re.search(r"(?i)\\gset\b", sql):
        return None
    parts, buf, i, n = [], [], 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            end = sql.find("\n", i + 2)
            end = n if end < 0 else end + 1
            buf.append(sql[i:end]); i = end
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            depth, j = 1, i + 2
            while j < n and depth:
                if sql[j:j + 2] == "/*": depth += 1; j += 2
                elif sql[j:j + 2] == "*/": depth -= 1; j += 2
                else: j += 1
            if depth: return None
            buf.append(sql[i:j]); i = j
        elif ch in ("'", '"'):
            esc = ch == "'" and i > 0 and sql[i - 1] in ("e", "E") and (i == 1 or not (sql[i - 2].isalnum() or sql[i - 2] == "_"))
            j = i + 1
            while j < n:
                if esc and sql[j] == "\\" and j + 1 < n:
                    j += 2
                elif sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch: j += 2
                    else: j += 1; break
                else: j += 1
            else: return None
            buf.append(sql[i:j]); i = j
        elif ch == "$":
            tag = re.match(r"\$[A-Za-z_0-9]*\$", sql[i:])
            if tag:
                end = sql.find(tag[0], i + len(tag[0]))
                if end < 0: return None
                end += len(tag[0])
                buf.append(sql[i:end]); i = end
            else:
                buf.append(ch); i += 1
        elif ch == ";":
            stmt = "".join(buf).strip()
            if stmt and not _comment_only.match(stmt): parts.append(stmt)
            buf = []; i += 1
        else:
            buf.append(ch); i += 1
    tail = "".join(buf).strip()
    if tail and not _comment_only.match(tail): parts.append(tail)
    if not parts: return None
    for stmt in parts:
        if re.search(r"(?im)^\s*\\", stmt) or not _safe_head.match(stmt):
            return None
    return parts


@lru_cache(maxsize=1)
def _driver():
    try:
        import asyncpg
        return asyncpg
    except (ImportError, OSError):
        return None


def prepare_driver():
    """Import only the optional driver during the access check; no credentials or I/O to PG."""
    global _loop
    with _lock:
        if _loop is None:
            # Some Windows hosts select a loop without subprocess pipe support.
            _loop = getattr(asyncio, "ProactorEventLoop", asyncio.new_event_loop)()
            _loop.call_soon(_driver)
            threading.Thread(target=_loop.run_forever, daemon=True, name="timeaudit-pg").start()
    return _loop


def _close(conn):
    _idle.pop(conn, None)
    if isinstance(conn, asyncio.subprocess.Process):
        conn.stdin.close()
        with suppress(ProcessLookupError):
            conn.kill()
    else:
        conn.terminate()


async def _psql(conn, setup, sql, marker, limit):
    # The marker follows rollback, so no request can inherit transaction settings.
    script = f"{setup}\n{sql.rstrip().removesuffix(';')}\n;\nROLLBACK;\n\\echo {marker}\n"
    conn.stdin.write(script.encode())
    await conn.stdin.drain()
    rows, size = [], 0
    while True:
        try:
            line = await conn.stdout.readline()
        except ValueError:  # asyncio's single-line buffer limit
            raise RuntimeError("query_output_too_large") from None
        if not line:
            raise ConnectionError
        if line.strip() == marker.encode():
            return rows
        size += len(line)
        if size > limit:
            raise RuntimeError("query_output_too_large")
        if line.strip():
            error = re.match(rb"(?:psql:[^ ]+:\s*)?(?:ERROR|FATAL|PANIC):\s+([0-9A-Z]{5}): (.*)", line)
            if error:
                raise QueryFailure(error[1].decode(), error[2].decode(errors="replace"))
            rows.append(line.decode())


@lru_cache(maxsize=2)
def _slots(use_psql):
    # Both limits belong to the single reader loop. Only psql needs Docker pipes.
    return asyncio.Semaphore(6 if use_psql else 12)


async def _fetch(stmts, deadline, statement_ms, lock_ms, name, limit, options):
    asyncpg = _driver()
    try:
        dsn = local_dsn() if asyncpg else None
    except RuntimeError:
        dsn = None
    args = stmts, deadline, statement_ms, lock_ms, name, limit, options
    if dsn is not None:
        rows = await _session_rows(*args, asyncpg, dsn)
        if rows is not None:
            return rows
    # A failed direct connection must also queue for a Docker slot.
    return await _session_rows(*args, None, None)


async def _session_rows(stmts, deadline, statement_ms, lock_ms, name, limit, options, asyncpg, dsn):
    use_psql = dsn is None
    async with _slots(use_psql):
        if deadline <= time.monotonic():
            raise TimeoutError
        conn = None
        for item, (kind, timer) in list(_idle.items()):
            if kind == use_psql:
                timer.cancel()
                del _idle[item]
                if (item.returncode is None if kind else not item.is_closed()):
                    conn = item
                    break
        if conn is None:
            if use_psql:
                docker = shutil.which("docker.exe") or shutil.which("docker")
                if not docker:
                    return None
                conn = await asyncio.create_subprocess_exec(
                    docker, "exec", "-i", "-e", "PGOPTIONS=-c default_transaction_read_only=on",
                    "audit-postgres", "psql", "-XAtq", "-U", "leyang", "-d", "time_audit",
                    "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose", "-v", "SHOW_CONTEXT=never",
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    limit=limit, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            else:
                try:
                    conn = await asyncpg.connect(dsn, timeout=min(1, deadline-time.monotonic()),
                        server_settings={"default_transaction_read_only": "on", "timezone": "Asia/Shanghai"})
                except (OSError, asyncpg.PostgresError, TimeoutError):
                    return None
        try:
            ms = max(1, min(statement_ms, int((deadline-time.monotonic())*1000)))
            setup = (f"BEGIN READ ONLY; SET LOCAL application_name='{name}'; SET LOCAL timezone='Asia/Shanghai';"
                     f" SET LOCAL statement_timeout={ms}; SET LOCAL lock_timeout={min(ms, lock_ms)};{options}")
            if use_psql:
                rows = await _psql(conn, setup, ";\n".join(stmts), name, limit)
            else:
                try:
                    await conn.execute(setup)
                    data = []
                    for stmt in stmts:
                        data.extend(await conn.fetch(stmt))
                    await conn.execute("ROLLBACK")
                except asyncpg.PostgresConnectionError:
                    return None
                except asyncpg.PostgresError as exc:
                    raise QueryFailure(exc.sqlstate, exc.message) from None
                rows = [str(row[0]) for row in data if row[0] is not None]
                if sum(len(row.encode())+1 for row in rows) > limit:
                    raise RuntimeError("query_output_too_large")
            _idle[conn] = (use_psql, asyncio.get_running_loop().call_later(IDLE_TTL_SECONDS, _close, conn))
            return rows
        finally:
            if conn not in _idle:
                _close(conn)


def local_rows(sql, window, deadline, statement_ms, lock_ms, name, *, limit=32*1024*1024):
    """Return None to use the original one-shot psql path, never replay a SQL error."""
    sql = sql.strip()
    options = ""
    while True:
        if sql.startswith(r"\set QUIET 1"):
            sql = sql.removeprefix(r"\set QUIET 1").strip()
            continue
        match = _options.match(sql)
        if match:
            options += " SET LOCAL " + match[1] + ";"
            sql = sql[match.end():].strip()
            continue
        break
    stmts = _split_statements(sql)
    if stmts is None:
        return None
    if "/* timeaudit:parallel-power */" in sql:
        # Cold daily reads of the wide hardware rows stall on serial heap I/O.
        # Favor a parallel index scan and timestamp-ordered merge for this transaction only.
        options += " SET LOCAL cpu_tuple_cost=0.25;"
    bound = []
    for stmt in stmts:
        for key, value in zip(("after_utc", "until_utc"), window):
            stmt = stmt.replace(f":'{key}'", "'" + value.isoformat().replace("'", "''") + "'")
        bound.append(stmt)
    loop = prepare_driver()
    job = asyncio.run_coroutine_threadsafe(
        _fetch(bound, deadline, statement_ms, lock_ms, name, limit, options), loop)
    try:
        return job.result(timeout=max(0, deadline-time.monotonic()))
    except TimeoutError:
        job.cancel()
        raise
    except OSError:
        return None
