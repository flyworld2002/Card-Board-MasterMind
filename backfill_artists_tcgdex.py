"""backfill_artists_tcgdex.py - second source for card_attributes.artist: TCGdex (api.tcgdex.net).

The Pokemon TCG API has no illustrator data yet for the newest sets (Mega Evolution, Perfect Order,
Surging Sparks, Shrouded Fable, ...). TCGdex does. For every card still missing an artist, look it up by
(set, card number) and fill it. Never overwrites an existing artist.

    python backfill_artists_tcgdex.py [--dry-run] [--set me3]
"""
import re, sys, time, argparse
from concurrent.futures import ThreadPoolExecutor
import requests
from db.connection import db_cursor

BASE = "https://api.tcgdex.net/v2/en"

def tcgdex_set_id(code):
    """DB set_code -> TCGdex set id: me3 -> me03, sv8pt5 -> sv08.5, zsv10pt5 -> sv10.5b (Black Bolt) ..."""
    c = code.lower()
    special = {"zsv10pt5": "sv10.5b", "rsv10pt5": "sv10.5w"}
    if c in special: return special[c]
    m = re.match(r"^([a-z]+)(\d+)(pt5)?$", c)
    if not m: return c
    pre, n, half = m.groups()
    n = n.zfill(2) if pre in ("sv", "me", "sm") else n
    return f"{pre}{n}" + (".5" if half else "")

def get(url):
    for a in range(3):
        try:
            r = requests.get(url, timeout=30)
            if r.status_code == 404: return None
            r.raise_for_status(); return r.json()
        except Exception:
            time.sleep(1.5)
    return None

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--dry-run", action="store_true"); ap.add_argument("--set"); a = ap.parse_args()
    filled = left = 0
    with db_cursor() as c:
        c.execute("""SELECT cs.set_code, cs.name, count(*) missing FROM card_master cm JOIN card_sets cs ON cs.id=cm.set_id
                     LEFT JOIN card_attributes ca ON ca.card_id=cm.id WHERE (ca.artist IS NULL OR ca.artist='')
                     GROUP BY cs.set_code, cs.name ORDER BY count(*) DESC""")
        sets = [r for r in c.fetchall() if not a.set or r["set_code"] == a.set]
        for s in sets:
            tid = tcgdex_set_id(s["set_code"])
            sj = get(f"{BASE}/sets/{tid}")
            if not sj:
                print(f"{s['name'][:30]:30} {s['set_code']:10} -> tcgdex '{tid}' not found; {s['missing']} left"); left += s["missing"]; continue
            idmap = {str(int(x["localId"])) if str(x["localId"]).isdigit() else str(x["localId"]): x["id"] for x in sj["cards"]}
            c.execute("""SELECT cm.id::text cid, cm.card_number, ca.id::text aid FROM card_master cm JOIN card_sets cs ON cs.id=cm.set_id
                         LEFT JOIN card_attributes ca ON ca.card_id=cm.id WHERE cs.set_code=%s AND (ca.artist IS NULL OR ca.artist='')""", (s["set_code"],))
            rows = c.fetchall()
            def num(n):
                n = (n or "").split("/")[0].strip()
                return str(int(n)) if n.isdigit() else n
            todo = [(r, idmap.get(num(r["card_number"]))) for r in rows]
            with ThreadPoolExecutor(8) as ex:
                res = list(ex.map(lambda t: (get(f"{BASE}/cards/{t[1]}") or {}).get("illustrator") if t[1] else None, todo))
            n_ok = 0
            for (r, _), name in zip(todo, res):
                if not name: continue
                n_ok += 1
                if a.dry_run: continue
                if r["aid"]: c.execute("UPDATE card_attributes SET artist=%s WHERE id=%s::uuid", (name, r["aid"]))
                else: c.execute("INSERT INTO card_attributes (card_id, artist) VALUES (%s::uuid, %s)", (r["cid"], name))
            filled += n_ok; left += len(rows) - n_ok
            print(f"{s['name'][:30]:30} {s['set_code']:10} (tcgdex {tid}) missing {len(rows):>4} -> filled {n_ok:>4}, left {len(rows)-n_ok}", flush=True)
    print(f"TOTAL filled {filled}{' (dry run)' if a.dry_run else ''}; still without artist {left}")

if __name__ == "__main__":
    main()
