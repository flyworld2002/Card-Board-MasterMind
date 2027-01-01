"""
importer/release_go_live.py — puts a planned listing live by itself at its time.

    python main.py --release-tick             what Task Scheduler runs every 5 minutes (CBMReleaseGoLive)
    python main.py --release-tick --dry-run   shows every approved listing and asks eBay to check it, changes nothing

An item of listing_releases (the web app's "Release schedule") goes live when
  - its status is 'ready': Fei approved the finished draft, and
  - planned_date + go_live_time (New York time) has come.

Steps, one listing at a time. Each looks at what is already there, so a stopped run goes on at the next tick:
  1. create the listing from its draft (ebay_create_new: eBay's check first, one call, never sent twice)
  2. cover picture, from images/listing_covers/<cover_file>
  3. discount for buying 2 or more (discount_percent)
  4. description, once eBay shows the $60 free shipping offer on the listing (after an hour: without it)
  5. a last look at the live listing, then status 'done'
Changes to the live listing wait for a gap between the 15-minute order runs, which also change listings.

A batch of single-card listings (template_ids, made by importer/single_listing.py batch) is one item with a draft per card.
It has no cover and no discount: every card's listing is created, then gets its description, then the last look.
  - a card that has sold down to fewer than 3 copies is left out, the others go live
  - a card with a problem does not hold up the others, but 3 problems in a row end the run until the next tick
  - a new listing that does not read back as planned stops the batch: back to 'waiting', it needs a new yes

A problem is written to go_live_error, which the calendar shows, and tried again at the next tick for up to 12 hours.
A listing that could not start within 12 hours of its time is not started any more: it needs a new date.
Does nothing while logs/ebay_push_new_STOP.txt exists.
"""
import json
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from db.connection import db_cursor
from importer import ebay_create_new as create
from importer import ebay_push_new as push
from importer import ebay_revise_new as revise
from importer.ebay_auth import get_account_name
from importer.ebay_create_listing import ALL_METADATA_FIELDS, fetch_listing_metadata
from importer.ebay_finances import get_access_token
from importer.ebay_listings_new import fetch_listing_new
from importer.ebay_media import upload_picture_bytes
from importer.ebay_variations_xml import fetch_item
from importer.listing_description import _live_facts
from importer.single_listing import MIN_COPIES, _live as single_facts, card_facts

ACCOUNT = 1
COVERS = Path(__file__).parent.parent / "images" / "listing_covers"
MARKETING = "https://api.ebay.com/sell/marketing/v1/"
TRY_HOURS = 12
OFFER_WAIT_MINUTES = 60
MIN_READY_SHARE = 0.8       # fewer of the draft's cards than this can be sold: something is off, do not start
DISCOUNT_DAYS = 1094


class NotYet(Exception):
    """Something has to wait for a later tick; not a problem."""


class Problem(Exception):
    """Shown on the calendar."""


def log(text: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}", flush=True)


# ── the table ────────────────────────────────────────────────────────────────

def _ready_rows() -> list[dict]:
    with db_cursor() as cur:
        cur.execute("""
            SELECT r.id::text AS id, r.title, r.template_id::text AS template_id, r.cover_file, r.discount_percent, r.setup,
                   r.template_ids::text[] AS template_ids,
                   r.go_live_error, r.planned_date + r.go_live_time AS due_at, now() AT TIME ZONE 'America/New_York' AS ny_now,
                   t.name AS template_name, t.title AS listing_title, t.account, t.listing_id, t.cover_image_url,
                   (SELECT extract(epoch FROM now() - min(p.listed_at)) / 60 FROM platform_listings p
                     WHERE p.listing_id = t.listing_id) AS minutes_live
            FROM listing_releases r LEFT JOIN listing_templates t ON t.id = r.template_id
            WHERE r.status = 'ready' ORDER BY due_at NULLS LAST, r.created_at""")
        return [dict(r) for r in cur.fetchall()]


def _save(release_id: str, **values) -> None:
    with db_cursor() as cur:
        cur.execute(f"UPDATE listing_releases SET {', '.join(f'{k} = %s' for k in values)}, updated_at = now() WHERE id = %s",
                    [json.dumps(v, ensure_ascii=False) if k == "setup" else v for k, v in values.items()] + [release_id])


# ── the steps ────────────────────────────────────────────────────────────────

def wait_for_gap() -> None:
    """Until the 15-minute order run is not working and will not start in the next 2.5 minutes."""
    ask = ("$t = Get-ScheduledTask EbayPullOrders; $n = ($t | Get-ScheduledTaskInfo).NextRunTime; "
           "if ($t.State -ne 'Running' -and (-not $n -or ($n - (Get-Date)).TotalSeconds -gt 150)) { 'go' } else { 'wait' }")
    for _ in range(60):
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ask], capture_output=True, text=True, timeout=60)
        if r.stdout.strip() == "go":
            return
        time.sleep(10)
    raise NotYet("the 15-minute order run has been busy for 10 minutes")


def _cover(row: dict) -> Path:
    if not row["cover_file"] or not (COVERS / row["cover_file"]).is_file():
        raise Problem(f"the cover picture is not on the PC ({row['cover_file'] or 'no file set'})")
    return COVERS / row["cover_file"]


def _check_draft(template_id: str, account: str) -> dict:
    """eBay's check-only answer for a draft. Problem when it is refused or would cost a fee."""
    if account != get_account_name(ACCOUNT):
        raise Problem(f"the draft is for account {account}, only {get_account_name(ACCOUNT)} goes live by itself")
    r = create.create_listing(template_id, ACCOUNT, dry_run=True)
    if r.get("error"):
        raise Problem(r["error"])
    if r["fees"]:
        raise Problem(f"eBay would charge a listing fee: {r['fees']}")
    return r


def check_before(row: dict) -> dict:
    """Everything that can be known before the listing is made. Returns eBay's check-only answer."""
    if not row["template_id"]:
        raise Problem("there is no draft for it yet")
    _cover(row)
    r = _check_draft(row["template_id"], row["account"])
    total = r["ready_count"] + r["not_ready_count"]
    if r["ready_count"] < total * MIN_READY_SHARE:
        raise Problem(f"only {r['ready_count']} of the {total} cards on the draft can be sold right now")
    return r


def make_listing(row: dict) -> str:
    if create._plan_file(row["template_id"]).exists():          # an earlier try without a clear answer
        r = create.finish_create(row["template_id"], ACCOUNT)
        if r["created"]:
            return r["listing_id"]
        if r["error"]:
            raise Problem(f"eBay gave no clear answer when it was created: {r['error']}")
    check_before(row)
    wait_for_gap()
    r = create.create_listing(row["template_id"], ACCOUNT, dry_run=False)
    if not r["created"]:
        raise Problem(r["error"])
    return r["listing_id"]


def _look(listing_id: str) -> tuple:
    item, details = fetch_item(listing_id, account_num=ACCOUNT), fetch_listing_metadata(listing_id, ACCOUNT)
    details["item_specifics"] = revise._specifics(item)
    return item, details, revise._cards(item), fetch_listing_new(listing_id, ACCOUNT)["pictures"]


def set_cover(listing_id: str, image: Path) -> str:
    """Changes only the listing's first picture; everything else is compared afterwards. Returns the picture's address."""
    item, details, cards, pictures = _look(listing_id)
    saved = push._save_before(listing_id, item)
    (push.LOGS / f"pictures_before_{listing_id}_{int(time.time())}.json").write_text(json.dumps(pictures), encoding="utf-8")
    url = upload_picture_bytes(image.read_bytes(), f"cover_{listing_id}.jpg", ACCOUNT)
    error = push._post_once({"listingIdentifier": {"listingId": listing_id}, "marketplace": "EBAY_US",
                             "options": {"operationMode": "EXECUTE"}, "product": {"imageUrls": [url]}}, ACCOUNT)
    unasked = []
    for wait in push.READ_BACK_WAITS:
        time.sleep(wait)
        try:
            _, details2, cards2, pictures2 = _look(listing_id)
        except Exception as e:
            log(f"  [{listing_id}] reading it back failed: {type(e).__name__}: {e}")
            continue
        unasked = [f for f in ALL_METADATA_FIELDS if not revise._same(f, details.get(f), details2.get(f))]
        unasked += push.differences(cards, cards2, push.make_change())[1]
        if not unasked and pictures2 and pictures2 != pictures:
            return pictures2[0]
    if unasked:
        push.STOP_FILE.write_text(f"{time.strftime('%Y-%m-%d %H:%M:%S')} cover of {listing_id}, before: {saved}\n"
                                  + "\n".join(unasked), encoding="utf-8")
        raise Problem(f"something else changed while the cover was added, all listing changes are stopped: {unasked[0]}")
    raise Problem(f"the cover is not on the listing: {error or 'eBay said yes but does not show it'}")


def _marketing(method: str, path: str, **kw) -> requests.Response:
    return requests.request(method, MARKETING + path, timeout=60, **kw, headers={
        "Authorization": "Bearer " + get_access_token(ACCOUNT), "Content-Type": "application/json"})


def _discounts_on(listing_id: str) -> list[dict]:
    r = _marketing("GET", "promotion?marketplace_id=EBAY_US&limit=200")
    r.raise_for_status()
    if r.json()["total"] > 200:
        raise Problem("more than 200 discounts on the account, cannot see which one is on this listing")
    out = []
    for p in r.json().get("promotions") or []:
        if p["promotionStatus"] == "ENDED":
            continue
        d = _marketing("GET", f"item_promotion/{p['promotionId']}")
        if d.status_code == 404:        # another kind of promotion (a sale event)
            continue
        d.raise_for_status()
        if listing_id in ((d.json().get("inventoryCriterion") or {}).get("listingIds") or []):
            out.append(d.json())
    return out


def ensure_discount(listing_id: str, name: str, percent: float) -> str:
    """The last day of the running 'buy 2 or more' discount. NotYet while eBay is still starting it."""
    found = _discounts_on(listing_id)
    if found:
        steps = {r["discountSpecification"]["minQuantity"]: float(r["discountBenefit"]["percentageOffOrder"])
                 for r in found[0].get("discountRules") or [] if "percentageOffOrder" in r["discountBenefit"]
                 and "minQuantity" in r["discountSpecification"]}
        if len(found) > 1 or steps != {1: 0.0, 2: percent}:
            raise Problem(f"another discount is on the listing already: {[d['name'] for d in found]}")
        if found[0]["promotionStatus"] == "SCHEDULED":
            raise NotYet("the discount is made, eBay is starting it")
        if found[0]["promotionStatus"] != "RUNNING":
            raise Problem(f"the discount is {found[0]['promotionStatus']}")
        return found[0]["endDate"][:10]
    start = datetime.now(timezone.utc) + timedelta(minutes=4)      # this PC's clock can be minutes behind
    iso = "%Y-%m-%dT%H:%M:%S.000Z"
    rules = [{"discountSpecification": {"minQuantity": q}, "discountBenefit": {"percentageOffOrder": f"{p:g}"}, "ruleOrder": i}
             for i, (q, p) in enumerate({1: 0, 2: percent}.items(), 1)]
    r = _marketing("POST", "item_promotion", json={
        "name": f"{name} buy more 2"[:90], "marketplaceId": "EBAY_US", "promotionStatus": "SCHEDULED",
        "promotionType": "VOLUME_DISCOUNT", "applyDiscountToSingleItemOnly": False,
        "startDate": start.strftime(iso), "endDate": (start + timedelta(days=DISCOUNT_DAYS)).strftime(iso),
        "inventoryCriterion": {"inventoryCriterionType": "INVENTORY_BY_VALUE", "listingIds": [listing_id]},
        "discountRules": rules})
    if r.status_code < 300:
        raise NotYet("the discount is made, eBay is starting it")
    if "38227" in r.text:       # refused in a listing's first minutes, accepted a little later
        raise NotYet("eBay does not take a discount for a listing this new yet")
    raise Problem(f"eBay refused the discount: {r.text[:300]}")


def last_look(row: dict, facts: dict) -> list[str]:
    """What is not as it should be on the finished listing."""
    live = push.snapshot(fetch_item(row["listing_id"], account_num=ACCOUNT))
    with db_cursor() as cur:
        cur.execute("SELECT external_id FROM platform_listings WHERE listing_id = %s AND platform = 'ebay' AND status = 'active'",
                    (row["listing_id"],))
        ours = {r["external_id"] for r in cur.fetchall()}
    wrong = []
    if live["title"] != row["listing_title"]:
        wrong.append(f"the title is {live['title']!r}")
    if set(live["cards"]) != ours:
        wrong.append(f"{len(live['cards'])} cards on eBay, {len(ours)} in the database")
    if not facts["offer60"]:
        wrong.append("eBay does not show the $60 free shipping offer")
    if facts["days"] != 1:
        wrong.append(f"{facts['days']} days to ship instead of 1")
    return wrong


def _day(iso: str) -> str:
    d = datetime.strptime(iso, "%Y-%m-%d")
    return f"{d:%b} {d.day}, {d.year}"


def _setup_after(setup: list, offer: bool, percent: float | None, until: str | None) -> list:
    out = []
    for s in setup or []:
        if s["topic"] == "Free shipping at $60":
            s = {**s, "setting": "On. eBay added it to the listing." if offer else "Not on the listing. Needs a look."}
        elif s["topic"] == "Discount" and until:
            s = {**s, "setting": f"{percent:g}% off when buying 2 or more, until {_day(until)}."}
        out.append(s)
    return out


def go_live(row: dict) -> None:
    if not row["listing_id"]:
        row["listing_id"], row["minutes_live"] = make_listing(row), 0
        log(f"{row['title']}: live as {row['listing_id']}")
    listing_id = row["listing_id"]
    if not row["cover_image_url"]:
        image = _cover(row)
        wait_for_gap()
        url = set_cover(listing_id, image)
        with db_cursor() as cur:
            cur.execute("UPDATE listing_templates SET cover_image_url = %s, updated_at = now() WHERE id = %s",
                        (url, row["template_id"]))
        log(f"{row['title']}: cover is on")

    # the discount and the description do not wait for each other
    waiting, until, percent = [], None, float(row["discount_percent"]) if row["discount_percent"] else None
    if percent:
        try:
            until = ensure_discount(listing_id, row["template_name"], percent)
        except NotYet as e:
            waiting.append(str(e))
    facts = _live_facts(listing_id, ACCOUNT)
    if facts["offer60"] or float(row["minutes_live"] or 0) > OFFER_WAIT_MINUTES:
        wait_for_gap()
        r = revise.sync_description(row["template_id"], ACCOUNT, dry_run=False)
        if r.get("error"):
            raise Problem(f"description: {r['error']}")
    else:
        waiting.append("eBay does not show the $60 free shipping offer yet")
    if waiting:
        raise NotYet("; ".join(waiting))

    wrong = last_look(row, facts)
    _save(row["id"], status="done", go_live_error="It is live, but this needs a look: " + "; ".join(wrong) if wrong else None,
          setup=_setup_after(row["setup"], facts["offer60"], percent, until))
    log(f"{row['title']}: done, discount until {until}" + (f"; LOOK AT: {wrong}" if wrong else ""))


# ── a batch of single-card listings ──────────────────────────────────────────

MAX_PROBLEMS_IN_A_ROW = 3


def _batch_cards(row: dict) -> list[dict]:
    """The batch's drafts in order. can_sell: 3 or more copies and at least one of them may be shown."""
    with db_cursor() as cur:
        cur.execute("""
            SELECT t.id::text AS template_id, t.title, t.account, t.listing_id, t.listing_kind, a.variant_id::text AS variant_id,
                   (SELECT extract(epoch FROM now() - min(p.listed_at)) / 60 FROM platform_listings p
                     WHERE p.listing_id = t.listing_id) AS minutes_live
            FROM listing_templates t JOIN listing_card_assignments a ON a.template_id = t.id
            WHERE t.id = ANY(%s::uuid[]) ORDER BY array_position(%s::uuid[], t.id)""", (row["template_ids"], row["template_ids"]))
        cards = [dict(r) for r in cur.fetchall()]
        if [c["template_id"] for c in cards] != row["template_ids"] or any(c["listing_kind"] != "single" for c in cards):
            raise Problem("the drafts of this batch are not complete any more, ask Claude")
        for c in cards:
            if not c["listing_id"]:
                cur.execute("SELECT * FROM resolve_listing_prices('ebay', NULL, %s)", (c["template_id"],))
                shown = sum(push._qty_for_new_card(r) for r in cur.fetchall() if r["status"] == "queued")
                c["can_sell"] = shown > 0 and card_facts(cur, c["variant_id"])["stock"] >= MIN_COPIES
    return cards


def _still_ready(release_id: str) -> bool:
    """False once Fei pressed "Hold it" or gave it a later time."""
    with db_cursor() as cur:
        cur.execute("SELECT status = 'ready' AND planned_date + go_live_time <= now() AT TIME ZONE 'America/New_York' AS yes "
                    "FROM listing_releases WHERE id = %s", (release_id,))
        r = cur.fetchone()
        return bool(r and r["yes"])


def _words(e: Exception) -> str:
    return str(e) if isinstance(e, Problem) else f"{type(e).__name__}: {e}"


def _make_single(card: dict) -> tuple[str | None, list]:
    """(listing id, what did not read back as planned). Settles an earlier try without a clear answer first."""
    if create._plan_file(card["template_id"]).exists():
        r = create.finish_create(card["template_id"], ACCOUNT)
        if r["created"]:
            return r["listing_id"], r["wrong"]
        if r["error"]:
            raise Problem(f"eBay gave no clear answer when it was created: {r['error']}")
    if not card["can_sell"]:
        return None, []
    _check_draft(card["template_id"], card["account"])
    wait_for_gap()
    r = create.create_listing(card["template_id"], ACCOUNT, dry_run=False)
    if not r["created"]:
        raise Problem(r["error"])
    return r["listing_id"], r["wrong"]


def go_live_batch(row: dict) -> None:
    cards, problems, in_a_row = _batch_cards(row), [], 0
    for card in cards:
        if card["listing_id"]:
            continue
        if not _still_ready(row["id"]):
            log(f"{row['title']}: held or moved, stopping here")
            return
        if push.STOP_FILE.exists():
            raise Problem("all listing changes are stopped because something changed that should not have; ask Claude")
        try:
            card["listing_id"], wrong = _make_single(card)
        except NotYet:
            raise
        except Exception as e:
            problems.append(f"{card['title']}: {_words(e)}")
            in_a_row += 1
            if in_a_row == MAX_PROBLEMS_IN_A_ROW:
                break
            continue
        in_a_row = 0
        if card["listing_id"]:
            card["minutes_live"] = 0
            log(f"{row['title']}: {card['title']} is live as {card['listing_id']}")
            if wrong:
                text = (f"Stopped after {sum(1 for c in cards if c['listing_id'])} of {len(cards)}. {card['title']} "
                        f"({card['listing_id']}) is not as planned: {'; '.join(wrong)}")[:1000]
                _save(row["id"], status="waiting", go_live_error=text)
                log(f"{row['title']}: {text}")
                return
    live = [c for c in cards if c["listing_id"]]
    left_out = [c["title"] for c in cards if not c["listing_id"] and not c["can_sell"]]
    if not live and not problems:
        raise Problem("no card of this batch has 3 copies left, nothing was put live")

    waiting, look_at = 0, []
    for card in live:
        try:
            facts = single_facts(card["listing_id"])
            if not (facts["offer60"] and facts["combined"]) and float(card["minutes_live"] or 0) <= OFFER_WAIT_MINUTES:
                waiting += 1
                continue
            wait_for_gap()
            r = revise.sync_description(card["template_id"], ACCOUNT, dry_run=False)
            if r.get("error"):
                raise Problem(f"description: {r['error']}")
            wrong = last_look({"listing_id": card["listing_id"], "listing_title": card["title"]}, facts)
            if not facts["combined"]:
                wrong.append("the combined shipping rule is not on it")
            look_at += [f"{card['title']}: {w}" for w in wrong]
        except NotYet:
            raise
        except Exception as e:
            problems.append(f"{card['title']}: {_words(e)}")
    if problems:
        raise Problem(f"{len(live)} of {len(cards)} are live. " + "; ".join(problems))
    if waiting:
        raise NotYet(f"{waiting} listing(s) do not show the free shipping offer or the combined shipping yet")
    setup = [s for s in row["setup"] or [] if s["topic"] != "Left out"]
    if left_out:
        setup.insert(0, {"by": "claude", "on": f"{row['ny_now']:%Y-%m-%d}", "topic": "Left out", "setting": "; ".join(left_out),
                         "why": "Fewer than 3 copies were left when the batch went live."})
    _save(row["id"], status="done", card_count=len(live), setup=setup,
          go_live_error=("It is live, but this needs a look: " + "; ".join(look_at))[:1000] if look_at else None)
    log(f"{row['title']}: done, {len(live)} live, {len(left_out)} left out" + (f"; LOOK AT: {look_at}" if look_at else ""))


def _batch_due(row: dict) -> bool:
    """Like _due. Counts from the planned time, so a batch that stopped halfway goes on after it got a new date."""
    if row["due_at"] is None or row["ny_now"] < row["due_at"]:
        return False
    if row["ny_now"] - row["due_at"] > timedelta(hours=TRY_HOURS):
        for template_id in row["template_ids"]:         # may be on eBay already: at least write it down
            if create._plan_file(template_id).exists():
                create.finish_create(template_id, ACCOUNT)
        live = sum(1 for c in _batch_cards(row) if c["listing_id"])
        raise Problem(f"Not finished within 12 hours: {live} of {len(row['template_ids'])} are live. Pick a new date to go on.")
    return True


def _preview_batch(row: dict) -> None:
    log(f"{row['title']}: {row['due_at']} New York time (now {row['ny_now']:%Y-%m-%d %H:%M}), batch of "
        f"{len(row['template_ids'])}, problem: {row['go_live_error'] or 'none'}")
    problems = 0
    for c in _batch_cards(row):
        try:
            if c["listing_id"]:
                log(f"  {c['title']}: live as {c['listing_id']}")
            elif not c["can_sell"]:
                log(f"  {c['title']}: LEFT OUT, fewer than 3 copies")
            else:
                card = _check_draft(c["template_id"], c["account"])["cards"][0]
                log(f"  {c['title']}: ready, ${card['price']:.2f} x{card['qty']}, {len(card['pictures'])} photo(s)")
        except Problem as e:
            problems += 1
            log(f"  {c['title']}: PROBLEM {e}")
    if problems:
        raise Problem(f"{problems} card(s) with a problem")


# ── the job ──────────────────────────────────────────────────────────────────

def _due(row: dict) -> bool:
    """True when this listing should be worked on now. Raises Problem when its time was missed."""
    if row["listing_id"]:       # started earlier, not finished
        if float(row["minutes_live"] or 0) > TRY_HOURS * 60:
            raise Problem(row["go_live_error"] or f"it is live as {row['listing_id']}, but the last steps did not finish")
        return True
    if row["due_at"] is None or row["ny_now"] < row["due_at"]:
        return False
    if row["template_id"] and create._plan_file(row["template_id"]).exists():       # may be on eBay already: settle it
        return True
    if row["ny_now"] - row["due_at"] > timedelta(hours=TRY_HOURS):
        raise Problem("Its time was missed by more than 12 hours, so it was not put live. Pick a new date.")
    return True


def _preview(row: dict) -> None:
    log(f"{row['title']}: {row['due_at']} New York time (now {row['ny_now']:%Y-%m-%d %H:%M}), listing "
        f"{row['listing_id'] or 'not made yet'}, problem: {row['go_live_error'] or 'none'}")
    if not row["listing_id"]:
        r = check_before(row)
        log(f"  ready: {r['ready_count']} cards, {r['not_ready_count']} left out, cover {row['cover_file']}, "
            f"{row['discount_percent']}% off 2 or more")


EVERY_MINUTES = 5       # how often the Windows task CBMReleaseGoLive runs; the web page calls the job late after 3 times this


def _heartbeat(ok: bool, note: str) -> None:
    """Tell the website this run happened. Never allowed to break the run itself."""
    try:
        with db_cursor() as cur:
            cur.execute("""
                INSERT INTO job_heartbeats (job, last_run_at, ok, note, every_minutes)
                VALUES ('release_go_live', now(), %s, %s, %s)
                ON CONFLICT (job) DO UPDATE SET last_run_at = now(), ok = EXCLUDED.ok, note = EXCLUDED.note,
                                                every_minutes = EXCLUDED.every_minutes""", (ok, note[:300], EVERY_MINUTES))
    except Exception as e:
        log(f"heartbeat not saved: {type(e).__name__}: {e}")


def tick(dry_run: bool = False) -> None:
    rows = _ready_rows()
    problems = 0
    for row in rows:
        try:
            batch = bool(row["template_ids"])
            if dry_run:
                (_preview_batch if batch else _preview)(row)
                continue
            if not (_batch_due if batch else _due)(row):
                if row["go_live_error"]:        # it was given a new date
                    _save(row["id"], go_live_error=None)
                continue
            if push.STOP_FILE.exists():
                raise Problem("all listing changes are stopped because something changed that should not have; ask Claude")
            (go_live_batch if batch else go_live)(row)
        except NotYet as e:
            log(f"{row['title']}: waiting, {e}")
            if row["go_live_error"]:
                _save(row["id"], go_live_error=None)
        except Exception as e:
            problems += 1
            text = (str(e) if isinstance(e, Problem) else f"{type(e).__name__}: {e}")[:1000]
            if dry_run or text != row["go_live_error"]:
                log(f"{row['title']}: PROBLEM {text}")
            if not dry_run and text != row["go_live_error"]:
                _save(row["id"], go_live_error=text)
    if not dry_run:
        _heartbeat(problems == 0, f"{len(rows)} approved, {problems} with a problem" if rows else "nothing approved")
