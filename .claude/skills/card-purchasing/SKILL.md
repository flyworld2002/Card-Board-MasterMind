---
name: card-purchasing
description: Resolve cards that don't match anything in our DB yet ("no card found" in the TCGplayer Fix-card-matches page, or "not found"/"card_only" in Staging Review) and import a purchase (TCGplayer order lines or a local/card-show buy) into the `staging` table for review. Use whenever asked to look up a missing card, link a TCGplayer order line, or enter a purchase manually. Encodes lessons from a 2026-12 session: a space-vs-hyphen bug that silently returns zero API results, set abbreviations that only resolve by card number, and the difference between an auto-match and a match that should be remembered as "linked by me".
---

# Card purchasing: resolving matches and importing into staging

## 1. A card is unmatched ("no card found" / `tcg_order_lines.match_status != 'matched'`)

Create the real `card_master` + `card_variants` rows with
`utils.pokemon_api.lookup_card_for_ebay()` (CBMM) rather than hand-inserting —
it checks the local DB first, then the PokemonTCG API, and creates the
`card_sets`/`card_master`/`card_variants` rows correctly in one call:

```python
from utils.pokemon_api import lookup_card_for_ebay
result = lookup_card_for_ebay(card_name="...", card_number="...", set_name="...", foil_type="holo")
```

**Known traps:**

- **GX/EX/V/VMAX names with a space silently return zero API results.** The
  PokemonTCG API indexes these hyphenated (`Decidueye-GX`, not `Decidueye GX`).
  A query with the space doesn't error — it just retries 3x, finds nothing,
  and reports "not found". If a plausible card isn't found on the first try,
  re-search with the name hyphenated before concluding it doesn't exist.
- **A TCGplayer/app set label with no `tcgplayer_set_aliases` row returns
  nothing**, even though the set exists in the API (e.g. "SM Base Set" has no
  alias even though "Sun & Moon" → `sm1` does). Check
  `tcgplayer_set_aliases` for the exact label first; if missing, insert a row
  (`api_set_id` = the PokemonTCG set code) rather than hardcoding the
  resolution — this is schema-driven by design, a new/renamed set is just a
  new row, no code change.
- **Third-party apps abbreviate sets in ways that don't map to anything** (a
  card-collection app showing "DLR", "POR", "CRI" for Delta Reign / Perfect
  Order / Chaos Rising). Don't guess the set from the abbreviation — search
  the API by **name + card number** instead (`_api_search('name:"X" number:N')`
  with no set filter) and read the real set name off the result. Card number
  is unique enough per name that this resolves cleanly even when the set
  label is opaque.
- **The displayed number (e.g. "118/103") uses `printedTotal`, not `total`.**
  The API's `total` field includes secret rares and can be much higher (141
  when `printedTotal` is 103) — don't treat a mismatch between the two as a
  sign you found the wrong card.
- After creating the card, there's no market price yet — refresh it via the
  picking API (confirm it's up first): `POST /api/jobs/market-price-refresh`
  with `{"card_id": "..."}`, header `x-picking-token: ...`, then poll
  `GET /api/jobs/{job_id}`. These calls can take 10–120+ seconds per card
  when the PokemonTCG API is slow/flaky (frequent 500/502s with backoff
  retries) — run them in the background rather than blocking on them.

## 2. Recording the match as "linked by me", not just an auto-match

Creating the `card_master`/`card_variants` row is often enough for the
nightly/live matcher to auto-match existing `tcg_order_lines` by
name+number+set (`match_source = 'set_name'`) — the line disappears from "To
fix" on its own. **That is not the same as it showing up under "Linked by
me"**, which filters on `match_source = 'manual'`. If the user wants these
kept/visible there (so the exact link is remembered and auditable), call the
RPC explicitly instead of relying on the silent auto-match:

```sql
select tcg_link_line('<tcg_order_lines.id>', '<card_variants.id>');
```

This sets `match_status='matched'`, `match_source='manual'` on every line
sharing that `(product_id, printing)`, upserts `tcg_products` with
`source='manual'` (so every future order of that product auto-links), and
pushes the card/finish fields into any matching `staging` rows not yet
processed. Find the line id and the right variant id first
(`tcg_order_lines` / `card_variants` by `card_id`) — don't call it against a
guessed id.

## 3. Verifying a variant match is the *physical* card, not just the name

A card can have several `card_variants` rows (plain holo, cosmos-holo,
stamped/product-exclusive promo, reverse holo, etc.) under one
`card_master` row. Before confirming a match is correct, pull every variant
for that `card_id` and compare all seven axes
(`foil_type, foil_pattern, texture, material, size, stamp_type, source_type`)
against what's actually being linked — don't trust a rarity string in a
free-text note (TCGplayer's generic "Miscellaneous Cards & Products" bucket
and its "Rarity: Promo" text are seller-entered and often wrong; the real
rarity/variant comes from the matched `card_master`/`card_variants` row, not
the listing text).

## 4. Importing a purchase (TCGplayer order or local/card-show buy) into `staging`

- `staging.price` is **per-unit cost**, not a line total —
  `push_staging_row_to_inventory` computes `purchases.total_cost` as
  `price * quantity`. Don't store a line total in `price`.
- `set_name` should match `card_sets.name` exactly (e.g. "Delta Reign", not
  "DLR"); `card_number` should be the bare number matching
  `card_master.card_number` (e.g. "118", not "118/103").
- Give every line in the same physical purchase/order the same
  `order_number` — `push_staging_row_to_inventory` looks up/creates the
  `purchases` row by `reference_id = order_number`, so same order_number =
  one consolidated purchase; it re-sums `total_cost` from all pushed lines
  each time, so lines can be approved/pushed individually without drifting.
- `source` should be one of the real values the rest of the app expects
  (`tcgplayer`, `ebay`, `local_shop`, `card_show`, `trade`, `other`) — a
  walk-in/local-shop buy is `local_shop`.
- **When only a lot total is known (not a per-card receipt)**, allocate cost
  proportionally to each card's estimated market price rather than splitting
  evenly — scale every line's market price by
  `actual_total_paid / sum(market_prices)`, round to cents, and nudge one
  line by a cent if needed so the lines sum exactly to what was paid. Tell
  the user this is an estimate/allocation method, not a fact, since they may
  prefer a different split.
- If the card/variant already exists locally, set `match_status='matched'`
  and `card_id` directly at insert time — no need to make the user manually
  re-match something you already resolved.
- Default new rows to `status='pending'` (awaiting review) even when
  pre-matched. Only set `status='approved'` when the user asks for it, and
  only call `push_staging_row_to_inventory` (or the UI's "Push to inventory")
  when the user explicitly says to push — approval and the actual inventory
  write are two separate asks.

## 5. Reading Staging Review's warning icons correctly

A ⚠️ next to a "matched" badge is `hasNumberMismatch()` —
it fires when the staging row's own `card_number` text differs from the
matched card's number (`matched_number`), which can be a pure formatting
difference (staging stored `"299"`, the card_master row stores `"SWSH299"`
because it was hand-entered with no `external_id`) and not a wrong match at
all. Confirm by comparing the two numbers directly (and the card name/set)
before assuming the match is bad.

To check whether a card is **already in inventory**, join
`card_variants` → `inventory` (and `purchases` if you need the order it came
from) filtered on that `card_id` — a `card_variants` row existing with no
matching `inventory` row means zero copies owned, not "already have it".

## 6. Environment notes

- `python3` inside the Bash tool resolves to a broken Windows Store alias on
  this machine. Use PowerShell with the full interpreter path instead:
  `& "C:\Users\Fei\AppData\Local\Programs\Python\Python313\python.exe" script.py`.
- The PokemonTCG API is frequently slow/flaky (500/502s, each retry backing
  off ~3s up to 4 attempts) — a single lookup can take over a minute.
  Run lookups with `run_in_background: true` rather than blocking, and poll
  or wait for the completion notification instead of re-running the same
  query out of impatience.
