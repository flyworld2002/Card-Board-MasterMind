-- Migration 055: shared stock.
-- listing_templates.stock_mode says how a listing gets its quantities:
--   split       as before: what is in stock minus what the other listings show (default, so nothing changes)
--   shared      new listings: all stock minus 1 kept back, at most 4; the last copy is left to the set listing
--   shared_set  set listings, later: all stock minus 1 kept back, at most 8; the last copy shows on ONE listing
-- Listings that are not 'split' take nothing away from the others.
-- Agreed with Fei 2026-12-29. importer/shared_stock.py lowers the other listings after a sale.

ALTER TABLE listing_templates ADD COLUMN IF NOT EXISTS stock_mode text NOT NULL DEFAULT 'split'
  CHECK (stock_mode IN ('split', 'shared', 'shared_set'));

-- The one listing that may show the last copy: a set listing that has the card live, else the oldest listing.
CREATE OR REPLACE FUNCTION last_copy_template(p_template_id uuid, p_variant_id uuid, p_platform text)
RETURNS uuid LANGUAGE sql STABLE AS $$
  SELECT lt.id
  FROM listing_card_assignments lca JOIN listing_templates lt ON lt.id = lca.template_id
  WHERE lca.variant_id = p_variant_id AND lt.platform = p_platform
    AND (lt.id = p_template_id OR lca.platform_listing_id IS NOT NULL)
  ORDER BY (lt.stock_mode = 'shared'), (lca.platform_listing_id IS NULL), lt.created_at, lt.id
  LIMIT 1
$$;

CREATE OR REPLACE FUNCTION shared_available_qty(p_mode text, p_template_id uuid, p_variant_id uuid, p_platform text, p_total integer)
RETURNS integer LANGUAGE sql STABLE AS $$
  SELECT CASE
    WHEN p_total >= 2 THEN LEAST(p_total - 1, CASE WHEN p_mode = 'shared_set' THEN 8 ELSE 4 END)
    WHEN p_total = 1 AND last_copy_template(p_template_id, p_variant_id, p_platform) = p_template_id THEN 1
    ELSE 0 END
$$;

CREATE OR REPLACE FUNCTION public.resolve_listing_prices(p_platform text, p_listing_id text DEFAULT NULL::text, p_template_id uuid DEFAULT NULL::uuid)
 RETURNS TABLE(row_id uuid, platform_listing_id uuid, card_id uuid, variant_id uuid, card_name text, card_number text, image_url text, derived_label text, set_name text, card_number_numeric integer, status text, group_id uuid, group_name text, market_price numeric, market_price_source text, previous_market_price numeric, resolved_price numeric, price_source text, available_qty integer, low_stock_qty integer, quantity_limit integer, manual_price numeric, row_low_stock_qty integer, row_quantity_limit integer, custom_name text, eps_picture_url text, total_inventory_qty integer, card_photo_id uuid, floor_price numeric)
 LANGUAGE plpgsql
 STABLE
AS $function$
DECLARE
  v_template_id uuid;
  v_base_price numeric;
  v_default_quantity_limit integer;
  v_display_sort text;
  v_stock_mode text;
BEGIN
  IF p_template_id IS NOT NULL THEN
    SELECT id, base_price, default_quantity_limit, display_sort, stock_mode
      INTO v_template_id, v_base_price, v_default_quantity_limit, v_display_sort, v_stock_mode
    FROM listing_templates
    WHERE id = p_template_id AND platform = p_platform;
  ELSE
    SELECT id, base_price, default_quantity_limit, display_sort, stock_mode
      INTO v_template_id, v_base_price, v_default_quantity_limit, v_display_sort, v_stock_mode
    FROM listing_templates
    WHERE platform = p_platform AND listing_id = p_listing_id;
  END IF;

  IF v_template_id IS NULL THEN
    RETURN;
  END IF;

  RETURN QUERY
  WITH base AS (
    SELECT
      lca.id AS row_id,
      lca.platform_listing_id,
      lca.status,
      lca.group_id,
      lca.variant_id,
      lca.priority_rank,
      cv.card_id,
      cv.foil_type,
      cv.foil_pattern,
      cv.texture,
      cv.material,
      cv.size,
      cv.stamp_type,
      cv.source_type,
      cm.name AS card_name,
      cm.card_number,
      COALESCE(cm.image_url_own, cm.image_url) AS image_url,
      cm.rarity,
      cm.card_number_numeric,
      cs.name AS set_name,
      cs.release_year,
      lca.manual_price,
      lca.floor_price,
      lca.low_stock_qty AS row_low_stock_qty,
      lca.quantity_limit AS row_quantity_limit,
      lca.custom_name,
      lca.eps_picture_url,
      lca.card_photo_id
    FROM listing_card_assignments lca
    JOIN card_variants cv ON lca.variant_id = cv.id
    JOIN card_master cm ON cv.card_id = cm.id
    JOIN card_sets cs ON cm.set_id = cs.id
    WHERE lca.template_id = v_template_id
  ),
  labeled AS (
    SELECT b.*,
           ft.display_name AS foil_type_display,
           fp.display_name AS foil_pattern_display,
           tx.display_name AS texture_display,
           mt.display_name AS material_display,
           COALESCE(r.sort_order, 999999) AS rarity_sort_order
    FROM base b
    LEFT JOIN foil_types ft ON b.foil_type = ft.code
    LEFT JOIN foil_patterns fp ON b.foil_pattern = fp.code
    LEFT JOIN textures tx ON b.texture = tx.code
    LEFT JOIN materials mt ON b.material = mt.code
    LEFT JOIN rarities r ON b.rarity = r.code
  ),
  grp AS (
    SELECT l.row_id, lcg.name AS group_name, lcg.profile_id, pp2.round_to AS profile_round_to
    FROM labeled l
    LEFT JOIN listing_card_groups lcg ON lcg.id = l.group_id
    LEFT JOIN pricing_profiles pp2 ON pp2.id = lcg.profile_id
  ),
  market AS (
    SELECT l.row_id, mp.market_price, mp.source AS market_price_source, mp.previous_market_price
    FROM labeled l
    LEFT JOIN LATERAL (
      SELECT m.market_price, m.source, m.previous_market_price
      FROM market_prices m
      WHERE m.variant_id = l.variant_id
      ORDER BY m.updated_at DESC LIMIT 1
    ) mp ON true
  ),
  inv_agg AS (
    SELECT i.variant_id, SUM(i.quantity - i.quantity_sold)::integer AS total_inventory_qty
    FROM inventory i
    WHERE i.is_graded = FALSE
    GROUP BY i.variant_id
  ),
  pl_agg AS (
    SELECT pl2.variant_id, SUM(pl2.quantity_listed)::integer AS listed_elsewhere_qty
    FROM platform_listings pl2
    WHERE pl2.platform = p_platform
      AND pl2.status = 'active'
      AND (p_listing_id IS NULL OR pl2.listing_id <> p_listing_id)
      -- shared listings do not take stock away from the others (migration 055)
      AND NOT EXISTS (SELECT 1 FROM listing_templates st
                      WHERE st.platform = pl2.platform AND st.listing_id = pl2.listing_id
                        AND st.stock_mode <> 'split')
    GROUP BY pl2.variant_id
  ),
  qty AS (
    SELECT l.row_id,
      COALESCE(ia.total_inventory_qty, 0) AS total_inventory_qty,
      CASE WHEN v_stock_mode = 'split'
        THEN GREATEST(COALESCE(ia.total_inventory_qty, 0) - COALESCE(pa.listed_elsewhere_qty, 0), 0)
        ELSE shared_available_qty(v_stock_mode, v_template_id, l.variant_id, p_platform, COALESCE(ia.total_inventory_qty, 0))
      END AS available_qty
    FROM labeled l
    LEFT JOIN inv_agg ia ON ia.variant_id = l.variant_id
    LEFT JOIN pl_agg pa ON pa.variant_id = l.variant_id
  ),
  tier AS (
    SELECT l.row_id, t.list_price, t.multiplier, t.plus, t.tier_found
    FROM labeled l
    LEFT JOIN grp g ON g.row_id = l.row_id
    LEFT JOIN market m ON m.row_id = l.row_id
    LEFT JOIN LATERAL (
      SELECT ppt.list_price, ppt.multiplier, ppt.plus, true AS tier_found
      FROM pricing_profile_tiers ppt
      WHERE ppt.profile_id = g.profile_id
        AND ppt.min_market <= COALESCE(m.market_price, 0)
        AND (ppt.max_market IS NULL OR COALESCE(m.market_price, 0) < ppt.max_market)
      ORDER BY ppt.min_market DESC, ppt.id
      LIMIT 1
    ) t ON true
  ),
  priced AS (
    SELECT
      l.row_id, l.platform_listing_id, l.card_id, l.variant_id,
      l.card_name, l.card_number, l.image_url,
      l.rarity || COALESCE(' ' || l.foil_type_display, '') ||
        COALESCE(' Â· ' || NULLIF(array_to_string(
          ARRAY[l.foil_pattern_display, l.texture_display, l.material_display,
                l.size, l.stamp_type, l.source_type],
          ' Â· '
        ), ''), '') AS derived_label,
      l.set_name, l.card_number_numeric, l.release_year, l.rarity_sort_order,
      l.priority_rank,
      l.status, l.group_id, g.group_name,
      m.market_price, m.market_price_source, m.previous_market_price,
      l.manual_price,
      l.floor_price,
      l.row_low_stock_qty,
      l.row_quantity_limit,
      l.custom_name,
      l.eps_picture_url,
      l.card_photo_id,
      COALESCE(
        CASE
          WHEN t.tier_found IS NOT TRUE THEN NULL
          WHEN t.list_price IS NOT NULL THEN t.list_price
          ELSE apply_price_rounding(
                 ROUND(COALESCE(m.market_price, 0) * t.multiplier + COALESCE(t.plus, 0), 2),
                 g.profile_round_to)
        END,
        ROUND(COALESCE(m.market_price, 0) * 2 + 1, 2)
      ) AS non_pin_price,
      COALESCE(t.tier_found, false) AS matched_a_tier,
      q.available_qty,
      q.total_inventory_qty,
      COALESCE(
        l.row_low_stock_qty,
        (SELECT pp.default_low_stock_qty FROM pricing_profiles pp WHERE pp.id = g.profile_id)
      ) AS low_stock_qty,
      COALESCE(
        l.row_quantity_limit,
        (SELECT pp.default_quantity_limit FROM pricing_profiles pp WHERE pp.id = g.profile_id),
        v_default_quantity_limit,
        24
      ) AS quantity_limit
    FROM labeled l
    LEFT JOIN grp g ON g.row_id = l.row_id
    LEFT JOIN market m ON m.row_id = l.row_id
    LEFT JOIN qty q ON q.row_id = l.row_id
    LEFT JOIN tier t ON t.row_id = l.row_id
  )
  SELECT
    p.row_id, p.platform_listing_id, p.card_id, p.variant_id,
    p.card_name, p.card_number, p.image_url, p.derived_label,
    p.set_name, p.card_number_numeric, p.status, p.group_id, p.group_name,
    p.market_price, p.market_price_source, p.previous_market_price,
    CASE
      WHEN p.manual_price IS NOT NULL THEN p.manual_price
      WHEN v_base_price IS NOT NULL THEN GREATEST(apply_shipping_band(p.non_pin_price, p_platform), v_base_price, COALESCE(p.floor_price, 0))
      ELSE GREATEST(apply_shipping_band(p.non_pin_price, p_platform), COALESCE(p.floor_price, 0))
    END AS resolved_price,
    CASE
      WHEN p.manual_price IS NOT NULL THEN 'pin'
      WHEN p.floor_price IS NOT NULL AND p.floor_price > GREATEST(apply_shipping_band(p.non_pin_price, p_platform), COALESCE(v_base_price, 0)) THEN 'floor'
      WHEN p.group_id IS NOT NULL AND p.matched_a_tier THEN 'group:' || p.group_id::text
      ELSE 'default'
    END AS price_source,
    p.available_qty,
    p.low_stock_qty,
    p.quantity_limit,
    p.manual_price,
    p.row_low_stock_qty,
    p.row_quantity_limit,
    p.custom_name,
    p.eps_picture_url,
    p.total_inventory_qty,
    p.card_photo_id,
    p.floor_price
  FROM priced p
  ORDER BY
    CASE WHEN v_display_sort = 'manual' THEN p.priority_rank END,
    CASE WHEN v_display_sort = 'alpha' THEN p.card_name END,
    CASE WHEN v_display_sort = 'number' THEN p.card_number_numeric END,
    CASE WHEN v_display_sort = 'release_date' THEN p.release_year END,
    CASE WHEN v_display_sort = 'release_date' THEN p.set_name END,
    CASE WHEN v_display_sort = 'release_date' THEN p.card_number_numeric END,
    CASE WHEN v_display_sort = 'rarity' THEN p.rarity_sort_order END,
    CASE WHEN v_display_sort = 'rarity' THEN p.card_number_numeric END,
    p.set_name, p.card_number_numeric;
END;
$function$;

CREATE OR REPLACE VIEW public.v_sold_out AS
 WITH inv AS (
         SELECT inventory.variant_id,
            (COALESCE(sum((inventory.quantity - inventory.quantity_sold)), (0)::bigint))::integer AS total_inventory_qty
           FROM inventory
          WHERE (inventory.is_graded = false)
          GROUP BY inventory.variant_id
        ), listed AS (
         SELECT platform_listings.variant_id,
            platform_listings.platform,
            platform_listings.listing_id,
            (COALESCE(sum(platform_listings.quantity_listed), (0)::bigint))::integer AS listed_qty
           FROM platform_listings
          WHERE (platform_listings.status = 'active'::text)
          GROUP BY platform_listings.variant_id, platform_listings.platform, platform_listings.listing_id
        ), candidates AS (
         SELECT lca.id AS assignment_id,
            pl.id AS platform_listing_id,
            pl.listing_id,
            pl.platform,
            pl.account,
            lt.id AS template_id,
            lt.name AS template_name,
            cv.id AS variant_id,
            cm.name AS card_name,
            cm.card_number,
            cs.id AS set_id,
            cs.name AS set_name,
            cs.series,
            cm.rarity,
            COALESCE(cm.image_url_own, cm.image_url) AS image_url,
            cv.foil_type,
            cv.foil_pattern,
            cv.texture,
            cv.material,
            cv.size,
            cv.stamp_type,
            cv.source_type,
            COALESCE(inv.total_inventory_qty, 0) AS total_inventory_qty,
            CASE WHEN (lt.stock_mode = 'shared_set'::text)
                 THEN (shared_available_qty(lt.stock_mode, lt.id, cv.id, pl.platform, COALESCE(inv.total_inventory_qty, 0)))::bigint
                 ELSE GREATEST((COALESCE(inv.total_inventory_qty, 0) - COALESCE(( SELECT sum(l2.listed_qty) AS sum
                   FROM listed l2
                  WHERE ((l2.variant_id = cv.id) AND (l2.platform = pl.platform) AND (l2.listing_id <> pl.listing_id) AND (NOT (EXISTS ( SELECT 1 FROM listing_templates st WHERE ((st.platform = l2.platform) AND (st.listing_id = l2.listing_id) AND (st.stock_mode <> 'split'::text))))))), (0)::bigint)), (0)::bigint) END AS available_qty
           FROM ((((((listing_card_assignments lca
             JOIN platform_listings pl ON ((pl.id = lca.platform_listing_id)))
             JOIN listing_templates lt ON ((lt.id = lca.template_id)))
             JOIN card_variants cv ON ((cv.id = lca.variant_id)))
             JOIN card_master cm ON ((cm.id = cv.card_id)))
             JOIN card_sets cs ON ((cs.id = cm.set_id)))
             LEFT JOIN inv ON ((inv.variant_id = cv.id)))
          WHERE ((pl.status = ANY (ARRAY['active'::text, 'out_of_stock'::text])) AND (COALESCE(pl.quantity_listed, 0) = 0) AND (lt.stock_mode <> 'shared'::text))
        )
 SELECT c.assignment_id,
    c.platform_listing_id,
    c.listing_id,
    c.platform,
    c.account,
    c.template_id,
    c.template_name,
    c.variant_id,
    c.card_name,
    c.card_number,
    c.set_id,
    c.set_name,
    c.series,
    c.rarity,
    c.image_url,
    c.total_inventory_qty,
    c.available_qty,
    ls.sale_price AS last_sold_price,
    ls.sold_at AS last_sold_at,
    ls.quantity_sold AS last_sold_qty,
    ls.platform_order_id AS last_sold_order_id,
    c.foil_type,
    c.foil_pattern,
    c.texture,
    c.material,
    c.size,
    c.stamp_type,
    c.source_type
   FROM (candidates c
     LEFT JOIN LATERAL ( SELECT s.sale_price,
            s.sold_at,
            s.quantity_sold,
            s.platform_order_id
           FROM sales s
          WHERE (s.variant_id = c.variant_id)
          ORDER BY s.sold_at DESC
         LIMIT 1) ls ON (true))
  WHERE (c.available_qty = 0);

CREATE OR REPLACE VIEW public.v_restock_candidates AS
 WITH inv AS (
         SELECT inventory.variant_id,
            (COALESCE(sum((inventory.quantity - inventory.quantity_sold)), (0)::bigint))::integer AS total_inventory_qty
           FROM inventory
          WHERE (inventory.is_graded = false)
          GROUP BY inventory.variant_id
        ), listed AS (
         SELECT platform_listings.variant_id,
            platform_listings.platform,
            platform_listings.listing_id,
            (COALESCE(sum(platform_listings.quantity_listed), (0)::bigint))::integer AS listed_qty
           FROM platform_listings
          WHERE (platform_listings.status = 'active'::text)
          GROUP BY platform_listings.variant_id, platform_listings.platform, platform_listings.listing_id
        ), candidates AS (
         SELECT lca.id AS assignment_id,
            pl.id AS platform_listing_id,
            pl.listing_id,
            pl.platform,
            pl.account,
            lt.id AS template_id,
            lt.name AS template_name,
            cv.id AS variant_id,
            cm.name AS card_name,
            cm.card_number,
            COALESCE(inv.total_inventory_qty, 0) AS total_inventory_qty,
            CASE WHEN (lt.stock_mode = 'shared_set'::text)
                 THEN (shared_available_qty(lt.stock_mode, lt.id, cv.id, pl.platform, COALESCE(inv.total_inventory_qty, 0)))::bigint
                 ELSE GREATEST((COALESCE(inv.total_inventory_qty, 0) - COALESCE(( SELECT sum(l2.listed_qty) AS sum
                   FROM listed l2
                  WHERE ((l2.variant_id = cv.id) AND (l2.platform = pl.platform) AND (l2.listing_id <> pl.listing_id) AND (NOT (EXISTS ( SELECT 1 FROM listing_templates st WHERE ((st.platform = l2.platform) AND (st.listing_id = l2.listing_id) AND (st.stock_mode <> 'split'::text))))))), (0)::bigint)), (0)::bigint) END AS available_qty
           FROM (((((listing_card_assignments lca
             JOIN platform_listings pl ON ((pl.id = lca.platform_listing_id)))
             JOIN listing_templates lt ON ((lt.id = lca.template_id)))
             JOIN card_variants cv ON ((cv.id = lca.variant_id)))
             JOIN card_master cm ON ((cm.id = cv.card_id)))
             LEFT JOIN inv ON ((inv.variant_id = cv.id)))
          WHERE ((pl.status = ANY (ARRAY['active'::text, 'out_of_stock'::text])) AND (COALESCE(pl.quantity_listed, 0) = 0) AND (lt.stock_mode <> 'shared'::text))
        )
 SELECT assignment_id,
    platform_listing_id,
    listing_id,
    platform,
    account,
    template_id,
    template_name,
    variant_id,
    card_name,
    card_number,
    total_inventory_qty,
    available_qty
   FROM candidates
  WHERE (available_qty > 0);
