"""
importer/ebay_orders_new.py — the sales pull's replacement for GetOrders, running next to the old one.

eBay stops the Trading API's GetOrders on 2027-06-30 (warnings from January 2027). fetch_orders_new() reads the same
orders from the Sell Fulfillment API and returns the same dicts as ebay_orders.fetch_orders().

Until the switch, compare_orders() only COMPARES: after every sales pull it asks both APIs for the same window and saves
the new API's lines, the old one's, and every difference in ebay_new_orders (shown on the web app's Sales page under
"New eBay API (test)"). It never writes to sales, inventory, listings or ebay_order_issues.

Known differences, all expected:
  - Finished cancellations: GetOrders stops returning the order (only a pending request shows up), the new API keeps it
    with cancelState CANCELED. Saved as result 'cancel_seen'.
  - An order older than 90 days that changes again (GetOrders cannot return it). Saved as result 'too_old'.
  - Listings without variations: the order line id is not the same in both APIs, so these lines are paired by
    order + item + quantity. At the switch, check for an already recorded sale the same way.
  - The title has no "[variation]" at the end, and paid_at can be a second or so later.

    python main.py --ebay-neworders [--since 2026-12-01] [--quiet]         both accounts
"""
import os
import threading
from datetime import datetime, timedelta, timezone

import requests
from psycopg2.extras import Json

from db.connection import db_cursor
from importer.ebay_auth import get_account_name
from importer.ebay_finances import FULFILLMENT_API_BASE, get_access_token
from importer.ebay_orders import ACCOUNT_ITEM_ALLOWLIST, _get_paid_floor, _match_line, fetch_orders
from importer.ebay_picking import _variation_name, detect_accounts

OVERLAP = timedelta(minutes=45)        # every run looks back a little: the two APIs do not update at the same second
FIRST_WINDOW = timedelta(days=29)      # GetOrders allows 30 days at most
OLD_CALL_REACH = timedelta(days=89)     # GetOrders never returns orders older than 90 days
MAX_SECONDS = 240                      # never hold up the next sales pull
FIELDS = ("order_id", "item_id", "variation_name", "quantity", "sale_price")


def fetch_orders_new(since: datetime = None, until: datetime = None, order_ids: list[str] = None, account_num: int = 1) -> list[dict]:
    """Same result as ebay_orders.fetch_orders() (plus payment_status), from the Sell Fulfillment API."""
    def stamp(d):
        return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    if order_ids:
        queries = [{"orderIds": ",".join(order_ids[i:i + 50])} for i in range(0, len(order_ids), 50)]
    else:
        queries = [{"filter": f"lastmodifieddate:[{stamp(since)}..{stamp(until) if until else ''}]", "limit": 200}]
    lines = []
    for query in queries:
        offset = 0
        while True:
            r = requests.get(f"{FULFILLMENT_API_BASE}/order", timeout=40, params=query | ({"offset": offset} if offset else {}),
                             headers={"Authorization": f"Bearer {get_access_token(account_num)}"})
            if r.status_code != 200:
                raise RuntimeError(f"getOrders (new API) failed ({r.status_code}) for account {account_num}: {r.text[:300]}")
            data = r.json()
            orders = data.get("orders", [])
            for o in orders:
                lines += _order_lines(o)
            if not data.get("next") or not orders:
                break
            offset += len(orders)
    return lines


def _order_lines(o: dict) -> list[dict]:
    paid = [p["paymentDate"] for p in o.get("paymentSummary", {}).get("payments", []) if p.get("paymentDate")]
    if not paid or o.get("orderPaymentStatus") in ("PENDING", "FAILED"):
        return []                      # not paid yet: comes back when it is, the payment changes the order
    cancel = o.get("cancelStatus", {}).get("cancelState") or "NONE_REQUESTED"
    out = []
    for l in o["lineItems"]:
        cost = l.get("discountedLineItemCost") or l["lineItemCost"]      # for the whole line, after our own discounts
        out.append({
            "order_id":           o["orderId"],
            "order_line_item_id": f"{l['legacyItemId']}-{l['lineItemId']}",
            "item_id":            l["legacyItemId"],
            "variation_name":     (_variation_name(l) or "").strip(),      # GetOrders sends it without outer spaces
            "title":              l.get("title") or "",
            "quantity":           l["quantity"],
            "sale_price":         round(float(cost["value"]) / l["quantity"], 2),
            "paid_at":            min(paid),
            "cancel_status":      "NotApplicable" if cancel == "NONE_REQUESTED" else cancel,
            "payment_status":     o.get("orderPaymentStatus"),
        })
    return out


# ── Comparing ────────────────────────────────────────────────────────────────

def _pair(new: list[dict], old: list[dict]) -> list[tuple]:
    """(new line or None, old line or None) for the lines of ONE order. Never uses a line twice."""
    left, pairs = list(old), []
    for same in (lambda n, o: n["order_line_item_id"] == o["order_line_item_id"],
                 lambda n, o: (n["item_id"], n["variation_name"], n["quantity"]) == (o["item_id"], o["variation_name"], o["quantity"]),
                 lambda n, o: (n["item_id"], n["quantity"]) == (o["item_id"], o["quantity"])):
        for n in [n for n in new if not any(n is p for p, _ in pairs)]:
            hit = next((o for o in left if same(n, o)), None)
            if hit:
                left = [o for o in left if o is not hit]
                pairs.append((n, hit))
    pairs += [(n, None) for n in new if not any(n is p for p, _ in pairs)]
    return pairs + [(None, o) for o in left]


def _time(value):
    return value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))


def _compare(n, o):
    """(result, [differences in plain words])"""
    if o is None:
        if n["cancel_status"] == "CANCELED":
            return "cancel_seen", []
        return ("too_old" if datetime.now(timezone.utc) - _time(n["paid_at"]) > OLD_CALL_REACH else "only_new"), []
    if n is None:
        return "only_old", []
    diffs = [f"{f}: old {o[f]!r}, new {n[f]!r}" for f in FIELDS if o[f] != n[f]]
    if (o["cancel_status"] == "NotApplicable") != (n["cancel_status"] == "NotApplicable") and n["cancel_status"] != "CANCELED":
        diffs.append(f"cancel_status: old {o['cancel_status']!r}, new {n['cancel_status']!r}")
    if abs(_time(o["paid_at"]) - _time(n["paid_at"])) > timedelta(minutes=5):
        diffs.append(f"paid_at: old {o['paid_at']}, new {n['paid_at']}")
    return ("different" if diffs else "same"), diffs


def _outcome(cur, line, account_num, paid_floor):
    """What the sales pull would do with this line: (outcome, variant_id, condition). Reads only."""
    allow = ACCOUNT_ITEM_ALLOWLIST.get(account_num)
    if allow is not None and line["item_id"] not in allow:
        return "ignored", None, None
    variant, condition = _match_line(cur, line)
    if paid_floor and _time(line["paid_at"]) < paid_floor:
        outcome = "pre_inventory"
    elif line["cancel_status"] != "NotApplicable":
        outcome = "cancelled"
    else:
        outcome = "sale" if variant else "unmatched"
    return outcome, variant, condition if variant else None


def _saved_lines(cur, account, order_ids):
    """What earlier runs saved for these orders: ({order: new lines}, {order: old lines}, {(order, line id): first seen})"""
    cur.execute("SELECT * FROM ebay_new_orders WHERE account = %s AND order_id = ANY(%s)", (account, order_ids))
    new, old, seen = {}, {}, {}
    for r in cur.fetchall():
        seen[r["order_id"], r["order_line_item_id"]] = r["first_seen_at"]
        if r["in_new"]:
            line = {k: r[k] for k in ("order_id", "order_line_item_id", "item_id", "variation_name", "title", "quantity",
                                      "cancel_status", "payment_status")}
            new.setdefault(r["order_id"], []).append(line | {"sale_price": float(r["sale_price"]), "paid_at": r["paid_at"].isoformat()})
        if r["old_line"]:
            old.setdefault(r["order_id"], []).append(r["old_line"])
    return new, old, seen


def _by_order(lines):
    out = {}
    for l in lines:
        out.setdefault(l["order_id"], []).append(l)
    return out


def _compare_account(account_num: int, since: datetime | None) -> dict:
    account = get_account_name(account_num)
    until = datetime.now(timezone.utc) - timedelta(minutes=2)
    if since is None:
        with db_cursor() as cur:
            cur.execute("SELECT max(window_to) AS t FROM ebay_new_order_runs WHERE account = %s AND error IS NULL", (account,))
            last = cur.fetchone()["t"]
        since = max(last - OVERLAP, until - FIRST_WINDOW) if last else until - FIRST_WINDOW
    fetched_new = fetch_orders_new(since, until, account_num=account_num)
    fetched_old = fetch_orders(since, until, account_num=account_num)
    new, old = _by_order(fetched_new), _by_order(fetched_old)
    ids = sorted(set(new) | set(old))
    counts, problems = {}, []
    with db_cursor() as cur:                                   # all or nothing
        paid_floor = _get_paid_floor(cur, account_num)
        saved_new, saved_old, seen = _saved_lines(cur, account, ids)
        cur.execute("DELETE FROM ebay_new_orders WHERE account = %s AND order_id = ANY(%s)", (account, ids))
        for oid in ids:
            # a side that did not return the order this time keeps what it returned before
            for n, o in _pair(new.get(oid) or saved_new.get(oid, []), old.get(oid) or saved_old.get(oid, [])):
                line = n or o
                result, diffs = _compare(n, o)
                outcome, variant, condition = _outcome(cur, line, account_num, paid_floor)
                counts[result] = counts.get(result, 0) + 1
                if result not in ("same", "cancel_seen", "too_old"):
                    problems.append(f"{result}: order {oid} {line['variation_name'][:60]} {'; '.join(diffs)}")
                first = (seen.get((oid, line["order_line_item_id"])) or (seen.get((oid, o["order_line_item_id"])) if o else None)
                         or datetime.now(timezone.utc))
                cur.execute(
                    """
                    INSERT INTO ebay_new_orders (account, order_id, order_line_item_id, item_id, variation_name, title, quantity,
                        sale_price, paid_at, cancel_status, payment_status, in_new, old_line, variant_id, condition, outcome,
                        result, differences, first_seen_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (account, oid, line["order_line_item_id"], line["item_id"], line["variation_name"], line["title"],
                     line["quantity"], line["sale_price"], line["paid_at"], line["cancel_status"], line.get("payment_status"),
                     n is not None, Json(o) if o else None, variant, condition, outcome, result, diffs, first))
        cur.execute(
            """INSERT INTO ebay_new_order_runs (account, window_from, window_to, lines_new, lines_old, problems)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (account, since, until, len(fetched_new), len(fetched_old), len(problems)))
        cur.execute("DELETE FROM ebay_new_order_runs WHERE started_at < now() - interval '90 days'")
    return {"account": account, "lines_new": len(fetched_new), "lines_old": len(fetched_old), "counts": counts, "problems": problems}


def _too_long():
    print("comparison took too long, stopped", flush=True)
    os._exit(1)


def compare_orders(since_str: str = None, quiet: bool = False) -> None:
    """Both accounts, one after the other. A failure is written down and never raised."""
    stop = threading.Timer(MAX_SECONDS, _too_long)
    stop.daemon = True
    if quiet:                                                  # scheduled run
        stop.start()
    since = datetime.fromisoformat(since_str).replace(tzinfo=timezone.utc) if since_str else None
    for n in detect_accounts():
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            r = _compare_account(n, since)
            print(f"[{now}] {r['account']}: new API {r['lines_new']} line(s), old {r['lines_old']}, {r['counts']}")
            for p in r["problems"]:
                print("   ", p)
        except Exception as e:
            print(f"[{now}] account {n} failed: {type(e).__name__}: {e}")
            try:
                with db_cursor() as cur:
                    cur.execute("INSERT INTO ebay_new_order_runs (account, error) VALUES (%s, %s)",
                                (get_account_name(n), f"{type(e).__name__}: {e}"[:500]))
            except Exception as e2:
                print(f"    could not save the error: {e2}")
    stop.cancel()
