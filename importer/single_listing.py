"""
importer/single_listing.py — listings of one card: makes the draft, the title, the details and the description.

    python -m importer.single_listing draft --variant-id UUID [--title "..."]    the draft, in the database only
    python -m importer.single_listing preview --template-id UUID --out DIR       asks eBay to check it, writes the page
    python -m importer.single_listing batch --release-id UUID --file JSON        the drafts of a calendar batch ([{"v": variant id}])
Going live, only after Fei's yes: importer/release_go_live.py for a batch on the calendar, or for one listing
importer.ebay_create_new create --template-id UUID --send.

Fei's rules (2026-12-31):
  - cards with 3 or more copies; shown: stock minus 2, at most 4, at most 2 when the market price is $5 or more
  - the price is the set listing's price, the one that charges shipping; it follows by itself (importer/copy_prices.py)
  - the card's own photo, no cover; the description leads to the big listings
  - own shipping policy, tied to the combined shipping rule: $0.99 for the first card, $0.20 for each extra one
"""
import argparse
import json
import re
from datetime import date
from pathlib import Path

from db.connection import db_cursor
from importer import listing_description as page
from importer.ebay import _find, _text
from importer.ebay_push_new import _qty_for_new_card
from importer.ebay_variations_xml import fetch_item

SHIPPING_POLICY = "282230183016"        # SINGLES Flat: USPSFirstClass $0.99, combined +0.2, 1BD
PRICE_POLICY = "247814264016"           # the big listings that charge shipping; their price is copied
MODEL_TEMPLATE = "4f96e21e-e4d6-47b4-94a0-41db08681bf2"     # Pokemon - Pikachu: everything else is set up like this one
MAX_TITLE = 80
MIN_COPIES = 3
TITLE_RARITIES = ("Double Rare", "Ultra Rare", "Illustration Rare", "Special Illustration Rare", "Hyper Rare", "Mega Hyper Rare",
                  "ACE SPEC Rare", "Shiny Rare", "Shiny Ultra Rare", "Mega Attack Rare")
BALLS = {"poke_ball": "Poke Ball", "master_ball": "Master Ball", "love_ball": "Love Ball", "dusk_ball": "Dusk Ball",
         "friend_ball": "Friend Ball", "quick_ball": "Quick Ball", "team_rocket": "Team Rocket", "energy_symbol": "Energy"}


# ── what the card is ─────────────────────────────────────────────────────────

def card_facts(cur, variant_id: str) -> dict:
    cur.execute("""SELECT v.id::text AS variant_id, v.foil_type, v.foil_pattern, v.stamp_type, m.name, m.card_number, m.rarity,
                          s.name AS set_name, s.series, s.base_set_number, s.release_year,
                          coalesce((SELECT sum(quantity - quantity_sold) FROM inventory i
                                    WHERE i.variant_id = v.id AND NOT i.is_graded), 0)::int AS stock
                   FROM card_variants v JOIN card_master m ON m.id = v.card_id JOIN card_sets s ON s.id = m.set_id
                   WHERE v.id = %s""", (variant_id,))
    c = dict(cur.fetchone())
    # the big listings that have the card, set listings that charge shipping first: for the photo and the buttons
    cur.execute("""SELECT t.listing_id, t.page_tab, p.external_id, a.card_photo_id::text AS card_photo_id
                   FROM platform_listings p JOIN listing_templates t ON t.platform = p.platform AND t.listing_id = p.listing_id
                   LEFT JOIN listing_card_assignments a ON a.platform_listing_id = p.id
                   WHERE p.variant_id = %s AND p.platform = 'ebay' AND p.status IN ('active', 'out_of_stock')
                     AND t.listing_kind <> 'single'
                   ORDER BY (t.page_tab = 'set') DESC, (t.shipping_policy_id IS NOT DISTINCT FROM %s) DESC, t.listing_id""",
                (variant_id, PRICE_POLICY))
    c["on"] = [dict(r) for r in cur.fetchall()]
    shown = " ".join(x["external_id"] or "" for x in c["on"] if x["page_tab"] == "set")
    promo = re.search(r"\b(SVP|MEP|SWSH)\s*0*(\d+)\b", shown)
    deck = re.search(r"\b(CL[VBC]) (\d+/\d+)", shown)
    number, total = str(c["card_number"]), str(c["base_set_number"] or "")
    c["short"] = None
    if deck:
        c["number"] = f"{deck[1]} {deck[2]}"
    elif promo:
        c["number"] = f"{promo[1]} {int(promo[2]):03d}"
    elif number.isdigit() and total.isdigit():
        c["number"] = f"{int(number):03d}/{int(total):03d}"
        if int(number) < 100:       # eBay search treats 084 and 84 as two words
            c["short"] = f"{int(number)}/{int(total)}"
    else:
        c["number"] = number
    c["set_short"] = ("TCG Classic" if deck else "Pokemon 151" if c["set_name"] == "151" else
                      re.sub(r" Black Star Promos$", " Promo", c["set_name"]))
    cosmos = re.search(r"\bCosmos?\b", shown)
    foil = {"holo": "Cosmos Holo" if cosmos else "Holo", "reverse_holo": "Reverse Holo"}.get(c["foil_type"], "")
    c["finish"] = f"{BALLS[c['foil_pattern']]} {foil}" if c["foil_pattern"] in BALLS else foil
    return c


def make_title(c: dict) -> str:
    """The card, both number styles and the set always; the rest as far as it fits into eBay's 80 characters."""
    rarity = c["rarity"] if c["rarity"] in TITLE_RARITIES else ""
    # (words, when they are left out: the highest number goes first, 0 always stays)
    parts = [(c["name"].replace("é", "e"), 0), (c["number"], 0), (c["set_short"], 0), (rarity, 4),
             (c["finish"], 5 if c["finish"] == "Holo" else 1), ("" if "Pokemon" in c["set_short"] else "Pokemon", 2),
             ("Card", 6), ("NM", 3), (c["short"], 0)]
    for limit in range(6, -1, -1):
        title = " ".join(words for words, rank in parts if words and rank <= limit)
        if len(title) <= MAX_TITLE:
            return title
    raise ValueError(f"no title of {MAX_TITLE} characters for {c['name']} {c['number']}")


def make_specifics(c: dict, model: dict) -> dict:
    energy = c["name"].endswith("Energy")
    out = {k: v for k, v in model.items() if k not in ("Character", "Card Type")}
    out.update({"Card Name": c["name"], "Card Number": c["number"], "Set": c["set_name"], "Graded": "No",
                "Rarity": c["rarity"] or ("Promo" if "Promo" in c["set_name"] else None),
                "Finish": c["finish"] or "Regular", "Card Type": "Energy" if energy else "Pokémon",
                "Year Manufactured": str(c["release_year"]) if c["release_year"] else None})
    if not energy:
        out["Character"] = re.sub(r"^Mega | (ex|EX|GX|V|VMAX|VSTAR)$", "", c["name"])
    return {k: v for k, v in out.items() if v}


# ── the draft ────────────────────────────────────────────────────────────────

COPIED = ("platform", "account", "base_price", "default_quantity_limit", "low_stock_threshold", "low_stock_bump", "category_id",
          "item_location", "item_country", "item_postal_code", "listing_duration", "payment_policy_id", "return_policy_id",
          "condition_id", "condition_descriptor_value", "copy_set_prices", "limit_big_cards", "stock_mode")


def make_draft(variant_id: str, title: str = None) -> dict:
    """One listing_templates row and its card. Nothing goes to eBay."""
    with db_cursor() as cur:
        c = card_facts(cur, variant_id)
        what = f"{c['name']} {c['number']}"
        cur.execute("""SELECT 1 FROM listing_templates t JOIN listing_card_assignments a ON a.template_id = t.id
                       WHERE t.listing_kind = 'single' AND a.variant_id = %s""", (variant_id,))
        if cur.fetchone():
            raise ValueError(f"{what} has a single-card draft or listing already")
        if c["stock"] < MIN_COPIES:
            raise ValueError(f"{what}: {c['stock']} in stock, a single-card listing needs {MIN_COPIES}")
        photo = next((x["card_photo_id"] for x in c["on"] if x["page_tab"] == "set" and x["card_photo_id"]), None)
        if not photo:
            raise ValueError(f"{what}: not on a set listing with a photo")
        cur.execute("SELECT * FROM listing_templates WHERE id = %s", (MODEL_TEMPLATE,))
        model = cur.fetchone()
        row = {**{k: model[k] for k in COPIED},
               "name": f"Single - {what} {c['set_short']} {c['finish']}".strip(), "title": title or make_title(c),
               "listing_kind": "single", "page_tab": "single", "source": "manual", "show_in_nav": False,
               "description_html": page.TOKEN, "shipping_policy_id": SHIPPING_POLICY, "copy_price_policy_id": PRICE_POLICY,
               "item_specifics": json.dumps(make_specifics(c, model["item_specifics"]), ensure_ascii=False)}
        cur.execute(f"INSERT INTO listing_templates ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))}) "
                    "RETURNING id::text AS id", list(row.values()))
        template_id = cur.fetchone()["id"]
        cur.execute("INSERT INTO listing_card_assignments (template_id, variant_id, priority_rank, status, card_photo_id) "
                    "VALUES (%s, %s, 1, 'queued', %s)", (template_id, variant_id, photo))
    return {"template_id": template_id, "name": row["name"], "title": row["title"]}


def _draft_of(variant_id: str) -> dict | None:
    """The card's single-card draft that is not on eBay and in no batch yet: left from an earlier try of the same batch."""
    with db_cursor() as cur:
        cur.execute("""SELECT t.id::text AS template_id, t.name, t.title FROM listing_templates t
                       JOIN listing_card_assignments a ON a.template_id = t.id WHERE t.listing_kind = 'single'
                       AND t.listing_id IS NULL AND a.variant_id = %s
                       AND NOT EXISTS (SELECT 1 FROM listing_releases r WHERE t.id = ANY(r.template_ids))""", (variant_id,))
        return cur.fetchone()


def make_batch(release_id: str, variant_ids: list[str]) -> list[dict]:
    """Drafts for every card of a planned calendar batch, which then waits for Fei's yes. Nothing goes to eBay."""
    with db_cursor() as cur:
        cur.execute("SELECT title, kind, status, template_ids, setup FROM listing_releases WHERE id = %s", (release_id,))
        release = cur.fetchone()
    if not release or release["kind"] != "singles" or release["status"] != "planned" or release["template_ids"]:
        raise ValueError("not a planned batch of single cards without drafts")
    drafts = [_draft_of(v) or make_draft(v) for v in variant_ids]
    rows = []
    with db_cursor() as cur:
        for d, v in zip(drafts, variant_ids):
            cur.execute("SELECT * FROM resolve_listing_prices('ebay', NULL, %s)", (d["template_id"],))
            r, c = cur.fetchone(), card_facts(cur, v)
            rows.append({"by": "claude", "on": date.today().isoformat(), "topic": f"{c['name']} {c['number']}",
                         "setting": f"${float(r['resolved_price'] or 0):.2f}, shows {_qty_for_new_card(r)} of {c['stock']}",
                         "why": f"Title: {d['title']}"})
        setup = [s for s in release["setup"] if s["topic"] != "Cards"] + rows
        cur.execute("UPDATE listing_releases SET template_ids = %s::uuid[], status = 'waiting', card_count = %s, setup = %s, "
                    "updated_at = now() WHERE id = %s AND status = 'planned'",
                    ([d["template_id"] for d in drafts], len(drafts), json.dumps(setup, ensure_ascii=False), release_id))
        if cur.rowcount != 1:
            raise RuntimeError("the calendar item changed meanwhile")
    return rows


# ── the description ──────────────────────────────────────────────────────────

def _live(listing_id: str) -> dict:
    """What only eBay knows: days to ship, the $60 offer, whether the combined shipping rule is on the listing."""
    details = _find(fetch_item(listing_id, account_num=1), "ShippingDetails")
    rule = _text(details, "ShippingDiscountProfileID", "0") if details is not None else "0"
    facts = page._live_facts(listing_id, 1)
    return {"days": facts["days"], "offer60": facts["offer60"], "combined": rule not in ("", "0")}


def describe(template_id: str, cur, everything: list[dict], facts: dict = None) -> str:
    cur.execute("SELECT t.listing_id, a.variant_id::text AS variant_id FROM listing_templates t "
                "JOIN listing_card_assignments a ON a.template_id = t.id WHERE t.id = %s AND t.listing_kind = 'single'",
                (template_id,))
    me = cur.fetchone()
    # not on eBay yet: leave out what only eBay knows, a later refresh adds it
    facts = facts or (_live(me["listing_id"]) if me["listing_id"] else {"days": 0, "offer60": False, "combined": False})
    return render(card_facts(cur, me["variant_id"]), everything, facts)


def render(c: dict, everything: list[dict], facts: dict) -> str:
    esc, box, head, grid, font = page._esc, page._box, page._head, page._grid, page.FONT
    by_listing = {q["listing_id"]: q for q in everything if q["listing_id"]}
    here = [by_listing[x["listing_id"]] for x in c["on"] if x["listing_id"] in by_listing]

    text = f"{c['name']} {c['number']}, {c['set_name']}. Near Mint to Mint, pack fresh. You get one card."
    if facts["days"]:
        text += " Ships the next business day." if facts["days"] == 1 else f" Ships within {facts['days']} business days."
    if facts["combined"]:
        text += " Buying more of our single-card listings? Add them to one cart and pay once: $0.20 shipping for each extra card."
    if facts["offer60"]:
        text = "US orders of $60 or more ship free. " + text

    line = " · ".join(x for x in (c["set_name"], c["number"], c["rarity"], c["finish"]) if x)
    h = box(f'<p style="margin:0;text-align:center;font-size:30px;font-weight:900;line-height:1.1;color:#ffffff;{font}">'
            f'{esc(c["name"])}</p><p style="margin:7px 0 0;text-align:center;font-size:15px;color:#9db2c6;{font}">{esc(line)}</p>',
            "26px 22px 4px")
    if facts["offer60"]:
        h += page.offer_box()
    # eBay shows exactly this span as the description on phones
    h += box(f'<div vocab="https://schema.org/" typeof="Product"><span property="description" '
             f'style="font-size:15px;line-height:1.6;color:#eaf6fb;{font}">{esc(text)}</span></div>')
    h += box(page._table(f'<span style="font-size:13px;line-height:1.5;color:#9fe0f2;{font}">The photo is a sample picture of '
                         f'the same card.</span>', "#12365c", "12px 14px", "border-radius:9px;"))
    if here:
        # the big listings that have this card, then the rest of its set; its first set listing decides the other buttons
        first = here[0]
        family, sets, eras, others = page._links(first, everything)
        big = here + [q for q in family if q not in here]
        new = lambda listings: [q for q in listings if q not in big]
        name = lambda q: page.EXTRAS[q["listing_id"]][1] if q["listing_id"] in page.EXTRAS else q["heading"]
        h += box(head("Want more cards? Pick them in one listing")
                 + grid([page._button(q, name(q), q["label"]) for q in big]))
        if new(sets):
            h += box(head(f"More {first['series']} sets") + grid([page._button(q, page._words(q)) for q in new(sets)]))
        if eras:
            h += box(head("Other eras" if first["series"] else "Shop by era")
                     + grid([page._button(q, s, f"{n} sets") for s, q, n in eras]))
        if new(others):
            h += box(head("Others") + grid([page._button(q, page._words(q)) for q in new(others)]))
    h += page.footer(True)
    whole = page._table(h, "#0a1f38", "0", "border-radius:12px;-webkit-text-size-adjust:100%;text-size-adjust:100%;")
    page._check({"heading": c["name"], "label": c["number"], "name": c["name"]}, whole, text)
    return whole


# ── preview ──────────────────────────────────────────────────────────────────

def preview(template_id: str, out: Path) -> dict:
    """eBay's check of the draft (nothing is made), and the page as it will look once it is live."""
    from importer.ebay_create_new import create_listing
    r = create_listing(template_id, 1, dry_run=True)
    with db_cursor() as cur:
        html = describe(template_id, cur, page._listings(cur), {"days": 1, "offer60": True, "combined": True})
    out.mkdir(parents=True, exist_ok=True)
    (out / f"single_{template_id}.html").write_text(html, encoding="utf-8")
    return r


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Drafts of single-card listings. Never changes eBay.")
    ap.add_argument("job", choices=("draft", "preview", "batch"))
    ap.add_argument("--variant-id")
    ap.add_argument("--template-id")
    ap.add_argument("--release-id")
    ap.add_argument("--file", help="batch only: JSON list of cards")
    ap.add_argument("--title", help="draft only: instead of the automatic title")
    ap.add_argument("--out", default="logs", help="preview only: the folder for the page")
    a = ap.parse_args()
    if not {"draft": a.variant_id, "preview": a.template_id, "batch": a.release_id and a.file}[a.job]:
        ap.error("draft needs --variant-id, preview needs --template-id, batch needs --release-id and --file")
    if a.job == "batch":
        for x in make_batch(a.release_id, [c["v"] for c in json.loads(Path(a.file).read_text(encoding="utf-8"))]):
            print(x["topic"], "|", x["setting"], "|", x["why"])
    else:
        print(make_draft(a.variant_id, a.title) if a.job == "draft" else preview(a.template_id, Path(a.out)))
