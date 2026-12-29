-- Migration 059: listing_price_changes, a log of every price change on a live listing.
-- Shown on the web app's Price refresh page, "Price changes" tab. A trigger on platform_listings
-- writes it, so every way of sending a price (weekly refresh, web buttons, copied set listing
-- prices) is covered. History starts when this migration is applied.
-- Same file in the web repo: sql/listing_price_changes.sql

CREATE TABLE public.listing_price_changes (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    platform_listing_id uuid,          -- no foreign key: the log outlives the row
    variant_id          uuid NOT NULL,
    platform            text,
    account             text,
    listing_id          text NOT NULL,
    old_price           numeric NOT NULL,
    new_price           numeric NOT NULL,
    followed            boolean NOT NULL DEFAULT false,  -- this listing copies the set listing's price
    changed_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX listing_price_changes_time_idx ON public.listing_price_changes (changed_at);
CREATE INDEX listing_price_changes_variant_idx ON public.listing_price_changes (variant_id, changed_at);

ALTER TABLE public.listing_price_changes ENABLE ROW LEVEL SECURITY;
CREATE POLICY "authenticated only" ON public.listing_price_changes FOR ALL
    USING (auth.role() = 'authenticated'::text);

CREATE FUNCTION public.log_listing_price_change()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path = public AS $$
BEGIN
  INSERT INTO listing_price_changes
         (platform_listing_id, variant_id, platform, account, listing_id, old_price, new_price, followed)
  VALUES (NEW.id, NEW.variant_id, NEW.platform, NEW.account, NEW.listing_id,
          COALESCE(OLD.pushed_price, OLD.list_price), NEW.pushed_price,
          EXISTS (SELECT 1 FROM listing_templates t
                    JOIN listing_card_assignments a ON a.template_id = t.id AND a.variant_id = NEW.variant_id
                   WHERE t.listing_id = NEW.listing_id AND t.copy_set_prices
                     AND a.manual_price IS NULL AND a.floor_price IS DISTINCT FROM NEW.pushed_price));
  RETURN NULL;
EXCEPTION WHEN OTHERS THEN
  RAISE WARNING 'price change not logged: %', SQLERRM;   -- the log must never stop a price update
  RETURN NULL;
END $$;

CREATE TRIGGER trg_platform_listings_price_log
AFTER UPDATE OF pushed_price ON public.platform_listings FOR EACH ROW
WHEN (NEW.pushed_price IS NOT NULL AND NEW.listing_id IS NOT NULL AND NEW.variant_id IS NOT NULL
      AND NEW.pushed_price <> COALESCE(OLD.pushed_price, OLD.list_price))
EXECUTE FUNCTION public.log_listing_price_change();

-- One item per card and day (New York time), newest first. "changes" = listings whose price moved,
-- "same" = the card's other live listings, which did not. One jsonb value, so no row limit applies.
CREATE FUNCTION public.get_price_changes(p_from date, p_to date)
RETURNS jsonb LANGUAGE sql STABLE SECURITY INVOKER SET search_path = public AS $$
  WITH c AS (
    SELECT l.*, (l.changed_at AT TIME ZONE 'America/New_York')::date AS day
      FROM listing_price_changes l
     WHERE l.changed_at >= p_from::timestamp AT TIME ZONE 'America/New_York'
       AND l.changed_at < (p_to + 1)::timestamp AT TIME ZONE 'America/New_York'
  ), per_listing AS (   -- several moves of one listing on one day become first old -> last new
    SELECT variant_id, day, listing_id, max(account) AS account, bool_or(followed) AS followed, count(*) AS moves,
           (array_agg(old_price ORDER BY changed_at, id))[1] AS old_price,
           (array_agg(new_price ORDER BY changed_at DESC, id DESC))[1] AS new_price,
           max(changed_at) AS changed_at
      FROM c GROUP BY variant_id, day, listing_id
  ), g AS (
    SELECT p.variant_id, p.day, max(p.changed_at) AS last_at,
           jsonb_agg(jsonb_build_object('listing_id', p.listing_id, 'account', p.account, 'name', t.name,
               'template_id', t.id, 'old', p.old_price, 'new', p.new_price, 'at', p.changed_at,
               'moves', p.moves, 'followed', p.followed) ORDER BY p.followed, p.changed_at, t.name) AS changes
      FROM per_listing p
      LEFT JOIN LATERAL (SELECT id, name FROM listing_templates t WHERE t.listing_id = p.listing_id LIMIT 1) t ON true
     GROUP BY p.variant_id, p.day
  )
  SELECT COALESCE(jsonb_agg(jsonb_build_object(
           'variant_id', g.variant_id, 'day', g.day, 'last_at', g.last_at, 'changes', g.changes,
           'card', m.name, 'number', m.card_number, 'set', s.name,
           'foil_type', v.foil_type, 'foil_pattern', v.foil_pattern, 'stamp_type', v.stamp_type,
           'image', COALESCE(ph.front_eps_url, m.image_url_own, m.image_url),
           'market_old', mk.old_price, 'market_new', mk.new_price, 'same', COALESCE(o.same, '[]'::jsonb)
         ) ORDER BY g.day DESC, g.last_at DESC, s.name, m.card_number_numeric), '[]'::jsonb)
    FROM g
    JOIN card_variants v ON v.id = g.variant_id
    JOIN card_master m ON m.id = v.card_id
    JOIN card_sets s ON s.id = m.set_id
    LEFT JOIN LATERAL (SELECT front_eps_url FROM card_photos p WHERE p.variant_id = v.id AND front_eps_url IS NOT NULL
                        ORDER BY created_at DESC LIMIT 1) ph ON true
    LEFT JOIN LATERAL (   -- the market price move behind it, if there was one in the days before
      SELECT r.old_price, r.new_price FROM price_refresh_changes r
       WHERE r.variant_id = v.id AND r.applied_at IS NOT NULL AND r.applied_at <= g.last_at
         AND r.applied_at > g.last_at - interval '3 days'
       ORDER BY r.applied_at DESC LIMIT 1) mk ON true
    LEFT JOIN LATERAL (
      SELECT jsonb_agg(jsonb_build_object('listing_id', pl.listing_id, 'name', t.name, 'template_id', t.id,
               'price', COALESCE(pl.pushed_price, pl.list_price), 'copies', COALESCE(t.copy_set_prices, false)) ORDER BY t.name) AS same
        FROM platform_listings pl
        LEFT JOIN LATERAL (SELECT id, name, copy_set_prices FROM listing_templates t WHERE t.listing_id = pl.listing_id LIMIT 1) t ON true
       WHERE pl.variant_id = v.id AND pl.status <> 'delisted' AND pl.listing_id IS NOT NULL
         AND NOT EXISTS (SELECT 1 FROM per_listing p WHERE p.variant_id = v.id AND p.day = g.day AND p.listing_id = pl.listing_id)) o ON true
$$;
REVOKE ALL ON FUNCTION public.get_price_changes(date, date) FROM public, anon;
GRANT EXECUTE ON FUNCTION public.get_price_changes(date, date) TO authenticated;
