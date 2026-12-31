-- 065: scheduled jobs on the PC report that they are alive, so the website can show it.
--
-- importer/release_go_live.py (task CBMReleaseGoLive) writes one row here at the end of every run. The Release schedule
-- page reads it: green when the last run is recent and had no problem, red when it is late or had a problem.
-- Same file in the web repo: sql/job_heartbeats.sql

CREATE TABLE IF NOT EXISTS public.job_heartbeats (
    job           text PRIMARY KEY,                       -- e.g. 'release_go_live'
    last_run_at   timestamptz NOT NULL DEFAULT now(),
    ok            boolean NOT NULL DEFAULT true,          -- false when something in the last run went wrong
    note          text,                                   -- short remark about the last run
    every_minutes integer NOT NULL                        -- how often the Windows task runs; the page calls it late after 3 times this
);

ALTER TABLE public.job_heartbeats ENABLE ROW LEVEL SECURITY;
CREATE POLICY "authenticated read" ON public.job_heartbeats FOR SELECT
    USING (auth.role() = 'authenticated'::text);
-- No write policy: only the PC job (direct database connection) writes.
