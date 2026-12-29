-- Migration 061: listing_releases.setup, how each release is configured and why.
-- Written by Claude before a listing goes live; shown in the item's detail on the "Release schedule" tab.
-- A list, in display order:
--   topic    what it is about, e.g. "Price copying"
--   setting  what was chosen, in plain words
--   why      the reason
--   by       'fei' (Fei's rule) | 'agreed' (Claude suggested, Fei said yes) | 'claude' (Claude chose)
--   on       date of the decision, YYYY-MM-DD
--   field, value  optional: the listing_templates column behind it and the value set, so the page can
--                 show when the listing no longer matches what is written here
-- Same file in the web repo: sql/listing_releases_setup.sql

ALTER TABLE public.listing_releases ADD COLUMN IF NOT EXISTS setup jsonb NOT NULL DEFAULT '[]'::jsonb
    CONSTRAINT listing_releases_setup_is_list CHECK (jsonb_typeof(setup) = 'array');
