-- 064: a planned listing goes live by itself at its own time.
--
-- importer/release_go_live.py (task CBMReleaseGoLive, every 5 minutes) puts an item of listing_releases on eBay when its
-- status is 'ready' (Fei approved the finished draft) and planned_date + go_live_time has come. Nothing else on this table
-- goes live by itself; this replaces the remark in migration 056.
-- Same file in the web repo: sql/listing_releases_go_live.sql

ALTER TABLE public.listing_releases
    ADD COLUMN IF NOT EXISTS go_live_time     time NOT NULL DEFAULT '12:00',   -- New York time
    ADD COLUMN IF NOT EXISTS cover_file       text,                            -- file in images/listing_covers on the PC
    ADD COLUMN IF NOT EXISTS discount_percent numeric(4,1) DEFAULT 2           -- off when buying 2 or more; null = none
        CONSTRAINT listing_releases_discount_check CHECK (discount_percent > 0 AND discount_percent <= 80),
    ADD COLUMN IF NOT EXISTS go_live_error    text;                            -- what stopped it, or what needs a look after

ALTER TABLE public.listing_releases DROP CONSTRAINT listing_releases_status_check;
ALTER TABLE public.listing_releases ADD CONSTRAINT listing_releases_status_check
    CHECK (status IN ('planned', 'preparing', 'waiting', 'ready', 'done', 'skipped'));
