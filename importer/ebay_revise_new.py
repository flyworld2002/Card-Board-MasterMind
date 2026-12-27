"""
importer/ebay_revise_new.py — changes a live listing's title, description and other listing details through eBay's new
Listing API. Cards, prices, quantities and pictures are not part of the call (importer/ebay_push_new.py does those).

eBay stops the call behind ebay_create_listing.revise_listing_metadata() and ebay_descriptions.sync_description() on
2027-06-30. These are the replacements with the same names and results. The web app's Push metadata live and Push
description buttons use them since 2026-12-26 (picking_api.py); main.py's commands still use the old ones.

    python -m importer.ebay_revise_new title --template-id UUID --title "NEW TITLE" [--account N]
    python -m importer.ebay_revise_new description --template-id UUID [--account N]

Both are a PREVIEW; add --send to change eBay. `description` sends the template's description with its navigation blocks,
when it differs from what was sent last.

Only the details that change are sent (the old call sent every detail from the template). The listing is saved to logs/
first, the call is sent once, then the listing is read back: the new details must be there and every other detail, card,
price, quantity and picture must be as before. If not, logs/ebay_push_new_STOP.txt is written, as in ebay_push_new.py.
Item specifics are added or changed, never removed: a listing often has more on eBay (a list of 30 Characters) than the
template has saved, and eBay replaces the whole set.
The database is written only after the change was seen on eBay. SKUs are never sent; a saved one is ignored.
"""
import argparse
import hashlib
import html
import json
import re
import time
import xml.etree.ElementTree as ET

from db.connection import db_cursor
from importer import ebay_push_new as push
from importer.ebay import _find, _findall, _text
from importer.ebay_create_listing import (ALL_METADATA_FIELDS, CONDITION_DESCRIPTOR_NAME, REQUIRED_METADATA_FIELDS,
                                          _load_template, fetch_listing_metadata)
from importer.ebay_descriptions import render_description
from importer.ebay_push_new import PushError
from importer.ebay_variations_xml import fetch_item, get_quantity_sold

MAX_TITLE = 80
MAX_DESCRIPTION = 500_000


def _same(field: str, a, b) -> bool:
    if field == "item_specifics":
        def clean(d):
            return {k: sorted(str(x).strip() for x in (v if isinstance(v, list) else [v])) for k, v in (d or {}).items() if v}
        return clean(a) == clean(b)
    if field == "description_html":     # eBay may store line breaks and &amp;-style codes a little differently
        def plain(t):
            return re.sub(r"\s+", "", html.unescape(t or ""))
        return plain(a) == plain(b)
    return str(a or "").strip() == str(b or "").strip()


def _specifics(item: ET.Element) -> dict:
    """{name: [every value]}; fetch_listing_metadata keeps only the first value."""
    box, out = _find(item, "ItemSpecifics"), {}
    for entry in _findall(box, "NameValueList") if box is not None else []:
        values = [v.text for v in _findall(entry, "Value") if v.text]
        if values:
            out[_text(entry, "Name")] = values
    return out


def _merge_specifics(live: dict, saved: dict) -> dict:
    """What eBay has now, with the saved values on top. A saved value that is one of several on eBay changes nothing."""
    out = dict(live)
    for name, value in saved.items():
        values = [str(x).strip() for x in (value if isinstance(value, list) else [value]) if x]
        if values and not set(values) <= set(live.get(name, [])):
            out[name] = values
    return out


def _cards(item: ET.Element) -> dict:
    """ebay_push_new.snapshot, also for a listing with one card."""
    if _find(item, "Variations") is not None:
        return push.snapshot(item)
    sold = get_quantity_sold(item)
    return {"title": _text(item, "Title"), "trait": None, "menu": [], "pictures": {},
            "cards": {"the card": {"price": float(_text(item, "StartPrice")), "sold": sold,
                                   "available": max(0, int(_text(item, "Quantity", "0")) - sold)}}}


def build_input(listing_id: str, new: dict, live: dict) -> dict:
    """The updateListing input with only the fields in `new`; `live` fills fields eBay wants together with a changed one."""
    def get(f):
        return new.get(f, live.get(f))
    product, terms = {}, {}
    if "title" in new:
        product["title"] = new["title"]
    if "description_html" in new:
        product["description"] = new["description_html"]
    if "category_id" in new:
        product["categories"] = {"primaryCategoryId": new["category_id"]}
    if "condition_id" in new or "condition_descriptor_value" in new:
        product["itemCondition"] = {"conditionId": get("condition_id")}
        if get("condition_descriptor_value"):
            product["itemCondition"]["conditionDescriptors"] = [
                {"name": CONDITION_DESCRIPTOR_NAME, "values": [get("condition_descriptor_value")]}]
    if "item_specifics" in new:
        product["aspects"] = [{"name": n, "values": v} for n, v in new["item_specifics"].items()]
    if any(f in new for f in ("item_country", "item_location", "item_postal_code")):
        terms["itemLocation"] = {"country": get("item_country"), "location": get("item_location"),
                                 "postalCode": get("item_postal_code")}
    if "listing_duration" in new:
        terms["lifecycleTerms"] = {"listingDurationInDays": new["listing_duration"]}
    if "shipping_policy_id" in new:
        terms["fulfillmentTerms"] = {"shippingTerms": {"businessPolicy": {"businessPolicyId": new["shipping_policy_id"]}}}
    if "return_policy_id" in new:
        terms["returnTerms"] = {"businessPolicyId": new["return_policy_id"]}
    if "payment_policy_id" in new:
        terms["paymentTerms"] = {"businessPolicyId": new["payment_policy_id"]}
    out = {"listingIdentifier": {"listingId": listing_id}, "marketplace": "EBAY_US", "options": {"operationMode": "EXECUTE"}}
    if product:
        out["product"] = product
    if terms:
        out["listingTerms"] = terms
    return out


def _check(fields: dict) -> None:
    for f in REQUIRED_METADATA_FIELDS:
        if f in fields and not str(fields[f] or "").strip():
            raise PushError(f"{f} cannot be empty")
    if len(fields.get("title") or "") > MAX_TITLE:
        raise PushError(f"the title has {len(fields['title'])} characters, eBay allows {MAX_TITLE}")
    if len(fields.get("description_html") or "") > MAX_DESCRIPTION:
        raise PushError(f"the description has {len(fields['description_html'])} characters, eBay allows {MAX_DESCRIPTION}")


def change_details(listing_id: str, account_num: int, fields: dict, dry_run: bool = True) -> dict:
    """{changed: [fields], before, sent, error, wrong, unasked}. Fields that are already right on eBay are not sent."""
    _check(fields)
    if push.STOP_FILE.exists():
        raise PushError(f"stopped earlier because something else changed; read {push.STOP_FILE}, then delete it")
    item, live = fetch_item(listing_id, account_num=account_num), fetch_listing_metadata(listing_id, account_num)
    cards, live["item_specifics"] = _cards(item), _specifics(item)
    if fields.get("item_specifics"):
        fields = {**fields, "item_specifics": _merge_specifics(live["item_specifics"], fields["item_specifics"])}
    # an optional field without a value is left alone on eBay, as the old call did
    new = {f: v for f, v in fields.items() if f in ALL_METADATA_FIELDS and f != "sku" and v and not _same(f, v, live.get(f))}
    out = {"changed": list(new), "before": {f: live.get(f) for f in new}, "sent": False, "error": None,
           "wrong": [], "unasked": []}
    if dry_run or not new:
        return out
    payload = build_input(listing_id, new, live)
    saved = push._save_before(listing_id, item)
    out["error"], out["sent"] = push._post_once(payload, account_num), True
    seen = False
    for wait in push.READ_BACK_WAITS:
        time.sleep(wait)
        try:
            after = fetch_listing_metadata(listing_id, account_num)
            item_after = fetch_item(listing_id, account_num=account_num)
            cards_after, after["item_specifics"] = _cards(item_after), _specifics(item_after)
        except Exception as e:
            print(f"  [{listing_id}] reading it back failed: {type(e).__name__}: {e}")
            continue
        seen = True
        out["wrong"] = [f"{f}: not changed on eBay" for f, v in new.items() if not _same(f, v, after.get(f))]
        out["unasked"] = [f"{f} changed: {str(live.get(f))[:100]!r} -> {str(after.get(f))[:100]!r}"
                          for f in ALL_METADATA_FIELDS if f not in new and not _same(f, live.get(f), after.get(f))]
        _, others = push.differences({**cards, "title": None}, {**cards_after, "title": None}, push.make_change())
        out["unasked"] += others
        if not out["unasked"] and (not out["wrong"] or (out["error"] or "").startswith("eBay refused")):
            break
    if not seen:
        raise RuntimeError(f"{listing_id}: a change was sent but the listing could not be read back. The database was not "
                           f"updated. Listing before the change: {saved}")
    if out["unasked"]:
        push.STOP_FILE.write_text(f"{time.strftime('%Y-%m-%d %H:%M:%S')} listing {listing_id}, before: {saved}\n"
                                  + "\n".join(out["unasked"]) + "\n\nsent: " + json.dumps(payload, ensure_ascii=False),
                                  encoding="utf-8")
    return out


def _problem(r: dict) -> str | None:
    if not r["wrong"] and not r["unasked"]:
        return None
    return "; ".join([*([r["error"]] if r["error"] else []), *r["wrong"], *(f"NOT ASKED FOR: {u}" for u in r["unasked"])])


def revise_listing_metadata(template_id: str, account_num: int = 1, dry_run: bool = True, **fields) -> dict:
    """Changes the given listing details on eBay, then in listing_templates."""
    out = {"template_id": template_id, "revised": False, "dry_run": dry_run}
    with db_cursor() as cur:
        template = _load_template(cur, template_id)
        if template is None:
            return {**out, "error": "no such template"}
        if not template["listing_id"]:
            return {**out, "error": "template has no live listing_id yet — use create_listing() instead"}
        cols = [k for k in ALL_METADATA_FIELDS if k in fields]
        if not cols:
            return {**out, "error": "no metadata fields provided to revise"}
        out["listing_id"] = template["listing_id"]
        send = {c: fields[c] for c in cols}
        if send.get("description_html"):    # buyers must see the filled-in blocks, never the {{codes}}
            send["description_html"] = render_description({**template, "description_html": fields["description_html"]}, cur)
        r = change_details(template["listing_id"], account_num, send, dry_run)
        out.update(changed_on_ebay=r["changed"], before=r["before"])
        if dry_run:
            return out
        if not r["wrong"]:
            cur.execute(f"UPDATE listing_templates SET {', '.join(f'{c} = %s' for c in cols)}, updated_at = now() WHERE id = %s",
                        [json.dumps(fields[c]) if c == "item_specifics" else fields[c] for c in cols] + [template_id])
            if send.get("description_html"):
                cur.execute("UPDATE listing_templates SET description_live_html = %s, pushed_description_hash = %s, "
                            "description_pushed_at = now() WHERE id = %s",
                            (send["description_html"], hashlib.sha256(send["description_html"].encode("utf-8")).hexdigest(), template_id))
            out.update(revised=True, fields=cols)
    problem = _problem(r)
    return {**out, "error": problem} if problem else out


def sync_description(template_id: str, account_num: int = 1, dry_run: bool = True) -> dict:
    """Sends the template's description with its navigation blocks when it differs from what was sent last."""
    out = {"template_id": template_id, "pushed": False, "dry_run": dry_run}
    with db_cursor() as cur:
        template = _load_template(cur, template_id)
        if template is None:
            return {**out, "error": "no such template"}
        if not template["listing_id"]:
            return {**out, "error": "template has no live listing_id yet"}
        rendered = render_description(template, cur)
        rendered_hash = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        out.update(changed=rendered_hash != template.get("pushed_description_hash"), rendered_html=rendered)
        if not out["changed"] or dry_run:
            return out
        r = change_details(template["listing_id"], account_num, {"description_html": rendered}, dry_run=False)
        if not r["wrong"]:
            cur.execute("UPDATE listing_templates SET description_live_html = %s, pushed_description_hash = %s, "
                        "description_pushed_at = now() WHERE id = %s", (rendered, rendered_hash, template_id))
            out["pushed"] = True
    problem = _problem(r)
    return {**out, "error": problem} if problem else out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Change a live listing's title or description through eBay's new Listing API. "
                                             "Preview unless --send.")
    ap.add_argument("job", choices=("title", "description"))
    ap.add_argument("--template-id", required=True)
    ap.add_argument("--title")
    ap.add_argument("--account", type=int, default=1, choices=(1, 2))
    ap.add_argument("--send", action="store_true", help="really change the listing on eBay")
    a = ap.parse_args()
    if a.job == "title" and not a.title:
        ap.error("title needs --title")
    try:
        if a.job == "title":
            result = revise_listing_metadata(a.template_id, a.account, not a.send, title=a.title)
        else:
            result = sync_description(a.template_id, a.account, not a.send)
    except PushError as e:
        raise SystemExit(f"Nothing sent: {e}")
    if result.get("rendered_html"):
        result["rendered_html"] = f"{len(result['rendered_html'])} characters"
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("error"):
        raise SystemExit(1)
