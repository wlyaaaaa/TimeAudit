# -*- coding: utf-8 -*-
"""
TimeAudit — Grafana 仪表盘自动备份
==================================
把 Grafana 里非文件预置的仪表盘导出成可读、可 diff 的 JSON 文件，
存到 grafana_dashboards/，并且【只在内容有变化时】自动 git commit + push。
同时把 grafana.db（SQLite 全量库）复制到 G:\\80_Backup\\TimeAudit\\grafana_db 做二进制兜底（带轮转、不进 git）。

为什么这样设计：
  - JSON 文件人类可读、git 能看出每次改了哪个面板 —— 这就是你要的"自动备份到 GitHub"。
  - grafana.db 是 Grafana 的完整存储（仪表盘+用户+数据源+偏好），换机/灾备时直接拿它恢复最省事。
  - 全程【不动】你现有的 provisioning，所以你在网页上照常自由编辑、保存仪表盘，毫无干扰。

手动跑：
    python E:\\TimeAudit\\backup_grafana.py
常用参数：
    --no-push          只本地 commit，不 push 到 GitHub
    --no-git           只导出文件，不碰 git
    --url   http://127.0.0.1:43000     Grafana 地址
    --source sqlite     默认；只读本机 grafana.db，不需要无人值守凭据
    --source api        API 模式；本机默认由密码中心直接交付账号
    GRAFANA_USER / GRAFANA_PASSWORD                     兼容已有私密进程环境
    --keep-db 14       grafana.db 二进制备份保留份数(默认 14)

恢复方法见《快速部署.md》"Grafana 仪表盘备份与恢复"一节。
"""
import argparse
import contextlib
import datetime
import glob
import hashlib
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from urllib.parse import quote, urlsplit

from grafana_auth import authorization_header

from grafana_dashboard_contract import (
    is_v2_dashboard, provisioned_dashboard_uids, validate_dashboard_document,
)
from backup_file_warnings import disk_space_warning, file_warning, sqlite_warning

# 非交互/计划任务环境里 stdout 默认 GBK，打印 ✓/❌ 等字符会 UnicodeEncodeError 崩溃。强制切 UTF-8。
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:
        pass

ROOT = os.path.dirname(os.path.abspath(__file__))
# 仪表盘 JSON = 前端"代码"，放进 git 跟踪的 grafana_dashboards/。
# grafana.db 二进制 = "数据"备份，放到 G 盘备份区。两者刻意分开。
DASH_DIR = os.path.join(ROOT, "grafana_dashboards")
DB_BACKUP_DIR = r"G:\80_Backup\TimeAudit\grafana_db"
GRAFANA_DB = os.path.join(ROOT, "grafana_data", "grafana.db")


def log(msg):
    print(f"[grafana-backup] {msg}", flush=True)


def resolve_proxy_settings(proxy_server):
    if not proxy_server or not proxy_server.strip():
        return None
    raw = proxy_server.strip()
    by_scheme = {}
    for part in raw.split(";"):
        if "=" in part:
            scheme, endpoint = part.split("=", 1)
            by_scheme[scheme.strip().lower()] = endpoint.strip()

    if by_scheme:
        http_endpoint = by_scheme.get("http") or by_scheme.get("https")
        https_endpoint = by_scheme.get("https") or by_scheme.get("http")
    else:
        http_endpoint = raw
        https_endpoint = raw

    def normalize(endpoint):
        if not endpoint:
            return None
        if re.match(r"^[a-z][a-z0-9+.-]*://", endpoint, re.IGNORECASE):
            return endpoint
        return "http://" + endpoint

    return {"http": normalize(http_endpoint), "https": normalize(https_endpoint)}


def initialize_windows_user_proxy():
    """Apply the currently enabled HKCU proxy to this scheduled process."""
    if os.name != "nt":
        return False
    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            enabled = int(winreg.QueryValueEx(key, "ProxyEnable")[0])
            server = str(winreg.QueryValueEx(key, "ProxyServer")[0])
        if enabled != 1:
            return False
        settings = resolve_proxy_settings(server)
        if not settings:
            return False
        for name in ("HTTP_PROXY", "http_proxy"):
            os.environ[name] = settings["http"]
        for name in ("HTTPS_PROXY", "https_proxy"):
            os.environ[name] = settings["https"]
        existing_no_proxy = os.environ.get("NO_PROXY", "")
        no_proxy = [part.strip() for part in existing_no_proxy.split(",") if part.strip()]
        for local in ("127.0.0.1", "localhost"):
            if local not in no_proxy:
                no_proxy.append(local)
        os.environ["NO_PROXY"] = ",".join(no_proxy)
        os.environ["no_proxy"] = os.environ["NO_PROXY"]
        return True
    except (OSError, ValueError):
        return False


def api_get(base_url, path, auth_header, timeout=15):
    """调 Grafana REST API，返回解析后的 JSON。"""
    req = urllib.request.Request(base_url.rstrip("/") + path)
    req.add_header("Authorization", auth_header)
    req.add_header("Accept", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def safe_filename(name):
    """把仪表盘标题清洗成安全的文件名片段（保留中文，去掉非法字符）。"""
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name).strip().strip(".")
    return (name or "untitled")[:80]


HARDWARE_SKU_IN_TITLE = re.compile(
    r"\s*(?:\((?:RTX\s*\d{4}|\d{4}X3D)\)|RTX\s*\d{4}|\d{4}X3D)",
    re.IGNORECASE,
)


def _normalize_dashboard_value(value, parent_key=None, preserve_ids=False):
    if isinstance(value, list):
        return [_normalize_dashboard_value(item, parent_key, preserve_ids) for item in value]
    if not isinstance(value, dict):
        return value
    normalized = {}
    for key, child in value.items():
        # Numeric dashboard/panel instance ids are machine-local. Matcher and
        # transformation ids, however, are semantic Grafana configuration
        # (for example ``byName`` and ``organize``); Grafana 13 rejects either
        # object when its id is missing.
        # Field override property ids such as unit and thresholds are semantic too.
        if key == "id" and (parent_key is None or (
            not preserve_ids and parent_key not in {"matcher", "transformations", "properties"}
        )):
            continue
        if key == "title" and isinstance(child, str):
            child = HARDWARE_SKU_IN_TITLE.sub("", child).strip()
        normalized[key] = _normalize_dashboard_value(child, key, preserve_ids)
    return normalized


def normalize_dashboard_for_public_backup(dashboard):
    """Remove machine-local ids/SKUs while preserving semantic config ids."""
    # V2 element/config ids participate in references inside the native spec.
    public = _normalize_dashboard_value(dashboard, preserve_ids=is_v2_dashboard(dashboard))
    if not is_v2_dashboard(public):
        return public
    panels = {
        "adfkm96": (11,),
        "adfkm96-r36-local": (11,),
        "addmc8x": (4, 6, 7, 8, 9),
        "addpc9x": (8, 10),
    }.get(public.get("uid"))
    if not panels:
        return public

    # Match only the known quoted literals. Keep other edits visible to the
    # version check and keep the machine-specific names out of the repository.
    examples = {
        "349e8df5ced0fb4759478bc6d4eecb9b764f934ad0b73d3e9c8af5e5e08a52d0": "'exampleclient.exe'",
        "182a100946ec99e0d584fde58c1179745b8124036cc08e7ca66aab4f8ad4e412": "'🚀 示例加速器'",
        "e2498f3b793a56ba02281fb52b618a29faa7252250373a8f7169d57fd8b5d197": "'exampletunnel.exe'",
    }

    def public_literal(match):
        literal = match[0]
        return examples.get(hashlib.sha256(literal.encode("utf-8")).hexdigest(), literal)

    for number in panels:
        panel = public["elements"].get(f"panel-{number}", {}).get("spec", {})
        for query in panel.get("data", {}).get("spec", {}).get("queries", []):
            if query.get("spec", {}).get("refId") != "A":
                continue
            spec = query["spec"]["query"]["spec"]
            if isinstance(spec.get("rawSql"), str):
                spec["rawSql"] = re.sub(r"'(?:[^']|'')*'", public_literal, spec["rawSql"])
    return public


def _dashboard_version(dashboard):
    """Return Grafana's monotonic dashboard generation, or None if invalid."""
    value = dashboard.get("version") if isinstance(dashboard, dict) else None
    if type(value) is int and value >= 0:
        return value
    return None


def _assert_dashboard_export_is_not_stale(path, previous, incoming, content):
    """Never let an older or ambiguous live copy replace repository work."""
    if previous is None or previous == content:
        return
    try:
        repository = json.loads(previous)
    except (TypeError, ValueError) as exc:
        raise DashboardSnapshotConflict(
            f"repository dashboard snapshot is invalid JSON: {os.path.basename(path)}"
        ) from exc

    repository_version = _dashboard_version(repository)
    incoming_version = _dashboard_version(incoming)
    if repository_version is None or incoming_version is None:
        raise DashboardSnapshotConflict(
            "dashboard version is missing or invalid; refusing ambiguous overwrite: "
            f"{os.path.basename(path)}"
        )
    if incoming_version < repository_version:
        raise DashboardSnapshotConflict(
            "live dashboard is older than repository snapshot; refusing rollback: "
            f"{os.path.basename(path)} "
            f"(live={incoming_version}, repository={repository_version})"
        )
    if incoming_version == repository_version:
        raise DashboardSnapshotConflict(
            "dashboard same-version divergence detected; refusing ambiguous overwrite: "
            f"{os.path.basename(path)} (version={incoming_version})"
        )


def write_dashboard_documents(documents, changed_paths=None, before_write=None):
    """Write normalized dashboard documents and remove obsolete snapshots safely."""
    provisioned_uids = provisioned_dashboard_uids()
    if before_write is None:
        before_write = assert_dashboard_worktree_clean
    normalized_documents = []
    for uid, dash in documents:
        if uid in provisioned_uids:
            log(f"  · 跳过文件预置仪表盘: {uid}")
            continue
        if not uid or not isinstance(dash, dict):
            continue
        dash = normalize_dashboard_for_public_backup(dash)
        validate_dashboard_document(
            dash,
            source=f"live dashboard {uid}",
            expected_uid=uid,
        )
        normalized_documents.append((uid, dash))

    existing_paths = glob.glob(os.path.join(DASH_DIR, "*.json"))
    filenames_by_uid = {}
    for path in existing_paths:
        filename = os.path.basename(path)
        try:
            with open(path, encoding="utf-8") as snapshot:
                document = json.load(snapshot)
        except (OSError, ValueError):
            continue
        uid = document.get("uid") if isinstance(document, dict) else None
        if isinstance(uid, str) and filename.startswith(uid + "__"):
            filenames_by_uid.setdefault(uid, []).append(filename)

    written = set()
    pending_writes = []
    for uid, dash in normalized_documents:
        panel_count = len(dash["elements"] if is_v2_dashboard(dash) else dash.get("panels", []))
        title = dash.get("title", uid)
        fname = f"{uid}__{safe_filename(title)}.json"
        previous_names = filenames_by_uid.get(uid, ())
        if previous_names and fname not in previous_names:
            if len(previous_names) != 1:
                raise DashboardSnapshotConflict(f"multiple repository snapshot paths for dashboard UID {uid}")
            # Artifact links refer to this file even when the live title changes.
            fname = previous_names[0]
        fpath = os.path.join(DASH_DIR, fname)
        # sort_keys + indent + ensure_ascii=False：稳定排序、缩进、保留中文 —— git diff 干净可读。
        content = json.dumps(dash, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        previous = None
        if os.path.exists(fpath):
            with open(fpath, "r", encoding="utf-8", newline="") as f:
                previous = f.read()
        if previous != content:
            # A human-edited snapshot may use a different key order or layout.
            # Compare the parsed document before treating equal versions as a
            # conflict; semantic divergence must still fail closed below.
            try:
                if previous is not None and json.loads(previous) == dash:
                    written.add(fname)
                    log(f"  ✓ {fname}  (面板 {panel_count} 个，内容已一致)")
                    continue
            except (ValueError, TypeError):
                pass
            _assert_dashboard_export_is_not_stale(
                fpath,
                previous,
                dash,
                content,
            )
            pending_writes.append((fname, fpath, content, panel_count))
        else:
            log(f"  ✓ {fname}  (面板 {panel_count} 个，内容已一致)")
        written.add(fname)

    # A later conflict must leave earlier snapshots untouched as well.
    before_write()
    os.makedirs(DASH_DIR, exist_ok=True)
    for fname, fpath, content, panel_count in pending_writes:
        _write_dashboard_json_atomically(fpath, content)
        _record_dashboard_change(changed_paths, fpath)
        log(f"  ✓ {fname}  (面板 {panel_count} 个)")

    # 清理已在 Grafana 中删除的仪表盘对应的旧 JSON（保持备份目录与现状一致）。
    for old in existing_paths:
        if os.path.basename(old) not in written:
            os.remove(old)
            _record_dashboard_change(changed_paths, old)
            log(f"  ✗ 删除不再需要的仪表盘快照: {os.path.basename(old)}")
    return written


def export_dashboards(base_url, auth_header, changed_paths=None, before_write=None):
    """Export dashboards through the Grafana API for remote/manual use."""
    items = api_get(base_url, "/api/search?type=dash-db", auth_header)
    if not isinstance(items, list):
        raise RuntimeError(f"/api/search 返回异常: {items}")
    log(f"通过 API 发现 {len(items)} 个仪表盘，开始导出 ...")

    documents = []
    for item in items:
        uid = item.get("uid")
        if not uid:
            continue
        full = api_get(base_url, f"/api/dashboards/uid/{uid}", auth_header)
        dash = full.get("dashboard")
        if dash:
            documents.append((uid, dash))
    return write_dashboard_documents(
        documents,
        changed_paths=changed_paths,
        before_write=before_write,
    )


def _sqlite_table_exists(connection, table):
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def _dashboard_documents_from_sqlite(connection):
    """Read both Grafana legacy and unified-storage dashboard schemas."""
    documents = []
    if _sqlite_table_exists(connection, "resource"):
        rows = connection.execute(
            """
            SELECT name, value
              FROM resource
             WHERE "group" = ? AND resource = ?
             ORDER BY name
            """,
            ("dashboard.grafana.app", "dashboards"),
        ).fetchall()
        for uid, value in rows:
            if isinstance(value, bytes):
                value = value.decode("utf-8")
            resource = json.loads(value)
            dash = dict(resource.get("spec") or {})
            metadata = resource.get("metadata") or {}
            dash["uid"] = uid
            dash["version"] = int(metadata.get("generation") or 0)
            documents.append((uid, dash))
        if documents:
            return documents

    if _sqlite_table_exists(connection, "dashboard"):
        rows = connection.execute(
            """
            SELECT uid, data
              FROM dashboard
             WHERE is_folder = 0 AND deleted IS NULL
             ORDER BY uid
            """
        ).fetchall()
        for uid, value in rows:
            if isinstance(value, bytes):
                value = value.decode("utf-8")
            dash = json.loads(value)
            dash["uid"] = uid
            documents.append((uid, dash))
    return documents


def export_dashboards_from_db(database_path=None, changed_paths=None, before_write=None):
    """Export a consistent read-only snapshot without unattended credentials."""
    if database_path is None:
        database_path = GRAFANA_DB
    absolute = os.path.abspath(database_path)
    connection = sqlite3.connect("file:" + quote(absolute, safe="/\\:") + "?mode=ro", uri=True)
    try:
        connection.execute("BEGIN")
        documents = _dashboard_documents_from_sqlite(connection)
        connection.commit()
    finally:
        connection.close()
    log(f"从本机 Grafana SQLite 一致快照发现 {len(documents)} 个仪表盘，开始导出 ...")
    return write_dashboard_documents(
        documents,
        changed_paths=changed_paths,
        before_write=before_write,
    )


def backup_grafana_db(keep):
    started = time.time()
    candidates = [(GRAFANA_DB, "grafana.db")]
    try:
        return _backup_grafana_db(keep, candidates)
    except (sqlite3.OperationalError, OSError) as exc:
        warning = disk_space_warning(exc, "grafana.db", "database_copy")
        if warning:
            for path, _ in candidates[1:]:
                for suffix in ('', '-journal'):
                    try:
                        os.unlink(os.fspath(path) + suffix)
                    except FileNotFoundError:
                        pass
        exc.backup_warning = warning or sqlite_warning(exc, candidates, started, "database_copy")
        raise


def _backup_grafana_db(keep, candidates):
    """Create a consistent SQLite backup and rotate old snapshots."""
    if not os.path.exists(GRAFANA_DB):
        raise FileNotFoundError("required_grafana_database_missing")
    os.makedirs(DB_BACKUP_DIR, exist_ok=True)
    ts = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y%m%d_%H%M%S_%f")
    dst = os.path.join(DB_BACKUP_DIR, f"grafana_{ts}.db")
    candidate = dst + ".partial"
    candidates.append((candidate, "grafana.db"))
    source = sqlite3.connect("file:" + quote(os.path.abspath(GRAFANA_DB), safe="/\\:") + "?mode=ro", uri=True)
    try:
        target = sqlite3.connect(candidate)
    except BaseException:
        source.close()
        raise
    try:
        source.backup(target)
        result = target.execute("PRAGMA quick_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError("grafana.db 快照 quick_check 未通过")
    finally:
        target.close()
        source.close()
    shutil.copystat(GRAFANA_DB, candidate)
    os.replace(candidate, dst)
    size_mb = round(os.path.getsize(dst) / (1024 * 1024), 2)
    log(f"已复制 grafana.db → {os.path.basename(dst)} ({size_mb} MB)")
    backups = sorted(glob.glob(os.path.join(DB_BACKUP_DIR, "grafana_*.db")), key=os.path.getctime)
    for old in backups[:-keep] if keep > 0 else []:
        os.remove(old)
        log(f"清理过期二进制备份: {os.path.basename(old)}")


class GitSyncError(RuntimeError):
    """Git backup state is unsafe or could not be verified."""


class DashboardSnapshotConflict(GitSyncError):
    """An export cannot overwrite a divergent repository snapshot safely."""


def _separate_git_curl_trace(result):
    """Retain bounded transport stages, never curl headers or payloads."""
    trace = re.compile(r"^\d{2}:\d{2}:\d{2}(?:\.\d+)?\s+http\.c:\d+\b")
    allowed = ("Trying ", "Connected ", "CONNECT tunnel", "Establish HTTP proxy tunnel",
               "schannel:", "ALPN", "SSL connection", "Recv failure", "Send failure",
               "Closing ", "Connection ", "Empty reply")
    stderr, stages = [], []
    for line in (result.stderr or "").splitlines(keepends=True):
        if not trace.match(line):
            stderr.append(line)
            continue
        if "== Info:" not in line:
            continue
        message = line.split("== Info:", 1)[1].strip()
        if not message.startswith(allowed):
            continue
        if re.search(r"authorization|cookie|[a-z][a-z0-9+.-]*://[^/\s]*@", message, re.I):
            continue
        if len(stages) == 40:
            del stages[10]  # Keep initial entry stages and the latest failure stages.
        stages.append(line.rstrip("\r\n"))
    result.stderr = "".join(stderr)
    result.curl_stages = stages


def _git_proxy_environment(env):
    snapshot = {}
    for key in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy",
                "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        if key not in env:
            continue
        raw = env[key]
        snapshot[key] = {"status": "invalid"}
        if (not isinstance(raw, str) or len(raw) > 4096
                or any(ord(char) < 32 or ord(char) == 127 for char in raw)):
            continue
        if key.lower() == "no_proxy":
            entries = [item.strip() for item in raw.split(",")]
            allowed = []
            for item in entries[:32]:
                if len(item) > 255:
                    continue
                if not re.fullmatch(r"(?:[A-Za-z0-9_.*-]+(?::[0-9]{1,5})?|[0-9.]+/[0-9]{1,2})", item):
                    ipv6 = re.fullmatch(r"\[([0-9a-fA-F:.]+)\](?::[0-9]{1,5})?|([0-9a-fA-F:.]+(?:/[0-9]{1,3})?)", item)
                    if not ipv6:
                        continue
                    try:
                        ipaddress.IPv6Network(ipv6[1] or ipv6[2], strict=False)
                    except ValueError:
                        continue
                allowed.append(item)
            snapshot[key] = {"status": "present", "entries": allowed}
            continue
        try:
            parsed = urlsplit(raw if "://" in raw else "//" + raw)
            host, port = parsed.hostname, parsed.port
            if (not host or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,253}", host)
                    or parsed.scheme not in ("", "http", "https", "socks4", "socks4a", "socks5", "socks5h")):
                continue
            snapshot[key] = {"scheme": parsed.scheme or None, "hostname": host,
                             "port": port, "has_credentials": parsed.username is not None}
        except (ValueError, TypeError):
            pass
    return snapshot


def git(args, check=False, *, network_trace=False):
    env = os.environ.copy()
    # A hidden scheduled task must fail rather than wait for an invisible
    # Git Credential Manager or terminal prompt.
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "Never"
    if network_trace:
        env.update(GIT_TRACE_CURL="1", GIT_TRACE_CURL_NO_DATA="1", GIT_TRACE_REDACT="1")
        try:
            proxy_environment = _git_proxy_environment(env)
        except Exception:
            proxy_environment = {"status": "unavailable"}
    result = subprocess.run(
        ["git", "-C", ROOT] + args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    if network_trace:
        result.proxy_environment = proxy_environment
        _separate_git_curl_trace(result)
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        suffix = f": {detail}" if detail else ""
        raise GitSyncError(
            f"git {' '.join(args)} failed with exit code {result.returncode}{suffix}"
        )
    return result


def _managed_dashboard_directory():
    """Return the repository-relative dashboard directory when it is in this checkout."""
    expected = os.path.normcase(os.path.abspath(os.path.join(ROOT, "grafana_dashboards")))
    actual = os.path.normcase(os.path.abspath(DASH_DIR))
    if actual != expected:
        # Tests and callers may deliberately export to a temporary directory.
        # Only the checkout's managed directory participates in Git safety checks.
        return None
    return "grafana_dashboards"


def _normalize_dashboard_paths(paths):
    """Reject anything outside the generated JSON snapshot allowlist."""
    normalized = set()
    prefix = "grafana_dashboards/"
    for raw_path in paths:
        if not isinstance(raw_path, str):
            raise GitSyncError("dashboard staging allowlist contains a non-string path")
        path = raw_path.replace("\\", "/")
        parts = path.split("/")
        if (
            not path.startswith(prefix)
            or not path.endswith(".json")
            or any(part in ("", ".", "..") for part in parts)
        ):
            raise GitSyncError(
                "dashboard staging allowlist must contain only grafana_dashboards/*.json"
            )
        normalized.add(path)
    return normalized


def _dashboard_relative_path(path):
    relative = os.path.relpath(path, ROOT).replace(os.sep, "/")
    return next(iter(_normalize_dashboard_paths([relative])))


def _record_dashboard_change(changed_paths, path):
    if changed_paths is not None:
        changed_paths.add(_dashboard_relative_path(path))


def _write_dashboard_json_atomically(path, content):
    """Replace one snapshot atomically, leaving no half-written JSON on failure."""
    fd, temporary = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.",
        suffix=".tmp",
        dir=os.path.dirname(path),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


def assert_dashboard_worktree_clean():
    """Fail before an unattended export can replace or delete manual dashboard work."""
    relative = _managed_dashboard_directory()
    if relative is None:
        return
    status = git(
        [
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--ignored=matching",
            "--",
            relative,
        ],
        check=True,
    )
    if status.stdout:
        raise GitSyncError(
            "uncommitted dashboard changes detected; refusing automatic export/deletion"
        )


def _git_nul_paths(args):
    output = git(args, check=True).stdout
    return {path.replace("\\", "/") for path in output.split("\0") if path}


def dashboard_json_paths():
    """Return every dashboard change Git currently sees, rejecting non-JSON entries."""
    relative = _managed_dashboard_directory()
    if relative is None:
        return set()
    observed = set()
    for args in (
        ["diff", "--no-renames", "--name-only", "-z", "--", relative],
        ["diff", "--cached", "--no-renames", "--name-only", "-z", "--", relative],
        ["ls-files", "--others", "--exclude-standard", "-z", "--", relative],
        [
            "ls-files",
            "--others",
            "--ignored",
            "--exclude-standard",
            "-z",
            "--",
            relative,
        ],
    ):
        observed.update(_git_nul_paths(args))
    return _normalize_dashboard_paths(observed)


def assert_dashboard_change_allowlist(expected_paths):
    """Ensure post-export Git changes are exactly the files this run generated/deleted."""
    expected = _normalize_dashboard_paths(expected_paths)
    observed = dashboard_json_paths()
    if observed != expected:
        raise GitSyncError(
            "dashboard changes no longer match this export's JSON allowlist; "
            "refusing Git staging"
        )
    return expected


@contextlib.contextmanager
def grafana_backup_lock():
    """Use a non-blocking checkout-local lock so scheduled backups cannot overlap."""
    lock_path = git(
        ["rev-parse", "--git-path", "timeaudit-grafana-backup.lock"], check=True
    ).stdout.strip()
    if not lock_path:
        raise GitSyncError("could not resolve the Grafana backup lock path")
    if not os.path.isabs(lock_path):
        lock_path = os.path.join(ROOT, lock_path)

    handle = open(lock_path, "a+b")
    locked = False
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            raise GitSyncError(
                "another Grafana backup process is running; refusing concurrent export"
            ) from exc
        yield
    finally:
        if locked:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def retryable_git_network_failure(result):
    if result.returncode == 0:
        return False
    detail = ((result.stderr or "") + "\n" + (result.stdout or "")).lower()
    markers = (
        "could not connect",
        "failed to connect",
        "tls connect error",
        "schannel: server closed abruptly",
        "schannel: failed to receive handshake, ssl/tls connection failed",
        "ssl routines",
        "unexpected eof",
        "connection reset",
        "connection timed out",
        "operation timed out",
        "the requested url returned error: 502",
        "the requested url returned error: 503",
        "the requested url returned error: 504",
    )
    return any(marker in detail for marker in markers)


def git_network(args, delays=(5, 15, 30)):
    """Retry only transport failures; repository-state failures stay fail-closed."""
    attempts = len(delays) + 1
    for attempt in range(1, attempts + 1):
        started_at = datetime.datetime.now().astimezone().isoformat()
        result = git(args, network_trace=True)
        if result.returncode == 0:
            return result
        failed_at = datetime.datetime.now().astimezone().isoformat()
        try:
            failure_dir = os.path.join(ROOT, "log")
            os.makedirs(failure_dir, exist_ok=True)
            with open(os.path.join(failure_dir, "backup-git-failures.jsonl"),
                      "a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps({
                    "schema": "timeaudit.git-network-failure.v1",
                    "started_at": started_at,
                    "failed_at": failed_at,
                    "exporter_pid": os.getpid(),
                    "operation": args[0],
                    "attempt": attempt,
                    "exit_code": result.returncode,
                    "stderr": result.stderr,
                    "curl_stages": getattr(result, "curl_stages", []),
                    "proxy_environment": getattr(result, "proxy_environment", {}),
                }, ensure_ascii=False) + "\n")
        except Exception as exc:
            log(f"警告：无法追加 Git 失败诊断记录：{exc}\n本次 Git stderr:\n{result.stderr}")
        if not retryable_git_network_failure(result) or attempt == attempts:
            detail = (result.stderr or result.stdout).strip()
            suffix = f": {detail}" if detail else ""
            raise GitSyncError(
                f"git {' '.join(args)} failed with exit code {result.returncode}{suffix}"
            )
        log(f"Git 网络瞬态失败，{delays[attempt - 1]} 秒后重试 ({attempt}/{attempts})。")
        time.sleep(delays[attempt - 1])
    raise AssertionError("unreachable")


def current_branch():
    branch = git(["branch", "--show-current"], check=True).stdout.strip()
    if not branch:
        raise GitSyncError("detached HEAD or unborn branch cannot be synchronized")
    return branch


def git_remote_state(*, allow_clean_default_ff=False):
    """Fetch upstream; only pre-export may fast-forward a clean default branch."""
    branch = current_branch()
    remote = git(["config", "--get", f"branch.{branch}.remote"], check=True).stdout.strip()
    merge_ref = git(["config", "--get", f"branch.{branch}.merge"], check=True).stdout.strip()
    if not remote or not merge_ref.startswith("refs/heads/"):
        raise GitSyncError(f"branch {branch} has no usable upstream configuration")

    remote_branch = merge_ref.removeprefix("refs/heads/")
    tracking_ref = f"refs/remotes/{remote}/{remote_branch}"
    fetch_refspec = f"+{merge_ref}:{tracking_ref}"
    git_network(["fetch", "--quiet", "--prune", remote, fetch_refspec])

    counts = git(
        ["rev-list", "--left-right", "--count", f"HEAD...{tracking_ref}"],
        check=True,
    ).stdout.split()
    if len(counts) != 2:
        raise GitSyncError(f"unexpected git divergence output: {' '.join(counts)}")
    ahead, behind = (int(value) for value in counts)
    if behind and not ahead and allow_clean_default_ff:
        default_head = git_network(["ls-remote", "--symref", remote, "HEAD"])
        default_refs = [line.split() for line in default_head.stdout.splitlines()]
        if (branch != remote_branch
                or ["ref:", merge_ref, "HEAD"] not in default_refs):
            raise GitSyncError(
                f"local branch {branch} is behind but is not the remote default branch; "
                "refusing automatic fast-forward"
            )
        if git(["status", "--porcelain=v1", "--untracked-files=all"], check=True).stdout:
            raise GitSyncError(
                f"local branch {branch} is behind and the worktree is not clean; "
                "preserving local changes instead of fast-forwarding"
            )
        target_oid = git(["rev-parse", tracking_ref], check=True).stdout.strip()
        git(["merge", "--ff-only", "--no-edit", "--no-overwrite-ignore", target_oid], check=True)
        if (git(["rev-parse", "HEAD"], check=True).stdout.strip() != target_oid
                or git(["status", "--porcelain=v1", "--untracked-files=all"], check=True).stdout):
            raise GitSyncError("fast-forward readback did not leave the expected clean checkout")
        log("干净默认分支已仅快进到远端；开始本轮仪表盘导出。")
        ahead, behind = 0, 0
    if behind:
        kind = "diverged" if ahead else "behind"
        raise GitSyncError(
            f"local branch {branch} is {kind} relative to "
            f"{remote}/{remote_branch} (ahead={ahead}, behind={behind}); "
            "refusing automatic backup commit/push"
        )
    return {
        "branch": branch,
        "remote": remote,
        "remote_branch": remote_branch,
        "remote_ref": merge_ref,
        "tracking_ref": tracking_ref,
        "ahead": ahead,
        "behind": behind,
    }


def assert_fresh_remote_oid(remote, remote_branch):
    """Read the remote directly and require its branch OID to equal local HEAD."""
    local_oid = git(["rev-parse", "HEAD"], check=True).stdout.strip()
    remote_ref = f"refs/heads/{remote_branch}"
    result = git_network(["ls-remote", "--exit-code", remote, remote_ref])
    rows = [line.split() for line in result.stdout.splitlines() if line.strip()]
    matches = [row for row in rows if len(row) >= 2 and row[1] == remote_ref]
    if not matches:
        raise GitSyncError(f"fresh remote readback did not return {remote}/{remote_branch}")
    remote_oid = matches[0][0]
    if local_oid.lower() != remote_oid.lower():
        raise GitSyncError(
            f"fresh remote OID mismatch for {remote}/{remote_branch} "
            f"(local={local_oid}, remote={remote_oid})"
        )
    return remote_oid


def verified_git_push():
    """Push only when ahead, then independently verify the remote branch OID."""
    state = git_remote_state()
    pushed = False
    if state["ahead"] > 0:
        git_network(
            [
                "push",
                "--quiet",
                state["remote"],
                f"HEAD:{state['remote_ref']}",
            ],
        )
        pushed = True
    remote_oid = assert_fresh_remote_oid(state["remote"], state["remote_branch"])
    return {**state, "pushed": pushed, "verified": True, "remote_oid": remote_oid}


def git_commit_and_push(do_push, dashboard_paths):
    """Stage and commit only this run's explicit dashboard JSON allowlist."""
    paths = sorted(_normalize_dashboard_paths(dashboard_paths))
    # Fetch before committing so a remote-newer/diverged branch is never
    # extended by unattended automation.
    if do_push:
        git_remote_state()

    if not paths:
        log("仪表盘 JSON 无暂存变化，不创建提交。")
    else:
        git(["add", "--all", "--", *paths], check=True)
        staged_paths = _git_nul_paths(
            [
                "diff",
                "--cached",
                "--no-renames",
                "--name-only",
                "-z",
                "--",
                "grafana_dashboards",
            ]
        )
        if staged_paths != set(paths):
            raise GitSyncError(
                "staged dashboard paths no longer match this export's JSON allowlist; "
                "refusing commit"
            )
        staged = git(["diff", "--cached", "--quiet", "--exit-code", "--", *paths])
        if staged.returncode not in (0, 1):
            detail = (staged.stderr or staged.stdout).strip()
            raise GitSyncError(f"git staged-diff check failed: {detail}")
        if staged.returncode != 1:
            raise GitSyncError(
                "dashboard allowlist had no staged changes after export; refusing ambiguous commit"
            )
        beijing_now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
        msg = "chore(grafana): 自动备份仪表盘快照 " + beijing_now.strftime("%Y-%m-%d %H:%M") + " 北京时间"
        git(["-c", "eagent.commitSource=automation", "commit", "-m", msg, "--", *paths], check=True)
        log("已本地提交仪表盘变更。")

    # This still runs for a clean worktree, repairing a prior unpushed commit.
    if do_push:
        sync = verified_git_push()
        if sync["pushed"]:
            log("已 push 到 GitHub，远端 OID 回读一致。")
        else:
            log("GitHub 已是最新，远端 OID 回读一致。")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=os.environ.get("GRAFANA_URL", "http://127.0.0.1:43000"))
    ap.add_argument("--source", choices=("sqlite", "api"), default="sqlite")
    ap.add_argument("--user", default=os.environ.get("GRAFANA_USER"))
    ap.add_argument("--keep-db", type=int, default=14)
    ap.add_argument("--no-git", action="store_true")
    ap.add_argument("--no-push", action="store_true")
    args = ap.parse_args()
    file_warnings = []
    started = time.time()
    if initialize_windows_user_proxy():
        log("已应用当前用户 Windows 代理设置。")

    try:
        with grafana_backup_lock():
            changed_paths = set()
            dashboard_conflict = None
            try:
                # Check before source extraction, then once more immediately before writes.
                # A scheduled job must never overwrite or delete a human's dashboard work.
                assert_dashboard_worktree_clean()
                if not args.no_git and not args.no_push:
                    # Repair clean-behind before this run generates any files.
                    # Later checks stay strict if the remote moves during export.
                    git_remote_state(allow_clean_default_ff=True)
                    assert_dashboard_worktree_clean()
                if args.source == "sqlite":
                    export_dashboards_from_db(
                        changed_paths=changed_paths,
                        before_write=assert_dashboard_worktree_clean,
                    )
                else:
                    auth_header = authorization_header(args.url, args.user)
                    export_dashboards(
                        args.url,
                        auth_header,
                        changed_paths=changed_paths,
                        before_write=assert_dashboard_worktree_clean,
                    )
                dashboard_paths = assert_dashboard_change_allowlist(changed_paths)
            except DashboardSnapshotConflict as e:
                dashboard_conflict = str(e)
                log(f"❌ 仪表盘导出失败: {dashboard_conflict}")
            except Exception as e:
                warning = file_warning(e, "grafana.db", "dashboard_source")
                if warning is None:
                    warning = sqlite_warning(e, [(GRAFANA_DB, "grafana.db")], started, "dashboard_source")
                if warning is not None:
                    file_warnings.append(warning)
                    print(json.dumps({"mode": "grafana", "status": "complete", "file_warnings": file_warnings,
                                      "current_data_copied": False, "retained_previous_backup": True}))
                    return 0
                log(f"❌ 仪表盘导出失败: {e}")
                log("  SQLite 模式请检查本机 grafana.db；API 模式请检查服务与认证。")
                return 1

            try:
                backup_grafana_db(args.keep_db)
            except Exception as e:
                warning = file_warning(e, "grafana.db", "database_copy")
                if warning is None:
                    warning = getattr(e, "backup_warning", None)
                if warning is None:
                    log(f"❌ grafana.db 复制失败: {e}")
                    return 1
                file_warnings.append(warning)
                log(f"⚠️ grafana.db 已跳过（{warning['reason']}），保留此前备份，下轮重试。")

            if dashboard_conflict is not None:
                print(json.dumps({
                    "mode": "grafana",
                    "status": "failed",
                    "reason": "dashboard_snapshot_conflict",
                    "error_summary": dashboard_conflict,
                    "file_warnings": file_warnings,
                    "local_snapshot_status": "retained_previous" if file_warnings else "complete",
                    "cloud_sync_status": None,
                }))
                return 1

            if not args.no_git:
                try:
                    git_commit_and_push(
                        do_push=not args.no_push,
                        dashboard_paths=dashboard_paths,
                    )
                except Exception as e:
                    log(f"❌ git 云备份失败，任务返回非零以触发调度重试: {e}")
                    print(json.dumps({"mode": "grafana", "status": "failed", "reason": "git_backup_failed",
                                      "local_snapshot_status": "complete" if not file_warnings else "retained_previous",
                                      "cloud_sync_status": "failed", "file_warnings": file_warnings,
                                      "summary": "本地快照已完成、云端推送失败" if not file_warnings else "此前本地快照已保留、云端推送失败"}))
                    return 1
    except Exception as e:
        log(f"❌ Grafana 备份互斥锁不可用: {e}")
        return 1

    log("✅ 完成。")
    print(json.dumps({"mode": "grafana", "status": "complete", "file_warnings": file_warnings,
                      "database_current_data_copied": not bool(file_warnings)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
