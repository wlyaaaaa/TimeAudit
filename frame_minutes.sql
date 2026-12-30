\set ON_ERROR_STOP on
-- Install in an existing TimeAudit database via psql. The collector stays online.
SET timezone = 'Asia/Shanghai';
SET lock_timeout = '100ms';
SET statement_timeout = '5s';

BEGIN;
CREATE TABLE IF NOT EXISTS public.hardware_frame_minute (
    m timestamptz PRIMARY KEY, ready boolean NOT NULL DEFAULT true,
    samples int NOT NULL DEFAULT 0,
    cur_sum double precision NOT NULL DEFAULT 0, cur_count int NOT NULL DEFAULT 0,
    av_sum double precision NOT NULL DEFAULT 0, av_count int NOT NULL DEFAULT 0,
    lo real, ft real
) WITH (fillfactor=80);

-- Only independent submission evidence belongs here. Never rewrite a hardware fact.
CREATE TABLE IF NOT EXISTS public.frame_submission_evidence (
    sampled_at timestamptz PRIMARY KEY, pid int NOT NULL, exe text NOT NULL,
    started_at timestamptz NOT NULL, ended_at timestamptz NOT NULL,
    recording text NOT NULL, chain text NOT NULL, submissions numeric[] NOT NULL,
    CHECK (ended_at-started_at BETWEEN interval '0.5s' AND interval '2s')
);
-- First install of this wallpaper exclusion policy invalidates the old slots.
-- Rerunning this file after an interruption only fills outstanding half-hour batches.
SELECT to_regprocedure('public.frame_seconds(jsonb)') IS NULL
    OR to_regprocedure('public.frame_wallpaper(jsonb)') IS NULL
    OR obj_description(to_regprocedure('public.frame_wallpaper(jsonb)'), 'pg_proc') IS DISTINCT FROM 'wallpaper_exclude_all_v2'
    AS refresh_windows \gset

-- Exclude dynamic wallpaper renderers and UI from all frame metrics (cur, av, lo, ft).
CREATE OR REPLACE FUNCTION public.frame_wallpaper(q jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT (q->>'frame_peak_excluded' = 'desktop_renderer' OR
        lower(q#>>'{frame_source,exe}') IN ('wallpaper32.exe','wallpaper64.exe','wallpaperui.exe')) IS TRUE
$$;
COMMENT ON FUNCTION public.frame_wallpaper(jsonb) IS 'wallpaper_exclude_all_v2';
CREATE OR REPLACE FUNCTION public.frame_seconds(batch jsonb)
RETURNS double precision LANGUAGE sql STABLE STRICT PARALLEL SAFE AS $$
    SELECT seconds FROM (
        SELECT CASE WHEN batch ? 'seconds' THEN (batch->>'seconds')::float8
                    ELSE extract(epoch FROM (batch->>'end')::timestamptz-(batch->>'start')::timestamptz)::float8 END seconds
    ) d WHERE seconds BETWEEN 0.5 AND 2 AND (batch->>'frame_count')::bigint >= 0
        AND batch->>'source' IN ('rtss','presentmon')
        AND (batch->>'end')::timestamptz > (batch->>'start')::timestamptz
$$;

CREATE OR REPLACE FUNCTION public.frame_batch_rate(batch jsonb)
RETURNS double precision LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT (batch->>'frame_count')::bigint / public.frame_seconds(batch)
$$;

CREATE OR REPLACE FUNCTION public.frame_evidence(at_time timestamptz, q jsonb, state text)
RETURNS jsonb LANGUAGE plpgsql STABLE PARALLEL SAFE AS $$
DECLARE batch jsonb := q->'game_frame_histogram';
BEGIN
    IF state IS DISTINCT FROM 'active' OR q IS NULL OR q ? 'fps_identity_pending' OR public.frame_wallpaper(q) THEN RETURN NULL; END IF;
    IF public.frame_seconds(batch) IS NOT NULL THEN
        IF batch ? 'seconds' AND q ? 'game_displayed_fps' AND q->>'game_displayed_fps' IS NULL THEN RETURN NULL; END IF;
        RETURN batch;
    END IF;
    IF at_time IS NOT NULL AND q ? 'game_frame_reject_reason' AND q#>>'{frame_source,foreground_match}'='true' THEN
        SELECT jsonb_build_object('source','presentmon','start',started_at,'end',ended_at,
                   'frame_count',cardinality(submissions),'timing_reject_reason','submission_times_only',
                   'recording',recording,'chain',chain)
        INTO batch FROM public.frame_submission_evidence
        WHERE sampled_at=at_time AND pid::text=q#>>'{frame_source,pid}' AND exe=q#>>'{frame_source,exe}';
        RETURN batch;
    END IF;
    RETURN NULL;
END $$;

-- A legacy multiframe estimate is only useful when the source never recorded a game counter.
CREATE OR REPLACE FUNCTION public.frame_window(q jsonb, av real, state text, raw_fps real, jitter real)
RETURNS double precision LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT CASE WHEN public.frame_wallpaper(q)
              OR q ?| ARRAY['fps_identity_pending','game_displayed_fps','game_frame_reject_reason','game_frame_histogram'] THEN NULL
         WHEN state='active' AND av>0
         AND (CASE WHEN q ? 'fps_average_frames' THEN (q->>'fps_average_frames')::int>=2
                   ELSE jitter>0 AND raw_fps>0 AND av<>raw_fps END) THEN av::double precision END
$$;

CREATE OR REPLACE FUNCTION public.frame_rate(q jsonb, av real, state text,
    raw_fps real DEFAULT NULL, jitter real DEFAULT NULL)
RETURNS double precision LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT coalesce(public.frame_batch_rate(public.frame_evidence(NULL,q,state)),
                    public.frame_window(q,av,state,raw_fps,jitter))
$$;

-- Keep the previous accepted end, not the end of a skipped overlapping window.
CREATE OR REPLACE FUNCTION public.frame_step(previous timestamptz[], a timestamptz, b timestamptz)
RETURNS timestamptz[] LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT CASE WHEN b>a AND (previous[1] IS NULL OR a>=previous[1]) THEN ARRAY[b,b]
                ELSE ARRAY[previous[1],NULL::timestamptz] END
$$;
CREATE OR REPLACE AGGREGATE public.frame_take(timestamptz,timestamptz) (
    SFUNC = public.frame_step, STYPE = timestamptz[], PARALLEL = SAFE
);

-- Hardware timestamps bound the indexed read. Attribute each whole counter interval once.
CREATE OR REPLACE FUNCTION public.frame_readings(first_at timestamptz,last_at timestamptz)
RETURNS TABLE("timestamp" timestamptz, measurement_quality jsonb, current_fps real, average_fps real,
    one_percent_low_fps real, frametime_ms real, frametime_jitter real, fps_capture_status text,
    fps_capture_detail text, rate float8, batch jsonb, frame_count bigint, duration float8)
LANGUAGE sql STABLE AS $$
    WITH raw AS MATERIALIZED (
        SELECT h.timestamp,h.measurement_quality,h.current_fps,h.average_fps,h.one_percent_low_fps,
               h.frametime_ms,h.frametime_jitter,h.fps_capture_status,h.fps_capture_detail,
               public.frame_evidence(h.timestamp,h.measurement_quality,h.fps_capture_status) AS x
        FROM public.fact_system_hardware h
        WHERE h.timestamp BETWEEN first_at AND last_at
    ), ordered AS (
        SELECT timestamp,x,(x->>'start')::timestamptz AS a,(x->>'end')::timestamptz AS b
        FROM raw WHERE x IS NOT NULL AND (x->>'start')::timestamptz>=first_at AND (x->>'end')::timestamptz<=last_at
    ), accepted AS MATERIALIZED (
        SELECT timestamp,x,(public.frame_take(a,b) OVER (ORDER BY a,b,timestamp ROWS UNBOUNDED PRECEDING))[2] AS finish
        FROM ordered
    )
    SELECT r.timestamp,r.measurement_quality,r.current_fps,r.average_fps,
           CASE WHEN NOT coalesce(r.x ? 'timing_reject_reason',false) AND (r.x->>'frame_count')::bigint IS DISTINCT FROM 0
                    AND NOT coalesce(r.measurement_quality ? 'game_frame_reject_reason',false) THEN r.one_percent_low_fps END,
           r.frametime_ms,r.frametime_jitter,r.fps_capture_status,r.fps_capture_detail,
           CASE WHEN a.finish IS NOT NULL THEN public.frame_batch_rate(a.x)
                WHEN r.x IS NULL THEN public.frame_window(r.measurement_quality,r.average_fps,r.fps_capture_status,
                                                         r.current_fps,r.frametime_jitter) END,
           a.x,(a.x->>'frame_count')::bigint,public.frame_seconds(a.x)
    FROM raw r LEFT JOIN accepted a ON r.timestamp=a.timestamp AND a.finish IS NOT NULL
$$;


-- Preserve independent frame-time checks, even when the display sample is missing.
CREATE OR REPLACE FUNCTION public.frame_valid(current_fps real, average_fps real,
    frametime_ms real, fps_capture_status text, fps_capture_detail text, measurement_quality jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT CASE WHEN public.frame_wallpaper(measurement_quality) THEN false
        WHEN fps_capture_status='active' AND fps_capture_detail='rtss_shared_memory_frame'
                     AND frametime_ms BETWEEN 0.1 AND 1 AND current_fps BETWEEN 1000 AND 10000
                THEN abs(frametime_ms-1000.0/nullif(current_fps,0)) < 0.001
        WHEN current_fps BETWEEN 0.5 AND 1000 THEN
        ((fps_capture_detail = 'rtss_shared_memory_frame'
            AND measurement_quality->>'fps_current_semantics' = 'latest_frame_reciprocal')
         OR average_fps BETWEEN 0.5 AND 1000 OR average_fps IS NULL OR average_fps = 0)
        AND (fps_capture_status = 'active' OR fps_capture_status IS NULL)
        AND frametime_ms BETWEEN 0.5 AND 2000
        AND ((fps_capture_detail = 'rtss_shared_memory_frame' AND measurement_quality IS NULL)
             OR ABS(frametime_ms - 1000.0 / current_fps) <= GREATEST(3.0, (1000.0 / current_fps) * 0.35))
        ELSE false END
$$;

-- Historical bins retain tenths of a millisecond. No frames means no peak.
CREATE OR REPLACE FUNCTION public.frame_peak_ms(q jsonb, last_ms real)
RETURNS real LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT CASE WHEN public.frame_wallpaper(q) THEN NULL
        WHEN (q->'game_frame_histogram') ? 'timing_reject_reason' OR q ? 'game_frame_reject_reason' THEN NULL
        WHEN jsonb_typeof(q->'game_frame_histogram'->'bins')='array' THEN
        (SELECT max((bin->>0)::real)/1000 FROM jsonb_array_elements(q->'game_frame_histogram'->'bins') bin)
        ELSE last_ms END
$$;

-- Match the collector's lock order: source first, then its minute trigger target.
LOCK TABLE public.fact_system_hardware, public.fact_window_hang_probe IN SHARE ROW EXCLUSIVE MODE NOWAIT;

-- Invalidate pre-migration minutes only once. A retry resumes unfinished slots.
ALTER TABLE public.hardware_frame_minute ADD COLUMN IF NOT EXISTS fps_estimated boolean;
ALTER TABLE public.hardware_frame_minute ADD COLUMN IF NOT EXISTS rate_sum double precision NOT NULL DEFAULT 0;
ALTER TABLE public.hardware_frame_minute ADD COLUMN IF NOT EXISTS rate_count int NOT NULL DEFAULT 0;
ALTER TABLE public.hardware_frame_minute ADD COLUMN IF NOT EXISTS window_sum double precision;
ALTER TABLE public.hardware_frame_minute ADD COLUMN IF NOT EXISTS window_count int NOT NULL DEFAULT 0;
ALTER TABLE public.hardware_frame_minute ALTER COLUMN window_sum SET DEFAULT 0;
ALTER TABLE public.hardware_frame_minute ALTER COLUMN fps_estimated SET DEFAULT false;

ALTER TABLE public.hardware_frame_minute
    ADD COLUMN IF NOT EXISTS measured_seconds float8 NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS latest_fps float8,
    ADD COLUMN IF NOT EXISTS latest_at timestamptz,
    ADD COLUMN IF NOT EXISTS batch_end timestamptz;

-- A conflict on the hardware timestamp does not fire an AFTER INSERT trigger.
CREATE OR REPLACE FUNCTION public.frame_add_sample() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    slot timestamptz := date_trunc('minute', NEW.timestamp);
    ok boolean;
    has_avg boolean;
    rate double precision;
    estimated boolean;
    batch jsonb;
    elapsed float8;
    a timestamptz;
    b timestamptz;
    previous_end timestamptz;
BEGIN
    IF slot < date_trunc('minute', statement_timestamp()) - interval '30 days' THEN RETURN NULL; END IF;
    ok := public.frame_valid(NEW.current_fps, NEW.average_fps, NEW.frametime_ms,
                            NEW.fps_capture_status, NEW.fps_capture_detail, NEW.measurement_quality);
    has_avg := ok AND NEW.average_fps BETWEEN 0.5 AND 1000;
    batch := public.frame_evidence(NEW.timestamp, NEW.measurement_quality, NEW.fps_capture_status);
    a := (batch->>'start')::timestamptz;
    b := (batch->>'end')::timestamptz;
    elapsed := public.frame_seconds(batch);
    rate := coalesce((batch->>'frame_count')::bigint / elapsed,
             public.frame_window(NEW.measurement_quality,NEW.average_fps,NEW.fps_capture_status,
                                 NEW.current_fps,NEW.frametime_jitter));
    estimated := rate IS NOT NULL AND elapsed IS NULL;
    IF a < slot THEN
        SELECT batch_end INTO previous_end FROM public.hardware_frame_minute WHERE m=slot-interval '1 minute';
    END IF;
    -- A late boundary insert can affect a minute that has already been counted.
    IF b > slot + interval '58s' AND NEW.timestamp < statement_timestamp()-interval '2s' THEN
        UPDATE public.hardware_frame_minute SET ready=false WHERE m=slot+interval '1 minute' AND samples>0;
    END IF;
    INSERT INTO public.hardware_frame_minute AS t
        (m, samples, cur_sum, cur_count, av_sum, av_count, lo, ft, fps_estimated, rate_sum, rate_count, window_sum, window_count,
         measured_seconds, latest_fps, latest_at, batch_end, ready)
    VALUES (slot, 1, CASE WHEN ok THEN NEW.current_fps ELSE 0 END, CASE WHEN ok THEN 1 ELSE 0 END,
            CASE WHEN has_avg THEN NEW.average_fps ELSE 0 END, CASE WHEN has_avg THEN 1 ELSE 0 END,
            CASE WHEN ok AND NOT coalesce(batch ? 'timing_reject_reason',false)
                 AND NOT coalesce(NEW.measurement_quality ? 'game_frame_reject_reason',false)
                 AND (batch->>'frame_count')::bigint IS DISTINCT FROM 0 AND NEW.one_percent_low_fps BETWEEN 0.1 AND 1000 THEN NEW.one_percent_low_fps END,
            CASE WHEN ok THEN public.frame_peak_ms(NEW.measurement_quality, NEW.frametime_ms) END,
            estimated, coalesce(rate,0), (rate IS NOT NULL)::int, coalesce((batch->>'frame_count')::bigint,0),
            (batch IS NOT NULL)::int,coalesce(elapsed,0),rate,CASE WHEN rate IS NOT NULL THEN NEW.timestamp END,
            b,coalesce(a>=previous_end,true))
    ON CONFLICT (m) DO UPDATE SET
        ready = t.ready AND excluded.ready AND coalesce(a>=t.batch_end,true),
        measured_seconds=t.measured_seconds+excluded.measured_seconds,
        latest_fps=CASE WHEN t.latest_at IS NULL OR excluded.latest_at>t.latest_at THEN excluded.latest_fps ELSE t.latest_fps END,
        latest_at=greatest(t.latest_at,excluded.latest_at), batch_end=greatest(t.batch_end,excluded.batch_end),
        samples = t.samples + 1, fps_estimated = CASE WHEN t.fps_estimated IS NOT NULL THEN t.fps_estimated OR excluded.fps_estimated END,
        window_sum = t.window_sum + excluded.window_sum, window_count = t.window_count + excluded.window_count,
        rate_sum = t.rate_sum + excluded.rate_sum, rate_count = t.rate_count + excluded.rate_count,
        cur_sum = t.cur_sum + excluded.cur_sum, cur_count = t.cur_count + excluded.cur_count,
        av_sum = t.av_sum + excluded.av_sum, av_count = t.av_count + excluded.av_count,
        lo = least(t.lo, excluded.lo), ft = greatest(t.ft, excluded.ft);
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION public.frame_prune() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM public.frame_submission_evidence e WHERE NOT EXISTS (SELECT FROM public.fact_system_hardware h WHERE h.timestamp=e.sampled_at);
    DELETE FROM public.hardware_frame_minute
    WHERE m < date_trunc('minute', statement_timestamp()) - interval '30 days';
    RETURN NULL;
END $$;

-- Inclusive bounds, including a sample precisely on the requested upper minute.
CREATE OR REPLACE FUNCTION public.frame_slot_stats(first_at timestamptz, last_at timestamptz,
    clip_first timestamptz, clip_last timestamptz)
RETURNS TABLE(m timestamptz, samples int, cur_sum double precision, cur_count int,
              av_sum double precision, av_count int, lo real, ft real, fps_estimated boolean,
              rate_sum float8, rate_count int, window_sum float8, window_count int,
              measured_seconds float8, latest_fps float8, latest_at timestamptz, batch_end timestamptz)
LANGUAGE sql STABLE AS $$
    WITH r AS MATERIALIZED (
        SELECT *, public.frame_peak_ms(measurement_quality, frametime_ms) AS peak_ms,
               public.frame_valid(current_fps,average_fps,frametime_ms,fps_capture_status,
                                  fps_capture_detail,measurement_quality) AS ok
        FROM public.frame_readings(greatest(clip_first,first_at-interval '3s'),
                                   least(clip_last,last_at+interval '3s'))
        WHERE timestamp BETWEEN first_at AND last_at
    )
    SELECT date_trunc('minute',timestamp), count(*)::int,
           sum(current_fps::float8) FILTER (WHERE ok), count(*) FILTER (WHERE ok)::int,
           sum(average_fps::float8) FILTER (WHERE ok AND average_fps BETWEEN 0.5 AND 1000),
           count(*) FILTER (WHERE ok AND average_fps BETWEEN 0.5 AND 1000)::int,
           min(one_percent_low_fps) FILTER (WHERE ok AND one_percent_low_fps BETWEEN 0.1 AND 1000),
           max(peak_ms) FILTER (WHERE ok), bool_or(rate IS NOT NULL AND duration IS NULL),
           sum(rate), count(rate)::int, sum(frame_count)::float8, count(frame_count)::int,
           sum(duration), (array_agg(rate ORDER BY timestamp DESC) FILTER (WHERE rate IS NOT NULL))[1],
           max(timestamp) FILTER (WHERE rate IS NOT NULL), max((batch->>'end')::timestamptz)
    FROM r GROUP BY 1
$$;

CREATE OR REPLACE FUNCTION public.frame_raw_stats(first_at timestamptz, last_at timestamptz)
RETURNS TABLE(m timestamptz, samples int, cur_sum double precision, cur_count int,
              av_sum double precision, av_count int, lo real, ft real, fps_estimated boolean, rate_sum double precision, rate_count int,
              window_sum double precision, window_count int)
LANGUAGE sql STABLE AS $$
    SELECT m,samples,cur_sum,cur_count,av_sum,av_count,lo,ft,fps_estimated,rate_sum,rate_count,window_sum,window_count
    FROM public.frame_slot_stats(first_at,last_at,first_at,last_at)
$$;


CREATE OR REPLACE FUNCTION public.frame_raw(first_at timestamptz, last_at timestamptz)
RETURNS TABLE(m timestamptz, samples int, cur_sum double precision, cur_count int,
              av_sum double precision, av_count int, lo real, ft real)
LANGUAGE sql STABLE AS $$
    SELECT m, samples, cur_sum, cur_count, av_sum, av_count, lo, ft
    FROM public.frame_raw_stats(first_at,last_at)
$$;

CREATE OR REPLACE FUNCTION public.frame_totals(first_at timestamptz, last_at timestamptz, with_basis boolean)
RETURNS TABLE(m timestamptz, cur double precision, av double precision, lo real, ft real, fps_estimated boolean, frames float8, seconds float8, latest_at timestamptz)
LANGUAGE sql STABLE AS $$
    WITH slots AS MATERIALIZED (
        SELECT g.slot, t.cur_sum, t.cur_count, t.av_sum, t.av_count, t.rate_sum, t.rate_count, t.window_sum, t.window_count, t.lo, t.ft, t.fps_estimated, t.measured_seconds, t.latest_fps, t.latest_at,
               t.ready IS TRUE AND (NOT with_basis OR t.window_sum IS NOT NULL) AND g.slot > date_trunc('minute', first_at)
                   AND g.slot < date_trunc('minute', last_at) AS use_summary
        FROM generate_series(date_trunc('minute',first_at), date_trunc('minute',last_at),
                             interval '1 minute') g(slot)
        LEFT JOIN public.hardware_frame_minute t ON t.m = g.slot
    )
    SELECT s.slot, CASE WHEN with_basis THEN s.latest_fps ELSE s.cur_sum / nullif(s.cur_count,0) END,
           CASE WHEN with_basis THEN s.window_sum / nullif(s.measured_seconds,0) ELSE s.av_sum / nullif(s.av_count,0) END, s.lo, s.ft, with_basis AND s.fps_estimated, s.window_sum, s.measured_seconds, s.latest_at
    FROM slots s WHERE use_summary
    UNION ALL
    -- Missing slots (including downtime) and both partial edges need the original bounds.
    SELECT s.slot, CASE WHEN with_basis THEN r.latest_fps ELSE r.cur_sum / nullif(r.cur_count,0) END,
           CASE WHEN with_basis THEN r.window_sum / nullif(r.measured_seconds,0) ELSE r.av_sum / nullif(r.av_count,0) END, r.lo, r.ft, with_basis AND coalesce(r.fps_estimated,false), r.window_sum, r.measured_seconds, r.latest_at
    FROM slots s LEFT JOIN LATERAL public.frame_slot_stats(greatest(s.slot,first_at),
         least(s.slot + interval '1 minute' - interval '1 microsecond',last_at),first_at,last_at) r ON true
    WHERE NOT use_summary
$$;

CREATE OR REPLACE FUNCTION public.frame_minutes(first_at timestamptz, last_at timestamptz, with_basis boolean)
RETURNS TABLE(m timestamptz, cur double precision, av double precision, lo real, ft real, fps_estimated boolean)
LANGUAGE sql STABLE AS $$
    SELECT m,cur,av,lo,ft,fps_estimated FROM public.frame_totals(first_at,last_at,with_basis)
$$;

-- The legacy viewer labels cur as a single-frame reciprocal. Do not put a rate there.
CREATE OR REPLACE FUNCTION public.frame_minutes(first_at timestamptz, last_at timestamptz)
RETURNS TABLE(m timestamptz, cur double precision, av double precision, lo real, ft real)
LANGUAGE sql STABLE AS $$
    SELECT m, cur, av, lo, ft FROM public.frame_minutes(first_at,last_at,false)
$$;

-- Reserve the history before attaching. Include the next minute for clock rollover.
INSERT INTO public.hardware_frame_minute (m, ready)
SELECT generate_series(date_trunc('minute', statement_timestamp()) - interval '30 days',
                       date_trunc('minute', statement_timestamp()) + interval '1 minute', interval '1 minute'), false
ON CONFLICT DO NOTHING;

\if :refresh_windows
UPDATE public.hardware_frame_minute SET ready=false
WHERE ready AND m BETWEEN date_trunc('minute', statement_timestamp()) - interval '30 days'
            AND date_trunc('minute', statement_timestamp());
\endif
CREATE OR REPLACE TRIGGER frame_add AFTER INSERT ON public.fact_system_hardware
FOR EACH ROW EXECUTE FUNCTION public.frame_add_sample();
-- main.auto_retention_cleanup issues this DELETE even when it finds no expired probes.
CREATE OR REPLACE TRIGGER frame_cleanup AFTER DELETE ON public.fact_window_hang_probe
FOR EACH STATEMENT EXECUTE FUNCTION public.frame_prune();
COMMIT;

-- Never hold up hardware writes during a history scan. A concurrent insert advances
-- samples in its own transaction, so a stale snapshot cannot overwrite that minute.
CREATE OR REPLACE FUNCTION pg_temp.fill_frame_minutes(a timestamptz, b timestamptz)
RETURNS void LANGUAGE sql AS $$
    WITH pending AS MATERIALIZED (
        SELECT m, samples FROM public.hardware_frame_minute WHERE (NOT ready OR window_sum IS NULL) AND m >= a AND m < b
    ), raw AS MATERIALIZED (SELECT * FROM public.frame_slot_stats(a,b - interval '1 microsecond','-infinity','infinity'))
    UPDATE public.hardware_frame_minute t SET
        measured_seconds=coalesce(r.measured_seconds,0), latest_at=r.latest_at, latest_fps=r.latest_fps, batch_end=r.batch_end,
        window_sum=coalesce(r.window_sum,0), window_count=coalesce(r.window_count,0),
        rate_sum=coalesce(r.rate_sum,0), rate_count=coalesce(r.rate_count,0),
        ready = true, samples = coalesce(r.samples,0), fps_estimated = coalesce(r.fps_estimated,false),
        cur_sum = coalesce(r.cur_sum,0), cur_count = coalesce(r.cur_count,0),
        av_sum = coalesce(r.av_sum,0), av_count = coalesce(r.av_count,0), lo = r.lo, ft = r.ft
    FROM pending p LEFT JOIN raw r ON p.m = r.m
    WHERE t.m = p.m AND (NOT t.ready OR t.window_sum IS NULL) AND t.samples = p.samples
$$;

-- Each batch commits separately. On interruption, rerun to resume unfinished minutes.
SELECT format('SELECT pg_temp.fill_frame_minutes(%L,%L)', a, a + interval '30 minutes')
FROM (SELECT DISTINCT date_bin('30 minutes',m,'2000-01-01'::timestamptz) AS a
      FROM public.hardware_frame_minute WHERE (NOT ready OR window_sum IS NULL)) batches ORDER BY a DESC
\gexec
SELECT format('SELECT pg_temp.fill_frame_minutes(%L,%L)', m, m + interval '1 minute')
FROM public.hardware_frame_minute WHERE (NOT ready OR window_sum IS NULL)
\gexec

SELECT count(*) AS minutes, count(*) FILTER (WHERE (NOT ready OR window_sum IS NULL)) AS pending,
       pg_total_relation_size('public.hardware_frame_minute') AS bytes
FROM public.hardware_frame_minute;
