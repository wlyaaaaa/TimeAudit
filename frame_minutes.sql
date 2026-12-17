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

SELECT to_regprocedure('public.frame_batch_rate(jsonb)') IS NULL AS refresh_windows \gset
CREATE OR REPLACE FUNCTION public.frame_batch_rate(batch jsonb)
RETURNS double precision LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT (batch->>'frame_count')::bigint / seconds
    FROM (SELECT extract(epoch FROM (batch->>'end')::timestamptz -
                         (batch->>'start')::timestamptz)::float8 AS seconds) d
    WHERE seconds BETWEEN 0.5 AND 2 AND (batch->>'frame_count')::bigint >= 0
$$;

-- The overlay-era RTSS batch is itself the measured window. Keep old averages intact.
CREATE OR REPLACE FUNCTION public.frame_window(q jsonb, av real, state text, raw_fps real, jitter real)
RETURNS double precision LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT CASE WHEN q ? 'fps_identity_pending' THEN NULL
         WHEN q ? 'game_displayed_fps' THEN
           CASE WHEN state='active' AND q->'game_frame_histogram'->>'source'='rtss'
                THEN public.frame_batch_rate(q->'game_frame_histogram') END
         WHEN state='active' AND av>0
         AND (CASE WHEN q ? 'fps_average_frames' THEN (q->>'fps_average_frames')::int>=2
                   ELSE jitter>0 AND raw_fps>0 AND av<>raw_fps END) THEN av::double precision END
$$;

-- Prefer actual RTSS submissions, including paired frame-generation presents.
CREATE OR REPLACE FUNCTION public.frame_rate(q jsonb, av real, state text,
    raw_fps real DEFAULT NULL, jitter real DEFAULT NULL)
RETURNS double precision LANGUAGE plpgsql STABLE PARALLEL SAFE AS $$
DECLARE
    batch jsonb;
    rate double precision;
BEGIN
    IF q ? 'fps_identity_pending' THEN RETURN NULL; END IF;
    batch := q->'game_frame_histogram';
    IF state = 'active' AND (batch->>'source' = 'rtss'
          OR (batch->>'source' = 'presentmon' AND NOT q ? 'game_displayed_fps'))
          AND (batch->>'frame_count')::bigint >= 0 THEN
        rate := public.frame_batch_rate(batch);
        IF rate IS NOT NULL OR NOT q ? 'game_displayed_fps' THEN RETURN rate; END IF;
    END IF;
    IF q ? 'game_displayed_fps' THEN
        RETURN (q->>'game_displayed_fps')::double precision;
    END IF;
    RETURN public.frame_window(q,av,state,raw_fps,jitter);
END $$;

-- Preserve independent frame-time checks, even when the display sample is missing.
CREATE OR REPLACE FUNCTION public.frame_valid(current_fps real, average_fps real,
    frametime_ms real, fps_capture_status text, fps_capture_detail text, measurement_quality jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT CASE WHEN fps_capture_status='active' AND fps_capture_detail='rtss_shared_memory_frame'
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
    SELECT CASE WHEN jsonb_typeof(q->'game_frame_histogram'->'bins')='array' THEN
        (SELECT max((bin->>0)::real)/1000 FROM jsonb_array_elements(q->'game_frame_histogram'->'bins') bin)
        ELSE last_ms END
$$;

-- Invalidate pre-migration minutes only once. A retry resumes unfinished slots.
ALTER TABLE public.hardware_frame_minute ADD COLUMN IF NOT EXISTS fps_estimated boolean;
ALTER TABLE public.hardware_frame_minute ADD COLUMN IF NOT EXISTS rate_sum double precision NOT NULL DEFAULT 0;
ALTER TABLE public.hardware_frame_minute ADD COLUMN IF NOT EXISTS rate_count int NOT NULL DEFAULT 0;
ALTER TABLE public.hardware_frame_minute ADD COLUMN IF NOT EXISTS window_sum double precision;
ALTER TABLE public.hardware_frame_minute ADD COLUMN IF NOT EXISTS window_count int NOT NULL DEFAULT 0;
ALTER TABLE public.hardware_frame_minute ALTER COLUMN window_sum SET DEFAULT 0;
ALTER TABLE public.hardware_frame_minute ALTER COLUMN fps_estimated SET DEFAULT false;

-- A conflict on the hardware timestamp does not fire an AFTER INSERT trigger.
CREATE OR REPLACE FUNCTION public.frame_add_sample() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    slot timestamptz := date_trunc('minute', NEW.timestamp);
    ok boolean;
    has_avg boolean;
    rate double precision;
    estimated boolean;
    win double precision;
BEGIN
    IF slot < date_trunc('minute', statement_timestamp()) - interval '8 days' THEN RETURN NULL; END IF;
    ok := public.frame_valid(NEW.current_fps, NEW.average_fps, NEW.frametime_ms,
                            NEW.fps_capture_status, NEW.fps_capture_detail, NEW.measurement_quality);
    has_avg := ok AND NEW.average_fps BETWEEN 0.5 AND 1000;
    rate := public.frame_rate(NEW.measurement_quality, NEW.average_fps, NEW.fps_capture_status,
                              NEW.current_fps, NEW.frametime_jitter);
    win := public.frame_window(NEW.measurement_quality, NEW.average_fps, NEW.fps_capture_status,
                              NEW.current_fps, NEW.frametime_jitter);
    estimated := win IS NOT NULL OR (rate IS NOT NULL AND NEW.measurement_quality->>'game_displayed_fps' IS NULL);
    INSERT INTO public.hardware_frame_minute AS t
        (m, samples, cur_sum, cur_count, av_sum, av_count, lo, ft, fps_estimated, rate_sum, rate_count, window_sum, window_count)
    VALUES (slot, 1, CASE WHEN ok THEN NEW.current_fps ELSE 0 END, CASE WHEN ok THEN 1 ELSE 0 END,
            CASE WHEN has_avg THEN NEW.average_fps ELSE 0 END, CASE WHEN has_avg THEN 1 ELSE 0 END,
            CASE WHEN ok AND NEW.one_percent_low_fps BETWEEN 0.1 AND 1000 THEN NEW.one_percent_low_fps END,
            CASE WHEN ok THEN public.frame_peak_ms(NEW.measurement_quality, NEW.frametime_ms) END,
            estimated, coalesce(rate,0), (rate IS NOT NULL)::int, coalesce(win,0), (win IS NOT NULL)::int)
    ON CONFLICT (m) DO UPDATE SET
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
    DELETE FROM public.hardware_frame_minute
    WHERE m < date_trunc('minute', statement_timestamp()) - interval '8 days';
    RETURN NULL;
END $$;

-- Inclusive bounds, including a sample precisely on the requested upper minute.
CREATE OR REPLACE FUNCTION public.frame_raw_stats(first_at timestamptz, last_at timestamptz)
RETURNS TABLE(m timestamptz, samples int, cur_sum double precision, cur_count int,
              av_sum double precision, av_count int, lo real, ft real, fps_estimated boolean, rate_sum double precision, rate_count int,
              window_sum double precision, window_count int)
LANGUAGE sql STABLE AS $$
    WITH r AS MATERIALIZED (
        SELECT timestamp, current_fps, average_fps, one_percent_low_fps,
               public.frame_peak_ms(measurement_quality, frametime_ms) AS peak_ms,
               public.frame_window(measurement_quality, average_fps, fps_capture_status, current_fps, frametime_jitter) AS win,
               public.frame_rate(measurement_quality, average_fps, fps_capture_status, current_fps, frametime_jitter) AS rate,
               measurement_quality->>'game_displayed_fps' IS NULL AS estimated,
               public.frame_valid(current_fps, average_fps, frametime_ms,
                                  fps_capture_status, fps_capture_detail, measurement_quality) AS ok
        FROM public.fact_system_hardware WHERE timestamp BETWEEN first_at AND last_at
    )
    SELECT date_trunc('minute', timestamp), count(*)::int,
           sum(current_fps::float8) FILTER (WHERE ok), count(*) FILTER (WHERE ok)::int,
           sum(average_fps::float8) FILTER (WHERE ok AND average_fps BETWEEN 0.5 AND 1000),
           count(*) FILTER (WHERE ok AND average_fps BETWEEN 0.5 AND 1000)::int,
           min(one_percent_low_fps) FILTER (WHERE ok AND one_percent_low_fps BETWEEN 0.1 AND 1000),
           max(peak_ms) FILTER (WHERE ok), bool_or(win IS NOT NULL OR (rate IS NOT NULL AND estimated)),
           sum(rate), count(rate)::int, sum(win), count(win)::int
    FROM r GROUP BY 1
$$;

CREATE OR REPLACE FUNCTION public.frame_raw(first_at timestamptz, last_at timestamptz)
RETURNS TABLE(m timestamptz, samples int, cur_sum double precision, cur_count int,
              av_sum double precision, av_count int, lo real, ft real)
LANGUAGE sql STABLE AS $$
    SELECT m, samples, cur_sum, cur_count, av_sum, av_count, lo, ft
    FROM public.frame_raw_stats(first_at,last_at)
$$;

CREATE OR REPLACE FUNCTION public.frame_minutes(first_at timestamptz, last_at timestamptz, with_basis boolean)
RETURNS TABLE(m timestamptz, cur double precision, av double precision, lo real, ft real, fps_estimated boolean)
LANGUAGE sql STABLE AS $$
    WITH slots AS MATERIALIZED (
        SELECT g.slot, t.cur_sum, t.cur_count, t.av_sum, t.av_count, t.rate_sum, t.rate_count, t.window_sum, t.window_count, t.lo, t.ft, t.fps_estimated,
               t.ready IS TRUE AND (NOT with_basis OR t.window_sum IS NOT NULL) AND g.slot > date_trunc('minute', first_at)
                   AND g.slot < date_trunc('minute', last_at) AS use_summary
        FROM generate_series(date_trunc('minute',first_at), date_trunc('minute',last_at),
                             interval '1 minute') g(slot)
        LEFT JOIN public.hardware_frame_minute t ON t.m = g.slot
    )
    SELECT s.slot, CASE WHEN with_basis THEN s.rate_sum / nullif(s.rate_count,0) ELSE s.cur_sum / nullif(s.cur_count,0) END,
           CASE WHEN with_basis THEN s.window_sum / nullif(s.window_count,0) ELSE s.av_sum / nullif(s.av_count,0) END, s.lo, s.ft, with_basis AND s.fps_estimated
    FROM slots s WHERE use_summary
    UNION ALL
    -- Missing slots (including downtime) and both partial edges need the original bounds.
    SELECT s.slot, CASE WHEN with_basis THEN r.rate_sum / nullif(r.rate_count,0) ELSE r.cur_sum / nullif(r.cur_count,0) END,
           CASE WHEN with_basis THEN r.window_sum / nullif(r.window_count,0) ELSE r.av_sum / nullif(r.av_count,0) END, r.lo, r.ft, with_basis AND coalesce(r.fps_estimated,false)
    FROM slots s LEFT JOIN LATERAL public.frame_raw_stats(greatest(s.slot,first_at),
         least(s.slot + interval '1 minute' - interval '1 microsecond',last_at)) r ON true
    WHERE NOT use_summary
$$;

-- The legacy viewer labels cur as a single-frame reciprocal. Do not put a rate there.
CREATE OR REPLACE FUNCTION public.frame_minutes(first_at timestamptz, last_at timestamptz)
RETURNS TABLE(m timestamptz, cur double precision, av double precision, lo real, ft real)
LANGUAGE sql STABLE AS $$
    SELECT m, cur, av, lo, ft FROM public.frame_minutes(first_at,last_at,false)
$$;

-- Reserve the history before attaching. Include the next minute for clock rollover.
INSERT INTO public.hardware_frame_minute (m, ready)
SELECT generate_series(date_trunc('minute', statement_timestamp()) - interval '8 days',
                       date_trunc('minute', statement_timestamp()) + interval '1 minute', interval '1 minute'), false
ON CONFLICT DO NOTHING;

\if :refresh_windows
UPDATE public.hardware_frame_minute SET ready=false
WHERE m >= '2026-12-15 07:50+08' AND m <= date_trunc('minute', statement_timestamp());
\endif
LOCK TABLE public.fact_system_hardware, public.fact_window_hang_probe IN SHARE ROW EXCLUSIVE MODE NOWAIT;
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
    ), raw AS MATERIALIZED (SELECT * FROM public.frame_raw_stats(a,b - interval '1 microsecond'))
    UPDATE public.hardware_frame_minute t SET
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
