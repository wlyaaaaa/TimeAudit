"""Small, dependency-free helpers shared by the collector and its watchdog tests."""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
from typing import Iterable


ROOT = Path(__file__).resolve().parent
HEARTBEAT_FILE = ROOT / "log" / "telemetry_heartbeat"
BACKFILL_HEARTBEAT_FILE = ROOT / "log" / "telemetry_backfill_heartbeat"
LIFECYCLE_HEALTH_FILE = ROOT / "log" / "lifecycle_health.json"
LIFECYCLE_HEALTH_SCHEMA = "timeaudit.lifecycle-health.v1"


def bounded_backoff_seconds(
    attempt: int,
    base_seconds: int = 60,
    max_seconds: int = 300,
) -> int:
    """Return an exponential retry delay capped at a practical upper bound."""
    exponent = max(0, min(int(attempt) - 1, 30))
    return min(max_seconds, base_seconds * (2**exponent))


def _normalized_path(path: os.PathLike[str] | str) -> str:
    expanded = os.path.expandvars(os.path.expanduser(str(path).strip('"')))
    return os.path.normcase(os.path.abspath(expanded))


def command_line_targets_script(
    command_line: Iterable[str] | None,
    script_path: os.PathLike[str] | str,
) -> bool:
    """Return True only when a command-line argument is this exact script path."""
    target = _normalized_path(script_path)
    for argument in command_line or ():
        if argument and _normalized_path(argument) == target:
            return True
    return False


def write_telemetry_heartbeat(
    path: os.PathLike[str] | str = HEARTBEAT_FILE,
    *, sample_at=None,
) -> bool:
    """Record the committed sample time, even if the disk stalls."""
    observed = sample_at or datetime.datetime.now(datetime.timezone.utc)
    return _write_health_file(path, observed.isoformat() + "\n", observed)


def write_lifecycle_health(reason, path=LIFECYCLE_HEALTH_FILE, observed=None):
    return _write_health_file(path, json.dumps({
        "schema": LIFECYCLE_HEALTH_SCHEMA,
        "state": "degraded" if reason else "healthy",
        "reason": reason,
    }), observed)


def write_telemetry_result(stage, reason, backfill, log=HEARTBEAT_FILE.parent, *, failed=None):
    at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    result = (dict(failed, state="recovered", recovered_at=at) if failed
              else dict(state="error", detail=f"{stage}:{reason}", at=at))
    for name in ("telemetry", "telemetry_backfill") if backfill else ("telemetry",):
        _write_health_file(log / f"{name}_failure_lane3.json", json.dumps(result))
    return result


def _write_health_file(path, content, observed=None):
    target = Path(path)
    temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(content, encoding="ascii")
        if observed is not None:
            # The watchdog uses LastWriteTimeUtc; readers also use the body.
            timestamp = observed.timestamp()
            os.utime(temporary, (timestamp, timestamp))
        os.replace(temporary, target)
        return True
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        return False
