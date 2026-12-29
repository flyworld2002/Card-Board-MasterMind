"""Keeps the prices of 'copy set listing prices' listings up to date on eBay (migration 058).

Meant to run after every order pull. resolve_listing_prices() already works out the copied price (the price live on eBay
for the same card on its set listing, unless the card has its own pin), so this only sends a listing when at least one
price differs from what was last sent. Queued cards are never added. Does nothing while no live listing has the switch on.

    python -m importer.copy_prices           shows what would change
    python -m importer.copy_prices --send    changes it
"""
import argparse
from datetime import datetime, timezone

from db.connection import db_cursor
from importer.ebay_pushprices import _compute_roster_changes, push_prices


def plan(cur, platform: str = "ebay") -> list[dict]:
    """[{listing_id, account, changes: [(name, old price, new price)]}] for live listings with a price to update."""
    cur.execute("SELECT listing_id, account FROM listing_templates "
                "WHERE platform = %s AND copy_set_prices AND listing_id IS NOT NULL ORDER BY listing_id", (platform,))
    out = []
    for t in cur.fetchall():
        changes = _compute_roster_changes(cur, platform, t["listing_id"])[1]
        cur.execute("SELECT id, pushed_price FROM platform_listings WHERE id = ANY(%s::uuid[])",
                    ([str(c["platform_listing_id"]) for c in changes],))
        sent = {str(r["id"]): r["pushed_price"] for r in cur.fetchall()}
        diff = []
        for c in changes:
            old = sent.get(str(c["platform_listing_id"]))
            if old is None or abs(float(old) - c["resolved_price"]) > 0.004:
                diff.append((c["external_id"], old, c["resolved_price"]))
        if diff:
            out.append({"listing_id": t["listing_id"], "account": t["account"], "changes": diff})
    return out


def run(send: bool = False, quiet: bool = False) -> list[dict]:
    with db_cursor() as cur:
        todo = plan(cur)
    if todo or not quiet:
        print(f"[{datetime.now(timezone.utc).isoformat()}] copied prices{'' if send else ' [PREVIEW]'}: "
              f"{sum(len(t['changes']) for t in todo)} price(s) on {len(todo)} listing(s) to change")
    numbers = {}
    if todo and send:
        from importer.ebay_auth import list_accounts
        numbers = {a["name"]: a["account_num"] for a in list_accounts()}
    for t in todo:
        for name, old, new in t["changes"]:
            print(f"   {t['listing_id']} {name}: {old} -> {new:.2f}")
        if not send:
            continue
        if t["account"] not in numbers:
            print(f"   {t['listing_id']}: unknown account {t['account']!r}")
            continue
        try:
            res = push_prices(t["listing_id"], account_num=numbers[t["account"]], quiet=True, promote_queued=False)
            print(f"   {t['listing_id']}: sent {res.get('pushed')}" + (f", warnings {res['warnings']}" if res.get("warnings") else ""))
        except Exception as e:     # the next run tries again
            print(f"   {t['listing_id']}: failed ({type(e).__name__}: {str(e)[:200]})")
    return todo


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Send copied set-listing prices to eBay. Preview unless --send.")
    ap.add_argument("--send", action="store_true", help="really change the prices on eBay")
    ap.add_argument("--quiet", action="store_true", help="print nothing when there is nothing to do")
    a = ap.parse_args()
    run(send=a.send, quiet=a.quiet)
