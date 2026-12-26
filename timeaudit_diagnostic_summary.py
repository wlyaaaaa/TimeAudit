"""Fast, bounded and payload-free historical evidence for PC diagnosis.

This provider is deliberately independent from Grafana and database passwords.
It performs one aggregate-only query through the existing PostgreSQL container
and returns a small versioned JSON document.  It never starts or repairs any
TimeAudit component.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import shutil
import subprocess
import time
from typing import Any
if __package__:
    from .diagnostic_validation import validate_aggregate
else:
    from diagnostic_validation import validate_aggregate


UTC = dt.timezone.utc
SCHEMA = "timeaudit.diagnostic-summary.v1"
OWNER_REF = "timeaudit:diagnostic-history"
DEFAULT_LOOKBACK_HOURS = 24
LIVE_WINDOW = dt.timedelta(hours=24)
MAX_WINDOW_HOURS = 168
MAX_CLOCK_SKEW_SECONDS = 300
FRESHNESS_SECONDS = 60
QUERY_TIMEOUT_SECONDS = 14
MAX_OUTPUT_BYTES = 1_048_576
CONTAINER_NAME = "audit-postgres"
AGGREGATE_FIELDS = frozenset("""main_cpu_core_pct_avg main_cpu_core_pct_max main_working_set_mib_max hardware_sample_count distinct_sample_seconds rapid_sample_count collector_instance_count cpu_temp_missing_samples cpu_power_missing_samples gpu_hotspot_missing_samples disk_missing_samples legacy_quality_samples fps_state_counts first_sample_utc last_sample_utc max_internal_gap_seconds cpu_usage_avg_pct cpu_usage_max_pct cpu_temp_avg_c cpu_temp_max_c cpu_power_avg_w cpu_power_max_w gpu_usage_avg_pct gpu_usage_max_pct gpu_temp_avg_c gpu_temp_max_c gpu_hotspot_max_c gpu_power_avg_w gpu_power_max_w ram_usage_avg_pct ram_usage_max_pct disk_latency_avg_ms disk_latency_p95_ms disk_latency_max_ms network_ping_avg_ms network_ping_max_ms packet_loss_samples fps_positive_sample_count fps_sample_count fps_estimated_samples fps_rejected_samples fps_covered_seconds fps_frame_count fps_avg fps_min fps_one_percent_low_avg frametime_p95_ms frametime_max_ms frametime_spike_samples
    occupied_slot_count cpu_valid_samples ram_valid_samples disk_busy_valid_samples disk_full_load_samples
    disk_busy_avg_pct disk_busy_max_pct commit_valid_samples commit_max_gib pagefile_valid_samples pagefile_max_pct
    hard_page_valid_samples hard_page_max_per_sec
    cpu_full_load_samples cpu_thermal_samples gpu_thermal_samples memory_pressure_samples storage_latency_samples telemetry_out_of_bounds_samples state_event_count collection_gap_seconds active_seconds idle_seconds display_off_seconds lock_seconds sleep_seconds foreground_hung_seconds capture_unknown_seconds summed_state_seconds recorded_coverage_seconds requested_window_seconds uncovered_seconds cross_state_overlap_seconds""".split())

STATE_NAMES = {
    "System_CollectionGap": "collection_gap", "System_Sleep": "sleep",
    "System_DisplayOff": "display_off", "System_LockScreen": "lock",
    "LockApp.exe": "lock", "LogonUI.exe": "lock",
    "System_Idle": "physical_idle", "Idle": "no_foreground_response",
    "System_Hung": "foreground_hung", "Unknown": "capture_unknown",
}
DIAGNOSTIC_STATE_ALIASES = {"physical_idle": "idle", "no_foreground_response": "idle"}
ACTIVITY_STATE_SQL = "\n      ".join(
    f"WHEN '{name}' THEN '{DIAGNOSTIC_STATE_ALIASES.get(state, state)}'"
    for name, state in STATE_NAMES.items()
)


def parse_utc(value: str) -> dt.datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError("timestamp_timezone_required")
    return parsed.astimezone(UTC)


def format_utc(value: dt.datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )


FRAME_RATE_SQL = """public.frame_rate(h.measurement_quality, h.average_fps, h.fps_capture_status,
                    h.current_fps, h.frametime_jitter)"""

VALID_FRAME_SQL = """CASE WHEN h.current_fps BETWEEN 0.5 AND 1000 THEN
      ((h.fps_capture_detail = 'rtss_shared_memory_frame'
          AND h.measurement_quality->>'fps_current_semantics' = 'latest_frame_reciprocal')
       OR h.average_fps BETWEEN 0.5 AND 1000 OR h.average_fps IS NULL OR h.average_fps = 0)
      AND (h.fps_capture_status = 'active' OR h.fps_capture_status IS NULL)
      AND h.frametime_ms BETWEEN 0.5 AND 2000
      AND ((h.fps_capture_detail = 'rtss_shared_memory_frame' AND h.measurement_quality IS NULL)
           OR ABS(h.frametime_ms - 1000.0 / h.current_fps)
              <= GREATEST(3.0, (1000.0 / h.current_fps) * 0.35))
    ELSE false END"""


LIVE_FIELDS = frozenset("""main_working_set_mib_max hardware_sample_count distinct_sample_seconds
    first_sample_utc last_sample_utc max_internal_gap_seconds collection_gap_seconds
    requested_window_seconds uncovered_seconds""".split())
LIVE_PG_TIMEOUTS = ("57014: canceling statement due to statement timeout",
                    "55P03: canceling statement due to lock timeout")


def _hardware_sql(live: bool) -> str:
    if live:
        return """
hardware_gaps AS (
  SELECT h."timestamp",
         CASE WHEN jsonb_typeof(h.measurement_quality->'main_working_set_mib') = 'number'
              THEN (h.measurement_quality->>'main_working_set_mib')::double precision END AS memory_mib,
         EXTRACT(EPOCH FROM (h."timestamp" - LAG(h."timestamp") OVER (ORDER BY h."timestamp"))) AS gap_seconds
  FROM public.fact_system_hardware h, bounds b
  WHERE h."timestamp" > b.t_from AND h."timestamp" <= b.t_to
),
hardware_summary AS (
  SELECT MAX(memory_mib) AS main_working_set_mib_max,
         COUNT(*)::bigint AS hardware_sample_count,
         COUNT(DISTINCT date_trunc('second', "timestamp"))::bigint AS distinct_sample_seconds,
         MIN("timestamp")::text AS first_sample_utc, MAX("timestamp")::text AS last_sample_utc,
         ROUND(COALESCE(MAX(gap_seconds), 0)::numeric, 3) AS max_internal_gap_seconds
  FROM hardware_gaps
),
"""
    return r"""
hardware_raw AS (
  SELECT
    h."timestamp", h.current_fps,
    h.one_percent_low_fps, h.frametime_ms,
    h.cpu_total_usage, h.cpu_package_temp, h.cpu_package_power,
    h.system_dpc_latency, h.gpu_usage, h.gpu_core_temp,
    h.gpu_hotspot_temp, h.gpu_board_power, h.system_ram_usage_pct,
    h.disk_busy_pct, NULLIF(h.system_commit_size_gb, 0) AS commit_gib,
    h.pagefile_usage_pct, h.system_hard_page_faults,
    h.disk_max_latency_ms, h.network_ping_ms, h.is_packet_loss,
    h.fps_capture_status, h.collector_instance_id,
    h.measurement_quality IS NULL AS legacy,
    h.measurement_quality ? 'game_frame_reject_reason' AS rejected,
    CASE WHEN jsonb_typeof(h.measurement_quality->'main_cpu_core_pct') = 'number'
         THEN (h.measurement_quality->>'main_cpu_core_pct')::float8 END AS main_cpu,
    CASE WHEN jsonb_typeof(h.measurement_quality->'main_working_set_mib') = 'number'
         THEN (h.measurement_quality->>'main_working_set_mib')::float8 END AS memory_mib,
    CASE WHEN h.fps_capture_status='active' THEN
      public.frame_evidence(h.timestamp,h.measurement_quality,h.fps_capture_status) END AS batch,
    public.frame_window(h.measurement_quality,h.average_fps,h.fps_capture_status,h.current_fps,h.frametime_jitter) AS estimate,
    ({valid_frame}) OR (h.fps_capture_status='active' AND h.fps_capture_detail IN
       ('rtss_shared_memory_frame','presentmon_foreground_frame') AND h.frametime_ms BETWEEN 0.1 AND 2000
       AND abs(h.frametime_ms-1000.0/nullif(h.current_fps,0))<0.001) AS valid_frame
  FROM public.fact_system_hardware h, bounds b
  WHERE h."timestamp" > b.t_from AND h."timestamp" <= b.t_to
  OFFSET 0
),
hardware_windows AS (
  -- Project before either sort. frame_evidence already validates durations
  -- and supplies the endpoints for recovered submission counts.
  SELECT "timestamp", current_fps, one_percent_low_fps, frametime_ms,
         cpu_total_usage, cpu_package_temp, cpu_package_power, system_dpc_latency,
         gpu_usage, gpu_core_temp, gpu_hotspot_temp, gpu_board_power, system_ram_usage_pct,
         disk_busy_pct, commit_gib, pagefile_usage_pct, system_hard_page_faults,
         disk_max_latency_ms, network_ping_ms, is_packet_loss, fps_capture_status,
         collector_instance_id, legacy, main_cpu, memory_mib, estimate, valid_frame,
         rejected OR (batch ? 'timing_reject_reason') AS timing_rejected,
         (batch->>'start')::timestamptz AS a, (batch->>'end')::timestamptz AS z,
         (batch->>'frame_count')::bigint AS frames, (batch->>'seconds')::float8 AS seconds
  FROM hardware_raw h
  OFFSET 0
),
ordered_samples AS (
  SELECT w.*, "timestamp" - lag("timestamp") OVER (ORDER BY "timestamp") AS sample_gap
  FROM hardware_windows w
),
hardware AS (
  SELECT assessed.*, CASE WHEN taken IS NOT NULL THEN frames / duration
                 WHEN frames IS NULL THEN estimate END AS rate
  FROM (
    SELECT w.*, coalesce(seconds, extract(epoch FROM z-a)::float8) AS duration,
           CASE WHEN a>=t_from AND z<=t_to THEN
             (public.frame_take(a,z) FILTER (WHERE a>=t_from AND z<=t_to)
              OVER (ORDER BY a,z,timestamp ROWS UNBOUNDED PRECEDING))[2] END AS taken
    FROM ordered_samples w, bounds b
  ) assessed
  OFFSET 0
),
hardware_summary AS (
  SELECT
    COUNT(*) FILTER (WHERE sample_gap < INTERVAL '0.8 seconds') AS rapid_sample_count,
    ROUND(COALESCE(EXTRACT(EPOCH FROM MAX(sample_gap)), 0), 3) AS max_internal_gap_seconds,
    AVG(main_cpu) AS main_cpu_core_pct_avg,
    MAX(main_cpu) AS main_cpu_core_pct_max,
    MAX(memory_mib) AS main_working_set_mib_max,
    COUNT(*)::bigint AS hardware_sample_count,
    COUNT(DISTINCT date_trunc('second', "timestamp"))::bigint AS distinct_sample_seconds,
    COUNT(DISTINCT ceil(extract(epoch FROM ("timestamp" - (SELECT t_from FROM bounds))))::int)
      AS occupied_slot_count,
    COUNT(DISTINCT collector_instance_id)::bigint AS collector_instance_count,
    COUNT(*) FILTER (WHERE cpu_package_temp IS NULL)::bigint AS cpu_temp_missing_samples,
    COUNT(*) FILTER (WHERE cpu_package_power IS NULL)::bigint AS cpu_power_missing_samples,
    COUNT(*) FILTER (WHERE gpu_hotspot_temp IS NULL)::bigint AS gpu_hotspot_missing_samples,
    COUNT(*) FILTER (WHERE disk_max_latency_ms IS NULL)::bigint AS disk_missing_samples,
    COUNT(*) FILTER (WHERE legacy)::bigint AS legacy_quality_samples,
    MIN("timestamp")::text AS first_sample_utc,
    MAX("timestamp")::text AS last_sample_utc,

    ROUND(AVG(cpu_total_usage)::numeric, 3) AS cpu_usage_avg_pct,
    ROUND(MAX(cpu_total_usage)::numeric, 3) AS cpu_usage_max_pct,
    ROUND(AVG(cpu_package_temp)::numeric, 3) AS cpu_temp_avg_c,
    ROUND(MAX(cpu_package_temp)::numeric, 3) AS cpu_temp_max_c,
    ROUND(AVG(cpu_package_power)::numeric, 3) AS cpu_power_avg_w,
    ROUND(MAX(cpu_package_power)::numeric, 3) AS cpu_power_max_w,

    ROUND(AVG(gpu_usage)::numeric, 3) AS gpu_usage_avg_pct,
    ROUND(MAX(gpu_usage)::numeric, 3) AS gpu_usage_max_pct,
    ROUND(AVG(gpu_core_temp)::numeric, 3) AS gpu_temp_avg_c,
    ROUND(MAX(gpu_core_temp)::numeric, 3) AS gpu_temp_max_c,
    ROUND(MAX(gpu_hotspot_temp)::numeric, 3) AS gpu_hotspot_max_c,
    ROUND(AVG(gpu_board_power)::numeric, 3) AS gpu_power_avg_w,
    ROUND(MAX(gpu_board_power)::numeric, 3) AS gpu_power_max_w,

    ROUND(AVG(system_ram_usage_pct)::numeric, 3) AS ram_usage_avg_pct,
    ROUND(MAX(system_ram_usage_pct)::numeric, 3) AS ram_usage_max_pct,
    COUNT(*) FILTER (WHERE cpu_total_usage BETWEEN 0 AND 100) AS cpu_valid_samples,
    COUNT(*) FILTER (WHERE system_ram_usage_pct BETWEEN 0 AND 100) AS ram_valid_samples,
    COUNT(disk_busy_pct) AS disk_busy_valid_samples,
    COUNT(*) FILTER (WHERE disk_busy_pct = 100) AS disk_full_load_samples,
    AVG(disk_busy_pct) AS disk_busy_avg_pct, MAX(disk_busy_pct) AS disk_busy_max_pct,
    COUNT(commit_gib) AS commit_valid_samples, MAX(commit_gib) AS commit_max_gib,
    COUNT(pagefile_usage_pct) AS pagefile_valid_samples, MAX(pagefile_usage_pct) AS pagefile_max_pct,
    COUNT(system_hard_page_faults) AS hard_page_valid_samples, MAX(system_hard_page_faults) AS hard_page_max_per_sec,
    ROUND(AVG(disk_max_latency_ms)::numeric, 3) AS disk_latency_avg_ms,
    ROUND((percentile_cont(0.95) WITHIN GROUP (
      ORDER BY disk_max_latency_ms
    ))::numeric, 3) AS disk_latency_p95_ms,
    ROUND(MAX(disk_max_latency_ms)::numeric, 3) AS disk_latency_max_ms,
    ROUND(AVG(network_ping_ms)::numeric, 3) AS network_ping_avg_ms,
    MAX(network_ping_ms)::bigint AS network_ping_max_ms,
    COUNT(*) FILTER (WHERE is_packet_loss = 1)::bigint AS packet_loss_samples,

    COUNT(*) FILTER (WHERE current_fps > 0 OR rate > 0)::bigint AS fps_positive_sample_count,
    COUNT(rate) AS fps_sample_count,
    COUNT(rate) FILTER (WHERE frames IS NULL) AS fps_estimated_samples,
    COUNT(*) FILTER (WHERE current_fps>0 AND rate IS NULL) AS fps_rejected_samples,
    SUM(duration) FILTER (WHERE taken IS NOT NULL) AS fps_covered_seconds,
    SUM(frames) FILTER (WHERE taken IS NOT NULL) AS fps_frame_count,
    COALESCE(SUM(frames) FILTER (WHERE taken IS NOT NULL)
          / SUM(duration) FILTER (WHERE taken IS NOT NULL),AVG(estimate)) AS fps_avg,
    MIN(rate) AS fps_min,
    ROUND(AVG(one_percent_low_fps) FILTER (
      WHERE valid_frame AND NOT coalesce(timing_rejected,false)
        AND frames IS DISTINCT FROM 0 AND one_percent_low_fps BETWEEN 0.1 AND 1000
    )::numeric, 3) AS fps_one_percent_low_avg,
    ROUND((percentile_cont(0.95) WITHIN GROUP (ORDER BY frametime_ms)
      FILTER (WHERE valid_frame))::numeric, 3) AS frametime_p95_ms,
    ROUND(MAX(frametime_ms) FILTER (WHERE valid_frame)::numeric, 3) AS frametime_max_ms,
    COUNT(*) FILTER (WHERE valid_frame AND frametime_ms >= 50)::bigint AS frametime_spike_samples,
    jsonb_strip_nulls(jsonb_build_object(
      'active', NULLIF(COUNT(*) FILTER (WHERE fps_capture_status = 'active'), 0),
      'gated_idle', NULLIF(COUNT(*) FILTER (WHERE fps_capture_status = 'gated_idle'), 0),
      'starting', NULLIF(COUNT(*) FILTER (WHERE fps_capture_status = 'starting'), 0),
      'waiting_frames', NULLIF(COUNT(*) FILTER (WHERE fps_capture_status = 'waiting_frames'), 0),
      'error', NULLIF(COUNT(*) FILTER (WHERE fps_capture_status = 'error'), 0),
      'source_unavailable', NULLIF(COUNT(*) FILTER (WHERE fps_capture_status = 'source_unavailable'), 0),
      'legacy_missing', NULLIF(COUNT(*) FILTER (WHERE fps_capture_status IS NULL), 0),
      'unknown', NULLIF(COUNT(*) FILTER (WHERE fps_capture_status IS NOT NULL AND fps_capture_status NOT IN
        ('active','gated_idle','starting','waiting_frames','error','source_unavailable')), 0)
    )) AS fps_state_counts,

    COUNT(*) FILTER (WHERE cpu_total_usage = 100) AS cpu_full_load_samples,
    COUNT(*) FILTER (
      WHERE cpu_package_temp >= 95 AND cpu_package_temp <= 120
    )::bigint AS cpu_thermal_samples,
    COUNT(*) FILTER (
      WHERE (gpu_core_temp >= 90 AND gpu_core_temp <= 120)
         OR (gpu_hotspot_temp >= 105 AND gpu_hotspot_temp <= 130)
    )::bigint AS gpu_thermal_samples,
    COUNT(*) FILTER (
      WHERE system_ram_usage_pct >= 95 AND system_ram_usage_pct <= 100
    )::bigint AS memory_pressure_samples,
    COUNT(*) FILTER (
      WHERE disk_max_latency_ms >= 1000 AND disk_max_latency_ms <= 600000
    )::bigint AS storage_latency_samples,
    COUNT(*) FILTER (
      WHERE cpu_total_usage < 0 OR cpu_total_usage > 100
         OR gpu_usage < 0 OR gpu_usage > 100
         OR system_ram_usage_pct < 0 OR system_ram_usage_pct > 100
         OR cpu_package_temp < 0 OR cpu_package_temp > 120
         OR gpu_core_temp < 0 OR gpu_core_temp > 120
         OR cpu_package_power < 0 OR gpu_board_power < 0
         OR disk_max_latency_ms < 0 OR system_dpc_latency < 0
    )::bigint AS telemetry_out_of_bounds_samples
  FROM hardware
),
""".replace("{valid_frame}", VALID_FRAME_SQL)


def build_aggregate_sql(*, live: bool = False) -> str:
    """Use the same bounds and interval unions for both projections."""
    columns = "s.collection_gap_seconds" if live else "s.*,\n         c.recorded_coverage_seconds"
    overlap = "" if live else """,
         GREATEST(
           s.summed_state_seconds - c.recorded_coverage_seconds,
           0
         )::bigint AS cross_state_overlap_seconds"""
    return f"""
WITH bounds AS NOT MATERIALIZED (
  SELECT :'after_utc'::timestamptz AS t_from,
         :'until_utc'::timestamptz AS t_to
),{_hardware_sql(live).rstrip()}
state_clip AS MATERIALIZED (
  SELECT
    CASE a.process_name
      {ACTIVITY_STATE_SQL}
      ELSE 'active'
    END AS state,
    GREATEST(a.start_time, b.t_from) AS s,
    LEAST(
      a.start_time + a.duration_seconds * INTERVAL '1 second',
      b.t_to
    ) AS e
  FROM public.app_usage_logs a, bounds b
  WHERE a.duration_seconds > 0
    AND a.start_time < b.t_to
    AND a.start_time + a.duration_seconds * INTERVAL '1 second' > b.t_from
),
state_with_previous AS (
  SELECT state, s, e,
         MAX(e) OVER (
           PARTITION BY state ORDER BY s, e
           ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
         ) AS previous_max_e
  FROM state_clip
),
state_marked AS (
  SELECT state, s, e,
         CASE WHEN previous_max_e IS NULL OR s > previous_max_e
              THEN 1 ELSE 0 END AS new_island
  FROM state_with_previous
),
state_grouped AS (
  SELECT state, s, e,
         SUM(new_island) OVER (
           PARTITION BY state ORDER BY s, e ROWS UNBOUNDED PRECEDING
         ) AS grp
  FROM state_marked
),
state_islands AS (
  SELECT state, grp, MIN(s) AS s, MAX(e) AS e
  FROM state_grouped
  GROUP BY state, grp
),
state_durations AS (
  SELECT state, SUM(EXTRACT(EPOCH FROM (e - s))) AS seconds
  FROM state_islands
  GROUP BY state
),
all_with_previous AS (
  SELECT s, e,
         MAX(e) OVER (
           ORDER BY s, e ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
         ) AS previous_max_e
  FROM state_clip
),
all_marked AS (
  SELECT s, e,
         CASE WHEN previous_max_e IS NULL OR s > previous_max_e
              THEN 1 ELSE 0 END AS new_island
  FROM all_with_previous
),
all_grouped AS (
  SELECT s, e,
         SUM(new_island) OVER (ORDER BY s, e ROWS UNBOUNDED PRECEDING) AS grp
  FROM all_marked
),
all_islands AS (
  SELECT grp, MIN(s) AS s, MAX(e) AS e
  FROM all_grouped
  GROUP BY grp
),
state_summary AS (
  SELECT
    (SELECT COUNT(*) FROM state_clip)::bigint AS state_event_count,
    COALESCE(ROUND(MAX(seconds) FILTER (WHERE state = 'collection_gap')), 0)::bigint AS collection_gap_seconds,
    COALESCE(ROUND(MAX(seconds) FILTER (WHERE state = 'active')), 0)::bigint
      AS active_seconds,
    COALESCE(ROUND(MAX(seconds) FILTER (WHERE state = 'idle')), 0)::bigint
      AS idle_seconds,
    COALESCE(ROUND(MAX(seconds) FILTER (WHERE state = 'display_off')), 0)::bigint
      AS display_off_seconds,
    COALESCE(ROUND(MAX(seconds) FILTER (WHERE state = 'lock')), 0)::bigint
      AS lock_seconds,
    COALESCE(ROUND(MAX(seconds) FILTER (WHERE state = 'sleep')), 0)::bigint
      AS sleep_seconds,
    COALESCE(ROUND(MAX(seconds) FILTER (WHERE state = 'foreground_hung')), 0)::bigint
      AS foreground_hung_seconds,
    COALESCE(ROUND(MAX(seconds) FILTER (WHERE state = 'capture_unknown')), 0)::bigint
      AS capture_unknown_seconds,
    COALESCE(ROUND(SUM(seconds)), 0)::bigint AS summed_state_seconds
  FROM state_durations
),
coverage_summary AS (
  SELECT COALESCE(ROUND(SUM(EXTRACT(EPOCH FROM (e - s)))), 0)::bigint
           AS recorded_coverage_seconds
  FROM all_islands
)
SELECT row_to_json(summary_row)
FROM (
  SELECT h.*, {columns},
         ROUND(EXTRACT(EPOCH FROM (b.t_to - b.t_from)))::bigint
           AS requested_window_seconds,
         GREATEST(
           ROUND(EXTRACT(EPOCH FROM (b.t_to - b.t_from)))::bigint
             - c.recorded_coverage_seconds,
           0
         )::bigint AS uncovered_seconds{overlap}
  FROM hardware_summary h
  CROSS JOIN state_summary s
  CROSS JOIN coverage_summary c
  CROSS JOIN bounds b
) summary_row;
""".strip()


def query_aggregate(
    after_utc: dt.datetime,
    until_utc: dt.datetime,
    *,
    docker_executable: str | None = None,
    timeout_seconds: int = QUERY_TIMEOUT_SECONDS,
    live: bool = False,
) -> dict[str, Any]:
    statement_seconds = min(12, max(1, timeout_seconds-2))
    if live:
        deadline = time.monotonic()+timeout_seconds
        if __package__:
            from .live_project_snapshot import _local_rows
        else:
            from live_project_snapshot import _local_rows
        rows = _local_rows(build_aggregate_sql(live=True), statement_seconds, deadline,
                           window=(after_utc, until_utc), lock_ms=1000)
        if rows is not None:
            return _decode_aggregate("\n".join(rows), after_utc, until_utc, live)
        if time.monotonic() >= deadline:
            raise TimeoutError
    docker = docker_executable or shutil.which("docker.exe") or shutil.which("docker")
    if not docker:
        raise RuntimeError("docker_unavailable")
    # Connection-local: keep seven days of scalar rows in memory and let
    # parallel index scans share the per-sample frame validation.
    sort_options = "" if live else (
        " -c work_mem=192MB -c jit=off -c max_parallel_workers_per_gather=4"
        " -c min_parallel_index_scan_size=32kB -c parallel_tuple_cost=0.015"
    )
    command = [
        docker,
        "exec",
        "-i",
        "-e",
        f"PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout={statement_seconds*1000} -c lock_timeout=1000{sort_options}",
        CONTAINER_NAME,
        "psql",
        "-X",
        "-U",
        "leyang",
        "-d",
        "time_audit",
        "-At",
        "-v",
        "ON_ERROR_STOP=1",
        "-v",
        "VERBOSITY=verbose",
        "-v",
        f"after_utc={format_utc(after_utc)}",
        "-v",
        f"until_utc={format_utc(until_utc)}",
    ]
    try:
        completed = subprocess.run(
            command,
            input=build_aggregate_sql(live=live),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="strict",
            timeout=deadline-time.monotonic() if live else timeout_seconds,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        if live:
            raise TimeoutError from None
        raise RuntimeError("query_timeout") from None
    except OSError:
        raise RuntimeError("query_unavailable") from None
    if completed.returncode != 0:
        if any(line.endswith(LIVE_PG_TIMEOUTS) for line in completed.stderr.splitlines()):
            if live:
                raise TimeoutError
            raise RuntimeError("query_timeout")
        raise RuntimeError("query_failed")
    return _decode_aggregate(completed.stdout.strip(), after_utc, until_utc, live)


def _decode_aggregate(stdout, after_utc, until_utc, live):
    if not stdout or len(stdout.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise RuntimeError("query_output_invalid")
    try:
        value = json.loads(stdout)
    except json.JSONDecodeError:
        raise RuntimeError("query_output_invalid") from None
    fields = LIVE_FIELDS if live else AGGREGATE_FIELDS
    return validate_aggregate(value, fields=fields, count_key="hardware_sample_count", after=after_utc, until=until_utc)


def _int(value: Any) -> int:
    return int(value or 0)


def _float(value: Any) -> float | None:
    if value is None:
        return None
    parsed = float(value)
    return round(parsed, 3) if math.isfinite(parsed) else None


def _optional_utc(value: Any) -> str | None:
    return None if value is None else format_utc(parse_utc(str(value)))


def _range(average: Any, maximum: Any) -> dict[str, float | None]:
    return {"average": _float(average), "maximum": _float(maximum)}


def _sample_gaps(aggregate, after_utc, until_utc):
    first, last = aggregate.get("first_sample_utc"), aggregate.get("last_sample_utc")
    if not aggregate.get("hardware_sample_count") or first is None or last is None:
        return None, None, None
    start = round(max(0.0, (parse_utc(first) - after_utc).total_seconds()), 3)
    end = round(max(0.0, (until_utc - parse_utc(last)).total_seconds()), 3)
    internal = _float(aggregate.get("max_internal_gap_seconds")) or 0.0
    return start, end, round(max(start, end, internal), 3)


def build_summary(
    aggregate: dict[str, Any],
    *,
    after_utc: dt.datetime,
    until_utc: dt.datetime,
    generated_at_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    generated = generated_at_utc or dt.datetime.now(UTC)
    sample_count = _int(aggregate.get("hardware_sample_count"))
    first_sample = _optional_utc(aggregate.get("first_sample_utc"))
    last_sample = _optional_utc(aggregate.get("last_sample_utc"))
    latest_age_seconds: float | None = None
    if last_sample is not None:
        latest_age_seconds = round(
            max(0.0, (until_utc - parse_utc(last_sample)).total_seconds()), 3
        )
    if sample_count == 0:
        coverage_status = "empty"
    elif latest_age_seconds is not None and latest_age_seconds <= FRESHNESS_SECONDS:
        coverage_status = "fresh"
    else:
        coverage_status = "stale"
    start_gap_seconds, end_gap_seconds, max_gap_seconds = _sample_gaps(aggregate, after_utc, until_utc)

    slots = math.ceil((until_utc - after_utc).total_seconds())
    occupied = aggregate["occupied_slot_count"]

    def load_counts(metric, valid_key):
        valid = aggregate[valid_key]
        full = aggregate[metric + "_full_load_samples"]
        return {"valid_samples": valid, "full_load_samples": full if valid else None,
                "full_load_pct_of_valid_samples": round(100 * full / valid, 3) if valid else None}

    signal_specs = (
        ("cpu_full_load_occurrences", "warning", "cpu_full_load_samples", "cpu_usage_pct_eq_100"),
        ("cpu_thermal_occurrences", "critical", "cpu_thermal_samples", "cpu_temp_c_gte_95"),
        ("gpu_thermal_occurrences", "critical", "gpu_thermal_samples", "gpu_core_c_gte_90_or_hotspot_gte_105"),
        ("memory_pressure_occurrences", "warning", "memory_pressure_samples", "ram_usage_pct_gte_95"),
        ("disk_full_load_occurrences", "warning", "disk_full_load_samples", "busiest_disk_active_pct_eq_100"),
        ("storage_latency_occurrences", "warning", "storage_latency_samples", "disk_latency_ms_gte_1000"),
        ("telemetry_out_of_bounds", "warning", "telemetry_out_of_bounds_samples", "timeaudit_physical_bounds_v1"),
        ("packet_loss_occurrences", "warning", "packet_loss_samples", "packet_loss_observed"),
        ("frametime_spike_occurrences", "warning", "frametime_spike_samples", "valid_game_frametime_ms_gte_50"),
    )
    signals = []
    for signal_id, severity, source_key, threshold_ref in signal_specs:
        count = _int(aggregate.get(source_key))
        if count:
            signals.append(
                {
                    "signal_id": signal_id,
                    "severity": severity,
                    "sample_count": count,
                    "threshold_ref": threshold_ref,
                    "evidence_kind": "threshold_occurrence",
                }
            )

    fps_positive_samples = _int(aggregate.get("fps_positive_sample_count"))
    fps_samples = _int(aggregate.get("fps_sample_count"))
    fps_rejected_samples = _int(aggregate["fps_rejected_samples"])
    estimated = _int(aggregate["fps_estimated_samples"])
    recorded = _int(aggregate.get("recorded_coverage_seconds"))
    overlap = _int(aggregate.get("cross_state_overlap_seconds"))
    return {
        "schema": SCHEMA,
        "status": "ok",
        "owner_ref": OWNER_REF,
        "generated_at_utc": format_utc(generated),
        "window": {
            "after_exclusive_utc": format_utc(after_utc),
            "until_inclusive_utc": format_utc(until_utc),
            "maximum_window_hours": MAX_WINDOW_HOURS,
            "requested_seconds": _int(aggregate.get("requested_window_seconds")),
            "hardware_sample_count": sample_count,
            "first_sample_utc": first_sample,
            "last_sample_utc": last_sample,
            "latest_sample_age_seconds": latest_age_seconds,
            "window_start_gap_seconds": start_gap_seconds,
            "window_end_gap_seconds": end_gap_seconds,
            "max_gap_seconds": max_gap_seconds,
            "coverage_status": coverage_status,
        },
        "data_quality": {
            "distinct_sample_seconds": _int(aggregate.get("distinct_sample_seconds")),
            "rapid_sample_count": _int(aggregate.get("rapid_sample_count")),
            "collector_instance_count": _int(aggregate.get("collector_instance_count")),
            "legacy_quality_samples": _int(aggregate.get("legacy_quality_samples")),
            "missing_samples": {k: _int(aggregate.get(k + "_missing_samples")) for k in ("cpu_temp", "cpu_power", "gpu_hotspot", "disk")},
            "observer_cost": {
                "scope": "main_process_only_not_total_stack",
                "cpu_core_pct_average": _float(aggregate.get("main_cpu_core_pct_avg")),
                "cpu_core_pct_maximum": _float(aggregate.get("main_cpu_core_pct_max")),
                "working_set_mib_maximum": _float(aggregate.get("main_working_set_mib_max")),
                "cpu_unit": "100 percent means one logical processor",
            },
            "sampling_target_seconds": 1,
            "requested_one_second_slots": slots,
            "observed_one_second_slots": occupied,
            "sample_coverage_pct": round(100 * occupied / slots, 3),
            "historical_values_rewritten": False,
        },
        "hardware": {
            "cpu": {
                "usage_pct": {**_range(aggregate.get("cpu_usage_avg_pct"), aggregate.get("cpu_usage_max_pct")),
                              **load_counts("cpu", "cpu_valid_samples")},
                "package_temp_c": _range(aggregate.get("cpu_temp_avg_c"), aggregate.get("cpu_temp_max_c")),
                "package_power_w": _range(aggregate.get("cpu_power_avg_w"), aggregate.get("cpu_power_max_w")),
            },
            "gpu": {
                "usage_pct": _range(aggregate.get("gpu_usage_avg_pct"), aggregate.get("gpu_usage_max_pct")),
                "core_temp_c": _range(aggregate.get("gpu_temp_avg_c"), aggregate.get("gpu_temp_max_c")),
                "hotspot_max_c": _float(aggregate.get("gpu_hotspot_max_c")),
                "board_power_w": _range(aggregate.get("gpu_power_avg_w"), aggregate.get("gpu_power_max_w")),
            },
            "memory_usage_pct": {**_range(aggregate.get("ram_usage_avg_pct"), aggregate.get("ram_usage_max_pct")),
                                 "valid_samples": aggregate["ram_valid_samples"]},
            "committed_memory_gib": {"maximum": _float(aggregate["commit_max_gib"]),
                                     "valid_samples": aggregate["commit_valid_samples"]},
            "pagefile_usage_pct": {"maximum": _float(aggregate["pagefile_max_pct"]),
                                   "valid_samples": aggregate["pagefile_valid_samples"]},
            "hard_page_counter_per_second": {"maximum": aggregate["hard_page_max_per_sec"],
                                             "valid_samples": aggregate["hard_page_valid_samples"]},
            "disk_busy_pct": {**_range(aggregate["disk_busy_avg_pct"], aggregate["disk_busy_max_pct"]),
                              **load_counts("disk", "disk_busy_valid_samples")},
            "disk_latency_ms": {
                "average": _float(aggregate.get("disk_latency_avg_ms")),
                "p95": _float(aggregate.get("disk_latency_p95_ms")),
                "maximum": _float(aggregate.get("disk_latency_max_ms")),
            },
            "network": {
                "ping_ms": _range(aggregate.get("network_ping_avg_ms"), aggregate.get("network_ping_max_ms")),
                "packet_loss_samples": _int(aggregate.get("packet_loss_samples")),
            },
        },
        "game_performance": {
            "capture_state_samples": aggregate.get("fps_state_counts", {}),
            "capture_failures_observed": any(aggregate.get("fps_state_counts", {}).get(k, 0) > 0 for k in ("error", "source_unavailable", "unknown")),
            "status": "observed" if fps_samples else "no_game_frames",
            "quality": (
                "mixed_valid_and_rejected"
                if fps_samples and fps_rejected_samples
                else "consistent"
                if fps_samples
                else "rejected_only"
                if fps_positive_samples
                else "no_game_frames"
            ),
            "positive_frame_samples": fps_positive_samples,
            "valid_frame_samples": fps_samples,
            "rejected_positive_samples": fps_rejected_samples,
            "fps_estimated_samples": estimated,
            "fps_basis": ("mixed_estimate" if estimated else "displayed") if fps_samples else None,
            "frame_count": aggregate.get("fps_frame_count"),
            "covered_seconds": aggregate.get("fps_covered_seconds"),
            "fps_average": aggregate.get("fps_avg"),
            "fps_minimum": aggregate.get("fps_min"),
            "one_percent_low_fps_average": _float(aggregate.get("fps_one_percent_low_avg")),
            "frametime_p95_ms": _float(aggregate.get("frametime_p95_ms")),
            "frametime_max_ms": _float(aggregate.get("frametime_max_ms")),
            "frametime_spike_samples": _int(aggregate.get("frametime_spike_samples")),
        },
        "activity_state": {
            "event_count": _int(aggregate.get("state_event_count")),
            "durations_seconds": {
                "active": _int(aggregate.get("active_seconds")),
                "idle": _int(aggregate.get("idle_seconds")),
                "display_off": _int(aggregate.get("display_off_seconds")),
                "lock": _int(aggregate.get("lock_seconds")),
                "sleep": _int(aggregate.get("sleep_seconds")),
                "foreground_hung": _int(aggregate.get("foreground_hung_seconds")),
                "capture_unknown": _int(aggregate.get("capture_unknown_seconds")),
                "collection_gap": _int(aggregate.get("collection_gap_seconds")),
            },
            "recorded_coverage_seconds": recorded,
            "uncovered_seconds": _int(aggregate.get("uncovered_seconds")),
            "cross_state_overlap_seconds": overlap,
            "quality": "overlap_detected" if overlap else "consistent",
        },
        "signals": signals,
        "interpretation": {
            "causality": "correlation_only",
            "sample_coverage": "one_second_slots_with_hardware_samples_not_continuous_duration",
            "disk_busy_pct": "busiest_physical_disk_per_sample",
            "hard_page_counter": "pages_input_or_page_reads_per_second_not_hardware_errors",
            "data_gap_meaning": "sleep_power_off_or_collection_gap",
            "scheduler_jitter_meaning": "not_kernel_dpc_latency",
            "fps_validity": "disjoint_frames_over_seconds_or_legacy_multiframe_estimate",
        },
        "privacy": {
            "raw_samples_included": False,
            "process_names_included": False,
            "process_paths_included": False,
            "window_titles_included": False,
            "command_lines_included": False,
            "remote_addresses_included": False,
            "database_credentials_included": False,
            "machine_identifiers_included": False,
        },
    }


def unavailable_summary(reason: str) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "status": "unavailable",
        "owner_ref": OWNER_REF,
        "reason": reason,
        "privacy": {
            "raw_samples_included": False,
            "process_names_included": False,
            "process_paths_included": False,
            "window_titles_included": False,
            "command_lines_included": False,
            "remote_addresses_included": False,
            "database_credentials_included": False,
            "machine_identifiers_included": False,
        },
    }


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise RuntimeError("argument_invalid")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = JsonArgumentParser()
    parser.add_argument("--after-utc")
    parser.add_argument("--until-utc")
    parser.add_argument("--hours", type=float)
    parser.add_argument("--json", action="store_true", help="JSON is already the default output")
    parser.add_argument("--live-output")
    parser.add_argument("--live-config")
    parser.add_argument("--live-static", action="store_true")
    parser.add_argument("--land-live-output", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(argv)
        now = dt.datetime.now(UTC)
        if args.land_live_output and not args.live_static:
            raise RuntimeError("argument_invalid")
        if args.live_static:
            if not args.live_output:
                raise RuntimeError("argument_invalid")
            if __package__:
                from .live_project_snapshot import export_snapshot
            else:
                from live_project_snapshot import export_snapshot
            export_snapshot(None, None, None, args.live_output, static=True,
                            config_path=args.live_config, land=args.land_live_output)
            return 0
        if args.hours is not None and (args.after_utc or args.until_utc):
            raise RuntimeError("window_argument_conflict")
        if args.hours is not None:
            if args.hours <= 0 or args.hours > MAX_WINDOW_HOURS:
                raise RuntimeError("window_hours_invalid")
            until_utc = now
            after_utc = until_utc - dt.timedelta(hours=args.hours)
        else:
            until_utc = parse_utc(args.until_utc) if args.until_utc else now
            after_utc = (
                parse_utc(args.after_utc)
                if args.after_utc
                else until_utc - dt.timedelta(hours=DEFAULT_LOOKBACK_HOURS)
            )
        if until_utc <= after_utc:
            raise RuntimeError("window_order_invalid")
        if until_utc > now + dt.timedelta(seconds=MAX_CLOCK_SKEW_SECONDS):
            raise RuntimeError("window_future_invalid")
        if until_utc - after_utc > dt.timedelta(hours=MAX_WINDOW_HOURS):
            raise RuntimeError("window_too_large")
        if args.live_output and until_utc - after_utc != LIVE_WINDOW:
            raise RuntimeError("live_window_must_be_24_hours")
        if args.live_output:
            if __package__:
                from .live_project_snapshot import export_snapshot
            else:
                from live_project_snapshot import export_snapshot
            def live_aggregate(timeout):
                values = query_aggregate(after_utc, until_utc, timeout_seconds=timeout, live=True)
                return dict(values, max_gap_seconds=_sample_gaps(values, after_utc, until_utc)[2])
            export_snapshot(live_aggregate, after_utc, until_utc, args.live_output, config_path=args.live_config)
            return 0
        aggregate = query_aggregate(after_utc, until_utc)
        result = build_summary(
            aggregate,
            after_utc=after_utc,
            until_utc=until_utc,
            generated_at_utc=now,
        )
        print(
            json.dumps(
                result,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
                allow_nan=False,
            )
        )
        return 0
    except (RuntimeError, ValueError, OSError) as exc:
        reason = str(exc)
        allowed = {
            "docker_unavailable",
            "argument_invalid",
            "live_window_must_be_24_hours",
            "query_failed",
            "query_output_invalid",
            "query_timeout",
            "query_unavailable",
            "timestamp_timezone_required",
            "window_future_invalid",
            "window_argument_conflict",
            "window_hours_invalid",
            "window_order_invalid",
            "window_too_large",
        }
        if reason not in allowed:
            reason = "internal_error"
        print(
            json.dumps(
                unavailable_summary(reason),
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
                allow_nan=False,
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
