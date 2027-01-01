"""
importer/ebay_push_new.py — prices, quantities, pictures, adding and removing a card through eBay's new Listing API.

eBay stops the calls importer/ebay_pushprices.py uses on 2027-06-30. This is the replacement. The web buttons use it since
2026-12-26 (picking_api.py), the main.py commands since 2026-12-27; the scheduled price job still uses ebay_pushprices.py.
What to push (prices, quantities, order, pictures, database rows) comes from the same functions as before; only the way
it reaches eBay is new.

    python -m importer.ebay_push_new prices --listing-id ID [--account N] [--no-queued]
    python -m importer.ebay_push_new push-card --row-id UUID [--account N]
    python -m importer.ebay_push_new remove-card --row-id UUID [--account N]
    python -m importer.ebay_push_new rename --row-id UUID --name "NEW NAME" [--account N]
    python -m importer.ebay_push_new photo --row-id UUID [--account N]
    python -m importer.ebay_push_new set-qty --platform-listing-id UUID --qty N [--price P] [--account N]

Each of these is a PREVIEW; add --send to change eBay.

How a change is made (send_checked):
  1. the listing as it is now is saved to logs/listing_before_<id>_<time>.xml.gz (kept 30 days)
  2. one updateListing call names only the cards that change, by their name on the listing (no SKUs)
  3. the listing is read again and EVERY card, price, quantity, picture and the name order is compared
  4. the database is written only for cards that were seen to be right on eBay
If a card that was not named changed (a sale in between is fine), logs/ebay_push_new_STOP.txt is written and this file
sends nothing more until somebody looked and deleted it. A change is never sent twice: after a timeout the listing is
read to see whether it arrived.

Learned from live tests (2026-12-26):
  - eBay's check-only mode shows the wrong card changing when there are no SKUs. Do not use it as a preview.
  - A card added with quantity 0 is reported as a success and then is not there. Refused here.
  - Removing a card that has a picture is refused unless the picture list is sent again without it.
  - eBay replaces the whole picture list with what is sent, so a picture change sends every card's pictures.
  - eBay takes a card off the listing when its quantity becomes 0 and it never sold there (both APIs do this). A card with
    sales stays, sold out. So a never-sold card at 0 is taken off here on purpose and its row goes back to 'queued'.
  - Renaming a card in place is refused by eBay. rename_card takes the old name off and adds the new one in one call.
    To eBay that is a new card: its sold count starts at 0 again, and renaming it back does NOT bring the count back
    (17 sold were lost in the test). From then on it counts as never sold, so at 0 it comes off the listing.
  - The name list decides the order buyers see and must always be complete; only the old API returns it in order.
  - Not tested: listings where some cards have a SKU. Refused here.

Sign-in: EBAY_ACCOUNT_{N}_LISTING_REFRESH_TOKEN (ebay_listing_signin.py).
"""
import argparse
import base64
import gzip
import json
import os
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import requests

from db.connection import db_cursor
from importer.card_photos import resolve_photo_urls
from importer.ebay import _find, _findall, _text
from importer.ebay_finances import OAUTH_TOKEN_URL, get_finances_profile
from importer.ebay_listings_new import GRAPHQL_URL, _picture_key, fetch_listing_new
from importer.ebay_listing_sync import _render_variation_name
from importer.ebay_pushprices import _compute_roster_changes, _do_promotions, _resolve_template, _stage_promotion
from importer.ebay_variations_xml import (EBAY_VARIATION_VALUE_MAX_LEN, fetch_item, get_quantity_sold, get_specifics_set,
                                          get_variation_specifics, prepare_variations_for_revise)

LISTING_WRITE_SCOPE = "https://api.ebay.com/oauth/api_scope/sell.listing"
LOGS = Path(__file__).parent.parent / "logs"
STOP_FILE = LOGS / "ebay_push_new_STOP.txt"
MAX_CARDS = 250                 # per call and per listing
KEEP_BACKUP_DAYS = 30
READ_BACK_WAITS = (5, 10, 20)   # seconds; eBay can need a moment to show a change

MUTATION = """mutation Update($input: UpdateListingInput!) {
  updateListing(input: $input) {
    __typename
    ... on UpdateListingSuccess { warnings { __typename ... on ListingValidationWarning { warningCode warningMessage } } }
    ... on UpdateListingValidationError {
      errorCode errorMessage
      violations { ... on StandardListingValidationRuleViolation { violationCode violationDescription additionalInformation { name value } } }
    }
  }
}"""

_tokens: dict[int, tuple[str, float]] = {}


class PushError(RuntimeError):
    """Nothing was sent."""


# ── reading ───────────────────────────────────────────────────────────────────

def snapshot(item: ET.Element) -> dict:
    """{title, trait, menu: [names in order], cards: {name: {price, available, sold}}, pictures: {name: [picture ids]}}
    A listing of one card has no name list: trait None, menu [], and its card is named ''."""
    node = _find(item, "Variations")
    if node is None:
        sold, photos = get_quantity_sold(item), _find(item, "PictureDetails")
        return {"title": _text(item, "Title"), "trait": None, "menu": [],
                "cards": {"": {"price": float(_text(item, "StartPrice")), "sold": sold,
                               "available": max(0, int(_text(item, "Quantity", "0")) - sold)}},
                "pictures": {"": [_picture_key(u.text) for u in _findall(photos, "PictureURL")] if photos is not None else []}}
    menu = get_specifics_set(node)
    if len(menu) != 1:
        raise PushError(f"cards on this listing must have exactly one name field, found {list(menu)}")
    trait, names = next(iter(menu.items()))
    cards = {}
    for v in _findall(node, "Variation"):
        specifics = get_variation_specifics(v)
        name = specifics.get(trait)
        if len(specifics) != 1 or not name or name in cards:
            raise PushError(f"cannot tell the cards apart by name: {specifics}")
        if _text(v, "SKU"):
            raise PushError(f"{name!r} has a SKU; listings with SKUs are not tested with the new API")
        sold = get_quantity_sold(v)
        cards[name] = {"price": float(_text(v, "StartPrice")), "sold": sold,
                       "available": max(0, int(_text(v, "Quantity", "0")) - sold)}
    pictures = {}
    for block in _findall(node, "Pictures"):
        for s in _findall(block, "VariationSpecificPictureSet"):
            pictures[(_text(s, "VariationSpecificValue") or "").strip()] = [_picture_key(u.text) for u in _findall(s, "PictureURL")]
    return {"title": _text(item, "Title"), "trait": trait, "menu": names, "cards": cards, "pictures": pictures}


def differences(before: dict, after: dict, change: dict) -> tuple[list[str], list[str]]:
    """(problems with cards that were meant to change, changes nobody asked for)"""
    sets, adds, removes, menu, photos = (change[k] for k in ("set", "add", "remove", "menu", "photos"))
    wrong, unasked = [], []
    if before["title"] != after["title"]:
        unasked.append(f"title is now {after['title']!r}")
    if (menu or before["menu"]) != after["menu"]:
        (wrong if menu else unasked).append("the name list is not as expected")
    for name, new in {**sets, **adds}.items():
        a = after["cards"].get(name)
        if a is None:
            wrong.append(f"{name}: not on the listing")
            continue
        sold = a["sold"] - before["cards"].get(name, {"sold": 0})["sold"]
        # a sale can fall just before the change (quantity stays) or after it (quantity drops)
        if abs(a["price"] - new["price"]) > 0.001 or not new["qty"] - max(sold, 0) <= a["available"] <= new["qty"]:
            wrong.append(f"{name}: ${a['price']:.2f} x{a['available']} on eBay, expected ${new['price']:.2f} x{new['qty']}")
        if name in adds and len(after["pictures"].get(name, [])) != len(new.get("pictures") or []):
            wrong.append(f"{name}: {len(after['pictures'].get(name, []))} picture(s) on eBay, expected {len(new.get('pictures') or [])}")
    wrong += [f"{name}: still on the listing" for name in removes if name in after["cards"]]
    for name, urls in photos.items():
        now = after["pictures"].get(name, [])
        # a picture that is not hosted by eBay gets a new address there, so only the number can be compared
        ours = all("ebayimg.com" in u for u in urls)
        if len(now) != len(urls) or (ours and now != [_picture_key(u) for u in urls]):
            wrong.append(f"{name}: the new pictures are not on eBay")
    for name, b in before["cards"].items():
        if name in removes:
            continue
        a = after["cards"].get(name)
        if a is None:
            if name not in sets:
                unasked.append(f"{name}: no longer on the listing")
            continue
        if name not in sets:
            if a["price"] != b["price"]:
                unasked.append(f"{name}: price {b['price']} -> {a['price']}")
            if a["available"] != b["available"] - (a["sold"] - b["sold"]):
                unasked.append(f"{name}: quantity {b['available']} -> {a['available']}, sold {b['sold']} -> {a['sold']}")
        if a and name not in photos and before["pictures"].get(name, []) != after["pictures"].get(name, []):
            unasked.append(f"{name}: pictures changed")
    unasked += [f"{name}: new on the listing" for name in after["cards"] if name not in before["cards"] and name not in adds]
    return wrong, unasked


# ── sending ───────────────────────────────────────────────────────────────────

def _token(account_num: int) -> str:
    cached = _tokens.get(account_num)
    if cached and cached[1] - time.time() > 60:
        return cached[0]
    refresh = os.getenv(f"EBAY_ACCOUNT_{account_num}_LISTING_REFRESH_TOKEN")
    if not refresh:
        raise PushError(f"no listing sign-in for account {account_num}: run  python ebay_listing_signin.py --account {account_num}")
    p = get_finances_profile(account_num)
    basic = base64.b64encode(f"{p['app_id']}:{p['cert_id']}".encode()).decode()
    r = requests.post(OAUTH_TOKEN_URL, timeout=30, headers={"Authorization": f"Basic {basic}"},
                      data={"grant_type": "refresh_token", "refresh_token": refresh, "scope": LISTING_WRITE_SCOPE})
    if r.status_code != 200:
        raise PushError(f"listing sign-in failed for {p['name']} ({r.status_code}): {r.text[:300]}")
    d = r.json()
    _tokens[account_num] = (d["access_token"], time.time() + d.get("expires_in", 7200))
    return _tokens[account_num][0]


def build_input(listing_id: str, trait: str, change: dict, live_pictures: dict = None) -> dict:
    """The updateListing input. live_pictures {name: [urls]} is only needed when pictures change or a card with a
    picture is added or removed, because eBay replaces the whole picture list with what is sent; without it the pictures are left alone."""
    if trait is None and (live_pictures is not None or change["add"] or change["remove"] or change["menu"]):
        raise PushError("on a listing of one card only the price and the quantity can be changed here")
    named = lambda name: {"product": {"traits": [{"name": trait, "value": name}]}} if trait else {}
    items = [{**named(n), "itemTerms": {"availability": {"quantityAvailable": c["qty"]},
                                        "pricingTerms": {"fixedPrice": f"{c['price']:.2f}"}}}
             for n, c in {**change["set"], **change["add"]}.items()]
    items += [{**named(n), "removeItemFromListing": True} for n in change["remove"]]
    out = {"listingIdentifier": {"listingId": listing_id}, "marketplace": "EBAY_US", "options": {"operationMode": "EXECUTE"}}
    if items:
        out["listingItems"] = {"items": items}
    menu, variations = change["menu"], {}
    if menu:
        variations["variationTraits"] = [{"name": trait, "values": menu}]
    if live_pictures is not None:
        pictures = {**{n: u for n, u in live_pictures.items() if u and (not menu or n in menu)},
                    **{n: c["pictures"] for n, c in change["add"].items() if c.get("pictures")}, **change["photos"]}
        variations["imagesVaryByTrait"] = {
            "traitName": trait, "traitValueImages": [{"traitValue": n, "traitImageUrls": u} for n, u in pictures.items()]}
    if variations:
        out["listingVariations"] = variations
    return out


def _save_before(listing_id: str, item: ET.Element) -> Path:
    LOGS.mkdir(exist_ok=True)
    for old in LOGS.glob("listing_before_*.xml.gz"):
        if time.time() - old.stat().st_mtime > KEEP_BACKUP_DAYS * 86400:
            old.unlink()
    path = LOGS / f"listing_before_{listing_id}_{time.strftime('%Y%m%d_%H%M%S')}.xml.gz"
    path.write_bytes(gzip.compress(ET.tostring(item, encoding="utf-8")))
    return path


def _post_once(payload: dict, account_num: int) -> str | None:
    """None when eBay reports success, else what went wrong. Never repeated: reading the listing decides what happened."""
    headers = {"Authorization": f"Bearer {_token(account_num)}"}
    try:
        r = requests.post(GRAPHQL_URL, timeout=120, headers=headers, json={"query": MUTATION, "variables": {"input": payload}})
        body = r.json()
    except (requests.RequestException, ValueError) as e:
        return f"no clear answer from eBay ({type(e).__name__})"
    result = (body.get("data") or {}).get("updateListing") if isinstance(body, dict) else None
    if r.status_code != 200 or not result or body.get("errors"):
        return f"HTTP {r.status_code}: {json.dumps(body)[:500]}"
    if result["__typename"] != "UpdateListingSuccess":
        return f"eBay refused: {result.get('errorCode')} {result.get('errorMessage')} {json.dumps(result.get('violations'))[:800]}"
    return None


def make_change(set_: dict = None, add: dict = None, remove: list = None, menu: list = None, photos: dict = None) -> dict:
    """set_/add: {name: {price, qty[, pictures]}}; menu: the full name list, needed when cards are added or removed;
    photos: {name: [urls]}, the complete new pictures of a card that is already on the listing."""
    return {"set": set_ or {}, "add": add or {}, "remove": list(remove or []), "menu": menu, "photos": photos or {}}


def check_change(before: dict, change: dict) -> None:
    live, adds, removes = before["cards"], change["add"], change["remove"]
    if len(change["set"]) + len(adds) + len(removes) > MAX_CARDS:
        raise PushError(f"more than {MAX_CARDS} cards in one change")
    if len(live) + len(adds) - len(removes) > MAX_CARDS:
        raise PushError(f"the listing would have {len(live) + len(adds) - len(removes)} cards, eBay allows {MAX_CARDS}: free a slot first")
    for name in [*change["set"], *removes, *change["photos"]]:
        if name not in live:
            raise PushError(f"{name!r} is not on the live listing, fix the name here or in Seller Hub")
    for name, c in {**change["set"], **adds}.items():
        if c["price"] <= 0 or c["qty"] < 0:
            raise PushError(f"{name}: price {c['price']}, quantity {c['qty']}")
    for name, urls in change["photos"].items():
        if not urls or not all(urls):
            raise PushError(f"{name}: no picture to send")
        if name in removes:
            raise PushError(f"{name}: cannot change the pictures of a card that is taken off")
    for name, c in adds.items():
        if name in live:
            raise PushError(f"{name!r} is already on the live listing")
        if c["qty"] < 1:
            raise PushError(f"{name}: quantity 0, eBay would not add the card")
        if len(name) > EBAY_VARIATION_VALUE_MAX_LEN:
            raise PushError(f"{name!r} is longer than {EBAY_VARIATION_VALUE_MAX_LEN} characters")
    if adds or removes:
        expected = (set(live) - set(removes)) | set(adds)
        if len(change["menu"]) != len(set(change["menu"])) or set(change["menu"]) != expected:
            raise PushError("the name list does not match the cards")


def send_checked(listing_id: str, account_num: int, item: ET.Element, change: dict, say=print) -> dict:
    """Sends one change and reads the listing back. {ok, error, wrong, unasked, confirmed: names seen right on eBay, item}"""
    if STOP_FILE.exists():
        raise PushError(f"stopped earlier because a wrong card changed; read {STOP_FILE}, then delete it")
    before = snapshot(item)
    check_change(before, change)
    live_pictures = None
    # eBay refuses a name list that misses a card which still has a picture, so those pictures have to go in the same call
    leaving = change["menu"] and set(before["pictures"]) - set(change["menu"])
    if leaving or change["photos"] or any(c.get("pictures") for c in change["add"].values()):
        live_pictures = {v["name"]: v["pictures"] for v in fetch_listing_new(listing_id, account_num)["variations"]}
        for name in before["cards"]:
            if [_picture_key(u) for u in live_pictures.get(name, [])] != before["pictures"].get(name, []):
                raise PushError(f"{name}: the two eBay APIs show different pictures, try again in a few minutes")
    payload = build_input(listing_id, before["trait"], change, live_pictures)
    saved = _save_before(listing_id, item)
    error = _post_once(payload, account_num)
    if error:
        say(f"  [{listing_id}] {error}")
    after = None
    for wait in READ_BACK_WAITS:
        time.sleep(wait)
        try:
            seen = fetch_item(listing_id, account_num=account_num)
            after = snapshot(seen)
        except Exception as e:
            say(f"  [{listing_id}] reading it back failed: {type(e).__name__}: {e}")
            continue
        after_item = seen
        wrong, unasked = differences(before, after, change)
        if not wrong and not unasked:
            break
        if error and error.startswith("eBay refused") and not unasked:
            break
    if after is None:
        raise RuntimeError(f"{listing_id}: a change was sent but the listing could not be read back. The database was not "
                           f"updated. Listing before the change: {saved}")
    if unasked:
        LOGS.mkdir(exist_ok=True)
        STOP_FILE.write_text(f"{time.strftime('%Y-%m-%d %H:%M:%S')} listing {listing_id}, before: {saved}\n"
                             + "\n".join(unasked) + "\n\nsent: " + json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        say(f"  [{listing_id}] STOPPED, something changed that was not asked for:")
        for u in unasked:
            say(f"      {u}")
    bad = {w.rsplit(": ", 1)[0] for w in wrong}
    names = [*change["set"], *change["add"], *change["remove"], *change["photos"]]
    return {"ok": not wrong and not unasked, "error": error, "wrong": wrong, "unasked": unasked,
            "confirmed": {n for n in names if n not in bad}, "item": after_item}


# ── the jobs ────────────────────────────────────────────────────────────

def _menu_after(variations: ET.Element, trait: str, live: set) -> list[str]:
    """The name list without left-over names no card uses any more (old removals left those behind)."""
    return [n for n in get_specifics_set(variations)[trait] if n in live]


def _sold_out_change(before: dict, sets: dict) -> dict:
    """The change for new prices and quantities. eBay itself drops a card that is set to 0 and never sold on this listing,
    and leaves its name and picture behind, so such a card is taken off completely. A listing of one card stays, out of
    stock (the account's out-of-stock setting is on since 2027-01-01)."""
    off = [] if before["trait"] is None else [n for n, c in sets.items() if c["qty"] == 0 and before["cards"][n]["sold"] == 0]
    return make_change(set_={n: c for n, c in sets.items() if n not in off}, remove=off,
                       menu=[n for n in before["menu"] if n in before["cards"] and n not in off] if off else None)


def _record_taken_off(cur, platform_listing_id: str, sold_out: bool = False) -> None:
    """The card is off eBay: its row goes back to 'queued', so it can go live again when there is stock."""
    if sold_out:
        cur.execute("UPDATE platform_listings SET quantity_listed = 0, pushed_qty = 0, pushed_at = now() WHERE id = %s",
                    (platform_listing_id,))
    cur.execute("UPDATE platform_listings SET status = 'delisted', sync_enabled = false WHERE id = %s", (platform_listing_id,))
    cur.execute("UPDATE listing_card_assignments SET status = 'queued', platform_listing_id = NULL, updated_at = now() "
                "WHERE platform_listing_id = %s", (platform_listing_id,))


def _qty_for_new_card(row: dict) -> int:
    """Same sum as _stage_promotion."""
    qty = row["available_qty"] or 0
    if row["low_stock_qty"] is not None:
        qty = max(qty - row["low_stock_qty"], 0)
    return qty if row["quantity_limit"] is None else min(qty, row["quantity_limit"])


def _group_writes(pending_writes: list) -> dict:
    """{variation name: its database writes}: every new card's writes end with its ebay_listing_map row."""
    out, group = {}, []
    for sql, params in pending_writes:
        group.append((sql, params))
        if "INSERT INTO ebay_listing_map" in sql:
            out[params[2]] = group
            group = []
    if group:
        raise PushError("unexpected database writes for a new card")
    return out


def push_prices(listing_id: str, account_num: int = 1, platform: str = "ebay", dry_run: bool = True, quiet: bool = False,
                promote_queued: bool = True) -> dict:
    """Same job and same summary as ebay_pushprices.push_prices, but only cards whose price or quantity on eBay is not
    right are sent (the old call had to resend the whole listing)."""
    say = (lambda *_: None) if quiet else print
    summary = {"listing_id": listing_id, "resolved": 0, "changed": 0, "pushed": 0, "promoted": 0, "already_right": 0,
               "still_broken": 0, "warnings": [], "stopped": False, "dry_run": dry_run}

    def warn(text):
        summary["warnings"].append(text)
        say(f"  [WARN] {text}")

    with db_cursor() as cur:
        template = _resolve_template(cur, platform, listing_id)
        if template is None:
            warn("no template for this listing_id")
            return summary
        resolved, changes, skipped = _compute_roster_changes(cur, platform, listing_id)
        summary.update(resolved=len(resolved), changed=len(changes))
        for s in skipped:
            warn(f"{s['derived_label']} ({s['external_id']}): not synced, {s['reason']}")
        item = fetch_item(listing_id, account_num=account_num)
        before = snapshot(item)

        sets, rows = {}, []
        for c in changes:
            name = (c["external_id"] or "").strip()
            live = before["cards"].get(name)
            if live is None:
                warn(f"{c['derived_label']}: {name!r} is not on the live listing, needs a manual fix")
                continue
            rows.append((name, c))
            price = round(c["resolved_price"], 2)
            if live["price"] != price or live["available"] != c["qty_to_push"]:
                sets[name] = {"price": price, "qty": c["qty_to_push"]}

        # Which queued cards go live: the old function decides. dry_run=True only means that it sends nothing itself.
        promotions, writes, deleted = [], {}, set()
        variations = prepare_variations_for_revise(item) if before["trait"] else None
        if promote_queued and before["trait"]:
            usable = [{**r, "available_qty": 0} if r["status"] == "queued" and _qty_for_new_card(r) < 1 else r for r in resolved]
            promotions, pending, _, _, deleted = _do_promotions(cur, template, platform, listing_id, account_num, usable,
                                                                variations, quiet=True, dry_run=True)
            writes = _group_writes(pending)
        changes_list = []
        sets = {n: c for n, c in sets.items() if n not in deleted}
        off, left = [], before
        if sets:
            changes_list.append(_sold_out_change(before, sets))
            off = changes_list[0]["remove"]
            left = {**before, "cards": {n: c for n, c in before["cards"].items() if n not in off}}
        if promotions:
            adds = {p["external_id"]: {"price": round(p["resolved_price"], 2), "qty": p["qty_to_push"],
                                       "pictures": resolve_photo_urls(cur, p)} for p in promotions}
            changes_list.append(make_change(add=adds, remove=sorted(deleted), menu=_menu_after(
                variations, before["trait"], (set(left["cards"]) - deleted) | set(adds))))
        summary["already_right"] = len(rows) - len(sets)

        for name, c in sets.items():
            b = before["cards"][name]
            say(f"  {name}: ${b['price']:.2f} x{b['available']} -> ${c['price']:.2f} x{c['qty']}"
                f"{' (never sold here, so it comes off the listing and goes back to queued)' if name in off else ''}")
        for name in sorted(deleted):
            say(f"  {name}: sold out, leaves the listing to free a slot")
        for p in promotions:
            say(f"  {p['external_id']}: NEW at ${p['resolved_price']:.2f} x{p['qty_to_push']}")
        for i, c in enumerate(changes_list):
            check_change(before if i == 0 else left, c)
        if dry_run:
            summary.update(pushed=len(sets) + len(promotions), promoted=len(promotions))
            say(f"[PREVIEW] {listing_id}: {len(sets)} card(s) to change, {len(promotions)} to add, {len(deleted)} to take "
                f"off, {summary['already_right']} already right")
            return summary

        confirmed = {name for name, _ in rows if name not in sets}
        for i, c in enumerate(changes_list):
            try:
                r = send_checked(listing_id, account_num, item, c, say)
            except Exception as e:
                if i == 0:
                    raise
                # the price changes before this one are live and checked, so they still have to be recorded
                summary["still_broken"] += len(c["add"])
                warn(f"queued cards not confirmed: {type(e).__name__}: {e}")
                break
            item = r["item"]
            confirmed |= r["confirmed"]
            summary["still_broken"] += len(r["wrong"])
            for w in r["wrong"]:
                warn(w)
            if r["unasked"]:
                summary["stopped"] = True
                summary["still_broken"] += len(r["unasked"])     # the web page shows its warning colour for these
                summary["warnings"] += [f"NOT ASKED FOR: {u}" for u in r["unasked"]]
            if not r["ok"]:
                break
            summary["pushed"] += len(c["set"]) + len(c["add"]) + (len(off) if i == 0 else 0)

        for name, c in rows:
            if name not in confirmed:
                continue
            if name in off:
                _record_taken_off(cur, c["platform_listing_id"], sold_out=True)
                warn(f"{name}: no stock and never sold on this listing, so it came off and is queued again")
                continue
            cur.execute(
                "UPDATE platform_listings SET pushed_price = %s, pushed_qty = %s, quantity_listed = %s, pushed_at = now(), "
                "status = CASE WHEN status = 'delisted' THEN status WHEN %s > 0 THEN 'active' ELSE 'out_of_stock' END "
                "WHERE id = %s",
                (c["resolved_price"], c["qty_to_push"], c["qty_to_push"], c["qty_to_push"], c["platform_listing_id"]))
        for p in promotions:
            if p["external_id"] in confirmed:
                summary["promoted"] += 1
                for sql, params in writes[p["external_id"]]:
                    cur.execute(sql, params)
        say(f"[{listing_id}] {summary['pushed']} card(s) updated on eBay and checked, {summary['already_right']} already "
            f"right, {summary['still_broken']} problem(s){', STOPPED' if summary['stopped'] else ''}")
    return summary


def _finish(r: dict, name: str) -> str | None:
    """The error text of a one-card change, None when it is fine."""
    if name in r["confirmed"] and not r["unasked"]:
        return None
    return "; ".join([*([r["error"]] if r["error"] else []), *r["wrong"], *(f"NOT ASKED FOR: {u}" for u in r["unasked"])])


def push_card(row_id: str, account_num: int = 1, dry_run: bool = True, quiet: bool = False) -> dict:
    """Puts one queued roster row on its live listing (the new-API push_single_card_live)."""
    say = (lambda *_: None) if quiet else print
    out = {"row_id": row_id, "pushed": False, "dry_run": dry_run, "error": None}
    with db_cursor() as cur:
        cur.execute("SELECT lca.id, lca.variant_id, lca.status, lca.custom_name, lca.eps_picture_url, lca.card_photo_id, "
                    "lt.platform, lt.listing_id FROM listing_card_assignments lca "
                    "JOIN listing_templates lt ON lt.id = lca.template_id WHERE lca.id = %s", (row_id,))
        row = cur.fetchone()
        if row is None or row["status"] != "queued":
            return {**out, "error": f"row is {row['status']!r}, not 'queued'" if row else "no such roster row"}
        platform, listing_id = row["platform"], row["listing_id"]
        template = _resolve_template(cur, platform, listing_id)
        cur.execute("SELECT * FROM resolve_listing_prices(%s, %s)", (platform, listing_id))
        resolved = next((r for r in cur.fetchall() if str(r["row_id"]) == str(row_id)), None)
        if template is None or resolved is None:
            return {**out, "error": "no template or no price for this row"}
        if _qty_for_new_card(resolved) < 1:
            return {**out, "error": "no quantity available, eBay would not add the card"}
        cur.execute("SELECT account FROM platform_listings WHERE platform = %s AND listing_id = %s AND account IS NOT NULL "
                    "LIMIT 1", (platform, listing_id))
        account = (cur.fetchone() or {}).get("account")
        item = fetch_item(listing_id, account_num=account_num)
        before = snapshot(item)
        variations = prepare_variations_for_revise(item)
        promotion, pending, _ = _stage_promotion(cur, template, platform, listing_id, row, resolved, variations,
                                                 before["trait"], template.get("display_sort") or "card_number", account)
        name = promotion["external_id"]
        photos = resolve_photo_urls(cur, promotion)
        change = make_change(add={name: {"price": round(promotion["resolved_price"], 2), "qty": promotion["qty_to_push"],
                                         "pictures": photos}},
                             menu=_menu_after(variations, before["trait"], set(before["cards"]) | {name}))
        check_change(before, change)
        out.update(external_id=name, resolved_price=promotion["resolved_price"], qty_to_push=promotion["qty_to_push"])
        text = (f"{name!r} on {listing_id}: ${promotion['resolved_price']:.2f} x{promotion['qty_to_push']}, "
                f"{len(photos)} picture(s), place {change['menu'].index(name) + 1} of {len(change['menu'])}")
        if dry_run:
            say(f"[PREVIEW] would add {text}")
            return out
        r = send_checked(listing_id, account_num, item, change, say)
        if name in r["confirmed"]:
            for sql, params in pending:
                cur.execute(sql, params)
            out["pushed"] = True
            say(f"Added and checked: {text}")
        return {**out, "error": _finish(r, name)}


def remove_card(row_id: str, account_num: int = 1, dry_run: bool = True, quiet: bool = False) -> dict:
    """Takes one active roster row off its live listing; the row goes back to 'queued' (the new-API remove_single_card_live)."""
    say = (lambda *_: None) if quiet else print
    out = {"row_id": row_id, "removed": False, "dry_run": dry_run, "error": None}
    with db_cursor() as cur:
        cur.execute("SELECT lca.status, lca.platform_listing_id, lt.listing_id, pl.external_id "
                    "FROM listing_card_assignments lca JOIN listing_templates lt ON lt.id = lca.template_id "
                    "LEFT JOIN platform_listings pl ON pl.id = lca.platform_listing_id WHERE lca.id = %s", (row_id,))
        row = cur.fetchone()
        if row is None or row["status"] != "active" or not row["external_id"]:
            return {**out, "error": f"row is {row['status']!r} with name {row['external_id']!r}, nothing live to remove"
                    if row else "no such roster row"}
        listing_id, name = row["listing_id"], row["external_id"].strip()
        item = fetch_item(listing_id, account_num=account_num)
        before = snapshot(item)
        if name not in before["cards"]:
            return {**out, "error": f"{name!r} is not on the live listing, needs a manual fix"}
        change = make_change(remove=[name], menu=[n for n in before["menu"] if n in before["cards"] and n != name])
        check_change(before, change)
        out["external_id"] = name
        if dry_run:
            b = before["cards"][name]
            say(f"[PREVIEW] would take {name!r} (${b['price']:.2f} x{b['available']}, {b['sold']} sold) off {listing_id}")
            return out
        r = send_checked(listing_id, account_num, item, change, say)
        if name in r["confirmed"]:
            _record_taken_off(cur, row["platform_listing_id"])
            out["removed"] = True
            say(f"Removed and checked: {name!r} is off {listing_id}, the row is back to 'queued'")
        return {**out, "error": _finish(r, name)}


def rename_card(row_id: str, new_name: str, account_num: int = 1, dry_run: bool = True) -> dict:
    """Gives a live card a new name in ONE change: the old name goes off and the new one comes on with the same price,
    quantity, pictures and place, so the card is never missing. The roster row stays the same row."""
    out, new_name = {"row_id": row_id, "renamed": False, "dry_run": dry_run, "error": None}, new_name.strip()
    with db_cursor() as cur:
        cur.execute("SELECT lca.status, lca.variant_id, lca.template_id, lca.platform_listing_id, lt.listing_id, pl.external_id "
                    "FROM listing_card_assignments lca JOIN listing_templates lt ON lt.id = lca.template_id "
                    "LEFT JOIN platform_listings pl ON pl.id = lca.platform_listing_id WHERE lca.id = %s", (row_id,))
        row = cur.fetchone()
        if row is None or row["status"] != "active" or not row["external_id"]:
            return {**out, "error": f"row is {row['status']!r}, nothing live to rename" if row else "no such roster row"}
        listing_id, old = row["listing_id"], row["external_id"].strip()
        cur.execute("SELECT variant_id FROM ebay_listing_map WHERE item_id = %s AND variation_name = %s", (listing_id, new_name))
        used = cur.fetchone()
        if not new_name or (used and str(used["variant_id"]) != str(row["variant_id"])):
            return {**out, "error": f"{new_name!r} is empty or belongs to another card on this listing"}
        item = fetch_item(listing_id, account_num=account_num)
        before = snapshot(item)
        if old not in before["cards"]:
            return {**out, "error": f"{old!r} is not on the live listing, needs a manual fix"}
        card = before["cards"][old]
        pictures = next(v["pictures"] for v in fetch_listing_new(listing_id, account_num)["variations"] if v["name"] == old)
        change = make_change(add={new_name: {"price": card["price"], "qty": card["available"], "pictures": pictures}},
                             remove=[old],
                             menu=[new_name if n == old else n for n in before["menu"] if n in before["cards"]])
        check_change(before, change)
        out.update(listing_id=listing_id, old_name=old, new_name=new_name, sold_before=card["sold"])
        text = (f"{old!r} -> {new_name!r} on {listing_id}: ${card['price']:.2f} x{card['available']}, "
                f"{len(pictures)} picture(s), {card['sold']} sold so far")
        if card["sold"]:
            print(f"  [WARN] eBay starts the sold count at 0 again ({card['sold']} now), and renaming back does not undo that")
        if dry_run:
            print(f"[PREVIEW] would rename {text}")
            return out
        r = send_checked(listing_id, account_num, item, change)
        if {old, new_name} <= r["confirmed"]:
            default = _render_variation_name(cur, row["variant_id"], row["template_id"])
            cur.execute("UPDATE platform_listings SET external_id = %s WHERE id = %s", (new_name, row["platform_listing_id"]))
            cur.execute("UPDATE listing_card_assignments SET custom_name = %s, updated_at = now() WHERE id = %s",
                        (None if new_name == default else new_name, row_id))
            # the old name stays in ebay_listing_map: orders placed under it still have to match
            cur.execute("INSERT INTO ebay_listing_map (item_id, listing_id, variation_name, variant_id, condition, source, "
                        "last_synced_at) VALUES (%s, %s, %s, %s, 'Near Mint', 'push', now()) "
                        "ON CONFLICT (item_id, variation_name) DO UPDATE SET last_synced_at = now()",
                        (listing_id, listing_id, new_name, row["variant_id"]))
            out.update(renamed=True, sold_after=snapshot(r["item"])["cards"][new_name]["sold"])
            print(f"Renamed and checked: {text}; eBay now counts {out['sold_after']} sold")
        errors = [e for e in dict.fromkeys((_finish(r, old), _finish(r, new_name))) if e]
        return {**out, "error": "; ".join(errors) or None}


def push_card_photo_live(row_id: str, account_num: int = 1, dry_run: bool = True, quiet: bool = False) -> dict:
    """Replaces the pictures of one active roster row's live card with the ones "Manage photos" last saved. Same result as
    ebay_pushprices.push_card_photo_live, but a preview unless dry_run=False is given."""
    say = (lambda *_: None) if quiet else print
    out = {"row_id": row_id, "pushed": False, "dry_run": dry_run}
    with db_cursor() as cur:
        cur.execute("SELECT lca.status, lca.eps_picture_url, lca.card_photo_id, lca.platform_listing_id, lt.listing_id, "
                    "pl.external_id FROM listing_card_assignments lca JOIN listing_templates lt ON lt.id = lca.template_id "
                    "LEFT JOIN platform_listings pl ON pl.id = lca.platform_listing_id WHERE lca.id = %s", (row_id,))
        row = cur.fetchone()
        if row is None:
            return {**out, "error": "no such roster row"}
        if row["status"] != "active" or not row["platform_listing_id"]:
            return {**out, "error": f"row is {row['status']!r}, not 'active' — nothing live to update"}
        if not row["external_id"]:
            return {**out, "error": "no external_id on the platform_listings row — can't locate the live variation"}
        photos = resolve_photo_urls(cur, row)
    if not photos or not all(photos):
        return {**out, "error": "no card_photo_id or eps_picture_url set on this row — nothing to push"}
    listing_id, name = row["listing_id"], row["external_id"].strip()
    item = fetch_item(listing_id, account_num=account_num)
    before, change = snapshot(item), make_change(photos={name: photos})
    if name not in before["cards"]:
        return {**out, "error": f"variation {name!r} not found live — mismatch, needs manual reconcile in Seller Hub"}
    check_change(before, change)
    out.update(external_id=row["external_id"], photo_urls=photos)
    now = before["pictures"].get(name, [])
    same = now == [_picture_key(u) for u in photos]
    if dry_run:
        say(f"[PREVIEW] {name!r} on {listing_id}: {len(now)} picture(s) now, {len(photos)} to send"
            f"{', already the same' if same else ''}")
        return out
    if same:
        say(f"[{listing_id}] {name!r} already has these pictures, nothing sent")
        return {**out, "pushed": True}
    r = send_checked(listing_id, account_num, item, change, say)
    out["pushed"] = name in r["confirmed"]
    error = _finish(r, name)
    if out["pushed"]:
        say(f"[{listing_id}] {name!r} has its {len(photos)} new picture(s), checked")
    return {**out, "error": error} if error else out


def push_missing_photos(listing_id: str, account_num: int = 1, dry_run: bool = True) -> dict:
    """Sends, in one change, the saved pictures of every active card whose pictures on eBay are not the saved ones.
    Used after a new listing came up without some of its pictures."""
    out = {"listing_id": listing_id, "dry_run": dry_run, "missing": [], "pushed": 0, "error": None}
    item = fetch_item(listing_id, account_num=account_num)
    before, photos = snapshot(item), {}
    with db_cursor() as cur:
        cur.execute("SELECT lca.eps_picture_url, lca.card_photo_id, pl.external_id FROM listing_card_assignments lca "
                    "JOIN platform_listings pl ON pl.id = lca.platform_listing_id "
                    "WHERE pl.listing_id = %s AND pl.status = 'active' AND lca.status = 'active'", (listing_id,))
        for row in cur.fetchall():
            name, urls = (row["external_id"] or "").strip(), resolve_photo_urls(cur, row)
            if name in before["cards"] and urls and all(urls) and [_picture_key(u) for u in urls] != before["pictures"].get(name, []):
                photos[name] = urls
    out["missing"] = list(photos)
    if photos and not dry_run:
        r = send_checked(listing_id, account_num, item, make_change(photos=photos))
        out["pushed"] = len(set(photos) & set(r["confirmed"]))
        out["error"] = "; ".join([*([r["error"]] if r["error"] else []), *r["wrong"],
                                  *(f"NOT ASKED FOR: {u}" for u in r["unasked"])]) or None
    print(f"[{listing_id}] pictures: {len(photos)} card(s) without the saved ones, {out['pushed']} sent"
          + (f"; {out['error']}" if out["error"] else ""))
    return out


def revise_multiple_variation_qty(listing_id: str, changes: list[dict], account_num: int = 1, dry_run: bool = True,
                                  quiet: bool = False) -> dict:
    """Balance Qty: sets the quantity, and the price when new_price is given, of cards that are live on ONE listing.
    changes: [{platform_listing_id, new_qty[, new_price]}]. At quantity 0 a card with sales stays, sold out; one that
    never sold here comes off and goes back to 'queued' (eBay's rule, see the top). Works without a template. Same result as ebay_pushprices.revise_multiple_variation_qty, but a preview unless dry_run=False is given."""
    say = (lambda *_: None) if quiet else print
    results, plan, sets = [], [], {}

    def refuse(pl_id, text):
        results.append({"platform_listing_id": pl_id, "revised": False, "dry_run": dry_run, "error": text})

    with db_cursor() as cur:
        cur.execute("SELECT id, external_id, quantity_listed, pushed_price FROM platform_listings "
                    "WHERE id = ANY(%s::uuid[]) AND listing_id = %s",
                    ([str(c["platform_listing_id"]) for c in changes], listing_id))
        rows = {str(r["id"]): r for r in cur.fetchall()}
        item = fetch_item(listing_id, account_num=account_num)
        try:
            before = snapshot(item)
        except PushError as e:
            for c in changes:
                refuse(c["platform_listing_id"], str(e))
            return {"listing_id": listing_id, "dry_run": dry_run, "results": results}
        for c in changes:
            pl_id, qty, price = c["platform_listing_id"], c["new_qty"], c.get("new_price")
            row = rows.get(str(pl_id))
            name = ((row or {}).get("external_id") or "").strip()
            live = before["cards"].get(name)
            if row is None:
                refuse(pl_id, "no such platform_listings row for this listing_id")
            elif qty < 0:
                refuse(pl_id, "quantity can't be negative")
            elif price is not None and round(float(price), 2) <= 0:
                refuse(pl_id, "price must be positive")
            elif not name and before["trait"]:
                refuse(pl_id, "no external_id on this row — can't locate the live variation")
            elif live is None:
                refuse(pl_id, f"variation {name!r} not found live — mismatch, needs manual reconcile in Seller Hub")
            elif name in sets:
                refuse(pl_id, f"{name!r} is in this change twice")
            else:
                sets[name] = {"price": live["price"] if price is None else round(float(price), 2), "qty": qty}
                plan.append((name, {"platform_listing_id": pl_id, "external_id": row["external_id"],
                                    "old_qty": row["quantity_listed"], "new_qty": qty,
                                    "old_price": row["pushed_price"], "new_price": price}))
        to_send = {n: c for n, c in sets.items()
                   if (before["cards"][n]["price"], before["cards"][n]["available"]) != (c["price"], c["qty"])}
        for name, _ in plan:
            b, c = before["cards"][name], sets[name]
            say(f"  {name}: ${b['price']:.2f} x{b['available']} -> ${c['price']:.2f} x{c['qty']}"
                f"{'' if name in to_send else ' (already right)'}")
        change = _sold_out_change(before, to_send)
        off = change["remove"]
        for name in off:
            say(f"  {name}: never sold here, so at 0 it comes off the listing and goes back to queued")
        check_change(before, change)
        if dry_run:
            say(f"[PREVIEW] {listing_id}: {len(to_send)} card(s) to change")
            results += [{**p, "revised": False, "dry_run": True} for _, p in plan]
            return {"listing_id": listing_id, "dry_run": True, "results": results}
        r = send_checked(listing_id, account_num, item, change, say) if to_send else None
        for name, p in plan:
            done = name not in to_send or name in r["confirmed"]
            error = _finish(r, name) if name in to_send else None
            if done and name in off:
                _record_taken_off(cur, p["platform_listing_id"], sold_out=True)
                p["taken_off"] = True
            elif done:
                cur.execute("UPDATE platform_listings SET quantity_listed = %s, pushed_qty = %s, "
                            "pushed_price = COALESCE(%s, pushed_price), pushed_at = now(), status = %s WHERE id = %s",
                            (p["new_qty"], p["new_qty"], p["new_price"], "active" if p["new_qty"] > 0 else "out_of_stock",
                             p["platform_listing_id"]))
            results.append({**p, "revised": done, "dry_run": False, **({"error": error} if error else {})})
        say(f"[{listing_id}] {sum(x['revised'] for x in results)} of {len(changes)} card(s) right on eBay and recorded")
    return {"listing_id": listing_id, "dry_run": False, "results": results}


def revise_single_variation_qty(platform_listing_id: str, new_qty: int, account_num: int = 1, dry_run: bool = True,
                                quiet: bool = False, new_price: float = None) -> dict:
    """revise_multiple_variation_qty for one card."""
    with db_cursor() as cur:
        cur.execute("SELECT listing_id FROM platform_listings WHERE id = %s", (platform_listing_id,))
        row = cur.fetchone()
    if row is None:
        return {"platform_listing_id": platform_listing_id, "revised": False, "dry_run": dry_run,
                "error": "no such platform_listings row"}
    return revise_multiple_variation_qty(row["listing_id"], [{"platform_listing_id": platform_listing_id, "new_qty": new_qty,
                                                              "new_price": new_price}], account_num, dry_run, quiet)["results"][0]


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Change live listings through eBay's new Listing API. Preview unless --send.")
    ap.add_argument("job", choices=("prices", "push-card", "remove-card", "rename", "photo", "set-qty"))
    ap.add_argument("--listing-id")
    ap.add_argument("--row-id")
    ap.add_argument("--name", help="rename only: the new name")
    ap.add_argument("--platform-listing-id")
    ap.add_argument("--qty", type=int)
    ap.add_argument("--price", type=float, help="set-qty only: also change the price")
    ap.add_argument("--account", type=int, default=1, choices=(1, 2))
    ap.add_argument("--no-queued", action="store_true", help="prices only: do not add queued cards")
    ap.add_argument("--send", action="store_true", help="really change the listing on eBay")
    a = ap.parse_args()
    if a.job == "set-qty" and (not a.platform_listing_id or a.qty is None):
        ap.error("set-qty needs --platform-listing-id and --qty")
    if a.job != "set-qty" and not (a.listing_id if a.job == "prices" else a.row_id):
        ap.error("prices needs --listing-id, the card jobs need --row-id")
    if a.job == "rename" and not a.name:
        ap.error("rename needs --name")
    try:
        if a.job == "prices":
            s = push_prices(a.listing_id, a.account, dry_run=not a.send, promote_queued=not a.no_queued)
            raise SystemExit(1 if s["stopped"] or s["still_broken"] else 0)
        if a.job == "set-qty":
            result = revise_single_variation_qty(a.platform_listing_id, a.qty, a.account, not a.send, new_price=a.price)
        elif a.job == "rename":
            result = rename_card(a.row_id, a.name, a.account, dry_run=not a.send)
        else:
            job = {"push-card": push_card, "remove-card": remove_card, "photo": push_card_photo_live}[a.job]
            result = job(a.row_id, a.account, dry_run=not a.send)
    except PushError as e:
        raise SystemExit(f"Nothing sent: {e}")
    if result.get("error"):
        raise SystemExit(f"Problem: {result['error']}")
