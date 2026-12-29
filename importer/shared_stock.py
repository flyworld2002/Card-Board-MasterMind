"""Keeps quantities right when the same card is on several listings (stock_mode, migration 055).

Meant to run after every order pull. Listings in 'shared' / 'shared_set' mode get exactly the agreed quantity. The older
'split' listings that hold one of those cards are only ever LOWERED, when together they show more than there is in stock.
Quantities only, never prices; new or queued cards are not added here. Does nothing while no listing is shared.

    python -m importer.shared_stock           shows what would change
    python -m importer.shared_stock --send    changes it, through the local picking API (same lock as the web buttons)
"""
import argparse
import os
from collections import defaultdict
from datetime import datetime, timezone

from db.connection import db_cursor
from importer.ebay_auth import get_account_name
from importer.ebay_pushprices import _compute_roster_changes


def lower_to_stock(rows: list[dict], total: int) -> dict:
    """{platform_listing_id: new quantity} so that the listings together show at most `total`; the highest gives first."""
    qty = {r["id"]: r["quantity_listed"] or 0 for r in rows}
    before = dict(qty)
    total = max(total, 0)
    while sum(qty.values()) > total:
        top = max(qty, key=lambda k: (qty[k], str(k)))
        qty[top] -= 1
    return {k: v for k, v in qty.items() if v != before[k]}


def plan(cur, platform: str = "ebay") -> dict:
    """{listing_id: {"account": name, "changes": [{platform_listing_id, old_qty, new_qty, name}]}}, database only."""
    cur.execute("SELECT listing_id, account FROM listing_templates "
                "WHERE platform = %s AND stock_mode <> 'split' AND listing_id IS NOT NULL ORDER BY listing_id", (platform,))
    shared = {r["listing_id"]: r["account"] for r in cur.fetchall()}
    if not shared:
        return {}
    out = defaultdict(lambda: {"account": None, "changes": []})

    def add(listing_id, account, pl_id, old, new, name):
        out[listing_id]["account"] = account
        out[listing_id]["changes"].append({"platform_listing_id": str(pl_id), "old_qty": old, "new_qty": new, "name": name})

    cur.execute("SELECT id, quantity_listed FROM platform_listings WHERE platform = %s AND listing_id = ANY(%s)",
                (platform, list(shared)))
    shown = {str(r["id"]): r["quantity_listed"] or 0 for r in cur.fetchall()}
    for listing_id, account in shared.items():
        for c in _compute_roster_changes(cur, platform, listing_id)[1]:
            old = shown[str(c["platform_listing_id"])]
            if old != c["qty_to_push"]:
                add(listing_id, account, c["platform_listing_id"], old, c["qty_to_push"], c.get("external_id"))

    cur.execute("""
        SELECT pl.id, pl.listing_id, pl.account, pl.external_id, pl.quantity_listed, pl.variant_id,
               COALESCE(i.total, 0) AS total
        FROM platform_listings pl
        LEFT JOIN listing_templates lt ON lt.platform = pl.platform AND lt.listing_id = pl.listing_id
        LEFT JOIN (SELECT variant_id, SUM(quantity - quantity_sold)::integer AS total FROM inventory
                   WHERE is_graded = false GROUP BY variant_id) i ON i.variant_id = pl.variant_id
        WHERE pl.platform = %s AND pl.status = 'active' AND pl.sync_enabled
          AND COALESCE(lt.stock_mode, 'split') = 'split'
          AND pl.variant_id IN (SELECT variant_id FROM platform_listings
                                WHERE platform = %s AND listing_id = ANY(%s) AND status IN ('active', 'out_of_stock'))""",
                (platform, platform, list(shared)))
    by_card = defaultdict(list)
    for r in cur.fetchall():
        by_card[r["variant_id"]].append(r)
    for rows in by_card.values():
        by_id = {r["id"]: r for r in rows}
        for pl_id, qty in lower_to_stock(rows, rows[0]["total"]).items():
            r = by_id[pl_id]
            add(r["listing_id"], r["account"], pl_id, r["quantity_listed"], qty, r["external_id"])
    return dict(out)


def _send(listing_id: str, account_num: int, changes: list[dict]) -> str:
    import requests
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    body = {"listing_id": listing_id, "account_num": account_num, "dry_run": False,
            "changes": [{"platform_listing_id": c["platform_listing_id"], "new_qty": c["new_qty"]} for c in changes]}
    try:
        r = requests.post(f"https://127.0.0.1:{os.getenv('PICKING_API_PORT', '8765')}/api/revise-variation-qty-batch",
                          json=body, headers={"x-picking-token": os.getenv("PICKING_API_TOKEN", "")},
                          timeout=300, verify=False)   # loopback: the certificate is for the tailnet name
        return "sent" if r.ok else f"HTTP {r.status_code} {r.text[:200]}"
    except Exception as e:
        return f"failed ({type(e).__name__}: {str(e)[:150]})"     # the next run tries again


def run(send: bool = False, quiet: bool = False) -> dict:
    with db_cursor() as cur:
        todo = plan(cur)
    if todo or not quiet:
        print(f"[{datetime.now(timezone.utc).isoformat()}] shared stock{'' if send else ' [PREVIEW]'}: "
              f"{sum(len(t['changes']) for t in todo.values())} card(s) on {len(todo)} listing(s) to change")
    numbers = {get_account_name(n): n for n in (1, 2)} if todo and send else {}
    for listing_id, t in todo.items():
        for c in t["changes"]:
            print(f"   {listing_id} {c['name']}: {c['old_qty']} -> {c['new_qty']}")
        if send:
            num = numbers.get(t["account"])
            print(f"   {listing_id}: " + (_send(listing_id, num, t["changes"]) if num else f"unknown account {t['account']!r}"))
    return todo


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Set the quantities of cards that are on several listings. Preview unless --send.")
    ap.add_argument("--send", action="store_true", help="really change the listings on eBay")
    ap.add_argument("--quiet", action="store_true", help="print nothing when there is nothing to do")
    a = ap.parse_args()
    run(send=a.send, quiet=a.quiet)
