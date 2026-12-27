"""Rename scan files on this PC after their cards were sent to staging:

    PRE 059 Umbreon - Reverse Holo Poke Ball - NM - 0037.jpeg      (0037 = place in the stack)

card_scans.file_name keeps the scanner's own name; only file_path follows the rename. Test stacks and the sample folders are never touched.
"""
import re
from pathlib import Path

from db.connection import db_cursor

SCANS_DIR = Path(__file__).resolve().parent.parent.parent / "card-scans"
KEEP = {"samples", "test100"}          # folders whose file names other files depend on
SHORT = {"Near Mint": "NM", "Lightly Played": "LP", "Moderately Played": "MP", "Heavily Played": "HP", "Damaged": "DMG"}
AXES = {"foil_type": "foil_types", "foil_pattern": "foil_patterns", "texture": "textures", "material": "materials",
        "size": "sizes", "stamp_type": "stamp_types", "source_type": "source_types"}


def scan_file_name(set_code, number, name, finish, condition, position, suffix):
    text = f"{set_code} {number} {name} - {finish or 'Standard'} - {SHORT.get(condition, condition)} - {position:04d}"
    text = re.sub(r"\s+", " ", re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", text)).strip()
    return text + suffix.lower()


def rename_sent_scans(batch_id: str, folder: Path = SCANS_DIR) -> dict:
    """Safe to run again: files that already have the right name are left alone."""
    labels = ", ".join(f"(SELECT display_name FROM {t} WHERE code = v.{a})" for a, t in AXES.items())
    with db_cursor() as cur:
        cur.execute(f"""
            SELECT s.id::text AS id, s.file_path, s.position, s.condition, m.name, m.card_number,
                   coalesce(t.on_card_code, CASE WHEN f.set_id = m.set_id THEN s.found_set END, t.name) AS set_code, concat_ws(' ', {labels}) AS finish
            FROM card_scans s JOIN card_master m ON m.id = s.card_id JOIN card_sets t ON t.id = m.set_id JOIN card_variants v ON v.id = s.variant_id
                 LEFT JOIN card_master f ON f.id = s.found_card_id      -- the program knows the printed code of its set
            WHERE s.batch_id = %s AND s.status = 'sent' AND NOT s.is_test ORDER BY s.position""", (batch_id,))
        rows = [dict(r) for r in cur.fetchall()]
    base, renamed, problems = folder.resolve(), 0, []
    for r in rows:
        old = (base / r["file_path"]).resolve()
        if not old.is_relative_to(base) or old.relative_to(base).parts[0].lower() in KEEP:
            continue
        new = old.with_name(scan_file_name(r["set_code"], r["card_number"].split("/")[0].zfill(3), r["name"], r["finish"],
                                           r["condition"], r["position"], old.suffix))
        if new.name == old.name:
            continue
        if new.exists():
            problems.append(f"scan {r['position']}: another file is already called {new.name}")
            continue
        moved = False
        try:
            old.rename(new)
            moved = True
            with db_cursor() as cur:
                cur.execute("UPDATE card_scans SET file_path = %s WHERE id = %s", (new.relative_to(base).as_posix(), r["id"]))
            renamed += 1
        except Exception as e:
            if moved:
                new.rename(old)         # the database did not learn the new name
            problems.append(f"scan {r['position']}: {e}")
    return {"renamed": renamed, "problems": problems}
