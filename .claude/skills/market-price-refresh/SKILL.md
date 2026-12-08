---
name: market-price-refresh
description: Refresh market_prices for a set or a single card via the proper built-in job (not ad-hoc TCGplayer scraping), check the picking API is up first, and correctly read the job's result — a "done" job with variants_updated=0 is not automatically a success. Use whenever asked to refresh/update market prices for a set or card.
---

# Refreshing market prices

**Never scrape TCGplayer in the browser for this.** There's a proper
built-in job backed by `importer/market_price_refresh.py`, exposed via the
picking API. The token for `x-picking-token` is the same one used
everywhere else this project calls the picking API (e.g.
`PICKING_API_TOKEN` in `card-board-mastermind-WebInvManagement/picking.js`)
— look it up there rather than hardcoding it in this file.

```bash
# Confirm the picking API is up first (see "Picking API" below if not)
curl https://desktop-tu1m2fc.tail2c58d7.ts.net:8765/api/picking/health

# Kick off a refresh — exactly one of set_name or card_id
curl -X POST "https://desktop-tu1m2fc.tail2c58d7.ts.net:8765/api/jobs/market-price-refresh" \
  -H "x-picking-token: <token>" \
  -H "Content-Type: application/json" \
  -d '{"set_name": "Delta Reign"}'   # or {"card_id": "<card_master.id>"}

# Poll (job runs in the background; individual card lookups can take
# 10-120+ seconds against a flaky upstream API — don't block synchronously,
# use Monitor or background polling instead of repeated foreground waits)
curl "https://desktop-tu1m2fc.tail2c58d7.ts.net:8765/api/jobs/{job_id}" \
  -H "x-picking-token: <token>"
```

## How the job actually works (read before interpreting results)

- One API call per `card_master` row (its `external_id`) returns pricing for
  **all** of that card's foil-type variants in one response — the unit of
  work is a card, not a variant.
- **Only works for cards with a non-null `external_id`** (resolved via the
  PokemonTCG API) — a manually-created `card_master` row has no
  `external_id` and is silently never touched by a set-scoped refresh.
- **Scope is `foil_pattern IS NULL` variants only.** Poke Ball/Master Ball
  pattern chase variants deliberately get no price here — the API has no
  separate price for them, and writing the plain price to them was a real
  bug found 2026-09-11 (fixed by excluding them entirely, not by
  overwriting with the wrong number). They need a different source/manual
  entry.
- **A set-scoped refresh skips cards already updated today** — re-running
  the same `set_name` is always safe/idempotent; it only re-hits what's
  still stale. A `card_id` refresh always calls the API regardless of
  freshness (that's a deliberate "do it now" click).
- A per-card failure (network error, not found in API) is counted and does
  **not** abort the rest of the batch. There's no per-card error detail
  stored anywhere — only the aggregate `failed` count. Re-running the set
  is itself the retry mechanism.

## Reading the result — "done" is not the same as "worked"

The job's final state is `{"total", "done", "failed", "variants_updated"}`.
**`done == total` with `variants_updated: 0` is a real, distinct outcome from
success** — it means every card that didn't outright fail got a response
from the PokemonTCG API with no usable TCGplayer price in it
(`extract_market_price()` returned null for every variant), so nothing was
written. This is not a bug in the refresh code; it's the upstream API
having no price data for that set right now. **Confirmed recurring for
Delta Reign (me6)** — seen 2026-11-15 (per the `weekly-price-refresh-plan`
memory) and again 2026-12-08, `variants_updated: 0` both times despite
~85% of cards returning `ok: true`.

Before reporting a refresh as successful, verify it actually wrote
something:

```sql
select max(mp.updated_at) from card_master cm
join card_sets cs on cs.id = cm.set_id
join card_variants cv on cv.card_id = cm.id
left join market_prices mp on mp.variant_id = cv.id
where cs.set_code = '<set_code>';
```

If the max `updated_at` is still old, say so plainly — existing prices are
untouched (not overwritten with bad data, just not refreshed), and this is
an upstream data-availability issue, not something fixable by retrying
immediately or by touching the DB directly.

## Picking API

The job endpoint lives behind the same picking API used for the Picking
page. If the health check fails:

```powershell
Get-ScheduledTaskInfo -TaskName "CBMPickingAPI"   # check LastTaskResult
Start-ScheduledTask -TaskName "CBMPickingAPI"     # restart if not running
```

Then re-check `GET /api/picking/health` after a few seconds before retrying
the refresh call.
