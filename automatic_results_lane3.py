"""Payload-free operation results for the TimeAudit live project."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

LOG = Path(__file__).resolve().parent / "log"
PENDING = Path(r"E:\Data\TimeAudit\PendingTelemetry")
BEIJING = timezone(timedelta(hours=8))

def read(path, parse):
    try:
        return parse(path.read_text(encoding="utf-8-sig").strip())
    except (OSError, ValueError):
        return None

def write_result(log, name):
    success = read(log / f"{name}_heartbeat", datetime.fromisoformat)
    failure = read(log / f"{name}_failure_lane3.json", json.loads)
    if failure:
        failure["detail"] = "写不进去" if name == "telemetry" else "程序没记下原因"
        failed_at = datetime.fromisoformat(failure["at"])
        if failure["state"] == "recovered":
            if failed_at.astimezone(BEIJING).date() == datetime.now(BEIJING).date(): return failure
            success = max(filter(None, (success, datetime.fromisoformat(failure["recovered_at"]))))
        elif success is None or failed_at >= success:
            return failure
    return dict(state="ok", at=success.isoformat()) if success else dict(state="missing", detail="一条结果都没记下")

def automatic_results(log=LOG, pending=PENDING):
    ingester = read(log / "ingester_heartbeat.json", json.loads) or {}
    watchdog = read(log / "watchdog_outcome.json", json.loads) or {}
    results = {"21": write_result(log, "telemetry"), "22": dict(state="missing", detail="一条结果都没记下"),
               "23": dict(state="missing", detail="等下一轮 · 刚开始记结果" if watchdog else "一条结果都没记下"),
               "24": write_result(log, "telemetry_backfill")}
    if ingester.get("schema") == "timeaudit.ingester-heartbeat.v1":
        at = datetime.fromtimestamp(ingester["updated_at_unix_ms"] / 1000, timezone.utc).isoformat()
        results["22"] = dict(state="ok" if ingester["state"] == "healthy" else "error", at=at,
                             pending_count=ingester["pending_files"])
        if results["22"]["state"] == "error":
            results["22"]["detail"] = f"还有 {ingester['pending_files']} 份没入库" if ingester["pending_files"] else "程序没记下原因"
    if grafana := watchdog.get("grafana"):
        paused = "paused_on_demand" in (grafana["status"], grafana.get("reason"))
        results["23"] = dict(state="ok" if paused or grafana["status"] == "healthy" else "error", at=grafana["at"])
        if paused:
            results["23"].update(reason="paused_on_demand", detail="已为省内存按需停用")
        elif results["23"]["state"] == "error":
            results["23"]["detail"] = "打不开"
    try:
        count = sum(p.is_file() and p.suffix == ".json" for p in pending.iterdir())
        results["24"]["pending_count"] = count
        if count and results["24"]["state"] == "error": results["24"]["detail"] = f"有 {count} 份没补进去"
    except OSError:
        pass
    return results
