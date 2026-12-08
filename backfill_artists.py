"""backfill_artists.py - fill card_attributes.artist from the Pokemon TCG API (api.pokemontcg.io).

For every set that has cards with an external_id but no artist, fetch the set's cards from the API
(select=id,artist) and write the artist where the API has one. Never overwrites an existing artist.
Cards without external_id (promos etc.) and sets the API has no artist data for yet (e.g. Perfect Order)
are reported and left alone; re-run later.

    python backfill_artists.py [--dry-run] [--set me6]
"""
import sys, time, argparse
import requests
from utils.pokemon_api import BASE_URL, _headers
from db.connection import db_cursor

def fetch_set(code):
    out, page = {}, 1
    while True:
        for attempt in range(3):
            try:
                r = requests.get(BASE_URL + "/cards", params={"q": f"set.id:{code}", "pageSize": 250, "page": page, "select": "id,artist"}, headers=_headers(), timeout=90)
                r.raise_for_status(); break
            except Exception as e:
                if attempt == 2: raise
                time.sleep(3)
        data = r.json()
        for c in data["data"]:
            if c.get("artist"): out[c["id"]] = c["artist"]
        if page * 250 >= data.get("totalCount", 0): break
        page += 1
    return out

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--dry-run", action="store_true"); ap.add_argument("--set"); a = ap.parse_args()
    tot_upd = tot_miss = 0
    with db_cursor() as c:
        c.execute("""SELECT cs.set_code, cs.name, count(*) missing FROM card_master cm JOIN card_sets cs ON cs.id=cm.set_id
                     LEFT JOIN card_attributes ca ON ca.card_id=cm.id
                     WHERE cm.external_id IS NOT NULL AND (ca.artist IS NULL OR ca.artist='')
                     GROUP BY cs.set_code, cs.name ORDER BY count(*) DESC""")
        sets = [r for r in c.fetchall() if not a.set or r["set_code"] == a.set]
        for s in sets:
            try: art = fetch_set(s["set_code"])
            except Exception as e:
                print(f"{s['name'][:30]:30} {s['set_code']:10} API error: {str(e)[:60]}"); continue
            c.execute("""SELECT cm.id::text cid, cm.external_id, ca.id::text aid FROM card_master cm JOIN card_sets cs ON cs.id=cm.set_id
                         LEFT JOIN card_attributes ca ON ca.card_id=cm.id
                         WHERE cs.set_code=%s AND cm.external_id IS NOT NULL AND (ca.artist IS NULL OR ca.artist='')""", (s["set_code"],))
            rows = c.fetchall(); upd = 0
            for r in rows:
                name = art.get(r["external_id"])
                if not name: continue
                upd += 1
                if a.dry_run: continue
                if r["aid"]: c.execute("UPDATE card_attributes SET artist=%s WHERE id=%s::uuid", (name, r["aid"]))
                else: c.execute("INSERT INTO card_attributes (card_id, artist) VALUES (%s::uuid, %s)", (r["cid"], name))
            tot_upd += upd; tot_miss += len(rows) - upd
            print(f"{s['name'][:30]:30} {s['set_code']:10} missing {len(rows):>4} -> filled {upd:>4}, API has no artist for {len(rows)-upd}")
    print(f"TOTAL filled {tot_upd}{' (dry run)' if a.dry_run else ''}; still without artist {tot_miss}")

if __name__ == "__main__":
    main()
