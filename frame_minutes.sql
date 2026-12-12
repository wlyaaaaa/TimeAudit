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

-- Same sample acceptance as PCConfig addmc8x panel 2. Missing fields stay missing.
CREATE OR REPLACE FUNCTION public.frame_valid(current_fps real, average_fps real,
    frametime_ms real, fps_capture_status text, fps_capture_detail text, measurement_quality jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT CASE WHEN current_fps BETWEEN 0.5 AND 1000 THEN
        ((fps_capture_detail = 'rtss_shared_memory_frame'
            AND measurement_quality->>'fps_current_semantics' = 'latest_frame_reciprocal')
         OR average_fps BETWEEN 0.5 AND 1000 OR average_fps IS NULL OR average_fps = 0)
        AND (fps_capture_status = 'active' OR fps_capture_status IS NULL)
        AND frametime_ms BETWEEN 0.5 AND 2000
        AND ((fps_capture_detail = 'rtss_shared_memory_frame' AND measurement_quality IS NULL)
             OR ABS(frametime_ms - 1000.0 / current_fps) <= GREATEST(3.0, (1000.0 / current_fps) * 0.35))
        ELSE false END
$$;

-- A conflict on the hardware timestamp does not fire an AFTER INSERT trigger.
CREATE OR REPLACE FUNCTION public.frame_add_sample() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    slot timestamptz := date_trunc('minute', NEW.timestamp);
    ok boolean;
    has_avg boolean;
BEGIN
    IF slot < date_trunc('minute', statement_timestamp()) - interval '8 days' THEN RETURN NULL; END IF;
    ok := public.frame_valid(NEW.current_fps, NEW.average_fps, NEW.frametime_ms,
                            NEW.fps_capture_status, NEW.fps_capture_detail, NEW.measurement_quality);
    has_avg := ok AND NEW.average_fps BETWEEN 0.5 AND 1000;
    INSERT INTO public.hardware_frame_minute AS t
        (m, samples, cur_sum, cur_count, av_sum, av_count, lo, ft)
    VALUES (slot, 1, CASE WHEN ok THEN NEW.current_fps ELSE 0 END, CASE WHEN ok THEN 1 ELSE 0 END,
            CASE WHEN has_avg THEN NEW.average_fps ELSE 0 END, CASE WHEN has_avg THEN 1 ELSE 0 END,
            CASE WHEN ok AND NEW.one_percent_low_fps BETWEEN 0.1 AND 1000 THEN NEW.one_percent_low_fps END,
            CASE WHEN ok THEN NEW.frametime_ms END)
    ON CONFLICT (m) DO UPDATE SET
        samples = t.samples + 1,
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
CREATE OR REPLACE FUNCTION public.frame_raw(first_at timestamptz, last_at timestamptz)
RETURNS TABLE(m timestamptz, samples int, cur_sum double precision, cur_count int,
              av_sum double precision, av_count int, lo real, ft real)
LANGUAGE sql STABLE AS $$
    WITH r AS MATERIALIZED (
        SELECT timestamp, current_fps, average_fps, one_percent_low_fps, frametime_ms,
               public.frame_valid(current_fps, average_fps, frametime_ms,
                                  fps_capture_status, fps_capture_detail, measurement_quality) AS ok
        FROM public.fact_system_hardware WHERE timestamp BETWEEN first_at AND last_at
    )
    SELECT date_trunc('minute', timestamp), count(*)::int,
           sum(current_fps::float8) FILTER (WHERE ok), count(*) FILTER (WHERE ok)::int,
           sum(average_fps::float8) FILTER (WHERE ok AND average_fps BETWEEN 0.5 AND 1000),
           count(*) FILTER (WHERE ok AND average_fps BETWEEN 0.5 AND 1000)::int,
           min(one_percent_low_fps) FILTER (WHERE ok AND one_percent_low_fps BETWEEN 0.1 AND 1000),
           max(frametime_ms) FILTER (WHERE ok)
    FROM r GROUP BY 1
$$;

-- Reserve the history before attaching. Include the next minute for clock rollover.
INSERT INTO public.hardware_frame_minute (m, ready)
SELECT generate_series(date_trunc('minute', statement_timestamp()) - interval '8 days',
                       date_trunc('minute', statement_timestamp()) + interval '1 minute', interval '1 minute'), false
ON CONFLICT DO NOTHING;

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
        SELECT m, samples FROM public.hardware_frame_minute WHERE NOT ready AND m >= a AND m < b
    ), raw AS MATERIALIZED (SELECT * FROM public.frame_raw(a,b - interval '1 microsecond'))
    UPDATE public.hardware_frame_minute t SET
        ready = true, samples = coalesce(r.samples,0),
        cur_sum = coalesce(r.cur_sum,0), cur_count = coalesce(r.cur_count,0),
        av_sum = coalesce(r.av_sum,0), av_count = coalesce(r.av_count,0), lo = r.lo, ft = r.ft
    FROM pending p LEFT JOIN raw r ON p.m = r.m
    WHERE t.m = p.m AND NOT t.ready AND t.samples = p.samples
$$;

-- Each batch commits separately. On interruption, rerun to resume unfinished minutes.
SELECT format('SELECT pg_temp.fill_frame_minutes(%L,%L)', a, a + interval '30 minutes')
FROM (SELECT DISTINCT date_bin('30 minutes',m,'2000-01-01'::timestamptz) AS a
      FROM public.hardware_frame_minute WHERE NOT ready) batches ORDER BY a DESC
\gexec
SELECT format('SELECT pg_temp.fill_frame_minutes(%L,%L)', m, m + interval '1 minute')
FROM public.hardware_frame_minute WHERE NOT ready
\gexec

CREATE OR REPLACE FUNCTION public.frame_minutes(first_at timestamptz, last_at timestamptz)
RETURNS TABLE(m timestamptz, cur double precision, av double precision, lo real, ft real)
LANGUAGE sql STABLE AS $$
    WITH slots AS MATERIALIZED (
        SELECT g.slot, t.cur_sum, t.cur_count, t.av_sum, t.av_count, t.lo, t.ft,
               t.ready IS TRUE AND g.slot > date_trunc('minute', first_at)
                   AND g.slot < date_trunc('minute', last_at) AS use_summary
        FROM generate_series(date_trunc('minute',first_at), date_trunc('minute',last_at),
                             interval '1 minute') g(slot)
        LEFT JOIN public.hardware_frame_minute t ON t.m = g.slot
    )
    SELECT s.slot, s.cur_sum / nullif(s.cur_count,0), s.av_sum / nullif(s.av_count,0), s.lo, s.ft
    FROM slots s WHERE use_summary
    UNION ALL
    -- Missing slots (including downtime) and both partial edges need the original bounds.
    SELECT s.slot, r.cur_sum / nullif(r.cur_count,0), r.av_sum / nullif(r.av_count,0), r.lo, r.ft
    FROM slots s LEFT JOIN LATERAL public.frame_raw(greatest(s.slot,first_at),
         least(s.slot + interval '1 minute' - interval '1 microsecond',last_at)) r ON true
    WHERE NOT use_summary
$$;
SELECT count(*) AS minutes, count(*) FILTER (WHERE NOT ready) AS pending,
       pg_total_relation_size('public.hardware_frame_minute') AS bytes
FROM public.hardware_frame_minute;
