"""shop_page.py - decide what to buy from one seller-store page.
stdin: rows "productId:lowestPrice:avail:pageMarket" separated by | (from the browser's cbm_pagerows)
stdout: JSON job list for cbm_runjobs + a table of decisions.
Reference store: tcg_products (TCGplayer product_id + printing -> variant_id), card_variants, inventory,
v_tcg_on_order, sales (120d), market_prices (Near Mint). Era scope: Sword & Shield, Scarlet & Violet, Mega Evolution.
"""
import sys, json, re
sys.path.insert(0, r"C:\Users\Fei\Card-Board-Master\Card-Board-MasterMind")
from db.connection import db_cursor

BOUGHT_PATH = r"C:\Users\Fei\AppData\Local\Temp\claude\C--Users-Fei-Card-Board-Master\d0d20e8b-eed2-45c4-a8c6-8cc007345dfd\scratchpad\cart_session.json"
try:
    ADDED = json.load(open(BOUGHT_PATH))   # variant_id -> qty already in cart / ordered this session
except Exception:
    ADDED = {}
import os
if os.path.exists(BOUGHT_PATH + ".pending"):          # previous page's jobs count as in the cart now
    for j in json.load(open(BOUGHT_PATH + ".pending")):
        ADDED[j["vid"]] = ADDED.get(j["vid"], 0) + j["q"]
    json.dump(ADDED, open(BOUGHT_PATH, "w"))
    os.remove(BOUGHT_PATH + ".pending")

FAV = re.compile(r"^(pikachu|mew|mewtwo|eevee|vaporeon|jolteon|flareon|espeon|umbreon|leafeon|glaceon|sylveon|charizard|charmander|charmeleon|snorlax|gengar|slowpoke|slowbro|alakazam|abra|kadabra|sableye|lucario|gardevoir|greninja|rayquaza|dragonite|lugia)\b", re.I)
ERA = re.compile(r"^(ME|SV|SWSH|Miscellaneous|Blister|McDonald)", re.I)
PR = {"Normal": "non_holo", "Reverse Holofoil": "reverse_holo", "Holofoil": "holo"}

rows = [r.split(":") for r in sys.stdin.read().strip().split("|") if r]
jobs, report = [], []
with db_cursor() as c:
    for pid, price, av, pmk in rows:
        price = float(price); av = int(av)
        c.execute("""SELECT tp.printing, tp.name tname, tp.set_label, v.id::text vid, v.foil_type ft, v.foil_pattern fp, v.texture tx,
                       cm.name cname, cm.rarity rar, cm.card_number cn,
                       coalesce((SELECT sum(i.quantity-i.quantity_sold) FROM inventory i WHERE i.variant_id=v.id),0) st,
                       (SELECT count(*) FROM inventory i WHERE i.variant_id=v.id) ever,
                       coalesce((SELECT on_order_qty FROM v_tcg_on_order o WHERE o.variant_id=v.id),0) oo,
                       coalesce((SELECT sum(quantity_sold) FROM sales s WHERE s.variant_id=v.id AND s.sold_at>now()-interval '120 days'),0) s120,
                       EXISTS (SELECT 1 FROM platform_listings pl WHERE pl.variant_id=v.id AND pl.status IN ('active','out_of_stock')) listed,
                       (SELECT market_price FROM market_prices mp WHERE mp.variant_id=v.id AND mp.condition IN ('Near Mint','NM') ORDER BY updated_at DESC LIMIT 1) mk
                     FROM tcg_products tp JOIN card_variants v ON v.id=tp.variant_id JOIN card_master cm ON cm.id=tp.card_id
                     WHERE tp.product_id=%s""", (int(pid),))
        vs = c.fetchall()
        if not vs:
            report.append((pid, f"product {pid}", "?", "-", f"UNMAPPED product (not in tcg_products): seller ${price:.2f}, page mkt ${pmk}", price, "UNMAP")); continue
        for v in vs:
            name = v["tname"]
            if not ERA.match(v["set_label"] or ""):
                continue
            have = int(v["st"]) + int(v["oo"]) + ADDED.get(v["vid"], 0)
            mk = float(v["mk"]) if v["mk"] is not None else None
            pat = (v["fp"] or v["tx"] or "")
            ft = v["ft"]
            regular = (v["rar"] in ("Common", "Uncommon", "Rare") and ft in ("non_holo", "reverse_holo") and not pat)
            fav = bool(FAV.match(v["cname"] or ""))
            lab = f"{name[:30]} {ft[:3]}"
            if mk is None or mk <= 0:
                if int(v["ever"]) == 0 and have == 0:
                    report.append((pid, lab, v["pr" if False else "printing"], have, "never stocked, no market price: seller $%.2f" % price, price, "REVIEW"))
                continue
            q = 0; ceil = 0.0; why = ""
            SNORLAX_DIME = bool(re.match(r"^(hop's )?snorlax", v["cname"] or "", re.I)) and price <= 0.10
            KANDA_SABLEYE = (v["cname"] == 'Sableye' and str(v["cn"]).lstrip('0') == '60' and 'Delta' in (v.get('sn') or v['set_label'] or ''))
            LUGIA_NICKEL = bool(re.match(r"^lugia", v["cname"] or "", re.I)) and price <= 0.05
            if KANDA_SABLEYE and mk and price <= mk*1.06:
                ceil = round(mk*1.06,2); q = av; why = "Shinji Kanda Sableye: no limit"
            elif LUGIA_NICKEL:
                ceil = 0.05; q = av; why = "Lugia at 5 cents or under: buy every one"
            elif SNORLAX_DIME:
                ceil = 0.10; q = 4; why = "Snorlax at 10 cents or under (any card)"
            elif have == 0:
                ceil = round(mk * 1.05 + 1e-9, 2); q = 3 if regular else (2 if mk <= 10 else 1); why = "sold out/never stocked"
            elif regular and have < 16 and (v["s120"] > 0 or v["listed"]):
                ceil = round(mk * 0.75 + 1e-9, 2); q = 16 - have; why = "bulk restock"
            elif pat in ("poke_ball",) and have < 16:
                ceil = round(mk * 1.0 + 1e-9, 2); q = 16 - have; why = "Poke Ball target 16"
            elif pat == "master_ball" and have <= 3:
                ceil = round(mk * 1.0 + 1e-9, 2); q = 1; why = "Master Ball low"
            elif (not regular) and have <= 3:
                ceil = round(mk * 1.0 + 1e-9, 2); q = max(1, 4 - have) if mk <= 10 else 1; why = "low stock"
            elif fav and re.match(r"^(pikachu|mew|mewtwo)\b", v["cname"] or "", re.I) and mk <= 10:
                ceil = round(mk * 1.1 + 1e-9, 2); q = 2; why = "favorite (near market ok)"
            elif fav and price <= 0.75 * mk:
                ceil = round(mk * 0.75 + 1e-9, 2); q = 2; why = "favorite under market"
            if q <= 0:
                continue
            q = min(q, av)
            if price > ceil + 1e-9:
                report.append((pid, lab, v["printing"], have, f"{why}: seller ${price:.2f} > ceiling ${ceil:.2f} (mkt ${mk:.2f})", price, "skip")); continue
            jobs.append({"id": int(pid), "pr": v["printing"], "q": q, "ceil": ceil, "vid": v["vid"], "lab": lab})
            report.append((pid, lab, v["printing"], have, f"{why}: x{q} seller ${price:.2f} vs mkt ${mk:.2f} (ceil ${ceil:.2f})", price, "ADD"))

print("JOBS=" + json.dumps([{k: j[k] for k in ("id", "pr", "q", "ceil")} for j in jobs], separators=(",", ":")))
json.dump(jobs, open(BOUGHT_PATH + ".pending", "w"))
print(f"{len(rows)} rows -> {len(jobs)} to add")
for r in report:
    print(f"  [{r[6]:6}] {r[1]:36} {str(r[2])[:9]:9} have {str(r[3]):>3} | {r[4]}")
