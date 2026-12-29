-- Migration 057: Listing templates page (tabs Sets / Pokémon / Artists / Rarity / Single cards).
-- Adds two columns and two read-only objects. No existing value, price or listing changes.
-- Same file in the web repo: sql/listing_templates_page.sql

ALTER TABLE public.listing_templates
    ADD COLUMN page_tab text NOT NULL DEFAULT 'set'
        CHECK (page_tab IN ('set', 'pokemon', 'artist', 'rarity', 'single')),
    -- Picture shown on the Listing templates page only. nav_image_url stays as it is: the
    -- eBay descriptions use that one.
    ADD COLUMN cover_image_url text;

CREATE VIEW public.v_listing_template_summary WITH (security_invoker = true) AS
SELECT t.id AS template_id,
       COALESCE(p.cards, 0)::int     AS live_cards,
       COALESCE(p.copies, 0)::int    AS live_copies,
       COALESCE(p.value, 0)::numeric AS live_value,
       COALESCE(q.n, 0)::int         AS queued_cards
  FROM listing_templates t
  LEFT JOIN (SELECT platform, listing_id, count(*) AS cards, sum(quantity_listed) AS copies,
                    sum(quantity_listed * COALESCE(pushed_price, list_price)) AS value
               FROM platform_listings
              WHERE status IN ('active', 'out_of_stock')
              GROUP BY 1, 2) p ON p.platform = t.platform AND p.listing_id = t.listing_id
  LEFT JOIN (SELECT template_id, count(*) AS n FROM listing_card_assignments
              WHERE status = 'queued' GROUP BY 1) q ON q.template_id = t.id;
REVOKE ALL ON public.v_listing_template_summary FROM anon;
GRANT SELECT ON public.v_listing_template_summary TO authenticated;

-- Which listings hold a card whose name (or name on eBay) contains the text.
CREATE FUNCTION public.find_templates_by_card(p_text text)
RETURNS TABLE(template_id uuid) LANGUAGE sql STABLE SECURITY INVOKER SET search_path = public AS $$
  SELECT DISTINCT a.template_id
    FROM listing_card_assignments a
    JOIN card_variants v ON v.id = a.variant_id
    JOIN card_master m ON m.id = v.card_id
   WHERE length(trim(p_text)) >= 3
     AND (strpos(lower(m.name), lower(trim(p_text))) > 0
          OR strpos(lower(COALESCE(a.custom_name, '')), lower(trim(p_text))) > 0)
$$;
REVOKE ALL ON FUNCTION public.find_templates_by_card(text) FROM public, anon;
GRANT EXECUTE ON FUNCTION public.find_templates_by_card(text) TO authenticated;
