"""Atomic PostgreSQL archives, integrity manifests and isolated restore checks."""
from __future__ import annotations
import argparse
from contextlib import contextmanager
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
import uuid
if __package__:
    from .backup_file_warnings import disk_space_warning, file_warning
else:
    from backup_file_warnings import disk_space_warning, file_warning

DEFAULT_BACKUP_DIR = Path(r"G:\80_Backup\TimeAudit\postgresql")
PG_DUMP_BUDGET_SECONDS = 90 * 60
PG_DUMP_SHUTDOWN_SECONDS = 15
PG_DUMP_HOST_BUDGET_SECONDS = PG_DUMP_BUDGET_SECONDS + 120
NAME = re.compile(r"^time_audit_\d{8}_\d{6}(?:_[a-f0-9]{6})?\.dump$")
IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
TRANSACTION = re.compile(r"^(time_audit_\d{8}_\d{6}_[a-f0-9]{6}\.dump)\.transaction-([a-f0-9]{32})$")


class BackupCommandError(RuntimeError):
    def __init__(self, reason, stage, *, exit_code=None, detail=""):
        super().__init__(reason)
        self.stage = stage
        self.exit_code = exit_code
        self.detail = detail


def error_summary(raw):
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw or "")
    # Preserve diagnostic stderr, never command arguments or successful output.
    text = re.sub(r"(?i)(postgres(?:ql)?://)[^\s]+", r"\1[redacted]", text)
    text = re.sub(r"(?i)((?:pgpassword|password|passwd|pwd|token|secret|api_key)[\"']?\s*[=:]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)", r"\1[redacted]", text)
    for key, value in os.environ.items():
        if value and re.search(r"(?i)password|passwd|token|secret|dsn|api_key|credential", key):
            text = text.replace(value, "[redacted]")
    return " ".join(text.split())[:1200]


@contextmanager
def failure_stage(stage):
    try:
        yield
    except (RuntimeError, ValueError, OSError) as exc:
        if not getattr(exc, "stage", None):
            exc.stage = stage
        raise


def failure_details(exc, mode):
    reason = str(exc) if isinstance(exc, RuntimeError) and re.fullmatch(r"[a-z_]+", str(exc)) else type(exc).__name__
    return {"reason": reason, "stage": getattr(exc, "stage", mode), "exit_code": getattr(exc, "exit_code", None), "error_summary": getattr(exc, "detail", error_summary(exc))}


def command(args, *, timeout=30, stdout=subprocess.PIPE):
    stage = {"top": "export_overlap_check", "inspect": "container_inspect"}.get(args[1], "docker_command")
    if "pg_dump" in args:
        stage = "pg_dump"
    elif "pg_restore" in args:
        stage = "archive_catalog"
    started = time.monotonic()
    try:
        result = subprocess.run(args, stdout=stdout, stderr=subprocess.PIPE, timeout=timeout, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        raise BackupCommandError("backup_command_timed_out", stage, detail=error_summary(exc.stderr) or f"timeout after {timeout} seconds") from None
    except OSError as exc:
        raise BackupCommandError("backup_command_unavailable", stage, detail=error_summary(exc)) from None
    if result.returncode:
        detail = error_summary(result.stderr)
        if (stage == "pg_dump" and "timeout" in args and result.returncode in (124, 137, 143)
                and time.monotonic() - started >= PG_DUMP_BUDGET_SECONDS):
            raise BackupCommandError("backup_command_timed_out", stage, exit_code=result.returncode,
                                     detail=detail or f"container timeout after {PG_DUMP_BUDGET_SECONDS} seconds")
        raise BackupCommandError("backup_command_failed", stage, exit_code=result.returncode, detail=detail)
    return result.stdout or b""


def docker_path():
    path = shutil.which("docker.exe") or shutil.which("docker")
    if not path:
        raise RuntimeError("docker_unavailable")
    return path


def _docker_query(args):
    """Retry transient Docker failures only on read-only queries, never the export."""
    for attempt in range(3):
        try:
            return command(args, timeout=30)
        except BackupCommandError as exc:
            transient = str(exc) == "backup_command_timed_out" or str(exc) == "backup_command_failed" and re.search(r"context deadline exceeded|temporarily unavailable|connection reset|i/o timeout", exc.detail, re.I)
            if not transient or attempt == 2:
                raise
            time.sleep(2**attempt)


def image_for(container):
    if not IDENTIFIER.fullmatch(container):
        raise ValueError("invalid_container")
    args = [docker_path(), "inspect", "--format", "{{.Image}}", container]
    image = _docker_query(args).decode("ascii").strip()
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise RuntimeError("container_image_identity_invalid")
    return image


def atomic_json(path, value, *, temporary_id=None):
    temporary = path.with_name(path.name + "." + (temporary_id or uuid.uuid4().hex) + ".tmp")
    created = False
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            created = True
            json.dump(value, stream, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if created:
            temporary.unlink(missing_ok=True)


def archive_list(path, *, image):
    # Mount an immutable archive into a short-lived existing-image container.
    # No network, ports, credentials, live database writes or image pulls.
    args = [docker_path(), "run", "--rm", "--pull=never", "--network", "none", "--cpus", "0.5", "--memory", "256m", "--pids-limit", "64", "--mount", f"type=bind,source={path.parent},target=/backup,readonly", "--entrypoint", "pg_restore", image, "--list", f"/backup/{path.name}"]
    raw = command(args, timeout=30)
    if len(raw) > 8388608:
        raise RuntimeError("archive_catalog_too_large")
    lines = raw.decode("utf-8", errors="replace").splitlines()
    entries = [line for line in lines if re.match(r"^\d+;", line)]
    if not entries or not any(" TABLE public fact_system_hardware " in line for line in entries):
        raise RuntimeError("archive_missing_required_table")
    return len(entries)


def verify(path: Path, *, container="audit-postgres", record=False):
    with failure_stage("archive_verification"):
        return _verify(path, container=container, record=record)


def _verify(path: Path, *, container, record):
    path = path.resolve(strict=True)
    before = path.stat()
    if before.st_size < 1024:
        raise RuntimeError("archive_too_small")
    with path.open("rb") as stream:
        if stream.read(5) != b"PGDMP":
            raise RuntimeError("archive_header_invalid")
    image = image_for(container)
    entries = archive_list(path, image=image)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(8388608):
            digest.update(block)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise RuntimeError("archive_changed_during_verification")
    manifest_path = path.with_suffix(path.suffix + ".json")
    previous = None
    if manifest_path.exists():
        if manifest_path.stat().st_size > 65536:
            raise RuntimeError("archive_manifest_too_large")
        previous = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(previous, dict):
            raise RuntimeError("archive_manifest_invalid")
        if previous.get("schema") != "timeaudit.backup-manifest.v1" or previous.get("sha256") != digest.hexdigest() or previous.get("bytes") != after.st_size:
            raise RuntimeError("archive_manifest_mismatch")
    value = {"schema": "timeaudit.backup-manifest.v1", "bytes": after.st_size, "mtime_ns": after.st_mtime_ns, "sha256": digest.hexdigest(), "archive_list_verified": True, "catalog_entries": entries, "verified_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(), "restore_check_verified": bool(previous and previous.get("restore_check_verified")), "verification_scope": "archive_catalog_and_sha256"}
    if previous and previous.get("restore_check_verified"):
        for key in ("restore_checked_at_utc", "restore_counts", "restore_checks"):
            if key in previous:
                value[key] = previous[key]
    if record:
        if not NAME.fullmatch(path.name):
            raise ValueError("record_requires_completed_owned_archive")
        atomic_json(manifest_path, value)
    return value


def _regular_owned_file(path: Path):
    if not path.exists() and not path.is_symlink():
        return False
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise RuntimeError("backup_transaction_path_invalid")
    return True


def _reconcile_transaction(marker: Path, *, container):
    match = TRANSACTION.fullmatch(marker.name)
    if not match or not _regular_owned_file(marker):
        raise RuntimeError("backup_transaction_invalid")
    identity = marker.stat()
    if not identity.st_ino:
        raise RuntimeError("backup_transaction_file_identity_unavailable")
    archive = marker.parent / match.group(1)
    partial = archive.with_suffix(archive.suffix + ".partial")
    manifest = archive.with_suffix(archive.suffix + ".json")

    def owned(path):
        if not path.exists() and not path.is_symlink():
            return False, False
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            return False, True
        same = (info.st_dev, info.st_ino) == (identity.st_dev, identity.st_ino)
        return same, not same

    owned_archive, foreign_archive = owned(archive)
    owned_partial, foreign_partial = owned(partial)
    temporary_manifests = []
    if owned_archive and not foreign_partial:
        temporary = marker.parent / (manifest.name + "." + match.group(2) + ".tmp")
        temporary_manifests = [temporary] if temporary.exists() or temporary.is_symlink() else []
        for path in temporary_manifests:
            _regular_owned_file(path)
    if manifest.exists() or manifest.is_symlink():
        if not _regular_owned_file(manifest) or not owned_archive:
            raise RuntimeError("backup_transaction_manifest_archive_conflict")
        # A crash after manifest publication leaves a valid completed backup.
        verify(archive, container=container)
    elif owned_archive:
        archive.unlink()
    if owned_partial:
        partial.unlink()
    for path in temporary_manifests:
        path.unlink()
    marker.unlink()
    if foreign_archive or foreign_partial:
        raise RuntimeError("backup_transaction_foreign_collision")


def _reconcile_transactions(directory: Path, *, container):
    for marker in sorted(directory.glob("time_audit_*.dump.transaction-*")):
        _reconcile_transaction(marker, container=container)


@contextmanager
def _directory_lock(directory: Path):
    # The OS releases this byte-range lock when a process exits, including a
    # crash. It covers reconciliation, export, verification and retention.
    with (directory / ".timeaudit-backup.lock").open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("backup_already_running") from None
        yield


def _completed_manifest_matches(path: Path):
    manifest = path.with_suffix(path.suffix + ".json")
    try:
        if not _regular_owned_file(path) or not _regular_owned_file(manifest):
            return False
        if manifest.stat().st_size > 65536:
            return False
        meta = json.loads(manifest.read_text(encoding="utf-8"))
        info = path.stat()
        return (
            isinstance(meta, dict)
            and meta.get("schema") == "timeaudit.backup-manifest.v1"
            and meta.get("bytes") == info.st_size
            and meta.get("mtime_ns") == info.st_mtime_ns
            and isinstance(meta.get("sha256"), str)
            and re.fullmatch(r"[a-f0-9]{64}", meta["sha256"]) is not None
            and meta.get("archive_list_verified") is True
            and isinstance(meta.get("catalog_entries"), int)
            and meta["catalog_entries"] > 0
        )
    except (OSError, ValueError, RuntimeError):
        return False


def backup(directory: Path, *, container="audit-postgres", db_user="leyang", db_name="time_audit", keep_archives=2):
    if not all(IDENTIFIER.fullmatch(v) for v in (container, db_user, db_name)) or not 1 <= keep_archives <= 3650:
        raise ValueError("invalid_backup_parameters")
    with failure_stage("backup_directory"):
        directory.mkdir(parents=True, exist_ok=True)
    with failure_stage("backup_lock"), _directory_lock(directory):
        return _backup_locked(directory, container=container, db_user=db_user, db_name=db_name, keep_archives=keep_archives)


def _backup_locked(directory: Path, *, container, db_user, db_name, keep_archives):
    with failure_stage("export_overlap_check"):
        processes = _docker_query([docker_path(), "top", container, "-eo", "pid,comm"]).decode("utf-8").splitlines()
        if any(row.split()[-1] == "pg_dump" for row in processes[1:] if row.split()):
            raise BackupCommandError("backup_already_running", "export_overlap_check", detail="pg_dump is still running in target container; export skipped")
    with failure_stage("transaction_recovery"):
        _reconcile_transactions(directory, container=container)
    filename = "time_audit_" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6] + ".dump"
    final = directory / filename
    partial = final.with_suffix(final.suffix + ".partial")
    transaction_id = uuid.uuid4().hex
    marker = final.with_name(final.name + ".transaction-" + transaction_id)
    if final.exists() or partial.exists() or final.with_suffix(final.suffix + ".json").exists():
        raise RuntimeError("backup_candidate_collision")
    with failure_stage("candidate_create"):
        stream = marker.open("xb")
    try:
        with failure_stage("archive_export"), stream:
            os.link(marker, partial)
            # Faster zlib compression keeps the same pg_restore format and costs less CPU on busy hosts.
            # Bound pg_dump inside Docker: terminating the Windows client alone can leave it running.
            command([docker_path(), "exec", container, "timeout", "-k", str(PG_DUMP_SHUTDOWN_SECONDS),
                     str(PG_DUMP_BUDGET_SECONDS), "pg_dump", "-U", db_user, "-d", db_name, "-Fc", "-Z", "1"],
                    timeout=PG_DUMP_HOST_BUDGET_SECONDS, stdout=stream)
            stream.flush()
            os.fsync(stream.fileno())
        result = verify(partial, container=container)
        with failure_stage("archive_publish"):
            os.rename(partial, final)
        with failure_stage("manifest_publish"):
            atomic_json(final.with_suffix(final.suffix + ".json"), result, temporary_id=transaction_id)
    except BaseException as original_error:
        try:
            with failure_stage("transaction_cleanup"):
                _reconcile_transaction(marker, container=container)
        except (RuntimeError, ValueError, OSError) as cleanup_error:
            cleanup_error.original_error = original_error
            raise
        stage = getattr(original_error, 'stage', 'archive_export')
        warning = disk_space_warning(original_error, filename, stage) or file_warning(original_error, filename, stage)
        if (warning is None and isinstance(original_error, BackupCommandError) and stage == 'pg_dump'
                and re.search(r'(?:stdout|standard output).*(?:not enough space|no space left|disk is full)', original_error.detail, re.I)):
            warning = {'relative_path': filename, 'reason': 'insufficient_destination_space', 'error_code': None, 'stage': stage}
        if warning:
            return {'mode': 'backup', 'status': 'failed', 'reason': warning['reason'], 'stage': stage, 'file_warnings': [warning],
                    'current_data_copied': False, 'completed_archives_preserved': True}
        raise
    with failure_stage("transaction_marker_cleanup"):
        marker.unlink()
    removed = 0
    # Only this tool's old, verified pairs are eligible for retention.
    with failure_stage("retention"):
        completed = sorted(
            (p for p in directory.glob("time_audit_*.dump") if NAME.fullmatch(p.name) and _completed_manifest_matches(p)),
            key=lambda p: p.stat().st_mtime, reverse=True,
        )
        for path in completed[keep_archives:]:
            path.unlink()
            path.with_suffix(path.suffix + ".json").unlink()
            removed += 1
    return {"mode": "backup", "status": "pass", "archive": final.name, "bytes": result["bytes"], "archive_list_verified": True, "sha256_recorded": True, "removed_verified_pairs": removed}


def restore_check(path: Path, *, container="audit-postgres"):
    if __package__:
        from .timeaudit_restore_check import start
    else:
        from timeaudit_restore_check import start
    return start(path, container=container)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("backup", "verify", "restore-check", "restore-status", "finish-restore"))
    parser.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUP_DIR)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--container", default="audit-postgres")
    parser.add_argument("--db-user", default="leyang")
    parser.add_argument("--db-name", default="time_audit")
    parser.add_argument("--keep-archives", type=int, default=2)
    parser.add_argument("--record", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.mode == "backup":
            value = backup(args.backup_dir, container=args.container, db_user=args.db_user, db_name=args.db_name, keep_archives=args.keep_archives)
        elif args.mode in {"restore-status", "finish-restore"}:
            if __package__:
                from .timeaudit_restore_check import status, finish
            else:
                from timeaudit_restore_check import status, finish
            value = status() if args.mode == "restore-status" else finish()
        else:
            path = args.archive
            if path is None:
                paths = [p for p in args.backup_dir.glob("time_audit_*.dump") if NAME.fullmatch(p.name)]
                if not paths:
                    raise RuntimeError("no_completed_archive")
                path = max(paths, key=lambda p: p.stat().st_mtime)
            if args.mode == "verify":
                verified = verify(path, container=args.container, record=args.record)
                value = {"status": "pass", "archive_list_verified": True, "sha256_verified": True, "bytes": verified["bytes"], "catalog_entries": verified["catalog_entries"], "manifest_recorded": args.record, "full_restore_verified": verified["restore_check_verified"]}
            else:
                value = restore_check(path, container=args.container)
        print(json.dumps(value, ensure_ascii=True, separators=(",", ":")))
        return 1 if value.get("status") == "failed" else 0
    except (RuntimeError, ValueError, OSError) as exc:
        original_error = getattr(exc, "original_error", exc)
        filename = getattr(original_error, "filename", None)
        if args.mode == "backup" and original_error is exc and filename:
            path = Path(filename).absolute()
            root = args.backup_dir.absolute()
            if path.is_relative_to(root) and root.is_dir():
                stage = getattr(original_error, "stage", "archive_copy")
                warning = disk_space_warning(original_error, path.relative_to(root), stage) or file_warning(original_error, path.relative_to(root), stage)
                if warning is not None:
                    print(json.dumps({"mode": "backup", "status": "failed", "reason": warning["reason"], "stage": stage, "file_warnings": [warning],
                                      "current_data_copied": False, "completed_archives_preserved": True,
                                      "verification_scope": "previous_completed_archives_only"}))
                    return 1
        busy = str(exc) == "backup_already_running"
        value = {"status": "busy" if busy else "failed", "mode": args.mode, **failure_details(original_error, args.mode), "completed_archives_preserved": getattr(original_error, "stage", None) != "retention"}
        if original_error is not exc:
            value["cleanup_failure"] = failure_details(exc, args.mode)
        print(json.dumps(value))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
