"""Local observations for the smoothness page, with their original attribution."""
import datetime as dt
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from hashlib import blake2s
import json
import logging
from math import ceil
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile
import time

if __package__:
    from .frame_histogram import FRAME_GAP_SECONDS
    from .game_live_reader import (ARCHIVE_SETUP, FRESH, fill_archive_game_sessions, note_archive_timeout, read_focus,
                                   read_game_evidence, summarize_game_history, history_connection, archive_before, query)
    from .personal_activity_reader import ActivityQueryError, intersect, merge, missing, seconds
    from .runtime_health import HEARTBEAT_FILE
    from .timeaudit_diagnostic_summary import VALID_FRAME_SQL, format_utc, parse_utc
else:
    from frame_histogram import FRAME_GAP_SECONDS
    from game_live_reader import (ARCHIVE_SETUP, FRESH, fill_archive_game_sessions, note_archive_timeout, read_focus,
                                   read_game_evidence, summarize_game_history, history_connection, archive_before, query)
    from personal_activity_reader import ActivityQueryError, intersect, merge, missing, seconds
    from runtime_health import HEARTBEAT_FILE
    from timeaudit_diagnostic_summary import VALID_FRAME_SQL, format_utc, parse_utc

CST = dt.timezone(dt.timedelta(hours=8))
DAY = dt.timedelta(days=1)
HARDWARE_STEP, GAME_WINDOW, HANG_STEP, HANG_THRESHOLD = 1, 3, 3, 5
MIN_FRAME_SAMPLES = 55
FRAME_STATS_VERSION = 2
FRAME_CACHE = Path(__file__).resolve().with_name("log") / "game-frame-sessions"
logger = logging.getLogger(__name__)
MICRO, SEVERE = 50, 100
GAME_EDGE_SECONDS = 2  # AHK confirms foreground every 2s, hardware samples every 1s.
RECORDING_TAIL_SECONDS = 42  # AHK seals at 30s, checks every 2s, and the ingester polls every 10s.
RECORDING_BASIS = "foreground_or_usage"
SESSION_KEYS = ("latest_session", "previous_session")
LOW_FPS_DATES = Path(__file__).resolve().with_name("log") / "game-low-fps-since"
GAME_FRAME_MATCH = """h.measurement_quality->'frame_source'->'pid'=to_jsonb(g.pid)
      AND lower(h.measurement_quality->'frame_source'->>'exe')=g.exe
      AND h.measurement_quality->'frame_source'->'foreground_match'='true'::jsonb"""

RATE_BASIS = """CASE WHEN h.measurement_quality ? 'game_displayed_fps' THEN 'displayed'
       WHEN h.measurement_quality->'game_frame_histogram'->>'frame_count' IS NOT NULL THEN 'batch_estimate'
       ELSE 'window_estimate' END"""

GAME_HISTOGRAMS = """
WITH b AS NOT MATERIALIZED (
  SELECT :'after_utc'::timestamptz AS s, :'until_utc'::timestamptz AS e
), game_slices AS (
  SELECT * FROM jsonb_to_recordset('{games}'::jsonb) g(seq int,s timestamptz,e timestamptz,pid int,exe text,low_key text)
  LIMIT {slice_count}
), low_slices AS (
  SELECT * FROM game_slices WHERE low_key IS NOT NULL LIMIT {low_slice_count}
), raw_game_frames AS (
  SELECT g.seq,g.low_key,g.s,g.e,h.timestamp,h.frametime_ms,h.valid_point,h.basis,h.reject,x.*,
         public.frame_seconds(h.histogram) AS duration,
         CASE WHEN x.start>=g.s AND x."end"<=g.e THEN public.frame_batch_rate(h.histogram)
              WHEN h.basis='window_estimate' AND h.timestamp>=g.s+interval '1 second' THEN h.estimate END AS rate,
         CASE WHEN x.timing_reject_reason IS NULL AND h.reject IS NULL AND x.frame_count IS DISTINCT FROM 0 THEN h.one_percent_low_fps END AS one_percent_low_fps,
         CASE WHEN x.timing_reject_reason IS NULL AND h.reject IS NULL AND x.frame_count IS DISTINCT FROM 0 THEN h.frametime_jitter END AS frametime_jitter,h.valid_timing
  FROM game_slices g CROSS JOIN b CROSS JOIN LATERAL (
    SELECT h.timestamp,h.frametime_ms,{basis} AS basis,h.one_percent_low_fps,h.frametime_jitter,({valid}) AS valid_point,
           h.measurement_quality->>'game_frame_reject_reason' AS reject,
           public.frame_evidence(h.timestamp,h.measurement_quality,h.fps_capture_status) AS histogram,
           public.frame_window(h.measurement_quality,h.average_fps,h.fps_capture_status,h.current_fps,h.frametime_jitter) AS estimate,
           (h.fps_capture_status='active' AND h.fps_capture_detail IN
               ('rtss_shared_memory_frame','presentmon_foreground_frame')
            AND h.frametime_ms BETWEEN 0.1 AND 2000
            AND abs(h.frametime_ms-1000.0/nullif(h.current_fps,0))<0.001) AS valid_timing
    FROM public.fact_system_hardware h
    WHERE h.timestamp >= b.s AND h.timestamp < b.e+interval '{edge} seconds'
      AND h.timestamp >= g.s-interval '{edge} seconds'
      AND h.timestamp <= g.e+interval '{edge} seconds' AND ({game_frame_match}) OFFSET 0
  ) h
  LEFT JOIN LATERAL jsonb_to_record(h.histogram) AS x(
      start timestamptz,"end" timestamptz,source text,frame_count bigint,
      stutter_count bigint,bins bigint[][],long_frames jsonb,timing_reject_reason text) ON true
), game_frame_records AS MATERIALIZED (
  SELECT * FROM (
    SELECT r.*, (public.frame_take(start,"end") OVER (
        PARTITION BY seq,(start>=s AND "end"<=e) ORDER BY start,"end",timestamp ROWS UNBOUNDED PRECEDING))[2] AS taken
    FROM raw_game_frames r
  ) observed WHERE start IS NULL OR taken IS NOT NULL

), game_frames AS (
  SELECT seq,date_bin('{game_window} seconds',timestamp,'2000-01-01+00'::timestamptz) AS at,
         max(frametime_ms) FILTER (WHERE valid_point AND frame_count IS DISTINCT FROM 0 AND timing_reject_reason IS NULL AND reject IS NULL) AS ms,max(timestamp) AS observed_at,
         sum(rate) AS fps_sum,count(rate) AS fps_samples
  FROM game_frame_records WHERE timestamp>=s AND timestamp<e AND (valid_point OR rate IS NOT NULL) GROUP BY 1,2
), game_batches AS (
  SELECT g.seq,g.start,g."end",g.source,
         g.stutter_count=0 AND cardinality(g.bins)>0 AND g.start>=g.s AND g."end"<=g.e AS frames_without_stutter,
         CASE WHEN jsonb_typeof(g.long_frames)='array' THEN g.long_frames END AS long_frames,
         CASE WHEN g.stutter_count=0 THEN 0 ELSE (
      SELECT max(g.bins[i][1])/1000.0 FROM generate_subscripts(g.bins,1) AS f(i)
    ) END AS peak_ms
  FROM game_frame_records g
  WHERE g.timestamp < g.e+interval '{edge} seconds' AND g.start<g."end" AND g.start<g.e AND g."end">g.s
    AND g.source IN ('rtss','presentmon') AND g.stutter_count>=0 AND g.bins IS NOT NULL
    AND (g.stutter_count=0 OR (g.source='presentmon' AND jsonb_typeof(g.long_frames)='array')
         OR (g.start>=g.s AND g."end"<=g.e))
), histograms AS MATERIALIZED (
  SELECT DISTINCT g.low_key,g.seq,g.start AS s,g."end" AS e,g.source,g.bins,g.duration,
         (g.start>=g.s AND g."end"<=g.e) AS inside
  FROM game_frame_records g
  WHERE g.low_key IS NOT NULL
    AND g.start<g.e AND g."end">g.s AND g.start<g."end" AND g.source IN ('rtss','presentmon')
    AND g.bins IS NOT NULL
), low_windows AS (
  SELECT w.low_key,w.seq,sum(h.duration) AS covered_seconds,
         count(h.s)>0 AND bool_and(previous_end IS NULL OR h.s=previous_end)
         AND min(h.s)-w.s<=interval '{edge} seconds' AND w.e-max(h.e)<=interval '{edge} seconds'
         AND ((min(h.s)=w.s AND max(h.e)=w.e) OR count(*) FILTER (WHERE has_frames)>1) AS complete
  FROM low_slices w LEFT JOIN (
    SELECT seq,s,e,duration,cardinality(bins)>0 AS has_frames,lag(e) OVER (PARTITION BY seq ORDER BY s,e) AS previous_end
    FROM histograms WHERE inside
  ) h USING(seq) GROUP BY w.low_key,w.seq,w.s,w.e
), low_coverage AS (
  SELECT low_key,sum(covered_seconds) AS covered_seconds,bool_and(complete) AS complete
  FROM low_windows GROUP BY low_key HAVING sum(covered_seconds)>0
), frame_counts AS MATERIALIZED (
  -- Group by session and duration before ranking, so only distinct durations sort.
  SELECT low_key,bins[i][1] AS us,sum(bins[i][2]) AS n
  FROM histograms CROSS JOIN LATERAL generate_subscripts(bins,1) AS f(i)
  WHERE inside GROUP BY 1,2
), ranks AS (
  SELECT low_key,us,sum(n) OVER (PARTITION BY low_key ORDER BY us) AS cumulative,
         sum(n) OVER (PARTITION BY low_key) AS total FROM frame_counts
), session_lows AS (
  SELECT DISTINCT ON (low_key) low_key,1000000.0/us AS fps FROM ranks
  WHERE cumulative>least(total-1,floor(total*99/100)) ORDER BY low_key,us
)
""".replace("{edge}", str(GAME_EDGE_SECONDS)).replace("{game_frame_match}", GAME_FRAME_MATCH).replace(
    "{valid}", VALID_FRAME_SQL).replace("{basis}", RATE_BASIS).replace("{game_window}", str(GAME_WINDOW))
GAME_FIELDS = """
  'frame_readings',(SELECT json_agg(json_build_array(g.low_key,
      extract(epoch FROM coalesce(g."end",g.timestamp)),
      json_build_array(g.rate,
          CASE WHEN g.one_percent_low_fps BETWEEN 0.1 AND 1000 THEN g.one_percent_low_fps END,
          CASE WHEN (g.valid_point OR g.valid_timing) AND g.frame_count IS DISTINCT FROM 0
                    AND g.timing_reject_reason IS NULL AND g.reject IS NULL THEN g.frametime_ms END,
          CASE WHEN g.frametime_jitter>0 OR (g.frametime_jitter=0 AND g.frame_count>=2)
                              THEN g.frametime_jitter END,g.basis,g.reject),
      CASE WHEN g.duration IS NOT NULL AND g.rate IS NOT NULL THEN json_build_array(
          (extract(epoch FROM g.start)*1000000)::bigint,(extract(epoch FROM g."end")*1000000)::bigint,
          g.frame_count,g.duration) END)
      ORDER BY g.start,g."end",g.timestamp)
    FROM game_frame_records g
    WHERE g.low_key IS NOT NULL AND ((g.start>=g.s AND g."end"<=g.e)
       OR (g.start IS NULL AND g.timestamp>=g.s AND g.timestamp<g.e))),

  'session_lows',(SELECT jsonb_object_agg(low_key,CASE WHEN complete THEN fps END)
    FROM (SELECT DISTINCT low_key FROM histograms) observed
    LEFT JOIN low_coverage USING(low_key) LEFT JOIN session_lows USING(low_key)),
  'measured_lows',(SELECT jsonb_object_agg(low_key,jsonb_build_array(fps,covered_seconds))
    FROM low_coverage LEFT JOIN session_lows USING(low_key)),
  'games',(SELECT json_agg(json_build_array(seq,extract(epoch FROM at),ms,observed_at,fps_sum,fps_samples)
                          ORDER BY seq,at) FROM game_frames),
  'no_stutter_seqs',(SELECT json_agg(DISTINCT seq) FROM game_batches WHERE frames_without_stutter),
  'game_batches',(SELECT json_agg(json_build_array(seq,extract(epoch FROM start),extract(epoch FROM "end"),peak_ms,source,long_frames)
                                 ORDER BY seq,start) FROM game_batches WHERE peak_ms IS NOT NULL)"""

# Either producer supplies recording evidence. Preserve native window bounds for confirmed identities.
RECORDING = """
(WITH bounds AS (SELECT :'after_utc'::timestamptz AS s, :'until_utc'::timestamptz AS e),
segments AS (
  SELECT tstzrange(greatest(c.timestamp,b.s),least(c.end_timestamp,b.e)) AS span
  FROM public.fact_process_context c,bounds b
  WHERE c.timestamp>=b.s-interval '1 day' AND c.timestamp<b.e
    AND c.end_timestamp>greatest(c.timestamp,b.s) AND c.is_foreground=1
  UNION ALL
  SELECT tstzrange(greatest(a.start_time,b.s),least(a.start_time+a.duration_seconds*interval '1 second',b.e))
  FROM public.app_usage_logs a,bounds b
  WHERE a.start_time>=b.s-interval '1 day' AND a.start_time<b.e AND a.duration_seconds>0
    AND a.start_time+a.duration_seconds*interval '1 second'>b.s AND lower(a.process_name)<>'system_collectiongap'
)
SELECT json_agg(json_build_array(extract(epoch FROM lower(span)),extract(epoch FROM upper(span))) ORDER BY span)
FROM unnest((SELECT range_agg(span) FROM segments)) AS joined(span))
"""

OPEN_FOREGROUND = """
(SELECT json_build_array(extract(epoch FROM timestamp),os_pid)
 FROM (
   SELECT timestamp,end_timestamp,os_pid FROM public.fact_process_context
   WHERE is_foreground=1 AND timestamp>=:'after_utc'::timestamptz-interval '1 day'
     AND timestamp<=:'until_utc'::timestamptz
   ORDER BY timestamp DESC LIMIT 1
 ) latest WHERE end_timestamp IS NULL)
"""

NO_HANG_PROBES = "SELECT NULL::timestamptz AS slot_at, NULL::timestamptz AS sample_at, " \
    "NULL::timestamptz AS finished_at, NULL::text AS reason WHERE false"
HANG_PROBE_PRELUDE = rf"""
SELECT to_regclass('public.fact_window_hang_probe') IS NOT NULL AS ta_has_hang_probes \gset
\if :ta_has_hang_probes
\set ta_hang_probe_source 'SELECT slot_at,sample_at,finished_at,reason FROM public.fact_window_hang_probe'
\else
\set ta_hang_probe_source '{NO_HANG_PROBES}'
\endif
"""

SQL = GAME_HISTOGRAMS + """
, hw_raw AS (
  SELECT h.timestamp AS at,
         lower(nullif(h.measurement_quality->'frame_source'->>'exe','')) AS name,
         (h.measurement_quality->'frame_source'->>'pid')::bigint AS pid,
         {basis} AS basis,
         ({valid}) AS valid_frame,
         h.current_fps, h.average_fps, h.frametime_jitter, h.fps_capture_status,
         h.measurement_quality ?| ARRAY['fps_identity_pending','game_displayed_fps','game_frame_reject_reason','game_frame_histogram'] AS has_game_flags,
         (h.measurement_quality->>'fps_average_frames')::int AS avg_frames,
         (h.measurement_quality ? 'fps_average_frames') AS has_avg_frames,
         h.measurement_quality->'game_frame_histogram' AS hist,
         (h.fps_capture_status='active' AND h.measurement_quality IS NOT NULL AND NOT (h.measurement_quality ? 'fps_identity_pending')) AS ev_eligible,
         (h.measurement_quality ? 'game_displayed_fps' AND h.measurement_quality->>'game_displayed_fps' IS NULL) AS disp_null,
         (h.measurement_quality ? 'game_frame_reject_reason' AND h.measurement_quality#>>'{frame_source,foreground_match}'='true') AS try_fse,
         h.measurement_quality#>>'{frame_source,pid}' AS pid_txt,
         h.measurement_quality#>>'{frame_source,exe}' AS exe_txt
  FROM b JOIN public.fact_system_hardware h
    ON h.timestamp BETWEEN b.e-interval '1 day' AND b.e-interval '1 microsecond'
  OFFSET 0  -- Evaluate JSON fields once per sample, before the repeated histogram checks.
), hw_ev AS MATERIALIZED (
  SELECT r.at, r.name, r.pid, r.basis, r.valid_frame,
         r.current_fps, r.average_fps, r.frametime_jitter, r.fps_capture_status,
         r.has_game_flags, r.avg_frames, r.has_avg_frames,
         CASE WHEN r.ev_eligible AND s2.hist_ok THEN (r.hist->>'start')::timestamptz
              WHEN r.ev_eligible AND NOT s2.hist_ok AND r.try_fse AND f.sampled_at IS NOT NULL THEN f.started_at END AS x_start,
         CASE WHEN r.ev_eligible AND s2.hist_ok THEN (r.hist->>'end')::timestamptz
              WHEN r.ev_eligible AND NOT s2.hist_ok AND r.try_fse AND f.sampled_at IS NOT NULL THEN f.ended_at END AS x_end,
         CASE WHEN r.ev_eligible AND s2.hist_ok THEN (r.hist->>'frame_count')::bigint
              WHEN r.ev_eligible AND NOT s2.hist_ok AND r.try_fse AND f.sampled_at IS NOT NULL THEN cardinality(f.submissions)::bigint END AS x_fc,
         CASE WHEN r.ev_eligible AND s2.hist_ok THEN s1.hist_sec
              WHEN r.ev_eligible AND NOT s2.hist_ok AND r.try_fse AND f.sampled_at IS NOT NULL THEN extract(epoch FROM f.ended_at - f.started_at)::float8 END AS x_dur,
         CASE WHEN r.ev_eligible AND s2.hist_ok THEN (r.hist->>'stutter_count')::bigint END AS x_stut,
         (r.ev_eligible AND (s2.hist_ok OR (r.try_fse AND f.sampled_at IS NOT NULL))) AS has_x
  FROM hw_raw r
  CROSS JOIN LATERAL (
    SELECT CASE WHEN r.hist ? 'seconds' THEN (r.hist->>'seconds')::float8
                ELSE extract(epoch FROM (r.hist->>'end')::timestamptz - (r.hist->>'start')::timestamptz)::float8 END AS hist_sec OFFSET 0
  ) s1
  CROSS JOIN LATERAL (
    SELECT (r.hist IS NOT NULL
            AND s1.hist_sec BETWEEN 0.5 AND 2
            AND (r.hist->>'frame_count')::bigint >= 0
            AND r.hist->>'source' IN ('rtss','presentmon')
            AND (r.hist->>'end')::timestamptz > (r.hist->>'start')::timestamptz
            AND NOT (r.hist ? 'seconds' AND r.disp_null)) AS hist_ok OFFSET 0
  ) s2
  LEFT JOIN public.frame_submission_evidence f
    ON r.ev_eligible AND NOT s2.hist_ok AND r.try_fse
   AND f.sampled_at = r.at AND f.pid::text = r.pid_txt AND f.exe = r.exe_txt
), hw_accepted AS (
  SELECT at, (public.frame_take(x_start, x_end) OVER (ORDER BY x_start, x_end, at ROWS UNBOUNDED PRECEDING))[2] AS finish
  FROM hw_ev, b
  WHERE has_x AND x_start >= b.e-interval '1 day' AND x_end <= b.e-interval '1 microsecond'
), readings AS MATERIALIZED (
  SELECT r.at, r.name,
         CASE WHEN a.finish IS NOT NULL THEN r.x_fc / r.x_dur
              WHEN NOT r.has_x AND NOT r.has_game_flags AND r.fps_capture_status='active' AND r.average_fps > 0
                   AND (CASE WHEN r.has_avg_frames THEN r.avg_frames >= 2
                             ELSE r.frametime_jitter > 0 AND r.current_fps > 0 AND r.average_fps <> r.current_fps END)
              THEN r.average_fps::double precision END AS fps,
         CASE WHEN a.finish IS NOT NULL THEN r.x_dur END AS duration,
         r.basis, r.pid, r.valid_frame,
         CASE WHEN a.finish IS NOT NULL THEN r.x_fc END AS frame_count,
         CASE WHEN a.finish IS NOT NULL THEN r.x_stut END AS stutter_count
  FROM hw_ev r LEFT JOIN hw_accepted a ON r.at = a.at AND a.finish IS NOT NULL
), frames AS (
  SELECT * FROM readings WHERE fps IS NOT NULL
), edges AS (
  SELECT *, name IS DISTINCT FROM lag(name) OVER w OR pid IS DISTINCT FROM lag(pid) OVER w
      OR at - lag(at) OVER w > interval '{frame_gap} seconds' AS changed
  FROM frames WINDOW w AS (ORDER BY at)
), numbered AS (
  SELECT *, count(*) FILTER (WHERE changed) OVER (ORDER BY at) AS segment FROM edges
), slotted AS (
  SELECT *,date_bin('60 seconds',at,min(at) OVER w) AS slot,
         least(max(at) OVER w + interval '{hardware_step} seconds',(SELECT e FROM b)) AS stop
  FROM numbered WINDOW w AS (PARTITION BY segment)
), minutes AS (
  SELECT segment,name,pid,slot,min(at) AS s,max(at) AS last_at,
         count(*) AS n,sum(frame_count) AS total,sum(duration) AS elapsed,sum(fps) AS estimated,
         min(basis) AS first_basis,max(basis) AS last_basis,
         slot+interval '60 seconds'<=max(stop) AND count(*)<{min_points} AS sparse
  FROM slotted GROUP BY segment,name,pid,slot
), limits AS (
  SELECT name,pid,min(s) AS s,max(last_at)+interval '{hardware_step} seconds' AS e,
         coalesce(sum(total)/sum(elapsed),sum(estimated)/sum(n)) AS fps,sum(n) AS sample_count,sparse,
         CASE WHEN min(first_basis)=max(last_basis) THEN min(first_basis) ELSE 'mixed_estimate' END AS basis
  FROM (SELECT *,count(*) FILTER (WHERE sparse) OVER (PARTITION BY segment ORDER BY slot) AS part
        FROM minutes) m GROUP BY segment,part,sparse,name,pid
), bands AS (
  SELECT name,s,least(e,lead(s) OVER (ORDER BY s),(SELECT e FROM b)) AS e,fps,basis,pid,sample_count,sparse FROM limits
), durations AS (
  SELECT name,sum(extract(epoch FROM e-s)) AS seconds FROM bands WHERE name IS NOT NULL GROUP BY name
), app_samples AS (
  SELECT name,date_bin('30 seconds',at,'2000-01-01+00'::timestamptz) AS bin,sum(frame_count) AS total,sum(duration) AS elapsed,sum(fps) AS estimated,
         min(basis) AS first_basis,max(basis) AS last_basis,count(fps) AS n,coalesce(sum(frame_count)/sum(duration),avg(fps)) AS fps FROM frames WHERE name IS NOT NULL GROUP BY name,bin
), app_stutters AS (
  SELECT name,round(100.0*sum(stutter_count)/nullif(sum(frame_count),0),2) AS stutter_pct
  FROM readings WHERE name IS NOT NULL AND stutter_count IS NOT NULL GROUP BY name
), apps AS (
  SELECT a.name AS process_name,round(d.seconds,1) AS seconds,coalesce(sum(total)/sum(elapsed),sum(estimated)/sum(n)) AS fps,
         CASE WHEN min(first_basis)=max(last_basis) THEN min(first_basis) ELSE 'mixed_estimate' END AS fps_basis,
         percentile_cont(0.1) WITHIN GROUP (ORDER BY fps) AS low, s.stutter_pct
  FROM app_samples a JOIN durations d USING(name) LEFT JOIN app_stutters s USING(name)
  GROUP BY a.name,d.seconds,s.stutter_pct
), hung_hits AS MATERIALIZED (
  SELECT a.timestamp,a.process_key,a.os_pid FROM public.fact_process_activity a,b
  WHERE a.timestamp >= b.s AND a.timestamp < b.e AND a.is_not_responding=1
), hung_names AS MATERIALIZED (
  SELECT k.process_key,r.process_name FROM (SELECT DISTINCT process_key FROM hung_hits) k
  LEFT JOIN LATERAL (SELECT process_name FROM public.dim_process_registry
                     WHERE process_key=k.process_key OFFSET 0) r ON true
), hung AS (
  SELECT h.*,r.process_name FROM hung_hits h LEFT JOIN hung_names r USING(process_key)
), windows AS (
  SELECT first+i*interval '24 hours' AS s,least(e,first+(i+1)*interval '24 hours') AS e
  FROM (SELECT date_trunc('day',s,'Asia/Shanghai') AS first,e FROM b) days,generate_series(1,7) i
  UNION SELECT e-interval '24 hours',e FROM b
), away AS (
  SELECT coalesce(range_agg(tstzrange(s,e)), '{}'::tstzmultirange) AS spans
  FROM jsonb_to_recordset('{away}'::jsonb) AS a(s timestamptz,e timestamptz)
), hang_windows AS (
  SELECT w.s,w.e,b.s AS lower_bound,b.e AS upper_bound,away.spans AS excluded,
         tstzmultirange(tstzrange(w.s,w.e)) - away.spans AS eligible
  FROM windows w CROSS JOIN b CROSS JOIN away
), hang_probes AS NOT MATERIALIZED (
  :ta_hang_probe_source
), sampled AS (
  SELECT w.s, w.s < w.e AND proof.complete AS complete, proof.gaps,
         greatest((
    SELECT hit.finished_at
    FROM (SELECT r, lower(r) AS lo FROM unnest(w.eligible) AS u(r) ORDER BY lo DESC OFFSET 0) span
    CROSS JOIN LATERAL (
      SELECT p.finished_at FROM hang_probes p
      WHERE p.slot_at >= w.s - interval '{hang_step} seconds' AND p.slot_at < w.e
        AND p.slot_at > span.lo - interval '{hang_step} seconds' AND p.slot_at < upper(span.r)
        AND p.reason IS NULL AND p.finished_at >= w.s AND p.finished_at <= w.e AND p.sample_at < w.e
      ORDER BY p.slot_at DESC LIMIT 1
    ) hit ORDER BY span.lo DESC LIMIT 1
  ), (
    SELECT hit.at
    FROM (SELECT r, lower(r) AS lo FROM unnest(w.eligible) AS u(r) ORDER BY lo DESC OFFSET 0) span
    CROSS JOIN LATERAL (
      SELECT h.at FROM (
        SELECT a.timestamp AS at,a.is_not_responding AS hang_flag FROM public.fact_process_activity a
        WHERE a.timestamp >= w.lower_bound AND a.timestamp < w.upper_bound
          AND a.timestamp >= span.lo AND a.timestamp < upper(span.r)
        ORDER BY a.timestamp DESC FETCH FIRST 1 ROW WITH TIES
      ) h WHERE h.hang_flag IN (0,1) LIMIT 1
    ) hit ORDER BY span.lo DESC LIMIT 1
  )) AS at
  FROM hang_windows w
  CROSS JOIN LATERAL (
    WITH probed AS MATERIALIZED (
      SELECT p.reason,
             range_agg(tstzrange(p.slot_at,p.slot_at+interval '{hang_step} seconds')) * w.eligible AS spans
      FROM hang_probes p
      WHERE p.slot_at>=w.s-interval '{hang_step} seconds' AND p.slot_at<w.e
        AND (p.reason IS NOT NULL OR (p.finished_at<=w.e AND p.sample_at<w.e))
      GROUP BY p.reason
    ), gaps AS (
      SELECT p.reason,u.span FROM probed p CROSS JOIN LATERAL unnest(p.spans) AS u(span)
      WHERE p.reason IS NOT NULL
      UNION ALL
      SELECT 'probe_not_committed',span FROM unnest(
        w.eligible - coalesce((SELECT range_agg(spans) FROM probed), '{}'::tstzmultirange)
      ) AS u(span)
    )
    SELECT count(*)=0 AS complete,
           coalesce(jsonb_agg(jsonb_build_object('start',extract(epoch FROM lower(span)),
             'end',extract(epoch FROM upper(span)),'reason',reason) ORDER BY span)
             FILTER (WHERE w.s=w.upper_bound-interval '24 hours'), '[]'::jsonb) AS gaps
    FROM gaps
  ) proof
)
SELECT jsonb_build_object(
  'bands',(SELECT json_agg(json_build_array(extract(epoch FROM s),extract(epoch FROM e),name,fps,basis,pid,sample_count,sparse) ORDER BY s) FROM bands),
  'last_frame',(SELECT max(at) FROM frames),
  'apps',(SELECT json_agg(apps ORDER BY seconds DESC,process_name) FROM apps),
  {game_fields},
  'hung',(SELECT json_agg(json_build_array(extract(epoch FROM timestamp),process_key,os_pid,process_name)
                       ORDER BY timestamp,process_key,os_pid) FROM hung),
  'sampled',(SELECT json_agg(json_build_array(extract(epoch FROM s),at,complete,gaps)) FROM sampled),
  'focus_windows',(SELECT json_agg(json_build_array(c.os_pid,extract(epoch FROM greatest(c.timestamp,b.s)),
                     extract(epoch FROM least(c.end_timestamp,b.e))))
    FROM public.fact_process_context c,b WHERE c.timestamp>=b.s-interval '1 day' AND c.timestamp<b.e
      AND c.end_timestamp>greatest(c.timestamp,b.s) AND c.is_foreground=1),
  'recorded',{recorded},'open_foreground',{open_foreground});
""".replace("{valid}", VALID_FRAME_SQL).replace("{basis}", RATE_BASIS).replace("{hardware_step}",str(HARDWARE_STEP)).replace(
    "{hang_step}", str(HANG_STEP)).replace("{game_fields}", GAME_FIELDS).replace(
    "{recorded}", RECORDING).replace("{open_foreground}", OPEN_FOREGROUND).replace(
    "{frame_gap}", str(FRAME_GAP_SECONDS)).replace("{min_points}", str(MIN_FRAME_SAMPLES))


def game_spans(evidence):
    return [(s, e, title, pid, PureWindowsPath(path).name.lower())
            for s,e,pid,path,kind,title in evidence if kind == "game"]


def session_sequences(session, games):
    if not session or session["start"] is None:
        return []
    start, end = (parse_utc(session[key]) for key in ("start", "end"))
    return [seq for seq, (a, b, title, _, _) in enumerate(games)
            if title == session["game_name"] and start <= a < b <= end]


def bind_games(sql, games, sessions, seqs=None):
    low_keys = {seq: key for key, session in sessions.items() for seq in session_sequences(session, games)}
    indexed = enumerate(games) if seqs is None else ((i,games[i]) for i in seqs)
    selected = [dict(seq=i,s=format_utc(s),e=format_utc(e),pid=pid,exe=exe,low_key=low_keys.get(i))
                for i,(s,e,_,pid,exe) in indexed]
    values = json.dumps(selected, ensure_ascii=False).replace("'", "''")
    return sql.replace("{slice_count}", str(len(selected))).replace(
        "{low_slice_count}", str(len(low_keys))).replace("{games}", values)


EFFICIENCY_SQL = r"""
\set QUIET 1
SET jit=off;
WITH games AS (
  SELECT * FROM jsonb_to_recordset('{games}'::jsonb) g(s timestamptz,e timestamptz,pid int,exe text)
), hardware AS (
  SELECT timestamp, cpu_package_power, gpu_board_power, measurement_quality, current_fps,
         average_fps, fps_capture_detail, fps_capture_status, frametime_ms,
         lag(timestamp) OVER (ORDER BY timestamp) AS prev
  FROM public.fact_system_hardware
  WHERE timestamp >= :'after_utc'::timestamptz - interval '60 seconds'
    AND timestamp < :'until_utc'::timestamptz + interval '60 seconds' AND timestamp <= CURRENT_TIMESTAMP
), samples AS (
  -- A later reading can close the final energy interval, but is not a sample inside the window.
  SELECT h.*, ({valid}) AS frame, h.timestamp <= :'until_utc'::timestamptz AS inside,
         CASE WHEN timestamp > :'after_utc'::timestamptz AND prev < :'until_utc'::timestamptz
                   AND timestamp - prev < interval '60 seconds'
              THEN (h.cpu_package_power+h.gpu_board_power) *
                   extract(epoch FROM least(timestamp, :'until_utc'::timestamptz)
                                      - greatest(prev, :'after_utc'::timestamptz))/3600000.0 END AS energy_kwh
  FROM hardware h WHERE h.timestamp >= :'after_utc'::timestamptz
), game_samples AS (
  SELECT DISTINCT ON (h.timestamp) h.timestamp,h.instant,h.watts,x.frame_count,
         x.start,x."end",public.frame_seconds(h.batch) AS duration
  FROM games g CROSS JOIN LATERAL (
    SELECT h.timestamp, CASE WHEN h.cpu_package_power>=0 AND h.gpu_board_power>=0 THEN h.cpu_package_power + h.gpu_board_power END AS watts, ({valid}) AS instant,
           public.frame_evidence(h.timestamp,h.measurement_quality,h.fps_capture_status) AS batch
    FROM public.fact_system_hardware h
    WHERE h.timestamp >= :'after_utc'::timestamptz AND h.timestamp <= :'until_utc'::timestamptz
      AND h.timestamp>=g.s-interval '2 seconds' AND h.timestamp<g.e+interval '2 seconds' AND ({match}) OFFSET 0
  ) h
  LEFT JOIN LATERAL jsonb_to_record(h.batch)
    AS x(start timestamptz,"end" timestamptz,frame_count bigint)
    ON x.start>=g.s AND x."end"<=g.e AND x.start>=:'after_utc'::timestamptz AND x."end"<=:'until_utc'::timestamptz
  WHERE x.frame_count IS NOT NULL OR h.timestamp>=g.s AND h.timestamp<g.e
  ORDER BY h.timestamp,x.frame_count NULLS LAST
), game_windows AS (
  SELECT *, (public.frame_take(start,"end") OVER (ORDER BY start,"end",timestamp ROWS UNBOUNDED PRECEDING))[2] AS taken
  FROM game_samples WHERE frame_count IS NOT NULL
), pairs AS (
  SELECT * FROM game_windows WHERE taken IS NOT NULL AND watts>0

)
SELECT jsonb_build_object(
  'energy_kwh', sum(energy_kwh),
  'hardware_samples', count(*) FILTER (WHERE inside),
  'cpu_power_samples', count(cpu_package_power) FILTER (WHERE inside),
  'gpu_power_samples', count(gpu_board_power) FILTER (WHERE inside),
  'power_samples', count(*) FILTER (WHERE inside AND cpu_package_power+gpu_board_power>0),
  'frame_samples', count(*) FILTER (WHERE inside AND frame),
  'capture_idle_samples', count(*) FILTER (WHERE inside AND fps_capture_status='gated_idle'),
  'frame_power_samples', count(*) FILTER (WHERE inside AND frame AND cpu_package_power+gpu_board_power>0),
  'game_frame_samples', (SELECT count(*) FROM game_samples WHERE instant),
  'game_frame_batches', (SELECT count(taken) FROM game_windows),
  'game_frame_seconds', (SELECT sum(duration) FROM game_windows WHERE taken IS NOT NULL),
  'paired_frames', (SELECT sum(frame_count) FROM pairs),
  'paired_samples', (SELECT count(*) FROM pairs),
  'paired_seconds', (SELECT sum(duration) FROM pairs),
  'first_paired_at', (SELECT min(start) FROM pairs),
  'last_paired_at', (SELECT max("end") FROM pairs),
  'efficiency', (SELECT round(1000.0 * sum(frame_count) / nullif(sum(watts*duration),0)::numeric,2) FROM pairs),
  'recorded',{recorded},'open_foreground',{open_foreground})
FROM samples;
""".replace("{valid}", VALID_FRAME_SQL).replace("{match}", GAME_FRAME_MATCH).replace(
    "{recorded}", RECORDING).replace("{open_foreground}", OPEN_FOREGROUND)


def recording_gaps(recorded, start, end, *, pending=None):
    if start >= end:
        return []
    inside = [(max(a,start),min(b,end)) for a,b in recorded if a < end and b > start]
    gaps = [(a,b) for a,b in missing(inside, start, end)
            if not (start < a and b < end and b-a <= GAME_EDGE_SECONDS)]
    return _without_writing_tail(gaps, start, end, pending)


def _without_writing_tail(gaps, start, end, tail):
    if gaps and tail is not None:
        a,b = gaps[-1]
        if start < a and b == end and tail[0] <= a < b <= tail[1] and b-a <= RECORDING_TAIL_SECONDS:
            return gaps[:-1]
    return gaps


def recording_tail(until):
    health, sampled, since = read_focus(until, later=dt.timedelta(seconds=RECORDING_TAIL_SECONDS))
    if sampled is not None and health.get("state") == "healthy" and not (health.get("locked") or health.get("screen_off")):
        # AHK resets focus_since after interruptions; a fresh sample alone does not cover the whole tail.
        return since.timestamp() - GAME_EDGE_SECONDS, sampled.timestamp() + GAME_EDGE_SECONDS


def open_recording_span(open_row, until):
    if not open_row:
        return None
    start, pid = open_row
    later = dt.timedelta(seconds=RECORDING_TAIL_SECONDS)
    health, sampled, since = read_focus(until, later=later)
    if (sampled is None or not pid or health.get("focus_pid") != pid or health.get("state") != "healthy"
            or health.get("locked") or health.get("screen_off")):
        return None
    try:
        published = parse_utc(HEARTBEAT_FILE.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return None
    if until - FRESH <= published <= until + later:
        # Only the overlap with continuous AHK observation can be awaiting a seal.
        return max(start, since.timestamp()), min(until, sampled).timestamp()


def split_open_recording_gaps(gaps, open_span, start, end, *, tail=None):
    # Capture confirmed open intervals before excluding the ordinary AHK write delay.
    pending = intersect(gaps, [open_span]) if open_span else []
    gaps = _without_writing_tail(gaps, start, end, tail)
    if not pending:
        return gaps, []
    return intersect(gaps, missing(pending, start, end)), pending


def read_game_efficiency(after, until):
    """Calculate frames per measured joule from paired batches entirely inside a confirmed game."""
    evidence = read_game_evidence(after, until, timeout=10)
    games = game_spans(evidence)
    facts, = query(bind_games(EFFICIENCY_SQL, games, {}), after, until, timeout=20)
    facts["game_seconds"] = seconds((s,e) for s,e,_,_,_ in games)
    facts["game_unrecognized_seconds"] = seconds((s,e) for s,e,_,_,kind,_ in evidence if kind == "unknown")
    facts["game_unjoined_seconds"] = seconds(missing([(s,e) for s,e,_,_,_,_ in evidence], after, until))
    a,b = after.timestamp(),until.timestamp()
    gaps = recording_gaps(facts.pop("recorded") or [], a, b)
    opened = open_recording_span(facts.pop("open_foreground", None), until)
    gaps, pending = split_open_recording_gaps(gaps, opened, a, b, tail=recording_tail(until))
    facts["game_uncovered_spans"] = gaps
    facts["game_recording_pending_spans"] = pending
    facts["game_uncovered_seconds"] = round(sum(b-a for a,b in gaps), 3)
    facts["game_recording_basis"] = RECORDING_BASIS
    facts["paired_seconds"] = facts["paired_seconds"] or 0
    required = (
        ("hardware_samples", "hardware_not_recorded"), ("frame_samples", "no_qualified_frames"),
        ("frame_power_samples", "no_same_sample_power"), ("game_seconds", "no_confirmed_game"),
        ("game_frame_samples", "no_attributed_game_frames"), ("game_frame_batches", "no_game_frame_counts"),
        ("paired_samples", "no_paired_game_power"),
    )
    # A complete batch stands on its own even if the last instantaneous frame was filtered out.
    facts["game_efficiency_basis"] = "paired_counter_seconds"
    if facts["game_frame_batches"]:
        required = (("paired_samples", "no_paired_game_power"),)
    facts["reason"] = next((reason for field, reason in required if not facts[field]), None)
    if facts["game_seconds"] and facts["reason"]:
        facts["game_names"] = sorted({title for _,_,title,_,_ in games if title})
    return facts


def batch_series(batches, start, end):
    """Attach each three-second cell average to its measured points, preserving gaps."""
    unit = 1_000_000
    cursor, stop = round(start * unit), round(end * unit)
    points, cell = [], []
    duration = frames = 0
    for a, b, n, elapsed, point in batches:
        if a < cursor or b > stop:
            continue
        if a > cursor:
            points.append([cursor / unit, None])
            cell = []
        # Cut at the nearest batch edge, without splitting any count.
        if not cell or (a + b) >= 2 * (cell_start + GAME_WINDOW * unit):
            cell_start, cell_frames, cell_seconds, cell = a, 0, 0, []
            points.append([a / unit, None])
        cell.append(point)
        cell_frames += n
        cell_seconds += elapsed
        points[-1][1] = cell_frames / cell_seconds
        for sample in cell:
            sample[2] = points[-1][1]
        frames += n
        duration += elapsed
        cursor = b
    if duration:
        if cursor < stop:
            points.append([cursor / unit, None])
        return dict(fps_source="frames", frame_count=frames, covered_seconds=duration,
                    avg_fps=frames / duration, fps_points=points)


def frame_series(readings, spans, gaps=None):
    """Use actual observations, with a single break even across a long absence."""
    gap = [None] * 5
    ordered = sorted(readings)
    valid = [at for at in ordered if readings[at][1] is not None]
    breaks = {}
    for _, end in spans[:-1]:
        i = bisect_right(ordered, end)
        if 0 < i < len(ordered):
            # A measured batch can end exactly at the switch. Keep that last point.
            breaks[ordered[i]] = end if ordered[i-1] < end else (end + ordered[i]) / 2
    for start, end in spans:
        # A partial minute at either side of a switch has no 55-point requirement.
        left = bisect_left(valid, start)
        for i in range(int((end - start) // 60)):
            a = start + i * 60
            b = a + 60
            right = bisect_right(valid, b) if b == end else bisect_left(valid, b)
            n = right - left
            if n < MIN_FRAME_SAMPLES:
                if gaps is not None:
                    gaps.append([a, f"这一分钟只有 {n} 个有效帧率点，少于 {MIN_FRAME_SAMPLES} 个"])
                # Real outages already break the line. Mark diffuse losses in
                # the widest gap without removing a reading.
                if n >= 2 and valid[left]-a <= FRAME_GAP_SECONDS and b-valid[right-1] <= FRAME_GAP_SECONDS:
                    j = max(range(left + 1, right), key=lambda k: valid[k] - valid[k-1])
                    if HARDWARE_STEP < valid[j]-valid[j-1] <= FRAME_GAP_SECONDS:
                        breaks[valid[j]] = (valid[j-1] + valid[j]) / 2
            left = right
    points = []
    for at in ordered:
        point = readings[at]
        if not points or points[-1][1:] == gap:
            if point[1:] == gap:
                continue
        elif point[1:] != gap:
            previous = points[-1][0]
            if at in breaks and previous < breaks[at]:
                points.append([breaks[at], *gap])
            elif at - previous > FRAME_GAP_SECONDS:
                points.append([previous + HARDWARE_STEP, *gap])
        points.append(point)
    return points


def frame_gap_note(reason):
    if reason in ("rtss_duration_below_100us", "rtss_zero_duration", "presentmon_invalid_duration"):
        return "帧时异常，旧记录没留下这段的交帧数"
    if reason in ("rtss_baseline", "presentmon_baseline"):
        return "刚开始采样，缺起始计数"
    if reason in ("rtss_source_changed", "presentmon_chain_changed"):
        return "刚切换帧源，前后计数不能相减"
    if reason in ("rtss_interval_out_of_range", "rtss_clock_skew", "presentmon_clock_skew",
                  "frame_interval_out_of_range", "presentmon_time_out_of_range"):
        return "采样时间不连续，算不出这段帧率"
    if reason in ("counter_reset", "rtss_counter_reset", "rtss_cursor_mismatch", "rtss_advance_out_of_range"):
        return "交帧计数重置或跳变，前后读数不能相减"
    if reason == "waiting_frames":
        return "这次还没收到游戏的连续交帧记录"
    if reason in ("presentmon_chain_missing", "presentmon_discontinuous"):
        return "游戏的交帧记录缺少来源或中间有断点"
    if reason == "presentmon_clock_unavailable":
        return "缺少交帧时钟频率，算不出这段时长"
    if reason in ("foreground_changed", "foreground_name_mismatch", "foreground_name_missing"):
        return "采样时前台程序变了，无法确认这段帧率属于哪个程序"
    if reason in ("rtss_ring_unstable", "rtss_ring_missing"):
        return "没读到稳定的交帧计数"
    return "这次采样缺少同一时段的有效交帧计数"


def measure_sessions(sessions, games, data, samples, events, coverage, batch_peaks, isolated):
    lows = data.get("session_lows") or {}
    measured_lows = data.get("measured_lows") or {}
    # Only a batch with actual frames can establish a measured zero.
    measured_events = {seq: [] for seq in data.get("no_stutter_seqs") or ()}
    for (seq, at), (ms, _) in sorted(batch_peaks.items()):
        groups = measured_events.setdefault(seq, [])
        start, end = (t.timestamp() for t in games[seq][:2])
        stop = min(end, at + GAME_WINDOW)
        if (seq, at - GAME_WINDOW) in batch_peaks:
            previous = groups[-1]
            previous[1], previous[2] = stop, max(previous[2], ms)
        else:
            groups.append([max(start, at), stop, ms])
    for seq, start, end, ms in isolated:
        measured_events.setdefault(seq, []).append([start, end, ms])
    batches = defaultdict(list)
    readings = defaultdict(dict)
    bases = defaultdict(set)
    gaps = defaultdict(list)
    for key, at, sample, batch in data.get("frame_readings") or ():
        if not sample and not batch:
            continue
        point = readings[key].setdefault(at, [at, None, None, None, None, None])
        if sample:
            point[1], point[3], point[4], point[5], basis, reject = sample
            if point[1] is not None:
                bases[key].add(basis)
            else:
                gaps[key].append([at, frame_gap_note(reject)])
        if batch:
            batches[key].append((*batch, point))
    for key, row in sessions.items():
        sources = bases[key]
        row.update(session_performance(row, games, samples, events, coverage, batches.get(key), measured_events, isolated))
        if row["fps_source"] == "frames" and "displayed" not in sources:
            sources.add("batch_estimate")
        if sources:
            row["fps_basis"] = next(iter(sources)) if len(sources)==1 else "mixed_estimate"
        row["frame_stats_version"] = FRAME_STATS_VERSION
        row["frame_step_seconds"] = HARDWARE_STEP
        row["frame_points"] = frame_series(readings[key], row["active_spans"], gaps[key])
        row["fps_gaps"] = sorted(gaps[key])
        row["low_fps_measured"], row["low_fps_covered_seconds"] = measured_lows.get(key, (None, None))
        if key in lows:
            fps = lows[key]
            row.update(low_fps=fps, low_fps_reason=None if fps is not None else "frame_histogram_coverage_gap")


def _frame_key(row, local, crossing=False, versions=None):
    proof = [row["game_name"], row["start"], row["end"], row["active_spans"], sorted(local),
             FRAME_GAP_SECONDS, MIN_FRAME_SAMPLES, FRAME_STATS_VERSION, crossing, versions]
    row["frame_evidence"] = blake2s(json.dumps(proof, default=str).encode()).hexdigest()
    return row["frame_evidence"]


def _frame_file(row, recent=False):
    slot = json.dumps([row["game_name"], row["end"], recent]).encode()
    return FRAME_CACHE / (blake2s(slot).hexdigest() + ".json")


def _cached(path, token):
    try:
        value = json.loads(path.read_bytes())
        row = value["row"]
        if (row["frame_evidence"] == token and row.get("frame_verified_at")
                and row.get("fps_reason") != "frame_history_read_failed"):
            return value
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("game_cache_read_failed slot=%s", path.name)


def _save(path, proof):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(json.dumps(proof, separators=(",", ":")).encode())
        Path(tmp.name).replace(path)
    except OSError:
        logger.warning("game_cache_write_failed slot=%s", path.name, exc_info=True)


def measure_archive(rows, evidence, deadline, history):
    games = game_spans(evidence)
    if len(rows) < 4:
        return _measure_group(rows, games, deadline, history)
    # Keep the longest cold reads on separate connections. Warm groups never start psql.
    groups = [[], [], []]
    for row in sorted(rows, key=lambda r: -r["seconds"]):
        min(groups, key=lambda group: sum(r["seconds"] for r in group)).append(row)

    def read(group):
        with history_connection(max(.01, deadline-time.monotonic())):
            return _measure_group(group, games, deadline, history)

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(read, group) for group in groups[1:]]
        complete = _measure_group(groups[0], games, deadline, history)
        return all([job.result() for job in jobs]) and complete


def _measure_group(rows, games, deadline, history):
    until = parse_utc(history["at"])
    cutoff = (until-30*DAY).timestamp()
    complete = True
    for row in rows:
        spans = row["active_spans"]
        a, b = spans[0][0], spans[-1][1]
        local = [g for g in games if g[2] == row["game_name"] and a <= g[0].timestamp() < g[1].timestamp() <= b]
        crossing = a <= cutoff+3600 and cutoff < b
        token = _frame_key(row, local, crossing)
        path = _frame_file(row)
        if cached := _cached(path, token):
            row.update(cached["row"])
            continue
        reason = "deadline"
        if time.monotonic() >= deadline:
            history["_archive_timeout"] = True
        else:
            try:
                _measure_archive_row(row, local, deadline, crossing)
            except ActivityQueryError as error:
                note_archive_timeout(history, error)
                reason = (str(error), error.diagnostic.get("stage"), error.diagnostic.get("sqlstate"))
            else:
                row["frame_verified_at"] = format_utc(dt.datetime.now(dt.timezone.utc))
                if b < until.timestamp() - RECORDING_TAIL_SECONDS:
                    _save(path, dict(row=row))
                continue
        complete = False
        logger.warning("archive_frame_failed game=%s start=%s end=%s reason=%s remaining=%.3f",
                       row["game_name"], row["start"], row["end"], reason, deadline-time.monotonic())
        row.pop("frame_verified_at", None)
        row.update(avg_fps=None, low_fps=None, game_events=None, sample_count=0, bucket_seconds=GAME_WINDOW,
                   low_fps_measured=None, low_fps_covered_seconds=None,
                   game_events_measured=None, game_events_covered_seconds=None, game_event_spans=None,
                   fps_basis=None, fps_source=None, frame_count=None, covered_seconds=None,
                   fps_points=[], frame_points=[], frame_step_seconds=HARDWARE_STEP,
                   fps_reason="frame_history_read_failed", low_fps_reason="frame_history_read_failed",
                   game_events_reason="frame_history_read_failed")
    return complete


def _measure_archive_row(row, games, deadline, crossing):
    sessions = {"0": row}
    start = min(a for a, *_ in games)
    end = max(b for _,b,*_ in games) + dt.timedelta(seconds=GAME_EDGE_SECONDS)
    data = read_game_batches(games, sessions, start, end, deadline)
    windows = [(s.timestamp(),e.timestamp()) for s,e,*_ in games]
    samples, coverage, peaks, batch_peaks, _, isolated = game_frame_evidence(windows, data.get("game_batches") or (), data["games"] or ())
    events = Counter(seq for seq, at in peaks if (seq, at-GAME_WINDOW) not in peaks)
    events.update(seq for seq, *_ in isolated)
    measure_sessions(sessions, games, data, samples, events, coverage, batch_peaks, isolated)
    # Only sessions that could cross the rolling cutoff during the archive cache hour
    # need per-batch counts. No extra database read, no duplicate payload on the wire.
    if crossing and row.get("frame_count") is not None:
        row["_cutoff_batches"] = [batch for *_, batch in data.get("frame_readings") or () if batch]


def remember_low_fps_date(history):
    known = min((path.name for path in LOW_FPS_DATES.glob("????-??-??")), default=None)
    found = min((parse_utc(row["start"]).astimezone(CST).date().isoformat()
                 for row in history.get("sessions", ()) if row.get("low_fps") is not None), default=None)
    if found and (known is None or found < known):
        # The date is in the filename, so each proof is atomic even for concurrent readers.
        LOW_FPS_DATES.mkdir(parents=True, exist_ok=True)
        (LOW_FPS_DATES / found).touch(exist_ok=True)
        return found
    return known


def session_performance(session, games, samples_by_seq, events_by_seq, coverage_by_seq=None, batches=None,
                        measured_events=None, isolated=()):
    if session is None:
        return None
    result = dict(session, avg_fps=None, low_fps=None, game_events=None,
                  game_events_measured=None, game_events_covered_seconds=None, game_event_spans=None,
                  fps_basis=None, fps_source=None, frame_count=None, covered_seconds=None,
                  sample_count=0, bucket_seconds=GAME_WINDOW, fps_points=[])
    if session["start"] is None:
        return dict(result, fps_reason="session_start_unknown", low_fps_reason="session_start_unknown",
                    game_events_reason="session_start_unknown")

    start, end = (parse_utc(session[key]).timestamp() for key in ("start", "end"))
    sequences = session_sequences(session, games)
    records = [sample for seq in sequences for sample in samples_by_seq.get(seq, ())]
    covered = merge(span for seq in sequences for span in (coverage_by_seq or {}).get(seq, ()))
    result["sample_count"] = sum(n for _, _, _, n in records)
    measured = batch_series(batches, start, end) if batches else None
    if measured:
        result.update(measured)
    elif records:
        result["fps_source"] = "instant"
        result["avg_fps"] = sum(total for _, _, total, _ in records) / result["sample_count"]
        cursor = start
        for seq in sorted(sequences, key=lambda i: games[i][0]):
            a,b = (point.timestamp() for point in games[seq][:2])
            if cursor < a:
                result["fps_points"].append([cursor, None])
            buckets = {int(at // GAME_WINDOW) * GAME_WINDOW: total/n
                       for at, _, total, n in samples_by_seq.get(seq, ())}
            for at in range(int(a // GAME_WINDOW) * GAME_WINDOW, ceil(b), GAME_WINDOW):
                result["fps_points"].append([max(a, at), buckets.get(at)])
            cursor = b
    result["fps_reason"] = None if result["fps_source"] else "no_frame_samples"
    measured_spans = merge(covered + [(a,b) for seq,a,b,_ in isolated if seq in sequences])
    if not records and not measured_spans and not measured:
        return dict(result, low_fps_reason="no_frame_samples", game_events_reason="no_frame_samples")
    result["low_fps_reason"] = "raw_frame_times_unavailable"
    if measured_spans and measured_events is not None:
        if any(seq in measured_events for seq in sequences):
            result["game_event_spans"] = sorted(span for seq in sequences for span in measured_events.get(seq, ()))
            result["game_events_measured"] = len(result["game_event_spans"])
        result["game_events_covered_seconds"] = sum(round(b*1e6) - round(a*1e6) for a,b in measured_spans) / 1e6
    complete = covered == [tuple(span) for span in session.get("active_spans", [(start, end)])]
    result.update(game_events=sum(events_by_seq[seq] for seq in sequences) if complete else None,
                  game_events_reason=None if complete else "frame_coverage_gap")
    return result


def frame_covered(spans, start, end):
    i = bisect_right(spans, (start, float("inf"))) - 1
    return i >= 0 and end <= spans[i][1]


def confirmed_desktop_windows(evidence, windows):
    # AHK samples every two seconds. Its intersection identifies the process,
    # but the native trace records the full window, including the switch edges.
    desktop = defaultdict(list)
    for start, end, pid, _, kind, _ in evidence:
        if pid and kind == "non_game":
            desktop[pid].append((start.timestamp(), end.timestamp()))
    by_pid = {pid: merge(spans) for pid, spans in desktop.items()}
    for pid, start, end in windows:
        spans = by_pid.get(pid, ())
        i = bisect_right(spans, (start, float("inf")))
        if (i and spans[i-1][1] > start) or (i < len(spans) and spans[i][0] < end):
            yield start, end


def game_frame_evidence(game_windows, batches, frame_rows):
    crossing, isolated = [], []
    batch_peaks, observed_peaks = {}, {}
    samples, receipts, untimed = defaultdict(list), defaultdict(list), defaultdict(list)

    def add_peak(peaks, seq, at, ms, last):
        peak, previous = peaks.get((seq, at), (0, last))
        peaks[seq, at] = (max(ms, peak), max(last, previous))

    for seq, start, end, ms, source, long_frames in batches:
        s,e = game_windows[seq]
        if source == "presentmon" and long_frames is not None:
            receipts[seq].append((max(s,start), min(e,end)))
            for at, us in long_frames:
                if s <= at < e:
                    add_peak(batch_peaks, seq, at // GAME_WINDOW * GAME_WINDOW, us / 1000, at)
            continue
        cell = start // GAME_WINDOW * GAME_WINDOW
        if ms >= MICRO and end >= cell + GAME_WINDOW:
            crossing.append((seq, cell, start, end, ms, source))
            continue
        # A batch with no long frames proves the same for its foreground portion.
        receipts[seq].append((max(s,start), min(e,end)))
        if ms >= MICRO:
            add_peak(batch_peaks, seq, cell, ms, end)

    for seq, at, ms, observed_at, fps_sum, n in frame_rows:
        s,e = game_windows[seq]
        start,end = max(s,at),min(e,at+GAME_WINDOW)
        if n:
            samples[seq].append((start,end,fps_sum,n))
        if ms is not None and ms >= MICRO:
            add_peak(observed_peaks, seq, at, ms, parse_utc(observed_at).timestamp())

    candidates = Counter()
    for seq, cell, start, end, ms, source in crossing:
        right = end // GAME_WINDOW * GAME_WINDOW
        if right == cell + GAME_WINDOW and (seq,cell) in batch_peaks and (seq,right) in batch_peaks:
            # Both cells already belong to one event. No frame timestamp is needed.
            receipts[seq].append((start,end))
            add_peak(batch_peaks, seq, right, ms, end)
            continue
        reason = "rtss_frame_timing_unavailable" if source == "rtss" else "legacy_frame_timing_unavailable"
        untimed[reason].append((start,end))
        candidates[seq,cell] += 1
        candidates[seq,right] += 1

    coverage = {seq: merge(spans) for seq, spans in receipts.items()}
    peaks = batch_peaks.copy()
    for (seq, at), (ms, last) in observed_peaks.items():
        s,e = game_windows[seq]
        if not frame_covered(coverage.get(seq, ()), max(s,at), min(e,at+GAME_WINDOW)):
            add_peak(peaks, seq, at, ms, last)
    for seq, cell, start, end, ms, source in crossing:
        # A single batch spanning two adjacent cells proves one group, without
        # proving which cell fired. Neither neighbour may be another candidate.
        nearby = [(seq,cell+i*GAME_WINDOW) for i in (-1,0,1,2)]
        if (end < cell + 2*GAME_WINDOW and not any(key in peaks for key in nearby)
                and [candidates[key] for key in nearby] == [0,1,1,0]):
            isolated.append((seq,start,end,ms))
    return samples, coverage, peaks, batch_peaks, untimed, isolated


def explain_game_gaps(uncovered, reasons, start, end):
    gaps = []
    for reason, spans in reasons:
        matched = intersect(uncovered, spans)
        gaps.extend(dict(start=start,end=end,reason=reason) for start,end in matched)
        uncovered = intersect(uncovered, missing(matched, start, end))
    return sorted(gaps, key=lambda gap: gap["start"])


# Confirm that the stored frame evidence still belongs to exactly these intervals.
# xmin changes on updates as well as late inserts, including independent backfills.
GAME_VERSIONS = """
WITH game_slices AS (
  SELECT * FROM jsonb_to_recordset('{games}'::jsonb) g(seq int,s timestamptz,e timestamptz)
)
SELECT json_build_array(seq,raw.version,extra.version)
FROM game_slices g
CROSS JOIN LATERAL (
  SELECT md5(string_agg((timestamp,xmin)::text,',' ORDER BY timestamp)) AS version
  FROM public.fact_system_hardware
  WHERE timestamp BETWEEN g.s-interval '2 seconds' AND g.e+interval '2 seconds'
    AND timestamp BETWEEN :'after_utc'::timestamptz AND :'until_utc'::timestamptz+interval '2 seconds'
) raw
CROSS JOIN LATERAL (
  SELECT md5(string_agg((sampled_at,xmin)::text,',' ORDER BY sampled_at)) AS version
  FROM public.frame_submission_evidence
  WHERE sampled_at BETWEEN g.s-interval '2 seconds' AND g.e+interval '2 seconds'
) extra;
"""

# For long sessions, combine counts of each measured duration before computing
# the percentile. Do not cut a foreground interval or average two percentiles.
PART_FIELDS = GAME_FIELDS[:GAME_FIELDS.index("'session_lows'")] + """
  'durations',(SELECT json_agg(json_build_array(low_key,us,n)) FROM frame_counts),
  'windows',(SELECT json_agg(json_build_array(low_key,covered_seconds,complete)) FROM low_windows),
  """ + GAME_FIELDS[GAME_FIELDS.index("'games'"):]


def read_game_batches(games, sessions, start, end, deadline):
    slices, chunks, elapsed = [], [], 0
    for seq, (a,b,*_) in enumerate(games):
        duration = (b-a).total_seconds()
        if slices and elapsed + duration > 9000:
            chunks.append(slices)
            slices, elapsed = [], 0
        slices.append(seq)
        elapsed += duration
    if slices:
        chunks.append(slices)
    # Several short statements share one Docker attachment and one read snapshot.
    fields = GAME_FIELDS if len(chunks) == 1 else PART_FIELDS
    sql = GAME_HISTOGRAMS + "SELECT json_build_object(" + fields + ");"
    statements = "\n".join(bind_games(sql, games, sessions, seqs) for seqs in chunks)
    records = query(ARCHIVE_SETUP + "SET work_mem='128MB';\nBEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
                    + statements + "\nCOMMIT;", start, end, timeout=deadline-time.monotonic())
    if len(chunks) == 1:
        return records[0]
    merged, bins, windows = defaultdict(list), defaultdict(Counter), defaultdict(list)
    for data in records:
        for key, us, n in data.pop("durations") or ():
            bins[key][us] += n
        for key, duration, complete in data.pop("windows") or ():
            windows[key].append((duration, complete))
        for key, values in data.items():
            merged[key].extend(values or ())
    measured, lows = {}, {}
    for key, spans in windows.items():
        elapsed = sum(t or 0 for t, _ in spans)
        if not elapsed:
            continue
        counts = bins[key]
        n = sum(counts.values())
        target = min(n-1, n*99//100)
        fps = None
        for us, count in sorted(counts.items()):
            target -= count
            if target < 0:
                fps = 1e6 / us
                break
        measured[key] = (fps, elapsed)
        lows[key] = fps if all(ok for _, ok in spans) else None
    return dict(merged, measured_lows=measured, session_lows=lows)


def read_game_parts(games, sessions, lower, until, deadline, parts):
    """Reuse completed session results and enough evidence for the moving seven-day window."""
    windows = [(s.timestamp(),e.timestamp()) for s,e,*_ in games]
    coverage, peaks, batch_peaks, untimed, isolated = {}, {}, {}, defaultdict(list), []
    through = 0
    signatures = query(ARCHIVE_SETUP + bind_games(GAME_VERSIONS, games, {}), lower, until,
                       timeout=deadline-time.monotonic()) if games else []
    versions = {seq: (raw,extra) for seq,raw,extra in signatures}
    pending, keep = [], set()

    def replay(indices, proof):
        nonlocal through
        through = max(through, proof['through'])
        for i, spans in proof['coverage']:
            coverage[indices[i]] = list(map(tuple, spans))
        for i, at, ms, last in proof['peaks']:
            peaks[indices[i], at] = ms,last
        for i, at in proof['batch']:
            batch_peaks[indices[i], at] = True
        for reason, spans in proof['untimed'].items():
            untimed[reason].extend(map(tuple, spans))
        isolated.extend((indices[i], *event) for i, *event in proof['isolated'])

    for key,row in sessions.items():
        indices = session_sequences(row, games)
        if not indices:
            # The rolling cutoff may hide the actual start of the oldest game.
            indices = [i for i,(s,e,name,*_) in enumerate(games)
                       if name == row['game_name'] and e <= parse_utc(row['end'])]
        token = _frame_key(row, [games[i] for i in indices], versions=[versions[i] for i in indices])
        keep.add(token)
        cached = parts.get(token) or _cached(_frame_file(row, True), token)
        if cached and cached['row'].get('frame_stats_version') == FRAME_STATS_VERSION:
            parts[token] = cached
            row.update({k:v for k,v in cached['row'].items() if k not in row})
            replay(indices, cached)
        else:
            pending.append((key,row,indices,token))
    for key in parts.keys() - keep:
        del parts[key]

    while pending:
        group, length = [], 0
        while pending and (not group or length + pending[0][1]['seconds'] <= 27000):
            item = pending.pop(0)
            group.append(item)
            length += item[1]['seconds']
        seqs = [i for _,_,indices,_ in group for i in indices]
        local = [games[i] for i in seqs]
        targets = {key:row for key,row,_,_ in group}
        data = read_game_batches(local, targets, lower, until, deadline)
        frame_rows = data.get('games') or ()
        samples, spans, observed, timed, missing_times, singles = game_frame_evidence(
            [windows[i] for i in seqs], data.get("game_batches") or (), frame_rows)
        events = Counter(seq for seq, at in observed if (seq, at-GAME_WINDOW) not in observed)
        events.update(seq for seq, *_ in singles)
        measure_sessions(targets, local, data, samples, events, spans, timed, singles)
        last = {}
        for seq, _, _, stamp, *_ in frame_rows:
            last[seq] = max(last.get(seq,0), parse_utc(stamp).timestamp())
        offset = 0
        for key,row,indices,token in group:
            row["frame_verified_at"] = format_utc(dt.datetime.now(dt.timezone.utc))
            local_ids = range(offset, offset+len(indices))
            proof = dict(row=dict(row), through=max((last.get(i,0) for i in local_ids),default=0),
                         coverage=[[i-offset,spans[i]] for i in local_ids if i in spans],
                         peaks=[[i-offset,at,*x] for (i,at),x in observed.items() if i in local_ids],
                         batch=[[i-offset,at] for i,at in timed if i in local_ids],
                         isolated=[[i-offset,*x] for i,*x in singles if i in local_ids],
                         untimed={reason:[(a,b) for a,b in gaps if any(windows[i][0] <= a < windows[i][1] for i in indices)]
                                  for reason,gaps in missing_times.items()})
            replay(indices, proof)
            if row['start'] and parse_utc(row['end']) < until-dt.timedelta(seconds=RECORDING_TAIL_SECONDS):
                parts[token] = proof
                _save(_frame_file(row, True), proof)
            offset += len(indices)
    return coverage, peaks, batch_peaks, untimed, isolated, through


def _session_summaries(history):
    # Keep the two legacy summaries small when a consumer reads just the latest game.
    for key in SESSION_KEYS:
        if row := history[key]:
            history[key] = dict(low_fps=None, low_fps_reason="raw_frame_times_unavailable") | {
                k:v for k,v in row.items() if k not in ("sample_count", "fps_points", "frame_points", "fps_gaps", "frame_step_seconds", "bucket_seconds", "game_event_spans")}
    history["low_fps_since"] = remember_low_fps_date(history)


def _read_smooth_totals(sql, lower, until, deadline):
    remaining = deadline - time.monotonic()
    try:
        data, = query(HANG_PROBE_PRELUDE + sql, lower, until, timeout=remaining - min(3, remaining/4))
    except ActivityQueryError:
        if time.monotonic() >= deadline:
            raise
        fallback = sql.replace(":ta_hang_probe_source", NO_HANG_PROBES).replace(
            "'probe_not_committed'", "'probe_read_failed'")
        data, = query(fallback, lower, until, timeout=deadline-time.monotonic())
    return data


def read_smooth_history(until=None, *, timeout=20, parts=None, evidence_parts=None):
    """Read game sessions plus observed events for 24 hours and seven Beijing calendar days."""
    with history_connection(timeout), ThreadPoolExecutor(max_workers=1) as pool:
        return _read_smooth_history(until, timeout, parts, evidence_parts, pool)


def _read_smooth_history(until, timeout, parts, evidence_parts, pool):
    until = until or dt.datetime.now(dt.timezone.utc)
    if until.utcoffset() is None:
        raise ValueError("until must include a timezone")
    until = until.astimezone(dt.timezone.utc)
    deadline = time.monotonic() + timeout
    midnight = until.astimezone(CST).replace(hour=0, minute=0, second=0, microsecond=0)
    week = midnight - 6 * DAY
    lower = until - 7 * DAY
    history = dict(at=format_utc(until))
    def measure(rows, evidence):
        return measure_archive(rows, evidence, deadline, history)

    def load_archive():
        path = FRAME_CACHE / "anchors.json"
        try:
            index = json.loads(path.read_bytes())
        except (OSError, ValueError):
            index = {}
        old = index.get("anchors")
        with history_connection(timeout):
            rows = archive_before(lower, deadline, measure, index)
        if index.get("anchors") is not old:
            _save(path, index)
        return rows

    archive_job = pool.submit(load_archive) if parts is not None else None
    evidence = read_game_evidence(lower, until, timeout=min(25, timeout / 2), parts=evidence_parts)
    games = game_spans(evidence)
    history.update(summarize_game_history(evidence, until, sessions_from=lower))
    excluded = merge((s,e) for s,e,_,_,kind,_ in evidence if kind == "away")
    excluded_json = json.dumps([dict(s=format_utc(s),e=format_utc(e)) for s,e in excluded])
    sessions = {SESSION_KEYS[i] if i < len(SESSION_KEYS) else str(i): row
                for i, row in enumerate(history["sessions"])}
    split = parts is not None or sum(row["seconds"] for row in sessions.values()) > 9000
    if split:
        classified = read_game_parts(games, sessions, lower, until, deadline, parts if parts is not None else {})
    sql = ARCHIVE_SETUP + "SET work_mem='128MB';\n" + bind_games(
        SQL.replace("{away}", excluded_json), [] if split else games, {} if split else sessions)
    try:
        data = _read_smooth_totals(sql, lower, until, deadline)
    except ActivityQueryError as error:
        if split:
            # Only completed foreground sessions survive a failed desktop/hang query.
            _session_summaries(history)
            error.game_history = dict(history, archive_state="budget",
                                      window={"from":format_utc(until-DAY), "to":format_utc(until)})
        raise
    away = [(s.timestamp(), e.timestamp()) for s,e in excluded]
    starts = [s for s,_ in away]
    events, active = [], {}
    frame_rows = data["games"] or []
    game_windows = [(s.timestamp(),e.timestamp()) for s,e,*_ in games]
    if split:
        coverage_by_seq, peaks, batch_peaks, untimed, isolated, through = classified
    else:
        samples_by_seq, coverage_by_seq, peaks, batch_peaks, untimed, isolated = game_frame_evidence(
            game_windows, data.get("game_batches") or (), frame_rows)
        through = max((parse_utc(row[3]).timestamp() for row in frame_rows),default=0)
    events_by_seq = Counter()
    measured = [span for spans in coverage_by_seq.values() for span in spans]
    unmeasured_games = merge(span for seq, (s,e) in enumerate(game_windows)
                             for span in missing(coverage_by_seq.get(seq, ()), s, e))
    for (seq, at), (ms, last_observed) in sorted(peaks.items()):
        s,e,title,_,exe = games[seq]
        start,end = max(s.timestamp(),at),min(e.timestamp(),at+GAME_WINDOW)
        prior = active.get(seq)
        if prior and prior["end"] == start:
            prior.update(end=end,max_frame_ms=max(prior["max_frame_ms"],ms),
                         last_observed=max(prior["last_observed"],last_observed))
        else:
            prior = dict(id=f"game:{start}:{exe}",kind="game",start=start,end=end,game_name=title,
                         process_name=exe,max_frame_ms=ms,last_observed=last_observed)
            events.append(prior)
            events_by_seq[seq] += 1
        active[seq] = prior

    batch_events = []
    for seq, start, end, ms in isolated:
        _,_,title,_,exe = games[seq]
        events_by_seq[seq] += 1
        batch_events.append(dict(id=f"game:{start}:{exe}",kind="game",start=start,end=end,game_name=title,
                                 process_name=exe,max_frame_ms=ms,last_observed=end))

    active = {}
    for at, key, pid, name in data["hung"] or []:
        i = bisect_right(starts, at) - 1
        if i >= 0 and at < away[i][1]:
            slot = (at // HANG_STEP) * HANG_STEP
            slot_end = min(slot + HANG_STEP, until.timestamp())
            j_lo = max(0, bisect_right(starts, slot) - 1)
            j_hi = bisect_left(starts, slot_end)
            slices = missing(away[j_lo:j_hi], slot, slot_end)
            if not slices:
                active.pop((key,pid),None)
                continue
        else:
            slices = [(at, min(at+HANG_STEP, until.timestamp(), away[i+1][0] if i+1 < len(away) else float("inf")))]
        for start, end in slices:
            s_i = bisect_right(starts, start) - 1
            prior = active.get((key,pid))
            if (prior and 0 < at-prior["last_observed"] < HANG_STEP*1.5
                    and (s_i < 0 or away[s_i][1] <= max(prior["last_observed"], prior["start"]))):
                prior.update(end=max(prior["end"], end),last_observed=at,samples=prior["samples"]+1)
            else:
                identity = blake2s(f"{start}/{key}/{pid}".encode(),digest_size=8).hexdigest()
                prior = dict(id=f"hang:{identity}",kind="hang",start=start,end=end,process_name=name,
                             last_observed=at,samples=1)
                events.append(prior)
            active[key,pid] = prior

    known = merge((s.timestamp(),e.timestamp()) for s,e,_,_,kind,_ in evidence if kind in ("away","non_game"))
    unknown = merge((s.timestamp(),e.timestamp()) for s,e,_,_,kind,_ in evidence if kind == "unknown")
    recorded = merge((s.timestamp(),e.timestamp()) for s,e,_,_,_,_ in evidence)
    identified = merge((s.timestamp(),e.timestamp()) for s,e,_,_,kind,_ in evidence if kind != "unknown")
    desktop = confirmed_desktop_windows(evidence, data.get("focus_windows") or ())
    known = merge(known + intersect(desktop, missing(recorded, lower.timestamp(), until.timestamp())))
    recording = data["recorded"] or []
    tail = recording_tail(until)
    open_span = open_recording_span(data.get("open_foreground"), until)
    sampled = {a: (at, complete, gaps) for a, at, complete, gaps in data["sampled"] or []}

    def events_in(a, b):
        # A crossing batch cannot be attributed to either side of a cutoff.
        return ([x for x in events if a <= x["start"] < b]
                + [x for x in batch_events if a <= x["start"] and x["end"] < b])

    def counts(start, end, *, include_gaps=False):
        a,b = start.timestamp(),end.timestamp()
        seen = events_in(a,b)
        observed = sum(event["kind"] == "game" for event in seen)
        hangs = sum(event["kind"] == "hang" for event in seen)
        clip = lambda spans: [(max(a,s), min(b,e)) for s,e in spans if a < e and b > s]
        cell = ceil(a / GAME_WINDOW) * GAME_WINDOW
        # The first counted cell may continue an event that began before the window.
        boundary = [(cell, min(e,b,cell+GAME_WINDOW)) for seq,(s,e) in enumerate(game_windows)
                    if s < a and cell < min(b,e) and (seq,cell) in batch_peaks
                    and not frame_covered(coverage_by_seq.get(seq, ()), max(s,cell-GAME_WINDOW), cell)]
        uncovered = merge(missing(clip(known+measured), a, b) + clip(unmeasured_games) + boundary)
        game_complete = a < b and not uncovered
        program_at, hang_complete, hang_gaps = sampled.get(a, (None, False, []))
        present = clip(recorded)
        gaps = recording_gaps(recording, a, b)
        gaps, pending_spans = split_open_recording_gaps(
            gaps, open_span if end == until else None, a, b, tail=tail if end == until else None)
        unrecognized = sum(e-s for s,e in present) - sum(e-s for s,e in clip(identified))
        game_event_gaps = explain_game_gaps(uncovered, [
            ("foreground_recording_missing", gaps),
            *untimed.items(),
            ("frame_coverage_missing", unmeasured_games),
            ("game_count_boundary_unconfirmed", boundary),
            ("foreground_identity_unconfirmed", unknown),
            ("foreground_recording_pending", pending_spans),
            ("foreground_evidence_discontinuous", [(a,b)]),
        ], a, b) if include_gaps else None
        return dict(game_events=observed if observed or game_complete else None, game_complete=game_complete,
                    game_uncovered_seconds=round(sum(e-s for s,e in gaps),3),
                    game_unrecognized_seconds=round(max(0,unrecognized),3),
                    program_hangs=hangs if hangs or program_at is not None or hang_complete else None,
                    hang_complete=hang_complete,program_sampled_at=program_at,
                    **(dict(game_uncovered_spans=gaps, game_recording_basis=RECORDING_BASIS,
                            game_recording_pending_spans=pending_spans,
                            game_event_gaps=game_event_gaps, hang_event_gaps=hang_gaps) if include_gaps else {}))

    start = until - DAY
    window = {"from":format_utc(start),"to":format_utc(until)}
    if not split:
        measure_sessions(sessions, games, data, samples_by_seq, events_by_seq, coverage_by_seq, batch_peaks, isolated)
        for row in sessions.values():
            _frame_key(row, [games[i] for i in session_sequences(row, games)])
            row["frame_verified_at"] = format_utc(dt.datetime.now(dt.timezone.utc))
    fill_archive_game_sessions(history, lower, deadline, recent=evidence, measure=measure, pending=archive_job)
    cutoff = (until-30*DAY).timestamp()
    for row in history.get("sessions", ()):
        windows = row.pop("_cutoff_batches", ())
        if windows and row["active_spans"][0][0] < cutoff < row["active_spans"][-1][1]:
            inside = [(n,d) for a,b,n,d in windows if a >= round(cutoff*1e6)]
            row.update(frame_count_30d=sum(n for n,d in inside),covered_seconds_30d=sum(d for n,d in inside))
    _session_summaries(history)
    summary = counts(start,until,include_gaps=True)
    frames_through = max([through] + [b for _, b in measured]
                         + [event["end"] for event in batch_events], default=0)
    return dict(summary=summary,game_history=history,
                daily_stutters=[dict(day=(week+i*DAY).date().isoformat(),
                    **counts(week+i*DAY,min(week+(i+1)*DAY,until))) for i in range(7)],
                stutters=dict(window=window,events=sorted(
                    events_in(start.timestamp(), until.timestamp()),key=lambda event: event["start"]),
                    observed_at=dict(hang=summary["program_sampled_at"],
                        game=format_utc(dt.datetime.fromtimestamp(frames_through, dt.timezone.utc))
                             if frames_through >= start.timestamp() else None),
                    method=dict(game_window_seconds=GAME_WINDOW,hang_sample_seconds=HANG_STEP,
                        hang_threshold_seconds=HANG_THRESHOLD,hardware_sample_seconds=HARDWARE_STEP,
                        game_min_ms=MICRO,severe_min_ms=SEVERE,frame_peak_basis="timed_frames_with_observed_fallback",
                        hang_basis="window_probe_receipts_and_activity_samples")),
                fps=dict(sources_at=data["last_frame"],
                         sources=[dict(start=s,end=e,process_name=PureWindowsPath(name).name if name else None,
                                       fps=fps,fps_basis=basis,pid=pid,sample_count=n,coverage_gap=sparse)
                                  for s,e,name,fps,basis,pid,n,sparse in data["bands"] or []],apps=data["apps"] or []))
