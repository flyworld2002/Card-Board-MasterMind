-- 063: stage_tcg_order carries the exact version into Staging, and never approves a guess.
--
-- Until 2026-12-30 a staged row only got foil type / pattern / texture from the order line, so a
-- line correctly linked to a stamped, Prize Pack or metal card arrived as the plain card unless
-- "Refresh card links" was clicked. It was also 'approved' whenever any card was found, even when
-- that card was only a same-name-and-number guess from another set.
--
-- Now: a linked line copies all 7 version fields from its linked variant. A line whose card is
-- known only by a guess ('name_number', 'special') arrives as not_found / pending, with
-- TCGplayer's page label in the notes, so you pick it (or link it once in Fix card matches and
-- press Refresh card links). A card found in its own known set without this finish yet stays
-- approved, as before. Same name and signature; the web app call is unchanged.

CREATE OR REPLACE FUNCTION public.stage_tcg_order(p_order text) RETURNS jsonb
LANGUAGE plpgsql AS $f$
DECLARE o tcg_orders; ln tcg_order_lines; cv card_variants; v_batch text; v_rate numeric; v_base numeric; v_id uuid; v_cond text;
        v_staged integer := 0; v_unmatched integer := 0; v_ok boolean;
BEGIN
    SELECT * INTO o FROM tcg_orders WHERE order_number = p_order FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Order % not found', p_order; END IF;
    IF o.status = 'cancelled' THEN RAISE EXCEPTION 'Order % is cancelled', p_order; END IF;
    SELECT import_batch INTO v_batch FROM staging WHERE order_number = p_order LIMIT 1;
    IF v_batch IS NOT NULL THEN
        RETURN jsonb_build_object('already', true, 'batch_id', v_batch);
    END IF;
    v_batch := 'TCGP_' || to_char(now() AT TIME ZONE 'UTC', 'YYYYMMDD_HH24MISS');
    SELECT COALESCE(NULLIF(o.subtotal, 0), SUM(unit_price * quantity)) INTO v_base FROM tcg_order_lines WHERE order_number = p_order;
    v_rate := CASE WHEN COALESCE(v_base, 0) > 0 THEN (COALESCE(o.shipping, 0) + COALESCE(o.tax, 0)) / v_base ELSE 0 END;
    FOR ln IN SELECT * FROM tcg_order_lines WHERE order_number = p_order ORDER BY line_no LOOP
        v_cond := CASE WHEN lower(ln.condition_raw) LIKE 'lightly played%' THEN 'Lightly Played'
                       WHEN lower(ln.condition_raw) LIKE 'moderately played%' THEN 'Moderately Played'
                       WHEN lower(ln.condition_raw) LIKE 'heavily played%' THEN 'Heavily Played'
                       WHEN lower(ln.condition_raw) LIKE 'damaged%' THEN 'Damaged'
                       ELSE 'Near Mint' END;
        SELECT * INTO cv FROM card_variants WHERE id = ln.variant_id;      -- all NULL when the line is not linked
        IF cv.id IS NULL THEN
            cv.foil_type := ln.foil_type; cv.foil_pattern := ln.foil_pattern; cv.texture := ln.texture;
        END IF;
        v_ok := ln.card_id IS NOT NULL
                AND (cv.id IS NOT NULL OR COALESCE(ln.match_source, '') NOT IN ('name_number', 'special'));
        INSERT INTO staging (import_batch, order_number, order_date, source, card_name, set_name, condition,
                             foil_type, foil_pattern, texture, material, size, stamp_type, source_type,
                             quantity, price, card_id, match_status, status, notes, card_number)
        VALUES (v_batch, p_order, o.ordered_on::timestamptz, 'tcgplayer', ln.card_name, ln.set_label, v_cond,
                cv.foil_type, cv.foil_pattern, cv.texture, cv.material, cv.size, cv.stamp_type, cv.source_type,
                ln.quantity, round(ln.unit_price * (1 + v_rate), 2), CASE WHEN v_ok THEN ln.card_id END,
                CASE WHEN v_ok THEN 'matched' ELSE 'not_found' END,
                CASE WHEN v_ok THEN 'approved' ELSE 'pending' END,
                'TCGPlayer: ' || ln.card_name || ' ' || COALESCE('#' || ln.card_number, '(no # printed)') || ' | Set: ' || COALESCE(ln.set_label, '?')
                    || COALESCE(' | Rarity: ' || ln.rarity, '') || ' | Condition: ' || COALESCE(ln.condition_raw, '?')
                    || ' | $' || to_char(ln.unit_price, 'FM999990.00') || ' x' || ln.quantity
                    || CASE WHEN v_ok OR ln.product_slug IS NULL THEN ''
                            ELSE ' | Page: ' || replace(regexp_replace(split_part(ln.product_slug, '?', 1), '^.*/pokemon/[^/]+/', ''), '-', ' ') END,
                NULLIF(ltrim(COALESCE(ln.card_number, ''), '0'), ''))
        RETURNING id INTO v_id;
        INSERT INTO tcg_staged_lines (staging_id, order_number, line_id, ordered_qty) VALUES (v_id, p_order, ln.id, ln.quantity);
        v_staged := v_staged + 1;
        IF NOT v_ok THEN v_unmatched := v_unmatched + 1; END IF;
    END LOOP;
    IF v_staged = 0 THEN RAISE EXCEPTION 'Order % has no card lines', p_order; END IF;
    UPDATE tcg_orders SET received_at = COALESCE(received_at, now()), received_by = COALESCE(received_by, 'staging_open'), last_changed_at = now()
    WHERE order_number = p_order;
    RETURN jsonb_build_object('already', false, 'batch_id', v_batch, 'staged', v_staged, 'unmatched', v_unmatched);
END $f$;
