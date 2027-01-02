"""
importer/listing_description.py — writes a listing's whole description from what the listing really is.

A template whose description_html is exactly {{auto_description}} gets this page (see ebay_descriptions.render_description);
every other template keeps its own text. Reads the database and the live listing, changes nothing.

Rules agreed with Fei (2026-12):
  - shipping prices and "free shipping" are never mentioned, except the $60 offer, and that only on a listing that charges
    shipping AND has the offer on eBay
  - no card types, artists, returns line or logo; no "100% positive feedback" (goes wrong with one bad review)
  - Common listings say the photos are samples, the others that front and back photos show the exact card
  - links: same set, every other set of the era (promo sets last), the other eras, then "Others" (what fits no set)

Preview one or all, writes HTML files only:
    python -m importer.listing_description --out DIR [--listing 336795459681]
"""
import argparse
import html
import re
from pathlib import Path

from db.connection import db_cursor
from importer.ebay import _find, _findall, _text
from importer.ebay_variations_xml import fetch_item

TOKEN = "{{auto_description}}"
ERAS = ("Mega Evolution", "Scarlet & Violet", "Sword & Shield")
STORE_URL = "https://www.ebay.com/str/biggyfish"
# main account only; both only grow, raise them by hand now and then (2026-12-28)
SHOP_LINE = {1: "100% authentic. 91K+ cards sold. 6,400+ feedback.", 2: "100% authentic."}
MAX_PHONE = 800  # eBay cuts the phone text here
MAX_NAMES = 20

# listings that are not one normal set: the name in the heading, the era, the label
SPECIAL = {
    "ME-HOLO": ("Mega Evolution Holos", "Mega Evolution", "Holo"),
    "ME-EX": ("Mega Evolution ex", "Mega Evolution", "Double Rare"),
    "Rarity - SV Double Rares": ("Scarlet & Violet ex", "Scarlet & Violet", "Double Rare"),
    "Rarity - ME Double Rares": ("Mega Evolution ex", "Mega Evolution", "Double Rare"),
    "Rarity - SV Full Arts": ("Scarlet & Violet Full Arts", "Scarlet & Violet", "Ultra Rare"),
    "Rarity - ME Full Arts": ("Mega Evolution Full Arts", "Mega Evolution", "Ultra Rare"),
    "Rarity - SV Holos": ("Scarlet & Violet Holos", "Scarlet & Violet", "Holo"),
    "2023 Classic Decks": ("Pokemon TCG Classic", None, "Classic Deck holos"),
    "2023 McDonald's": ("McDonald's 2023 Match & Battle", None, "Promos"),
    "Pokemon - Pikachu": ("Pikachu", None, "30th Celebration, 151, Promos and more"),
    "Pokemon - Eevee Family": ("Eevee & Evolutions", None, "Prismatic Evolutions, 151, Promos and more"),
    "Pokemon - Snorlax": ("Snorlax", None, "Promos, 151, 30th Celebration and more"),
    "Pokemon - Charizard": ("Charizard", None, "Charizard ex, Promos, 151 and more"),
    "Artist - Komiya": ("Tomokazu Komiya", None, "cards illustrated by Tomokazu Komiya"),
}
# buttons that are not a normal set: listing -> (section, words on the button, picture). "sets" = last in its own era's sets only (promos),
# "others" = the Others section on every page. Mega Evolution Holos gets no button anywhere (Fei, 2026-12-28)
EXTRAS = {
    "336853381498": ("sets", "Scarlet & Violet Promos", "scarlet-and-violet-black-star-promos"),
    "335336413541": ("others", "Pokemon TCG Classic", "pokemon-tcg-classic"),
    "335081047848": ("others", "McDonald's 2023", "mcdonalds-2023"),
}
HEADINGS = {"151": "Pokemon 151"}
SET_ORDER = {"Pokémon GO": 10.5}  # the others take their number from the listing name (SV4.5 -> 4.5)

POPULAR = """Charizard,Pikachu,Eevee,Mewtwo,Mew,Umbreon,Gengar,Greninja,Lucario,Snorlax,Rayquaza,Lugia,Gardevoir,Dragonite,
Sylveon,Espeon,Vaporeon,Jolteon,Flareon,Leafeon,Glaceon,Arceus,Blaziken,Arcanine,Gyarados,Slowpoke,Alakazam,Squirtle,
Blastoise,Bulbasaur,Venusaur,Charmander,Zoroark,Ho-Oh,Groudon,Kyogre,Garchomp,Tyranitar,Magikarp,Ditto,Psyduck,Piplup,
Totodile,Cyndaquil,Mudkip,Torchic,Snivy,Oshawott,Tepig,Zekrom,Reshiram,Victini,Keldeo,Genesect,Moltres,Articuno,Zapdos,
Lycanroc,Milotic,Ninetales,Luxray,Cinderace,Terapagos,Raichu,Meowth,Morpeko,Zeraora,Kangaskhan,Slowbro,Slowking,Mimikyu,
Darkrai,Sableye,Zorua,Chandelure,Pichu,Entei,Raikou,Suicune,Dragapult,Miraidon,Koraidon,Ogerpon,Meowscarada,Excadrill,
Armarouge,Delphox,Ampharos,Wailord,Pinsir,Exeggutor,Golurk,Metagross,Absol,Haunter,Gastly,Ivysaur,Charmeleon,Wartortle,
Jigglypuff,Machamp,Oddish,Tinkaton,Sprigatito,Fuecoco,Quaxly,Lapras,Hydreigon""".replace("\n", "").split(",")
_NAME = re.compile(r"\b(" + "|".join(sorted(map(re.escape, POPULAR), key=len, reverse=True)) + r")\b")

FONT = "font-family:Arial,sans-serif;"

# The small card picture on each button: web repo gallery-site/sets/<name>.jpg, 200x200. Cloudflare's biggyfish-cards
# site follows that repo: push, and it is live in a minute. Add a name here only after its picture loads; a set without one
# gets a plain button. Not on eBay hosting: eBay deletes pictures used only in a description after about 30 days.
PICTURE_URL = "https://biggyfish-cards.pages.dev/sets/"
PICTURES = {n.strip() for n in """151,30th-celebration-common,30th-celebration-holo,ascended-heroes,astral-radiance,battle-styles,
black-bolt,brilliant-stars,champions-path,chaos-rising,chilling-reign,crown-zenith,darkness-ablaze,
delta-reign,destined-rivals,evolving-skies,fusion-strike,journey-together,lost-origin,
mega-evolution,obsidian-flames,paldea-evolved,paldean-fates,paradox-rift,perfect-order,
phantasmal-flames,pitch-black,pokemon-go,prismatic-evolutions,scarlet-and-violet,
scarlet-and-violet-black-star-promos,shining-fates,shrouded-fable,silver-tempest,stellar-crown,
surging-sparks,sword-and-shield,temporal-forces,twilight-masquerade,vivid-voltage,white-flare,
mcdonalds-2023,mega-evolution-holos,pokemon-tcg-classic""".split(",")}


# ── what the listing is ──────────────────────────────────────────────────────

def _listings(cur) -> list[dict]:
    cur.execute("""SELECT t.id, t.listing_id, t.name, t.account, t.finish_kind, t.title, s.name AS set_name, s.series,
                          ARRAY(SELECT DISTINCT cm.rarity FROM listing_card_assignments a
                                JOIN card_variants v ON v.id = a.variant_id JOIN card_master cm ON cm.id = v.card_id
                                WHERE a.template_id = t.id AND a.status = 'active' AND cm.rarity IS NOT NULL) AS rarities
                   FROM listing_templates t LEFT JOIN card_sets s ON s.id = t.set_id
                   WHERE coalesce(t.platform, 'ebay') ILIKE 'ebay%%' AND t.listing_kind <> 'single'""")
    out = []
    for r in cur.fetchall():
        q = dict(r)
        special = next((v for k, v in SPECIAL.items() if q["name"].startswith(k)), None)
        if special:
            q["heading"], q["series"], q["label"] = special
            q["set_name"] = None
        else:
            q["heading"], q["label"] = HEADINGS.get(q["set_name"], q["set_name"]), _label(q)
            q["series"] = q["series"] if q["series"] in ERAS else None
        q["common"] = q["finish_kind"] == "non_holo"
        q["main"] = q["account"] == "BIGGYFISH"
        # the listing another set's or era's button may open
        q["nav"] = q["finish_kind"] if q["finish_kind"] in ("non_holo", "reverse_holo") and "Ball" not in q["name"] else None
        number = re.search(r"(\d+(?:\.\d+)?)", q["name"].split(" - ")[0])
        q["order"] = SET_ORDER.get(q["set_name"], float(number[1]) if number else 0)
        out.append(q)
    return out


def _label(q: dict) -> str:
    rarities = set(q["rarities"])
    if q["finish_kind"] == "non_holo":
        return "Common to " + ("Double Rare" if "Double Rare" in rarities else
                               "Rare Holo" if "Rare Holo" in rarities else "Rare")
    if "Promo" in q["name"]:
        return "Promos"
    top = "Ultra Rare" if rarities & {"Ultra Rare", "Illustration Rare", "Special Illustration Rare", "Hyper Rare"} else "Double Rare"
    if "Master Ball" in q["name"]:
        return "Poke Ball & Master Ball"
    if "Ball" in q["name"]:
        return f"Poke Ball to {top}"
    return f"{'Reverse Holo' if 'Reverse Holo' in q['name'] else 'Holo'} to {top}"


def _popular(cur, template_id: str) -> list[str]:
    """Popular Pokemon with a card in stock on this listing, the shop's best sellers of the past year first."""
    cur.execute("""SELECT DISTINCT cm.name FROM listing_card_assignments a JOIN card_variants v ON v.id = a.variant_id
                   JOIN card_master cm ON cm.id = v.card_id JOIN inventory i ON i.variant_id = v.id
                   WHERE a.template_id = %s AND a.status = 'active' AND i.quantity > 0""", (template_id,))
    here = {n for r in cur.fetchall() for n in _NAME.findall(r["name"])}
    cur.execute("""SELECT cm.name, sum(s.quantity_sold) AS sold FROM sales s JOIN card_variants v ON v.id = s.variant_id
                   JOIN card_master cm ON cm.id = v.card_id
                   WHERE s.sold_at > now() - interval '365 days' GROUP BY cm.name""")
    sold = dict.fromkeys(POPULAR, 0)
    for r in cur.fetchall():
        for n in set(_NAME.findall(r["name"])):
            sold[n] += int(r["sold"])
    return sorted(here, key=lambda n: (-sold[n], n))[:MAX_NAMES]


def _live_facts(listing_id: str, account_num: int) -> dict:
    """What eBay has set: days to ship, whether buyers get the $60 offer, how many cards can be bought."""
    item = fetch_item(listing_id, account_num=account_num)
    details = _find(item, "ShippingDetails")
    option = _find(details, "ShippingServiceOptions") if details is not None else None
    cost = float(_text(option, "ShippingServiceCost", "0")) if option is not None else 0.0
    promo = _find(details, "PromotionalShippingDiscountDetails") if details is not None else None
    offer = (promo is not None and _text(details, "ApplyShippingDiscount") == "true"
             and float(_text(promo, "OrderAmount", "0")) == 60 and float(_text(promo, "ShippingCost", "1")) == 0)
    block = _find(item, "Variations")
    in_stock = 0
    for v in (_findall(block, "Variation") if block is not None else []):
        status = _find(v, "SellingStatus")
        sold = int(_text(status, "QuantitySold", "0")) if status is not None else 0
        in_stock += int(_text(v, "Quantity", "0")) > sold
    return {"days": int(_text(item, "DispatchTimeMax", "0")), "offer60": offer and cost > 0, "in_stock": in_stock,
            "title": _text(item, "Title")}


# ── where the buttons go ─────────────────────────────────────────────────────

def _pick(candidates: list[dict], common: bool) -> dict | None:
    want = "non_holo" if common else "reverse_holo"
    return next((q for q in candidates if q["nav"] == want), candidates[0] if candidates else None)


def _links(me: dict, everything: list[dict]) -> tuple[list, list, list, list]:
    live = [q for q in everything if q["listing_id"] and q["set_name"]]
    family = sorted((q for q in live if me["set_name"] and q["set_name"] == me["set_name"]), key=lambda q: q["name"])
    by_set: dict[tuple, list] = {}
    for q in sorted(live, key=lambda q: (q["order"], q["name"])):
        if q["nav"] and q["series"]:
            by_set.setdefault((q["series"], q["set_name"]), []).append(q)
    sets = [_pick(c, me["common"]) for (series, name), c in by_set.items()
            if series == me["series"] and name != me["set_name"]]
    eras = []
    for series in ERAS:
        names = [c for (s, _), c in by_set.items() if s == series]
        if series != me["series"] and names:
            eras.append((series, _pick(names[-1], me["common"]), len(names)))  # the newest set
    extras = [(EXTRAS[q["listing_id"]][0], q) for q in everything
              if q["listing_id"] in EXTRAS and q["heading"] != me["heading"]]
    sets += [q for where, q in extras if where == "sets" and q["series"] == me["series"]]
    return family, sets, eras, [q for where, q in extras if where == "others"]


# ── the page ─────────────────────────────────────────────────────────────────

def _esc(s) -> str:
    return html.escape(str(s))


def _table(inner: str, bg: str, pad: str, more: str = "") -> str:
    # eBay's phone app drops a background that is not on a table
    return (f'<table role="presentation" width="100%" bgcolor="{bg}" cellpadding="0" cellspacing="0" '
            f'style="background:{bg};{more}"><tr><td style="padding:{pad};">{inner}</td></tr></table>')


def _box(inner: str, pad: str = "18px 22px 4px") -> str:
    return _table(inner, "#0a1f38", pad)


def _head(text: str) -> str:
    return f'<p style="margin:0 0 10px;font-size:16px;font-weight:bold;color:#ffffff;{FONT}">{_esc(text)}</p>'


def _picture(q: dict) -> str | None:
    if q["listing_id"] in EXTRAS:
        name = EXTRAS[q["listing_id"]][2]
        return f"{PICTURE_URL}{name}.jpg" if name in PICTURES else None
    name = (q["set_name"] or "").lower().replace("é", "e").replace("&", "and").replace("'", "").replace(" ", "-")
    if name == "30th-celebration":
        name += "-common" if q["common"] else "-holo"
    return f"{PICTURE_URL}{name}.jpg" if name in PICTURES else None


def _words(q: dict) -> str:
    return EXTRAS[q["listing_id"]][1] if q["listing_id"] in EXTRAS else q["set_name"]


def _button(q: dict, text: str, sub: str = "", here: bool = False) -> str:
    border = "2px solid #3fc3e8" if here else "1px solid #1d4d7a"
    small = f'<span style="display:block;font-size:12px;color:#3fc3e8;margin-top:3px;{FONT}">{_esc(sub)}</span>' if sub else ""
    words = f'<span style="display:block;font-size:14px;font-weight:bold;color:#eaf6fb;{FONT}">{_esc(text)}</span>{small}'
    picture = _picture(q)
    if picture:
        words = (f'<table role="presentation" cellpadding="0" cellspacing="0"><tr><td width="58"><img src="{_esc(picture)}" alt="" '
                 f'width="58" height="58" style="display:block;width:58px;height:58px;border-radius:7px;"></td>'
                 f'<td style="padding:0 2px 0 10px;">{words}</td></tr></table>')
    cell = _table(words, "#12365c", "7px" if picture else "12px 13px", f"border:{border};border-radius:9px;")
    return cell if here else (f'<a href="https://www.ebay.com/itm/{q["listing_id"]}" '
                              f'style="display:block;text-decoration:none;">{cell}</a>')


def _grid(cells: list[str]) -> str:
    rows = ""
    for i in range(0, len(cells), 2):
        pair = (cells[i:i + 2] + ["&nbsp;"])[:2]
        rows += "<tr>" + "".join(f'<td width="50%" valign="top" style="padding:4px;">{c}</td>' for c in pair) + "</tr>"
    return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows}</table>'


def phone_text(me: dict, facts: dict) -> str:
    numbers = re.search(r"(?<!\d)0*(\d+)\s*-\s*0*(\d+)(?!\d)", facts["title"] or me["title"] or "")
    count = facts["in_stock"] // 10 * 10
    parts = [f"{me['heading'].replace('Holos', 'Holo')} singles"]
    if count:
        parts.append(f"{count}+ cards to pick from")
    if numbers:
        parts.append(f"numbers {numbers[1]}-{numbers[2]}")
    text = ", ".join(parts) + ". Near Mint to Mint, pack fresh. Pick your cards in the drop-down menu."
    if facts["days"]:
        text += " Ships the next business day." if facts["days"] == 1 else f" Ships within {facts['days']} business days."
    if facts["offer60"]:
        text = "US orders of $60 or more ship free. " + text
    return text


def offer_box() -> str:
    return _box(_table(
        f'<p style="margin:0;text-align:center;font-size:21px;font-weight:900;line-height:1.2;color:#0a1f38;{FONT}">'
        f'Spend $60, get FREE shipping</p><p style="margin:4px 0 0;text-align:center;font-size:13px;line-height:1.4;'
        f'color:#0a1f38;{FONT}">US orders of $60 or more. Add your cards to one cart and pay once.</p>',
        "#3fc3e8", "14px 16px", "border-radius:9px;"))


def footer(main: bool) -> str:
    h = _box(f'<p style="margin:0 0 8px;font-size:14px;line-height:1.6;color:#c3d4e3;{FONT}">Every order is packed for '
              f'protection. Questions about shipping or a card? Send a message any time.</p>')
    h += _box(f'<p style="margin:0;text-align:center;font-size:18px;font-weight:900;color:#ffffff;{FONT}">BIGGYFISH '
              f'<span style="color:#3fc3e8;">CARD SHOP</span></p><p style="margin:5px 0 12px;text-align:center;font-size:12px;'
              f'color:#9db2c6;{FONT}">{_esc(SHOP_LINE[1 if main else 2])}</p><p style="margin:0;text-align:center;">'
              f'<a href="{STORE_URL}" style="display:inline-block;background:#3fc3e8;color:#0a1f38;font-weight:bold;'
              f'font-size:14px;text-decoration:none;border-radius:8px;padding:10px 20px;{FONT}">Visit the store</a></p>',
              "18px 22px 26px")
    return h


def render(me: dict, everything: list[dict], facts: dict, popular: list[str]) -> str:
    text = phone_text(me, facts)
    era = f"{me['series']} " if me["series"] else ""
    h = _box(f'<p style="margin:0;text-align:center;font-size:30px;font-weight:900;line-height:1.1;color:#ffffff;{FONT}">'
             f'{_esc(me["heading"])}</p><p style="margin:7px 0 0;text-align:center;font-size:15px;color:#9db2c6;{FONT}">'
             f'Pokemon {_esc(era)}singles: {_esc(me["label"])}</p>', "26px 22px 4px")
    if facts["offer60"]:
        h += offer_box()
    # eBay shows exactly this span as the description on phones
    h += _box(f'<div vocab="https://schema.org/" typeof="Product"><span property="description" '
              f'style="font-size:15px;line-height:1.6;color:#eaf6fb;{FONT}">{_esc(text)}</span></div>')
    note = ("Photos are samples of the same card." if me["common"] else
            "Cards with front and back photos are the exact card you'll get. All others show a sample picture of the same card.")
    h += _box(_table(f'<span style="font-size:13px;line-height:1.5;color:#9fe0f2;{FONT}">{_esc(note)}</span>',
                     "#12365c", "12px 14px", "border-radius:9px;"))
    if len(popular) > 2:
        h += _box(_head("Popular Pokemon here") + f'<p style="margin:0;font-size:14px;line-height:1.6;color:#c3d4e3;{FONT}">'
                                                  f'{_esc(", ".join(popular))}</p>')
    family, sets, eras, others = _links(me, everything)
    if len(family) > 1:
        h += _box(_head(f"More from {me['set_name']}") + _grid([
            _button(q, q["label"], "You are here" if q["id"] == me["id"] else "See the cards", q["id"] == me["id"])
            for q in family]))
    if sets:
        title = f"Other {me['series']} sets" if me["set_name"] else f"{me['series']} sets"
        h += _box(_head(title) + _grid([_button(q, _words(q)) for q in sets]))
    if eras:
        title = "Other eras" if me["series"] else "Shop by era"
        h += _box(_head(title) + _grid([_button(q, s, f"{n} sets") for s, q, n in eras]))
    if others:
        h += _box(_head("Others") + _grid([_button(q, _words(q)) for q in others]))
    h += footer(me["main"])
    # without the text-size line an iPhone enlarges some paragraphs by itself
    page = _table(h, "#0a1f38", "0", "border-radius:12px;-webkit-text-size-adjust:100%;text-size-adjust:100%;")
    _check(me, page, text)
    return page


def _check(me: dict, page: str, text: str) -> None:
    """Stops a broken page before anything can send it."""
    wrong = []
    if not me["heading"] or not me["label"]:
        wrong.append("no set name")
    if "{{" in page or "None" in page:
        wrong.append("a piece was not filled in")
    if len(text) > MAX_PHONE:
        wrong.append("the phone text is too long")
    if wrong:
        raise ValueError(f"description of {me['name']}: {', '.join(wrong)}")


def build(template_id: str, cur, everything: list[dict] | None = None) -> str:
    everything = everything or _listings(cur)
    if not any(str(q["id"]) == str(template_id) for q in everything):      # a listing of one card
        from importer.single_listing import describe
        return describe(template_id, cur, everything)
    me = next(q for q in everything if str(q["id"]) == str(template_id))
    # a listing that is not on eBay yet: leave out what only eBay knows, a later refresh adds it
    facts = (_live_facts(me["listing_id"], 1 if me["main"] else 2) if me["listing_id"] else
             {"days": 0, "offer60": False, "in_stock": 0, "title": me["title"]})
    return render(me, everything, facts, _popular(cur, template_id))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Preview the automatic descriptions. Writes HTML files, changes nothing.")
    ap.add_argument("--out", required=True)
    ap.add_argument("--listing", help="one eBay listing number, default all")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    with db_cursor() as c:
        rows = _listings(c)
        for q in rows:
            if q["listing_id"] and a.listing in (None, q["listing_id"]):
                page = build(q["id"], c, rows)
                (out / f"{q['listing_id']}.html").write_text(page, encoding="utf-8")
                shown = re.search(r'property="description"[^>]*>(.*?)</span>', page, re.S)[1]
                print(f"{q['listing_id']} | {q['heading']} | {q['label']} | {len(page)} | {html.unescape(shown)}")
