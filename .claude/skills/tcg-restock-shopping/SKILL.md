---
name: tcg-restock-shopping
description: Fei's rules for manually shopping TCGplayer to restock sold-out or low inventory — seller selection, pricing vs. market, which cards and how many to buy, bulk-commons bands, and favorites that skip the usual caps. Use whenever asked to shop for, buy, restock, or build a cart of cards on TCGplayer. Hard rule throughout — add to cart only, never place an order or enter payment without an explicit yes on the exact items and total.
---

# Restocking inventory on TCGplayer

Fei asked me to take over this manual shopping routine (2026-12-04) for resale
stock. Core loop: open the card, filter **Near Mint**, sort by item price
(lowest first), work down applying the rules below, add candidates to cart,
then review the full list with Fei before anything is ever bought.

## Seller selection

- Prefer **100%** feedback, or **0%** (no feedback yet — that's fine, not a
  red flag).
- **Skip any seller with more than 100 sales**, even at 100% feedback —
  quality control tends to slip at that volume. This applies to bulk-commons
  sellers too, not just chase cards. **Confirmed 2026-12-07** on a live test
  (Milotic #50, Twilight Masquerade, Normal): for a $0.01-$0.06 bulk common
  nearly every listing under the cap belongs to a seller with 100+ sales —
  the ≤100 sellers that remain are almost all 1-copy listings. Fei's call:
  keep the cap at 100 for everything anyway, even if it means assembling a
  bulk-commons restock from several small 1-2-copy sellers (more shipping,
  more separate orders) instead of one large order from a high-volume
  seller.
- **97–99%** feedback sellers are lowest priority — only pick one if the
  price is clearly good *and* there are no non-5-star comments about
  condition or "not actually NM".
- When multiple needed cards are available from the same seller, bundle them
  to share shipping.

## Check the whole seller store, not just the searched card

When a seller's listing for the card you searched looks good (price, feedback,
sales count), don't stop there — take the time to browse that seller's full
store/inventory for other cards worth pulling in: things that match the
"of interest" rules above (favorites, favorite artists, Poke Ball/Master
Ball/Cosmos Holo), and especially anything we're **low on or sold out of**.
Bundling more from a seller you're already buying from shares shipping, so
it's worth the extra time per seller rather than grabbing one card and
moving to the next listing.

## Price

- Compare to the TCGplayer **market price** — cheaper is better, default to
  at/under market.
- "Item price only" sort ignores shipping — always judge the all-in price
  (item + shipping), not the sorted number alone. Shipping over $2 is fine if
  the item is clearly under market.
- **A seller with very high shipping (e.g. $19.99) isn't an automatic skip**
  (2026-12-07) — it can still be worth it if the discounts are deep enough
  across everything you'd bundle from that seller to clearly outweigh it.
  Add up (market price − item price) across all the candidates you'd
  actually buy from that seller; if the total savings clears the shipping
  cost with real margin (not just barely), it's worth it. Same bundling
  motion as "check the whole seller store" below — a single $0.05 card never
  justifies $19.99 shipping, but ten deeply-discounted singles might.
- **Choosing cards vs. reporting a final order use different math:**
  - While *picking* what to add: compare price to market **without tax**;
    shipping only matters as "does this seller's package justify its own
    shipping."
  - When Fei asks for the **final order total vs. market %**: include
    **both** shipping and tax (NY rate **8.875%**, applied to items +
    shipping).
- Market price source: use the DB's `market_prices` table (weekly refresh) —
  it's good enough for day-to-day decisions and can lag live TCGplayer by a
  few days. Only check live TCGplayer for a genuinely borderline call on an
  expensive card; don't spot-check everything against live prices.
- Condition must say **Near Mint** on the actual seller listing page, not
  just the search result row — an LP listing has slipped through that way
  once before.
- An intentionally non-NM card Fei added himself (e.g. a cheap LP pickup for
  another use) is fine — only flag a non-NM card *I* added, never his own.

## Which cards, and how many

- **Stock**, for a buy decision = inventory on hand **+ cards already on the
  way** (`v_tcg_on_order` — TCGplayer orders not yet received). An order just
  placed but not yet pulled in by Grok needs to be counted "on the way" by
  hand until it shows up in Incoming.
- Prioritize **popular Pokémon** and cards **low in stock relative to sales**
  (check the DB: current stock vs. units sold in the last 120 days).
- **Cheap cards:** buy more than one at a time (e.g. 4).
- **Cards over $10:** keep quantity low, unless it's an especially
  good-looking or popular card.
- No hard budget ceiling.
- Also worth grabbing on sight: **SV / Mega Evolution-era** cards or variants
  never stocked before, and any **Cosmos Holo** priced under market or under
  $1.

## Bulk commons rule

"Small cards" = regular Common/Uncommon/Rare in non-holo, regular holo, and
reverse holo (no special pattern/stamp).

- Keep each at **16–24** copies in stock (inventory + on the way); never
  above 24.
- Restock to what actually sold, not a fixed amount — e.g. Sableye: bought
  25, sold 25 in 4 weeks, so rebuy ~25.
- Restock **in phases by sales velocity**, not everything at once.
- The >100-sales seller skip applies here too — prefer small sellers even for
  bulk buys.

## Favorites — no quantity cap, but price bar still applies

These skip the 16–24 cap and the "keep quantity low over $10" guidance.
**They do not skip the price rule** — "market price is fine" is explicitly
**not** a rule, even for a favorite, especially under $5. Stock already held
doesn't cap a favorite buy either; price is the only gate.

- **General favorites** (until Fei has a real favorites field in the DB): a
  public top-50 popular-Pokémon list — Charizard, Pikachu, Eevee +
  Eeveelutions, Gengar, Greninja, Lucario, Umbreon, Mewtwo, Mew, Gardevoir,
  Blaziken, Arcanine, Dragonite, Rayquaza, Lugia, Snorlax, starters, etc.
  Target **~25% under market** (40% is the ideal, but don't pass on a good
  one just for missing 40% — report whatever % was found). Ask Fei which
  specific ones count if the list isn't confirmed.
- **Named personal favorites:** Slowpoke, Alakazam, Snorlax (including forms
  like Hop's Snorlax) — no cap, buy whenever the price is right (~15–25%
  under market, NM).
- **Favorite artists:** anything illustrated by **Komiya** or **Shinji
  Kanda** at 15%+ under market (NM) — check `card_attributes.artist` (not
  populated for every set yet — was missing for Delta Reign at first; Delta
  Reign Sableye #60 is Shinji Kanda).
- **Rare reverse holo bulk exception:** okay to pay ~$0.25 each even if
  that's at or slightly above market — below market is a bonus, not
  required.

## Poké Ball Holo / Master Ball Holo / Cosmos Holo (2026-12-07)

When a shopping pass turns up **Poke Ball Holo**, **Master Ball Holo**, or
**Cosmos Holo** pattern cards, go ahead and add to cart (don't just flag and
wait) when **either**:
- we don't have that card/variant in inventory at all, **or**
- it's low-priced (under market, same price logic as everything else).

Report what was added (card, price, seller) either way so Fei sees it.

- **Poke Ball Holo stock target:** keep **16** in stock (inventory + on the
  way) — this is Fei's specific band for this pattern, distinct from the
  general 16–24 bulk-commons range above.

## Bring up to Fei, don't just add (2026-12-08)

During a full-store scan, collect these into a short "for Fei" list and show it
before adding (he decides, often paying closer to market):

- **Pikachu rares** (Rare or better, not bulk commons), grouped together with
  every **Poke Ball / Master Ball** pattern card found.
- **Mew and Mewtwo** cards - he may pay close to market.
- **Sold-out or never-stocked cards, and low-stock cards**, even at market or up
  to ~5% above market - this applies while going through a seller's FULL STORE, not to the card that started the search (that one still follows the normal under-market rule). Check cards NOT in stock and cards LOW in stock, not only
  the 16-24 bulk band.

Also: the seller cap is **100 sales** (an earlier session used 200 by mistake;
100 Sleeves at 136 sales was over it).

## Adding to cart (2026-12-08)

Add candidates to the cart without waiting for permission (Fei reviews the cart
later), but still never place an order. Before adding, verify the exact printing
(Normal / Reverse Holofoil / Holofoil) on the seller product page and check stock
of THAT printing: seller store pages do not show printing, and a non-holo was
added once when the need was the reverse holo.

## Store-scan pipeline (2026-12-08)

Go through a seller's whole store one page at a time (all variants, SWSH/SV/ME
eras only). Reference store = table `tcg_products` (TCGplayer product + printing
-> our `card_variants` row); `shop_page.py` (in this folder) takes the page's
"productId:lowestPrice:qty:pageMarket" rows and prints add-jobs using the rules
above; a browser runner opens each product page, requires a Near Mint listing of
the exact printing under the price ceiling, then adds to cart. Unmapped products
(not in `tcg_products`, e.g. some Cosmos Holo) must be identified from the product
page and inserted (source 'manual'), never skipped. Full notes: memory file
`reference_tcg_shopping_pipeline.md`.

## Seller sales count (2026-12-08)

CORRECTED 2026-12-08: the 100-sale cap is STILL in force (Fei 12-07: 'under 100 sales'; large sellers
have bad quality control). His 'I don't really care about sales count' was only about one seller he picked
himself (Smokebreak). Check sellerRating (100% or 0%) and sellerSales (<=100) BEFORE adding.
Original note:  When Fei adds one card from a
seller to the cart himself, scan that seller's whole store page by page.

## Snorlax at 10 cents or under (2026-12-08)

Any Snorlax card (any set or variant, holo included) at $0.10 or less is always a buy,
regardless of stock or caps. Flag it to Fei.

## Lugia at 5 cents or under (2026-12-08)

Every Lugia card (any set or variant) at $0.05 or less: buy every copy seen, no stock cap.
Lugia at $0.06-$0.10: mention to Fei.

## Fei's mindset (learned 2026-12-08)

- Price is the trigger: 65% or more under market is interesting even if stock is high
  (unless clearly too much), especially popular artwork / Pokemon he picks.
- Cards over $10: keep lesser stock (slow business); show him anything over ~$5 first.
- Sold-out cards: mostly under market; up to +5% over market ONLY if completely sold
  out with strong sales; never pay up for non-holo.
- Mid-price cards (~$5-10) at only ~15% under market with weak sales are not buys.
- Chaos Rising Deoxys line (#31-34 all Deoxys forms): RH at ~$0.25 or below is a buy even
  at about market. Snorlax: around market and below only. Shinji Kanda cards (e.g.
  Talonflame #14 Perfect Order): RH at $0.25 or below, no limits. Quantity = what the
  seller has, or ~8 for popular Pokemon/cards; not a fixed 4.


## Justify the shipping (2026-12-08)

Every seller package in the cart must justify its shipping (~$1.49+). Never leave a 1-3 card
package. When a specific card brings you to a seller, scan that seller's whole store (page by
page) to bundle enough wanted cards; if the package still cannot justify its shipping (rule of
thumb: items roughly 4x the shipping, ~$6+ or ~15+ cards), remove it.

## Shinji Kanda Sableye (2026-12-08)

Delta Reign Sableye #60 (RH and non-holo) is by Shinji Kanda: no stock limit, buy at/under about
market (RH up to ~$0.34). Still justify each package's shipping.

## What counts as needed: the Sold Out view (2026-12-08)

Use Fei's Sold Out page (`v_sold_out`: cards assigned to live eBay listing rosters with 0 available) and
cards on active listings that are below the band as the primary restock list. The old '120-day sales'
filter is only a priority hint, not a gate: 366 of 493 sold-out variants had no sales in 120 days.

## Near Mint filtered store page (2026-12-08)

Scan a seller via `https://www.tcgplayer.com/search/pokemon/product?seller=<key>&productLineName=pokemon&view=grid&ProductTypeName=Cards&Condition=Near+Mint&Language=English` (reached by 'Filter to This Seller', then Product Line = Pokemon). Tiles marked 'Out of Stock' = no NM copy from that seller. With the Condition filter the tile's Market Price is the NM market. The Printing filter is only an existence filter (no RH price). Only Common/Uncommon/Rare cards (multi-variant) need a product-page drill-down for the Normal vs Reverse Holofoil price; all other rarities have one variant, so decide from the tile directly.

## Safety rule (applies to everything above)

Add to cart only. Review the exact proposed items and total with Fei and get
a clear yes before placing any order or entering payment. The cart is
account-wide and Fei may edit it in parallel with my additions — re-read the
cart's actual contents before reporting what's in it, don't trust what I
remember adding.

## Related references

- Cart: `https://www.tcgplayer.com/cart` (Fei's own logged-in Chrome).
  Product pages: `https://www.tcgplayer.com/product/<product_id>` (ids live
  in `tcg_products`).
- Orders flow: Grok → Dropbox inbox → `main.py --tcg-orders-process` →
  `tcg_orders`/`tcg_order_lines`; "on order" counts via `v_tcg_on_order` once
  Grok has pulled a just-placed order in (ask Fei to run "Grok do orders" if
  it isn't showing yet).
- Current context driving the lower-volume phase of this: Delta Reign (me6)
  cost ~$2,300 to stock, recouping slowly before scaling restock volume back
  up — see the `delta-reign-recoup-plan` memory.
