"""One-shot local evidence export. Run from TimeAudit with -m diagnostics.stutter_blackbox."""
import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import time

from db_config import local_dsn

OUTPUT = Path(__file__).resolve().parents[1] / "log" / "stutter-blackbox"
PENDING = Path(r"E:\Data\TimeAudit\PendingTelemetry")
START, END = "$1::timestamptz", "$2::timestamptz"
QUERIES = {
    "hardware": f"""
        SELECT timestamp, cpu_total_usage, cpu_package_temp, system_ram_usage_pct,
            system_commit_size_gb, system_hard_page_faults, pagefile_usage_pct,
            disk_max_latency_ms, disk_busy_pct, gpu_usage, gpu_core_temp, gpu_board_power,
            measurement_quality->'gpu_vram_mb' AS gpu_vram_mb,
            measurement_quality->'lhm_age_seconds' AS lhm_age_seconds,
            pcie_bus_utilization, measurement_quality->>'pcie_reason' AS pcie_reason,
            measurement_quality->'frame_source' AS frame_source,
            measurement_quality->>'game_frame_reject_reason' AS frame_reject_reason,
            fps_capture_status, fps_capture_detail,
            public.frame_rate(measurement_quality,average_fps,fps_capture_status,
                              current_fps,frametime_jitter) AS fps,
            CASE WHEN frametime_ms>0 AND fps_capture_status='active' THEN frametime_ms END AS frametime_ms
        FROM public.fact_system_hardware
        WHERE timestamp > {START} AND timestamp <= {END} ORDER BY timestamp""",
    "processes": f"""
        SELECT timestamp, os_pid, process_key, process_name, proc_cpu_usage, proc_ram_mb,
            proc_disk_read_rate_mb, proc_disk_write_rate_mb, proc_disk_iops,
            proc_gpu_usage, proc_vram_used_gb, proc_vram_shared_mb, is_not_responding
        FROM public.fact_process_activity LEFT JOIN public.dim_process_registry USING(process_key)
        WHERE timestamp > {START} AND timestamp <= {END} ORDER BY timestamp, os_pid""",
    "windows": f"""
        SELECT greatest(timestamp,{START}) AS start_at, least(end_timestamp,{END}) AS until_at,
            end_timestamp IS NULL AS open_at_read, os_pid, process_name, window_title
        FROM public.fact_process_context LEFT JOIN public.dim_process_registry USING(process_key)
        WHERE timestamp >= {START} - interval '1 day' AND timestamp <= {END}
          AND is_foreground=1 AND (end_timestamp IS NULL OR end_timestamp > {START})
        ORDER BY timestamp""",
    "hang_probes": f"""
        SELECT slot_at, sample_at, finished_at, reason FROM public.fact_window_hang_probe
        WHERE slot_at >= {START} - interval '3 seconds' AND slot_at <= {END}
          AND sample_at > {START} AND sample_at <= {END} ORDER BY sample_at""",
}


async def read_sources(report, start, end):
    # The shared interactive reader gives up after a one-second connect, even during a stall.
    try:
        import asyncpg
        db = await asyncpg.connect(local_dsn(), timeout=25, command_timeout=10, server_settings={
            "default_transaction_read_only": "on", "timezone": "Asia/Shanghai",
            "statement_timeout": "5000", "lock_timeout": "1000", "application_name": "stutter_blackbox"})
    except Exception as exc:
        report.update(dict.fromkeys(QUERIES))
        report["missing"].update(dict.fromkeys(QUERIES, getattr(exc, "sqlstate", None) or type(exc).__name__))
        return
    try:
        await read_tables(db, report, start, end)
    finally:
        try:
            await db.close(timeout=1)
        except (OSError, TimeoutError):
            db.terminate()


async def read_tables(db, report, start, end):
    for key, sql in QUERIES.items():
        try:
            rows = await db.fetch(f"SELECT row_to_json(s) FROM ({sql}) s", start, end)
            report[key] = [json.loads(row[0]) for row in rows] if rows else None
            if not rows:
                report["missing"][key] = "no_samples"
        except Exception as exc:
            report[key] = None
            report["missing"][key] = getattr(exc, "sqlstate", None) or type(exc).__name__


def pending_evidence(start, end):
    # Read only published files. Constructing PendingTelemetry would take ownership.
    lo, hi = (at.strftime("%Y%m%dT%H%M%S%f") for at in (start, end))
    for path in sorted(PENDING.glob("*.json")):
        if not lo < path.name.split("-")[0] <= hi:
            continue
        try:
            kind, stamp, data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # A committed batch may disappear between enumeration and read.
        if kind == "activity":
            fields = "os_pid name cpu gpu ram_mb vram_gb r_rate w_rate iops is_not_responding hang_probe".split()
            data = [{k: p[k] for k in fields if k in p} for p in data]
        elif kind == "context":
            data = [{k: p[k] for k in ("os_pid", "window_title", "timestamp", "end_timestamp") if k in p}
                    for group in data for p in group]
        elif kind == "hardware":
            data["fps"] = (data.get("measurement_quality") or {}).get("game_displayed_fps")
            data["frametime_ms"] = data.get("frametime_ms") or None
            for key in ("current_fps", "average_fps", "one_percent_low_fps", "frametime_jitter"):
                data.pop(key, None)
        else:
            continue
        yield dict(kind=kind, timestamp=stamp, data=data)


def capture(end, seconds, source):
    start = end - timedelta(seconds=seconds)
    report = dict(source=source, triggered_at=end.isoformat(), start_exclusive=start.isoformat(),
                  window_seconds=seconds, missing={}, null_meaning="该拍原始记录缺测，未补零")
    report["pending"] = list(pending_evidence(start, end))
    asyncio.run(read_sources(report, start, end))
    report["coverage"] = {}
    for key, field in (("hardware", "timestamp"), ("processes", "timestamp"), ("hang_probes", "sample_at")):
        ticks = sorted({datetime.fromisoformat(r[field]) for r in report[key] or ()})
        report["coverage"][key] = dict(
            samples=len(ticks), first=ticks[0].isoformat(), last=ticks[-1].isoformat(),
            tail_seconds=(end-ticks[-1]).total_seconds(),
            max_interval_seconds=max(((b-a).total_seconds() for a, b in zip(ticks, ticks[1:])), default=None)
        ) if ticks else None
    for row in report["hardware"] or ():
        if row["gpu_vram_mb"] is None:
            row["vram_reason"] = "no_fresh_recorded_gpu_memory_sensor"
        if row["fps"] is None or row["frametime_ms"] is None:
            row["frame_missing_reason"] = (row["frame_reject_reason"]
                                           or (row["fps_capture_detail"] if row["fps_capture_status"] != "active" else None)
                                           or "no_valid_frame_sample")
    hangs = [p for p in report["processes"] or () if p["is_not_responding"] == 1]
    good = {int(datetime.fromisoformat(p["slot_at"]).timestamp()) for p in report["hang_probes"] or () if not p["reason"]}
    report["unverified_slots_utc"] = [t for t in range(int(start.timestamp()//3)*3, int(end.timestamp())+1, 3)
                                      if t not in good and start.timestamp() <= t and t+3 <= end.timestamp()]
    if not good or report["unverified_slots_utc"] or report["processes"] is None:
        report["missing"]["unresponsive"] = "incomplete_window_scans_or_processes"
    report["unresponsive"] = hangs or (None if "unresponsive" in report["missing"] else [])
    return report


def snapshots(directory):
    return sorted(directory.glob("stutter-????????T??????.??????Z.json"), reverse=True)


def save(report, directory):
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromisoformat(report["triggered_at"]).astimezone(timezone.utc)
    path = directory / stamp.strftime("stutter-%Y%m%dT%H%M%S.%fZ.json")
    temp = path.with_suffix(".tmp")
    try:
        temp.write_text(json.dumps(report, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    for old in snapshots(directory)[30:]:
        old.unlink(missing_ok=True)
    return path


def main():
    parser = argparse.ArgumentParser(description="保存最近两分钟卡顿现场")
    parser.add_argument("--window-seconds", type=int, default=120)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    parser.add_argument("--latest", action="store_true", help="只读最近一份")
    parser.add_argument("--filetime", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.latest:
        files = snapshots(args.output_dir)
        if not files:
            parser.error("还没有快照")
        print(files[0].read_text(encoding="utf-8"))
        return
    if not 1 <= args.window_seconds <= 600:
        parser.error("窗口为 1 到 600 秒")
    end = (datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=args.filetime // 10)
           if args.filetime else datetime.now(timezone.utc))
    report = capture(end, args.window_seconds, "Ctrl+Win+B" if args.filetime else "cli")
    path = save(report, args.output_dir)
    if not args.filetime:
        print(path)
        if report["missing"]:
            print(json.dumps(report["missing"], ensure_ascii=False), file=sys.stderr)
        if not any(report[k] for k in QUERIES):
            raise SystemExit(1)
        return
    # A stall can delay commits. Keep the first copy available while waiting for backfill.
    if (report["coverage"]["hardware"] or {}).get("tail_seconds", 120) > 4:
        heartbeat = OUTPUT.parent / "telemetry_heartbeat"
        for _ in range(60):
            time.sleep(3)
            if not path.exists():
                return
            try:
                if datetime.fromisoformat(heartbeat.read_text().strip()) >= end:
                    break
            except (ValueError, OSError):
                pass
        updated = capture(end, args.window_seconds, report["source"])
        if all(len(updated[k] or ()) >= len(report[k] or ()) for k in QUERIES):
            updated["pending"] = report["pending"] or updated["pending"]
            save(updated, args.output_dir)


if __name__ == "__main__":
    main()
