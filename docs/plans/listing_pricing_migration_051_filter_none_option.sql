-- Migration 051: Batch add cards / advanced search — '__none__' in a variant-axis filter array matches cards with NO value on that axis
-- (foil pattern, texture, material, size, stamp type, source type). Signature unchanged.
CREATE OR REPLACE FUNCTION public.search_roster_candidates(p_template_id uuid, p_series text[] DEFAULT NULL::text[], p_set_ids uuid[] DEFAULT NULL::uuid[], p_name_terms text[] DEFAULT NULL::text[], p_related_pokemon text[] DEFAULT NULL::text[], p_rarities text[] DEFAULT NULL::text[], p_foil_types text[] DEFAULT NULL::text[], p_foil_patterns text[] DEFAULT NULL::text[], p_textures text[] DEFAULT NULL::text[], p_materials text[] DEFAULT NULL::text[], p_sizes text[] DEFAULT NULL::text[], p_stamp_types text[] DEFAULT NULL::text[], p_source_types text[] DEFAULT NULL::text[], p_exclude_secret_rare boolean DEFAULT true, p_limit integer DEFAULT 500)
 RETURNS TABLE(variant_id uuid, card_id uuid, card_name text, card_number text, set_id uuid, set_name text, series text, rarity text, foil_type text, foil_type_display text, foil_pattern text, foil_pattern_display text, texture text, texture_display text, material text, material_display text, size text, stamp_type text, source_type text, is_secret_rare boolean)
 LANGUAGE plpgsql
 STABLE
AS $function$
BEGIN
  RETURN QUERY
  SELECT
    cv.id AS variant_id,
    cm.id AS card_id,
    cm.name AS card_name,
    cm.card_number,
    cs.id AS set_id,
    cs.name AS set_name,
    cs.series,
    cm.rarity,
    cv.foil_type,
    ft.display_name AS foil_type_display,
    cv.foil_pattern,
    fp.display_name AS foil_pattern_display,
    cv.texture,
    tx.display_name AS texture_display,
    cv.material,
    mt.display_name AS material_display,
    cv.size,
    cv.stamp_type,
    cv.source_type,
    (cs.total_cards IS NOT NULL AND cm.card_number_numeric > cs.total_cards) AS is_secret_rare
  FROM card_variants cv
  JOIN card_master cm ON cm.id = cv.card_id
  JOIN card_sets cs ON cs.id = cm.set_id
  LEFT JOIN foil_types ft ON ft.code = cv.foil_type
  LEFT JOIN foil_patterns fp ON fp.code = cv.foil_pattern
  LEFT JOIN textures tx ON tx.code = cv.texture
  LEFT JOIN materials mt ON mt.code = cv.material
  WHERE (p_series IS NULL OR cs.series = ANY(p_series))
    AND (p_set_ids IS NULL OR cs.id = ANY(p_set_ids))
    AND (p_name_terms IS NULL OR EXISTS (
          SELECT 1 FROM unnest(p_name_terms) t WHERE cm.name ILIKE '%' || t || '%'
        ))
    AND (p_related_pokemon IS NULL OR cm.scenes && p_related_pokemon)
    AND (p_rarities IS NULL OR cm.rarity = ANY(p_rarities))
    AND (p_foil_types IS NULL OR cv.foil_type = ANY(p_foil_types))
    AND (p_foil_patterns IS NULL OR cv.foil_pattern = ANY(p_foil_patterns) OR ('__none__' = ANY(p_foil_patterns) AND cv.foil_pattern IS NULL))
    AND (p_textures IS NULL OR cv.texture = ANY(p_textures) OR ('__none__' = ANY(p_textures) AND cv.texture IS NULL))
    AND (p_materials IS NULL OR cv.material = ANY(p_materials) OR ('__none__' = ANY(p_materials) AND cv.material IS NULL))
    AND (p_sizes IS NULL OR cv.size = ANY(p_sizes) OR ('__none__' = ANY(p_sizes) AND cv.size IS NULL))
    AND (p_stamp_types IS NULL OR cv.stamp_type = ANY(p_stamp_types) OR ('__none__' = ANY(p_stamp_types) AND cv.stamp_type IS NULL))
    AND (p_source_types IS NULL OR cv.source_type = ANY(p_source_types) OR ('__none__' = ANY(p_source_types) AND cv.source_type IS NULL))
    AND (NOT p_exclude_secret_rare OR NOT (cs.total_cards IS NOT NULL AND cm.card_number_numeric > cs.total_cards))
    AND NOT EXISTS (
      SELECT 1 FROM listing_card_assignments lca
      WHERE lca.template_id = p_template_id AND lca.variant_id = cv.id
    )
  ORDER BY cs.name, cm.card_number_numeric
  LIMIT p_limit;
END;
$function$
;
