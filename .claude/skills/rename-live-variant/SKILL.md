---
name: rename-live-variant
description: Rename a card that is already live as a variation on an eBay multi-variation listing and push the corrected name live. Use whenever the user asks to fix / rename the name of a card that is active on eBay (e.g. "fix the Classic Collection names", "rename this variant and push it live"). One command on eBay's new Listing API swaps the old name for the new one in a single change; the card is never off the listing and keeps its price, quantity, picture, place and roster row. Its eBay sold count restarts at 0, so say that first. Preview first, one listing at a time.
---

# Rename a live eBay variant

One command does the whole rename (eBay's new Listing API, default since
2026-12-27, live-tested):

```bash
export PYTHONUTF8=1      # use python, python3 is not installed on this machine
python -m importer.ebay_push_new rename --row-id <ROW_ID> --name "NEW NAME" [--account N]          # preview
python -m importer.ebay_push_new rename --row-id <ROW_ID> --name "NEW NAME" [--account N] --send   # live
```

The old name goes off and the new name comes on in the same change. The card
keeps its live price, quantity, picture and place, and stays the same roster row
and the same card in the DB, so stock, market prices, sales history and photos
stay attached. Without `--send` nothing changes.

## The sold count restarts

eBay sees the new name as a new card: **the card's sold count goes to 0, and
renaming back does not restore it.** The listing's total sold is not affected.
The preview shows how many the card has sold. Tell the user that number before
the rename, every time it is not 0.

## Step 0: Look at the row

```sql
select lca.id row_id, lca.status, lca.variant_id, lca.custom_name,
       cm.name card_name, cm.card_number, pl.external_id live_text, pl.listing_id,
       pl.pushed_price, pl.quantity_listed
from listing_card_assignments lca
join card_variants cv on cv.id=lca.variant_id
join card_master cm on cm.id=cv.card_id
left join platform_listings pl on pl.id=lca.platform_listing_id
where lca.id = '<row_id>';
```

- `queued`: nothing is live. Set `custom_name` on the row and stop; the name is
  used when the card goes live. Do not push it, queued cards stay queued.
- Quantity 0 on eBay: stop and tell the user. eBay drops a card that is added at
  quantity 0, so the new name would not come on. Rename it once it is in stock.
- `card_master.name` also wrong: that is a separate change the user decides on (it
  affects other listings and the inventory pages). Do not rename it unprompted.

## Step 1: Preview, then ask

Run the preview for every card. Show the user the list, old name -> new name with
price, quantity and sold count, and get a yes before the first live call.

## Step 2: Rename

Run with `--send`. It saves the listing to `logs/`, sends one change, reads the
listing back and compares every card, price, quantity, picture and the order. The
DB is written only after that check: the live name (`platform_listings`), the
roster row's `custom_name`, and a new `ebay_listing_map` row for the new name. The
old name's `ebay_listing_map` row stays so old orders keep matching. Never delete it.

If something nobody asked for changed, it writes `logs/ebay_push_new_STOP.txt` and
no listing change is sent until that file is deleted. Show the user the file
first; never delete it on your own.

## Step 3: Verify

```bash
python -m importer.rename_variation list <LISTING_ID>     # read only
```

New name live, old name gone, price and quantity as before. In the DB:

```sql
select lca.status, lca.custom_name, pl.external_id, pl.quantity_listed, pl.status
from listing_card_assignments lca join platform_listings pl on pl.id = lca.platform_listing_id
where lca.id = '<row_id>';

select variation_name from ebay_listing_map
where item_id='<LISTING_ID>' and variant_id='<variant_id>';   -- old and new name
```

## If the one-step rename is refused

Only when `rename` gives an error that is not about the name itself, and with the
user's yes: take the card off, set the name, put it back, without a pause between.

```bash
python main.py --ebay-remove-card --row-id <ROW_ID> [--account N] [--dry-run]
# update listing_card_assignments set custom_name = '<NEW NAME>' where id = '<ROW_ID>';
python main.py --ebay-push-card --row-id <ROW_ID> [--account N] [--dry-run]
```

- Check first that the card has stock and a saved picture (`card_photo_id` or
  `eps_picture_url`); without them it can't go back on.
- The push works the price out again from the price group and market price, so it
  can differ from the old live price. Compare with `select resolved_price from
  resolve_listing_prices('ebay', '<LISTING_ID>') where row_id = '<row_id>'` and
  tell the user before removing.
- If the push fails after the removal, fix the cause and push again straight away.
  Never leave the card off the listing without telling the user.

## Report

Per card: old name -> new name, price, quantity, sold count before. List first any
card that errored or is off the listing. Say plainly if anything is not live yet.

## Rules

- One listing at a time: finish and verify before the next.
- Do not use `rename_variation.py apply` / `bulk-apply` (old API, resends the whole
  listing, known to break).
- No SKUs. Listings where a card has a SKU are refused (none has any now).
- Name conventions the user has set: hyphen before GX/EX becomes a space
  (`Solgaleo GX`); plain ASCII for eBay search (é -> e, ♀ -> ` F`, ♂ -> ` M`);
  Classic Collection names are `(Classic) Name Actual Number`, where the number
  is the original set's number and total from TCGplayer (`customAttributes.number`),
  never guessed.
