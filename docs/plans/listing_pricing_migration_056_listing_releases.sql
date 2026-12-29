-- Migration 056: listing_releases, the plan of future listings, stores and platforms.
-- Shown on the web app's Price refresh page, "Release schedule" tab. Fei can move items there;
-- Claude reads this table before preparing the next release. Nothing goes live from this table by itself.
-- Same file in the web repo: sql/listing_releases.sql

CREATE TABLE public.listing_releases (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    title        text NOT NULL,
    kind         text NOT NULL CHECK (kind IN ('pokemon', 'artist', 'rarity', 'singles', 'store', 'platform', 'step')),
    planned_date date,                                  -- null = no date yet
    fixed_date   boolean NOT NULL DEFAULT false,        -- true = not moved along when the others are pushed back
    status       text NOT NULL DEFAULT 'planned' CHECK (status IN ('planned', 'preparing', 'waiting', 'done', 'skipped')),
    card_count   integer,
    note         text,                                  -- what it is, written by Claude
    fei_note     text,                                  -- Fei's note for Claude
    template_id  uuid REFERENCES public.listing_templates(id) ON DELETE SET NULL,
    moved_by_fei boolean NOT NULL DEFAULT false,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX listing_releases_date_idx ON public.listing_releases (planned_date);
CREATE INDEX listing_releases_template_idx ON public.listing_releases (template_id);

ALTER TABLE public.listing_releases ENABLE ROW LEVEL SECURITY;
CREATE POLICY "authenticated only" ON public.listing_releases FOR ALL
    USING (auth.role() = 'authenticated'::text);

-- Moves one or several items in one go: [{"id": "...", "date": "2027-01-05" or null}, ...]
CREATE FUNCTION public.move_listing_releases(p_moves jsonb)
RETURNS integer LANGUAGE sql SECURITY INVOKER SET search_path = public AS $$
  WITH u AS (
    UPDATE listing_releases r
       SET planned_date = m.date, moved_by_fei = true, updated_at = now()
      FROM jsonb_to_recordset(p_moves) AS m(id uuid, date date)
     WHERE r.id = m.id AND r.status <> 'done'
    RETURNING 1)
  SELECT count(*)::int FROM u
$$;
REVOKE ALL ON FUNCTION public.move_listing_releases(jsonb) FROM public, anon;
GRANT EXECUTE ON FUNCTION public.move_listing_releases(jsonb) TO authenticated;
