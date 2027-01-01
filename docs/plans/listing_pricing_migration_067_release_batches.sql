-- 067: a calendar item can be a batch of single-card listings.
--
-- template_ids: the drafts of the batch, one listing per card, in the order they go live (importer/release_go_live.py).
-- Plain ids without a foreign key on purpose: a second link between listing_releases and listing_templates would make the
-- web page's "listing_templates(...)" lookup ambiguous and break the calendar.
-- Same file in the web repo: sql/listing_releases_batches.sql

ALTER TABLE public.listing_releases ADD COLUMN IF NOT EXISTS template_ids uuid[];
