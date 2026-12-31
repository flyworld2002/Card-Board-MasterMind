-- Migration 062: listings that keep themselves sorted, newest set first (Fei, 2026-12-30).
-- For one-Pokemon and evolution-line listings. Switch: listing_templates.auto_sort = 'newest_set_first'.
-- With the switch on, adding a card (or changing which card a row is) puts it in its place right away, so
-- ebay_push_new also adds it at the right place of the live drop-down. NULL = off, nothing changes.
-- Order: era, main sets before promos/small sets, newest set first, card number, then the version
-- (regular, reverse holo, other patterns, Poke Ball, Master Ball, stamped ones last).
-- A new set only needs card_sets.release_date. Without it the middle of release_year is used.
-- Same file in the web repo: sql/listing_auto_sort.sql

ALTER TABLE card_sets ADD COLUMN IF NOT EXISTS release_date date;
COMMENT ON COLUMN card_sets.release_date IS 'English release date; used to order cards by set on listings with auto_sort';

UPDATE card_sets s SET release_date = d.d::date
FROM (VALUES
  ('me1','2025-09-26'),('me2','2025-11-14'),('me2pt5','2026-01-30'),('me3','2026-03-27'),('me4','2026-05-22'),
  ('me5','2026-07-17'),('me55','2026-09-16'),('me55c','2026-09-16'),('me6','2026-11-06'),
  ('sv1','2023-03-31'),('sv2','2023-06-09'),('sv3','2023-08-11'),('sv3pt5','2023-09-22'),('sv4','2023-11-03'),
  ('sv4pt5','2024-01-26'),('sv5','2024-03-22'),('sv6','2024-05-24'),('sv6pt5','2024-08-02'),('sv7','2024-09-13'),
  ('sv8','2024-11-08'),('sv8pt5','2025-01-17'),('sv9','2025-03-28'),('sv10','2025-05-30'),
  ('zsv10pt5','2025-07-18'),('rsv10pt5','2025-07-18'),
  ('swsh1','2020-02-07'),('swsh2','2020-05-01'),('swsh3','2020-08-14'),('swsh35','2020-09-25'),('swsh4','2020-11-13'),
  ('swsh45','2021-02-19'),('swsh45sv','2021-02-19'),('swsh5','2021-03-19'),('swsh6','2021-06-18'),('swsh7','2021-08-27'),
  ('cel25','2021-10-08'),('cel25c','2021-10-08'),('swsh8','2021-11-12'),('swsh9','2022-02-25'),('swsh9tg','2022-02-25'),
  ('swsh10','2022-05-27'),('swsh10tg','2022-05-27'),('pgo','2022-07-01'),('swsh11','2022-09-09'),('swsh11tg','2022-09-09'),
  ('swsh12','2022-11-11'),('swsh12tg','2022-11-11'),('swsh12pt5','2023-01-20'),('swsh12pt5gg','2023-01-20'),
  ('sm1','2017-02-03'),('sm2','2017-05-05'),('sm3','2017-08-04'),('sm35','2017-10-06'),('sm75','2018-09-07'),
  ('det1','2019-03-29'),('sm115','2019-08-23')
) d(code, d)
WHERE s.set_code = d.code AND s.release_date IS NULL;

ALTER TABLE listing_templates ADD COLUMN IF NOT EXISTS auto_sort text;
ALTER TABLE listing_templates DROP CONSTRAINT IF EXISTS listing_templates_auto_sort_check;
ALTER TABLE listing_templates ADD CONSTRAINT listing_templates_auto_sort_check CHECK (auto_sort = 'newest_set_first');
COMMENT ON COLUMN listing_templates.auto_sort IS
  'newest_set_first = the roster keeps itself sorted when cards are added (needs display_sort manual); NULL = off';

CREATE OR REPLACE FUNCTION public.resort_listing_cards(p_template_id uuid)
 RETURNS integer
 LANGUAGE plpgsql
 SECURITY INVOKER
 SET search_path = public
AS $function$
DECLARE
  v_moved integer;
BEGIN
  IF NOT EXISTS (SELECT 1 FROM listing_templates WHERE id = p_template_id
                 AND auto_sort = 'newest_set_first' AND display_sort = 'manual') THEN
    RETURN 0;
  END IF;

  WITH cards AS (
    SELECT lca.id, lca.priority_rank, cm.card_number_numeric, cm.card_number, s.series, s.set_code,
           COALESCE(s.release_date, make_date(s.release_year, 7, 1), s.created_at::date) AS released,
           cv.foil_type, cv.foil_pattern, cv.texture, cv.stamp_type
    FROM listing_card_assignments lca
    JOIN card_variants cv ON cv.id = lca.variant_id
    JOIN card_master cm ON cm.id = cv.card_id
    JOIN card_sets s ON s.id = cm.set_id
    WHERE lca.template_id = p_template_id
  ), keyed AS (
    SELECT cards.*,
      CASE series
        WHEN 'Mega Evolution' THEN DATE '2025-09-01'
        WHEN 'Scarlet & Violet' THEN DATE '2023-03-01'
        WHEN 'Sword & Shield' THEN DATE '2020-02-01'
        WHEN 'Sun & Moon' THEN DATE '2017-02-01'
        ELSE CASE
          WHEN released >= DATE '2027-01-01' THEN released
          WHEN released >= DATE '2025-09-01' THEN DATE '2025-09-01'
          WHEN released >= DATE '2023-03-01' THEN DATE '2023-03-01'
          WHEN released >= DATE '2020-02-01' THEN DATE '2020-02-01'
          WHEN released >= DATE '2017-02-01' THEN DATE '2017-02-01'
          ELSE released END
      END AS era,
      CASE WHEN lower(set_code) IN ('mep', 'svp', 'swshp', 'smp', 'basep') THEN 1
           WHEN series IN ('Other', 'POP', 'McDonald''s Collection') THEN 2
           WHEN lower(set_code) IN ('mee', 'sve') THEN 3
           ELSE 0 END AS side
    FROM cards
  ), ranked AS (
    SELECT id, priority_rank, ROW_NUMBER() OVER (ORDER BY
      era DESC, side, released DESC, set_code,
      card_number_numeric NULLS LAST, card_number,
      (stamp_type IS NOT NULL),
      (foil_type = 'reverse_holo'),
      CASE foil_pattern WHEN 'poke_ball' THEN 2 WHEN 'master_ball' THEN 3 ELSE (foil_pattern IS NOT NULL)::int END,
      (texture IS NOT NULL), foil_type, stamp_type, id) AS place
    FROM keyed
  )
  UPDATE listing_card_assignments lca SET priority_rank = r.place
  FROM ranked r WHERE r.id = lca.id AND lca.priority_rank IS DISTINCT FROM r.place;
  GET DIAGNOSTICS v_moved = ROW_COUNT;
  RETURN v_moved;
END
$function$;

REVOKE ALL ON FUNCTION public.resort_listing_cards(uuid) FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION public.resort_listing_cards(uuid) TO authenticated;

CREATE OR REPLACE FUNCTION public.trg_resort_listing_cards()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY INVOKER
 SET search_path = public
AS $function$
BEGIN
  PERFORM resort_listing_cards(NEW.template_id);
  RETURN NULL;
END
$function$;
REVOKE ALL ON FUNCTION public.trg_resort_listing_cards() FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION public.trg_resort_listing_cards() TO authenticated;

DROP TRIGGER IF EXISTS trg_listing_cards_auto_sort ON listing_card_assignments;
CREATE TRIGGER trg_listing_cards_auto_sort
  AFTER INSERT OR UPDATE OF variant_id ON listing_card_assignments
  FOR EACH ROW EXECUTE FUNCTION trg_resort_listing_cards();
