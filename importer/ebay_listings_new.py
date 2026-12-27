"""
importer/ebay_listings_new.py — reads listings through eBay's new Listing API (GraphQL), next to the old Trading API.

sellerListingSearch replaces GetMyeBaySelling, sellerListings replaces GetItem (one listing per call, 5,000 calls a day
for each). eBay stops the Trading API's create/revise calls on 2027-06-30; the read calls have no announced end yet.

View only: this file holds no mutation, and its sign-in has only the sell.listing.read permission, so eBay itself would
refuse a change. That sign-in is separate from the one the sales pull uses (made by ebay_listing_signin.py):
    EBAY_ACCOUNT_{N}_LISTING_REFRESH_TOKEN

    python -m importer.ebay_listings_new [--account N] [--item ITEM_ID] [--limit 10]

Compares both APIs for every live listing and prints what differs, how many calls failed and how long they took. The
full result goes to logs/listings_compare_<account>.json. Nothing is written to the database.
"""
import argparse
import base64
import json
import os
import statistics
import time
from collections import Counter
from pathlib import Path

import requests

from importer.ebay import _find, _findall, _text, fetch_active_listing_ids
from importer.ebay_auth import get_account_name
from importer.ebay_finances import OAUTH_TOKEN_URL, get_finances_profile
from importer.ebay_variations_xml import fetch_item

GRAPHQL_URL = "https://graphqlapi.ebay.com/graphql"
LISTING_READ_SCOPE = "https://api.ebay.com/oauth/api_scope/sell.listing.read"
PAGE_SIZE = 100
TRIES = 3

LIST_QUERY = """
query ActiveListings($size: Int!, $cursor: String) {
  sellerListingSearch {
    activeListings(searchInput: {pagination: {maxPageSize: $size, pageCursor: $cursor}}) {
      __typename
      ... on SellerListingSearchInvalidInput { errorCode errorMessage }
      ... on SellerListings {
        listings { listingId listing { sellerProduct { title } } }
        pagination { nextCursor totalElements }
      }
    }
  }
}"""

LISTING_QUERY = """
query OneListing($id: ID!) {
  sellerListings(input: {listings: [{listingId: $id}]}) {
    __typename
    ... on ListingIdsMaxLimitError { errorCode errorMessage }
    ... on ListingsSuccess {
      listings {
        __typename
        ... on ListingPartialSuccess { listingId errors { errorCode errorMessage } listing { ...Fields } }
        ... on ListingSuccess { listingId listing { ...Fields } }
      }
    }
  }
}
fragment Fields on ListingV2 {
  __typename
  listingId
  sellerProduct { title images { ebayImageUrl order } }
  items {
    itemId
    sku
    itemSellerProduct { traits { name value } }
    itemTerms {
      availability { quantityAvailable quantitySold }
      pricingTerms { fixedPrice { original { value currency } } }
    }
  }
  ... on VariationListing {
    listingVariations { imagesVaryByTrait { traitName traitValueImages { traitValue traitImages { ebayImageUrl order } } } }
  }
}"""

_tokens: dict[int, tuple[str, float]] = {}
stats = {"calls": 0, "retries": Counter(), "seconds": []}


class ListingApiError(RuntimeError):
    pass


def token_from_refresh(profile: dict, refresh_token: str) -> tuple[str, float]:
    basic = base64.b64encode(f"{profile['app_id']}:{profile['cert_id']}".encode()).decode()
    r = requests.post(OAUTH_TOKEN_URL, timeout=30, headers={"Authorization": f"Basic {basic}"},
                      data={"grant_type": "refresh_token", "refresh_token": refresh_token, "scope": LISTING_READ_SCOPE})
    if r.status_code != 200:
        raise ListingApiError(f"listing sign-in failed for {profile['name']} ({r.status_code}): {r.text[:300]}")
    d = r.json()
    return d["access_token"], time.time() + d.get("expires_in", 7200)


def get_listing_token(account_num: int) -> str:
    cached = _tokens.get(account_num)
    if cached and cached[1] - time.time() > 60:
        return cached[0]
    key = f"EBAY_ACCOUNT_{account_num}_LISTING_REFRESH_TOKEN"
    refresh = os.getenv(key)
    if not refresh:
        raise ListingApiError(f"{key} is missing in .env: run  python ebay_listing_signin.py --account {account_num}")
    _tokens[account_num] = token_from_refresh(get_finances_profile(account_num), refresh)
    return _tokens[account_num][0]


def _query(query: str, variables: dict, account_num: int) -> dict:
    """One read. Connection problems, 429 and 5xx are tried again; anything else raises. GraphQL errors come as HTTP 200."""
    for attempt in range(1, TRIES + 1):
        start = time.time()
        stats["calls"] += 1
        try:
            r = requests.post(GRAPHQL_URL, json={"query": query, "variables": variables}, timeout=60,
                              headers={"Authorization": f"Bearer {get_listing_token(account_num)}"})
            problem = f"HTTP {r.status_code}" if r.status_code == 429 or r.status_code >= 500 else None
        except requests.RequestException as e:
            r, problem = None, type(e).__name__
        if problem is None:
            stats["seconds"].append(time.time() - start)
            try:
                body = r.json()
            except ValueError:
                raise ListingApiError(f"HTTP {r.status_code}, not JSON: {r.text[:300]}")
            if r.status_code != 200 or body.get("errors"):
                raise ListingApiError(f"HTTP {r.status_code}: {json.dumps(body.get('errors') or body)[:500]}")
            return body["data"]
        stats["retries"][problem] += 1
        if attempt == TRIES:
            raise ListingApiError(f"{problem} after {TRIES} tries")
        time.sleep(2 ** attempt)


def fetch_active_listings_new(account_num: int = 1) -> list[dict]:
    """[{item_id, title}] of every active listing."""
    out, cursor, total = {}, None, None
    while True:
        res = _query(LIST_QUERY, {"size": PAGE_SIZE, "cursor": cursor}, account_num)["sellerListingSearch"]["activeListings"]
        if res["__typename"] != "SellerListings":
            raise ListingApiError(f"{res['__typename']}: {res.get('errorCode')} {res.get('errorMessage')}")
        before = len(out)
        for ref in res["listings"] or []:
            listing = ref["listing"] or {}
            out[ref["listingId"]] = {"item_id": ref["listingId"], "title": (listing.get("sellerProduct") or {}).get("title")}
        page = res["pagination"] or {}
        total, cursor = page.get("totalElements"), page.get("nextCursor")
        if not cursor or len(out) == before:
            break
    if total is not None and total != len(out):
        raise ListingApiError(f"incomplete list: got {len(out)} of {total}")
    return list(out.values())


def _urls(images) -> list[str]:
    ordered = sorted(enumerate(images or []), key=lambda p: (p[1]["order"] if p[1].get("order") is not None else p[0], p[0]))
    return [i["ebayImageUrl"] for _, i in ordered if i.get("ebayImageUrl")]


def fetch_listing_new(item_id: str, account_num: int = 1) -> dict:
    """{title, pictures, variations: [{name, quantity, price, sku, pictures}]}; a field eBay left out is None."""
    res = _query(LISTING_QUERY, {"id": item_id}, account_num)["sellerListings"]
    if res["__typename"] != "ListingsSuccess":
        raise ListingApiError(f"{res['__typename']}: {res.get('errorCode')} {res.get('errorMessage')}")
    if len(res["listings"] or []) != 1:
        raise ListingApiError(f"{len(res['listings'] or [])} listings returned for {item_id}")
    hit = res["listings"][0]
    listing = hit.get("listing")
    if hit["__typename"] != "ListingSuccess" or not listing:
        raise ListingApiError(f"{item_id}: {hit['__typename']} {json.dumps(hit.get('errors'))}")
    product = listing.get("sellerProduct") or {}
    by_trait = ((listing.get("listingVariations") or {}).get("imagesVaryByTrait") or {}).get("traitValueImages") or []
    pictures = {(t["traitValue"] or "").strip(): _urls(t["traitImages"]) for t in by_trait}
    variations = []
    for item in listing["items"]:
        traits = (item.get("itemSellerProduct") or {}).get("traits") or []
        terms = item.get("itemTerms") or {}
        price = (((terms.get("pricingTerms") or {}).get("fixedPrice") or {}).get("original") or {}).get("value")
        name = traits[0]["value"].strip() if traits else product.get("title")
        variations.append({"name": name, "quantity": (terms.get("availability") or {}).get("quantityAvailable"),
                           "price": None if price is None else float(price), "sku": item.get("sku") or None,
                           "pictures": pictures.get(name, [])})
    return {"title": product.get("title"), "pictures": _urls(product.get("images")), "variations": variations}


def fetch_listing_old(item_id: str, account_num: int = 1) -> dict:
    """The same shape from GetItem."""
    item = fetch_item(item_id, account_num=account_num)

    def left(node):
        selling = _find(node, "SellingStatus")
        sold = int(_text(selling, "QuantitySold", "0")) if selling is not None else 0
        return max(0, int(_text(node, "Quantity", "0")) - sold)

    details = _find(item, "PictureDetails")
    title = _text(item, "Title")
    out = {"title": title, "variations": [],
           "pictures": [u.text for u in _findall(details, "PictureURL")] if details is not None else []}
    node = _find(item, "Variations")
    if node is None:
        out["variations"].append({"name": title, "quantity": left(item), "price": float(_text(item, "StartPrice", "0")),
                                  "sku": _text(item, "SKU"), "pictures": []})
        return out
    pictures = {}
    for block in _findall(node, "Pictures"):
        for s in _findall(block, "VariationSpecificPictureSet"):
            pictures[(_text(s, "VariationSpecificValue") or "").strip()] = [u.text for u in _findall(s, "PictureURL")]
    for v in _findall(node, "Variation"):
        name = _text(_find(_find(v, "VariationSpecifics"), "NameValueList"), "Value").strip()
        out["variations"].append({"name": name, "quantity": left(v), "price": float(_text(v, "StartPrice", "0")),
                                  "sku": _text(v, "SKU"), "pictures": pictures.get(name, [])})
    return out


def _picture_key(url: str) -> str:
    """The picture's id in an eBay picture address: size, server and query string can differ for the same picture."""
    parts = url.split("?")[0].split("/")
    return parts[parts.index("z") + 1] if "z" in parts[:-1] else url.split("?")[0]


def diff_listing(new: dict, old: dict) -> list[tuple[str, str]]:
    """(kind, text) for every difference."""
    out = []
    keys = lambda urls: [_picture_key(u) for u in urls]
    if new["title"] != old["title"]:
        out.append(("title", f"old {old['title']!r}, new {new['title']!r}"))
    if keys(new["pictures"]) != keys(old["pictures"]):
        out.append(("listing pictures", f"old {len(old['pictures'])}, new {len(new['pictures'])}"))
    count_new, count_old = Counter(v["name"] for v in new["variations"]), Counter(v["name"] for v in old["variations"])
    for name in count_old - count_new:
        out.append(("missing in new", name))
    for name in count_new - count_old:
        out.append(("only in new", name))
    by_name = {v["name"]: v for v in new["variations"]}
    for o in old["variations"]:
        n = by_name.get(o["name"])
        if n is None:
            continue
        for field in ("quantity", "price", "sku"):
            if n[field] != o[field]:
                out.append((field, f"{o['name']}: old {o[field]}, new {n[field]}"))
        if keys(n["pictures"]) != keys(o["pictures"]):
            out.append(("card pictures", f"{o['name']}: old {len(o['pictures'])}, new {len(n['pictures'])}"))
    return out


def compare_listing(item_id: str, account_num: int) -> dict:
    """A difference is read again a moment later: a sale or a price push between the two reads is not a real one."""
    first = None
    for attempt in range(2):
        start = time.time()
        old = fetch_listing_old(item_id, account_num)
        middle = time.time()
        new = fetch_listing_new(item_id, account_num)
        end = time.time()
        found = diff_listing(new, old)
        result = {"item_id": item_id, "title": old["title"], "variations": len(old["variations"]),
                  "old_seconds": round(middle - start, 2), "new_seconds": round(end - middle, 2)}
        if not found:
            return {**result, "differences": [], "went_away": first or []}
        if attempt == 0:
            first = found
            time.sleep(5)
    return {**result, "differences": found, "went_away": [d for d in first if d not in found]}


def compare_account(account_num: int, item_id: str = None, limit: int = None) -> None:
    account = get_account_name(account_num)
    print(f"\n=== {account} ===")
    if item_id:
        ids = [item_id]
    else:
        old_list = {l["item_id"]: l for l in fetch_active_listing_ids(account_num)}
        new_list = {l["item_id"]: l for l in fetch_active_listings_new(account_num)}
        print(f"active listings: old {len(old_list)}, new {len(new_list)}, missing in new {sorted(set(old_list) - set(new_list))}, "
              f"only in new {sorted(set(new_list) - set(old_list))}")
        ids = list(old_list)[:limit]
    results, failed, kinds = [], [], Counter()
    for i, lid in enumerate(ids, 1):
        try:
            r = compare_listing(lid, account_num)
        except Exception as e:
            failed.append({"item_id": lid, "error": f"{type(e).__name__}: {e}"[:400]})
            print(f"  [{i}/{len(ids)}] {lid} FAILED {failed[-1]['error']}", flush=True)
            continue
        results.append(r)
        kinds.update(k for k, _ in r["differences"])
        print(f"  [{i}/{len(ids)}] {lid} {r['variations']} card(s), {'same' if not r['differences'] else str(len(r['differences'])) + ' different'}"
              f" (old {r['old_seconds']}s, new {r['new_seconds']}s) {(r['title'] or '')[:60]}", flush=True)
        for kind, text in r["differences"][:5]:
            print(f"        {kind}: {text}")
    same = sum(not r["differences"] for r in results)
    print(f"{account}: {same} of {len(ids)} listings the same, {len(results) - same} different {dict(kinds)}, {len(failed)} failed; "
          f"{sum(r['variations'] for r in results)} cards compared")
    if results:
        print(f"seconds per listing: old {statistics.mean(r['old_seconds'] for r in results):.1f}, "
              f"new {statistics.mean(r['new_seconds'] for r in results):.1f}, slowest new {max(r['new_seconds'] for r in results)}")
    log = Path(__file__).parent.parent / "logs"
    log.mkdir(exist_ok=True)
    (log / f"listings_compare_{account}.json").write_text(
        json.dumps({"listings": results, "failed": failed}, indent=1, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Compare eBay's new listing API with the old one. View only.")
    ap.add_argument("--account", type=int, help="1 or 2; both when left out")
    ap.add_argument("--item", help="one listing only (needs --account)")
    ap.add_argument("--limit", type=int, help="only the first N listings")
    a = ap.parse_args()
    if a.item and not a.account:
        ap.error("--item needs --account")
    from importer.ebay_picking import detect_accounts
    for num in [a.account] if a.account else detect_accounts():
        try:
            compare_account(num, a.item, a.limit)
        except ListingApiError as e:
            print(f"account {num}: {e}")
    print(f"\nnew API: {stats['calls']} calls, {sum(stats['retries'].values())} had to be repeated {dict(stats['retries'])}")
