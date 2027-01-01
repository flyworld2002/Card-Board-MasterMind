"""
importer/ebay_create_new.py — creates a new eBay listing from a template's queued cards through eBay's new Listing API,
and ends a listing.

eBay stops the call importer/ebay_create_listing.py uses on 2027-06-30. This is the replacement: the web app's Create
listing button uses it since 2026-12-26 (picking_api.py), main.py --ebay-create-listing since 2026-12-27. The
template checks, prices, quantities, names and database rows are the same as there. No SKUs are sent.

    python -m importer.ebay_create_new create --template-id UUID [--account N]
    python -m importer.ebay_create_new finish --template-id UUID [--account N]
    python -m importer.ebay_create_new end --listing-id ID [--account N]

`create` and `end` are a PREVIEW; add --send to change eBay. The create preview asks eBay to check the listing (nothing is
created) and shows the fees.

How a listing is created:
  1. eBay checks it first (check-only mode); a refusal stops here
  2. the plan is written to logs/listing_create_<template>.json
  3. one createListing call with every card and every picture
  4. the listing is read back and compared, the database is written, the plan file is removed
The call is never sent twice. When eBay gave no clear answer, or the database could not be written, the plan file stays and
blocks another create for that template; `finish` looks for the listing on eBay and writes the database. The web button
runs `finish` by itself when it is pressed again (settle_unfinished).
"""
import argparse
import json
import re
import time
import uuid

import requests

from db.connection import db_cursor
from importer.card_photos import resolve_photo_urls
from importer.ebay_auth import get_account_name
from importer.ebay_descriptions import render_description
from importer.ebay_create_listing import (CONDITION_DESCRIPTOR_NAME, DEFAULT_SPECIFIC_NAME, REQUIRED_METADATA_FIELDS,
                                          _load_template)
from importer.ebay_listing_sync import _render_variation_name
from importer.ebay_listings_new import GRAPHQL_URL, fetch_active_listings_new
from importer.ebay_push_new import LOGS, MAX_CARDS, READ_BACK_WAITS, PushError, _qty_for_new_card, _token, snapshot
from importer.ebay_variations_xml import EBAY_VARIATION_VALUE_MAX_LEN, fetch_item

MAX_TITLE = 80

_WARNINGS = "warnings { __typename ... on ListingValidationWarning { warningCode warningMessage } }"
_FEES = "listingFees { listingFeeType feeAmount { value } promotionalDiscount { value } }"
_ERROR = ("errorCode errorMessage violations { ... on StandardListingValidationRuleViolation "
          "{ violationCode violationDescription inputPath additionalInformation { name value } } }")
CREATE = f"""mutation Create($input: CreateListingInput!) {{ createListing(input: $input) {{ __typename
  ... on CreateListingSuccess {{ listing {{ listingId }} {_FEES} {_WARNINGS} }}
  ... on CreateListingValidationSuccess {{ {_FEES} {_WARNINGS} }}
  ... on CreateListingValidationError {{ {_ERROR} }} }} }}"""
END = f"""mutation End($input: EndListingInput!) {{ endListing(input: $input) {{ __typename
  ... on EndListingSuccess {{ listing {{ listingId }} }}
  ... on EndListingValidationError {{ {_ERROR} }} }} }}"""


class NoClearAnswer(RuntimeError):
    """The call was sent and eBay may or may not have done it."""


def _call(query: str, field: str, payload: dict, account_num: int) -> dict:
    """The result object. PushError when eBay clearly refused, NoClearAnswer otherwise. Sent once."""
    headers = {"Authorization": f"Bearer {_token(account_num)}"}
    try:
        r = requests.post(GRAPHQL_URL, timeout=180, headers=headers, json={"query": query, "variables": {"input": payload}})
        body = r.json()
    except (requests.RequestException, ValueError) as e:
        raise NoClearAnswer(f"no clear answer from eBay ({type(e).__name__})") from e
    result = (body.get("data") or {}).get(field) if isinstance(body, dict) else None
    if result and result["__typename"].endswith("ValidationError"):
        raise PushError(f"eBay refused: {result['errorCode']} {result['errorMessage']} {json.dumps(result['violations'])[:1200]}")
    if r.status_code != 200 or not result:
        raise NoClearAnswer(f"HTTP {r.status_code}: {json.dumps(body)[:800]}")
    return result


def _fees(result: dict) -> list[dict]:
    amount = lambda f, k: float((f.get(k) or {}).get("value") or 0)
    fees = [{"type": f["listingFeeType"], "amount": round(amount(f, "feeAmount") - amount(f, "promotionalDiscount"), 2)}
            for f in result.get("listingFees") or [] if f["listingFeeType"]]      # the one without a type is the total
    return [f for f in fees if f["amount"] > 0]


# ── building ─────────────────────────────────────────────────────────────────

def build_create_input(template: dict, cards: list[dict], specific_name: str = DEFAULT_SPECIFIC_NAME, check_only: bool = True,
                       key: str = None) -> dict:
    """cards: [{name, price, qty, pictures}] in the order buyers should see. A 'single' template makes a listing of one card,
    without a name list; its pictures are the listing's own."""
    single = template.get("listing_kind") == "single"
    condition = {"conditionId": template["condition_id"]}
    if template.get("condition_descriptor_value"):
        condition["conditionDescriptors"] = [{"name": CONDITION_DESCRIPTOR_NAME, "values": [template["condition_descriptor_value"]]}]
    product = {"title": template["title"], "description": template["description_html"], "itemCondition": condition,
               "categories": {"primaryCategoryId": template["category_id"]},
               "aspects": [{"name": n, "values": [str(x) for x in (v if isinstance(v, list) else [v])]} for n, v in (template.get("item_specifics") or {}).items() if v]}
    variations = {"variationTraits": [{"name": specific_name, "values": [c["name"] for c in cards]}]}
    # no main picture: Fei wants card pictures only (2026-11-08)
    if any(c["pictures"] for c in cards):
        variations["imagesVaryByTrait"] = {"traitName": specific_name, "traitValueImages": [
            {"traitValue": c["name"], "traitImageUrls": c["pictures"]} for c in cards if c["pictures"]]}
    if single:
        product["imageUrls"] = cards[0]["pictures"]
    return {
        "idempotencyKey": key or uuid.uuid4().hex.upper(), "marketplace": "EBAY_US",
        "options": {"operationMode": "VALIDATE" if check_only else "EXECUTE"},
        "listingItems": {"items": [
            {**({} if single else {"product": {"traits": [{"name": specific_name, "value": c["name"]}]}}),
             "itemTerms": {"availability": {"quantityAvailable": c["qty"]}, "pricingTerms": {"fixedPrice": f"{c['price']:.2f}"}}}
            for c in cards]},
        **({} if single else {"listingVariations": variations}), "product": product,
        "listingTerms": {
            "listingFormat": "FIXED_PRICE", "lifecycleTerms": {"listingDurationInDays": template["listing_duration"]},
            "itemLocation": {"country": template["item_country"], "postalCode": template["item_postal_code"],
                             "location": template["item_location"]},
            "fulfillmentTerms": {"shippingTerms": {"businessPolicy": {"businessPolicyId": template["shipping_policy_id"]}}},
            "returnTerms": {"businessPolicyId": template["return_policy_id"]},
            "paymentTerms": {"businessPolicyId": template["payment_policy_id"]}}}


def check_plan(template: dict, cards: list[dict]) -> None:
    if len(cards) > MAX_CARDS:
        raise PushError(f"{len(cards)} cards are ready, eBay allows {MAX_CARDS} on one listing: move some to another template")
    single = template.get("listing_kind") == "single"
    if single and len(cards) != 1:
        raise PushError(f"a single-card listing needs exactly one card, this one has {len(cards)}")
    names = [c["name"] for c in cards]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise PushError(f"these names are used by more than one card: {', '.join(twice)}")
    for c in cards:
        if not single and (not c["name"] or c["name"] != c["name"].strip() or len(c["name"]) > EBAY_VARIATION_VALUE_MAX_LEN):
            raise PushError(f"{c['name']!r}: empty, has spaces around it, or is longer than {EBAY_VARIATION_VALUE_MAX_LEN} characters")
        if c["price"] <= 0 or c["qty"] < 1:
            raise PushError(f"{c['name']}: price {c['price']}, quantity {c['qty']}")
    if len(template["title"]) > MAX_TITLE:
        raise PushError(f"the title has {len(template['title'])} characters, eBay allows {MAX_TITLE}")
    if not any(c["pictures"] for c in cards):
        raise PushError("no card has a picture, eBay needs at least one")


def _plan(cur, template_id: str, platform: str) -> tuple[dict, list[dict], list]:
    template = _load_template(cur, template_id)
    if template is None:
        raise PushError("no such template")
    if template["listing_id"]:
        raise PushError(f"template already has a live listing ({template['listing_id']}), push to that one instead")
    missing = [f for f in REQUIRED_METADATA_FIELDS if not template.get(f)]
    if missing:
        raise PushError(f"missing required metadata: {', '.join(missing)}; clone from an existing listing or set it first")
    cur.execute("SELECT * FROM resolve_listing_prices(%s, NULL, %s)", (platform, template_id))
    queued = [dict(r) for r in cur.fetchall() if r["status"] == "queued"]
    cards = [{"row_id": str(r["row_id"]), "variant_id": str(r["variant_id"]), "price": round(float(r["resolved_price"] or 0), 2),
              "qty": _qty_for_new_card(r), "pictures": resolve_photo_urls(cur, r),
              "name": "" if template["listing_kind"] == "single" else r["custom_name"] or _render_variation_name(cur, r["variant_id"], template_id)}
             for r in queued if _qty_for_new_card(r) > 0]
    if template["listing_kind"] == "single":       # the address with _57 is the full-size photo, _1 and _12 are small ones
        for c in cards:
            c["pictures"] = [re.sub(r"\$_\d+\.", "$_57.", u) for u in c["pictures"]]
    not_ready = [r for r in queued if _qty_for_new_card(r) < 1]
    if not cards:
        raise PushError(f"no ready cards to create a listing with ({len(not_ready)} queued but 0 available quantity)")
    # {{auto_description}} and other placeholders become the real page
    template = {**template, "description_html": render_description(template, cur)}
    check_plan(template, cards)
    return template, cards, not_ready


# ── after creating ───────────────────────────────────────────────────────────

def compare(expected: list[dict], title: str, live: dict) -> list[str]:
    """What is not as planned on the new listing."""
    wrong = [] if live["title"] == title else [f"title is {live['title']!r}"]
    if live["menu"] != ([c["name"] for c in expected] if live["trait"] else []):
        wrong.append("the name list is not as planned")
    for c in expected:
        a = live["cards"].get(c["name"])
        if a is None:
            wrong.append(f"{c['name']}: not on the listing")
            continue
        if abs(a["price"] - c["price"]) > 0.001 or a["available"] + a["sold"] != c["qty"]:
            wrong.append(f"{c['name']}: ${a['price']:.2f} x{a['available']} on eBay, expected ${c['price']:.2f} x{c['qty']}")
        if len(live["pictures"].get(c["name"], [])) != len(c["pictures"]):
            wrong.append(f"{c['name']}: {len(live['pictures'].get(c['name'], []))} picture(s) on eBay, expected {len(c['pictures'])}")
    return wrong + [f"{n}: not planned but on the listing" for n in live["cards"] if n not in {c["name"] for c in expected}]


def _read_back(listing_id: str, plan: dict, account_num: int) -> tuple[dict, list[str]]:
    live, wrong = None, []
    for wait in READ_BACK_WAITS:
        time.sleep(wait)
        try:
            live = snapshot(fetch_item(listing_id, account_num=account_num))
        except Exception as e:
            print(f"  [{listing_id}] reading it back failed: {type(e).__name__}: {e}")
            continue
        wrong = compare(plan["cards"], plan["title"], live)
        if not wrong:
            break
    if live is None:
        raise RuntimeError(f"listing {listing_id} was created but could not be read back")
    return live, wrong


def record_new_listing(cur, plan: dict, listing_id: str, on_listing: set) -> int:
    """The database rows of a new listing, the same ones the old create_listing writes. Cards eBay left out stay queued."""
    template_id, platform = plan["template_id"], plan["platform"]
    cur.execute("UPDATE listing_templates SET listing_id = %s, updated_at = now() WHERE id = %s AND listing_id IS NULL",
                (listing_id, template_id))
    if cur.rowcount != 1:
        raise RuntimeError(f"template {template_id} is gone or has got another listing meanwhile")
    done = 0
    for c in plan["cards"]:
        if c["name"] not in on_listing:
            continue
        new_id = str(uuid.uuid4())
        cur.execute("INSERT INTO platform_listings (id, platform, account, listing_id, external_id, variant_id, list_price, "
                    "quantity_listed, status, sync_enabled, template_id, listed_at, pushed_price, pushed_qty, pushed_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'active', true, %s, now(), %s, %s, now())",
                    (new_id, platform, plan["account"], listing_id, c["name"], c["variant_id"], c["price"], c["qty"], template_id,
                     c["price"], c["qty"]))
        cur.execute("UPDATE listing_card_assignments SET status = 'active', platform_listing_id = %s, updated_at = now() "
                    "WHERE id = %s", (new_id, c["row_id"]))
        cur.execute("INSERT INTO ebay_listing_map (item_id, listing_id, variation_name, variant_id, condition, source, "
                    "last_synced_at) VALUES (%s, %s, %s, %s, 'Near Mint', 'push', now()) ON CONFLICT (item_id, variation_name) "
                    "DO UPDATE SET variant_id = EXCLUDED.variant_id, source = EXCLUDED.source, last_synced_at = now()",
                    (listing_id, listing_id, c["name"], c["variant_id"]))
        done += 1
    return done


def _find_created(plan: dict, account_num: int) -> str | None:
    """The listing a create without a clear answer may have made: the same title and cards, and unknown to the database."""
    ids = [x["item_id"] for x in fetch_active_listings_new(account_num) if x["title"] == plan["title"]]
    with db_cursor() as cur:
        cur.execute("SELECT listing_id FROM listing_templates WHERE listing_id = ANY(%s) UNION "
                    "SELECT listing_id FROM platform_listings WHERE listing_id = ANY(%s)", (ids, ids))
        known = {r["listing_id"] for r in cur.fetchall()}
    names, hits = {c["name"] for c in plan["cards"]}, []
    for i in ids:
        if i in known:
            continue
        try:
            if set(snapshot(fetch_item(i, account_num=account_num))["cards"]) <= names:
                hits.append(i)
        except PushError:
            continue
    if len(hits) > 1:
        raise RuntimeError(f"more than one new listing fits: {hits}; look in Seller Hub")
    return hits[0] if hits else None


def _plan_file(template_id: str):
    return LOGS / f"listing_create_{template_id}.json"


def _complete(plan: dict, listing_id: str, account_num: int) -> dict:
    live, wrong = _read_back(listing_id, plan, account_num)
    with db_cursor() as cur:
        done = record_new_listing(cur, plan, listing_id, set(live["cards"]))
    _plan_file(plan["template_id"]).unlink(missing_ok=True)
    print(f"[{listing_id}] created with {done} card(s), {len(live['pictures'])} with pictures; database written"
          + ("" if wrong else "; read back: all as planned"))
    for w in wrong:
        print(f"  [{listing_id}] {w}")
    return {"template_id": plan["template_id"], "created": True, "dry_run": False, "listing_id": listing_id,
            "ready_count": done, "not_ready_count": plan["not_ready_count"], "wrong": wrong}


# ── the jobs ─────────────────────────────────────────────────────────────────

def create_listing(template_id: str, account_num: int = 1, platform: str = "ebay", dry_run: bool = True,
                   specific_name: str = DEFAULT_SPECIFIC_NAME) -> dict:
    """A new listing from the template's queued cards that have quantity; the others stay queued."""
    out = {"template_id": template_id, "created": False, "dry_run": dry_run}
    path = _plan_file(template_id)
    if path.exists():
        return {**out, "error": f"an earlier create for this template was not finished ({path}); run finish first"}
    sent = False
    try:
        with db_cursor() as cur:
            template, cards, not_ready = _plan(cur, template_id, platform)
        out.update(ready_count=len(cards), not_ready_count=len(not_ready))
        checked = _call(CREATE, "createListing", build_create_input(template, cards, specific_name), account_num)
        out["fees"] = _fees(checked)
        print(f"{'[PREVIEW] would create' if dry_run else 'Creating'} {template['title']!r}: {len(cards)} card(s), "
              f"{sum(1 for c in cards if c['pictures'])} with pictures, {len(not_ready)} left queued (no quantity); "
              f"eBay's check passed, fees: {out['fees'] or 'none'}")
        for w in checked.get("warnings") or []:
            print(f"  eBay notes: {w.get('warningCode')} {w.get('warningMessage')}")
        if dry_run:
            return {**out, "cards": cards}
        key = uuid.uuid4().hex.upper()
        plan = {"template_id": template_id, "platform": platform, "account": get_account_name(account_num), "key": key,
                "title": template["title"], "cards": cards, "not_ready_count": len(not_ready)}
        payload = build_create_input(template, cards, specific_name, False, key)
        LOGS.mkdir(exist_ok=True)
        with path.open("x", encoding="utf-8") as f:      # "x": two creates at the same moment cannot both go on
            json.dump(plan, f, ensure_ascii=False, indent=1)
        sent = True
        try:
            made = _call(CREATE, "createListing", payload, account_num)
        except PushError:
            path.unlink()
            raise
        listing_id = made["listing"]["listingId"]
        plan["listing_id"] = listing_id
        path.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
        return {**_complete(plan, listing_id, account_num), "fees": _fees(made)}
    except PushError as e:
        return {**out, "error": str(e)}
    except Exception as e:
        later = f". The listing may be on eBay: wait a minute, then run finish for this template ({path})" if sent else ""
        return {**out, "error": f"{type(e).__name__}: {e}{later}"}


def finish_create(template_id: str, account_num: int = 1) -> dict:
    """After a create that got no clear answer: finds the listing and writes the database, or clears the way for a new try."""
    path = _plan_file(template_id)
    if not path.exists():
        return {"template_id": template_id, "created": False, "error": "nothing to finish for this template"}
    plan = json.loads(path.read_text(encoding="utf-8"))
    listing_id = plan.get("listing_id") or _find_created(plan, account_num)
    if listing_id:
        return _complete(plan, listing_id, account_num)
    minutes = (time.time() - path.stat().st_mtime) / 60
    if minutes < 15:
        return {"template_id": template_id, "created": False,
                "error": f"not on eBay (yet); try again when 15 minutes have passed since the create ({minutes:.0f} so far)"}
    path.unlink()
    print("eBay did not create the listing; it can be created again now")
    return {"template_id": template_id, "created": False, "error": None}


def settle_unfinished(template_id: str, account_num: int = 1) -> str | None:
    """Finishes an earlier create that got no clear answer. None: nothing in the way, a new listing can be created.
    Otherwise the text to show instead of creating one."""
    if not _plan_file(template_id).exists():
        return None
    r = finish_create(template_id, account_num)
    if r["created"]:
        return (f"the earlier try did go through: eBay listing {r['listing_id']} exists with {r['ready_count']} card(s) and is "
                "recorded now, reload the page")
    return r["error"] and f"an earlier try got no clear answer from eBay, so no second listing is made: {r['error']}"


def end_listing(listing_id: str, account_num: int = 1, reason: str = "NOT_AVAILABLE", dry_run: bool = True) -> dict:
    """Ends a listing on eBay. The database is not touched."""
    out = {"listing_id": listing_id, "ended": False, "dry_run": dry_run, "error": None}
    if dry_run:
        print(f"[PREVIEW] would end {listing_id} {snapshot(fetch_item(listing_id, account_num=account_num))['title']!r}")
        return out
    try:
        _call(END, "endListing", {"listingIdentifier": {"listingId": listing_id}, "endListingReason": reason}, account_num)
    except (PushError, NoClearAnswer) as e:
        return {**out, "error": str(e)}
    return {**out, "ended": True}


def main():
    ap = argparse.ArgumentParser(description="Create or end an eBay listing through the new Listing API (preview unless --send)")
    ap.add_argument("job", choices=["create", "finish", "end"])
    ap.add_argument("--template-id")
    ap.add_argument("--listing-id")
    ap.add_argument("--account", type=int, default=1)
    ap.add_argument("--send", action="store_true", help="really change eBay")
    a = ap.parse_args()
    if not (a.listing_id if a.job == "end" else a.template_id):
        ap.error(f"{a.job} needs {'--listing-id' if a.job == 'end' else '--template-id'}")
    if a.job == "create":
        r = create_listing(a.template_id, a.account, dry_run=not a.send)
    elif a.job == "finish":
        r = finish_create(a.template_id, a.account)
    else:
        r = end_listing(a.listing_id, a.account, dry_run=not a.send)
    if r.get("error"):
        raise SystemExit(f"NOT DONE: {r['error']}")


if __name__ == "__main__":
    main()
