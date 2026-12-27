"""
importer/tcg_refunds.py
What got refunded, read from the "Order Refund" message-thread pages Grok saves ("do unread").

The thread page's Details section has a Refund box:
    Partial Refund on December 21, 2026 for $5.16
    Seller Note: dents in charc and different gengar
    Product | Qty | Amount
    Pokemon - ME: Mega Evolution Promo - Charcadet - 022 - Near Mint Holofoil | - | $2.98
Each box becomes one row in tcg_order_refund_details (order, date, amount, note, items). The Incoming page shows
those cards, and its "refunded $X" link opens a cleaned copy of the saved thread page (refund_page_html below).
"""

import datetime as dt
import json
import os
import re

from bs4 import BeautifulSoup

from db.connection import db_cursor

DEFAULT_INBOX = os.getenv("TCG_ORDERS_INBOX", r"C:\Users\Fei\Dropbox\tcg_orders\inbox")
ORDER_RE = r"[A-F0-9]{8}-[A-F0-9]{6}-[A-F0-9]{5}"
HEAD_RE = re.compile(r"(Partial|Full)?\s*Refund\s+on\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})\s+for\s+\$([\d,]+\.\d{2})", re.I)
THREAD_FILE_RE = re.compile(rf"^thread_({ORDER_RE})_(\d+)_(\d{{8}})_(\d{{4}})\.html$")


def _money(s):
    m = re.search(r"\$\s*([\d,]+\.\d{2})", s or "")
    return float(m.group(1).replace(",", "")) if m else None


def _text(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def parse_refunds(html: str) -> list[dict]:
    """Every Refund box on a thread page -> {date, amount, kind, note, items:[{product, name, qty, amount}]}."""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for node in soup.find_all(string=HEAD_RE):
        m = HEAD_RE.search(node)
        head = node.parent
        box = head.parent if head is not None else None
        if box is None:
            continue
        try:
            date = dt.datetime.strptime(re.sub(r"\s+", " ", m.group(2)), "%B %d, %Y").date()
        except ValueError:
            continue
        note = ""
        for tr in box.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) >= 2 and "seller note" in _text(tds[0]).lower():
                note = _text(tds[1])
        items = []
        for tbl in box.find_all("table"):
            first = tbl.find("tr")
            hdr = [_text(c).lower() for c in (first.find_all(["th", "td"]) if first else [])]
            if hdr[:3] != ["product", "qty", "amount"]:
                continue
            for tr in tbl.find_all("tr")[1:]:
                tds = [_text(c) for c in tr.find_all(["td", "th"])]
                if len(tds) < 3:
                    continue
                parts = [p.strip() for p in tds[0].split(" - ")]
                name = " - ".join(parts[2:-1]) if len(parts) >= 4 else (parts[-2] if len(parts) >= 2 else tds[0])
                cond = parts[-1] if parts else ""
                q = re.search(r"\d+", tds[1])
                items.append({"product": tds[0], "name": name, "set": parts[1] if len(parts) > 1 else "", "condition": cond,
                              "qty": int(q.group(0)) if q else None, "amount": _money(tds[2])})
        out.append({"date": date, "amount": float(m.group(3).replace(",", "")), "kind": (m.group(1) or "").strip().lower() or None,
                    "note": note or None, "items": items})
    return out


def ingest_refund_details(path: str, dry_run: bool = False) -> dict:
    """One saved thread page -> tcg_order_refund_details rows (upsert by order + date + amount; newest capture wins)."""
    name = os.path.basename(path)
    m = THREAD_FILE_RE.match(name)
    if not m:
        return {"found": 0}
    order = m.group(1)
    with open(path, encoding="utf-8", errors="replace") as fh:
        refunds = parse_refunds(fh.read())
    if dry_run or not refunds:
        return {"found": len(refunds)}
    captured = dt.datetime.strptime(m.group(3) + m.group(4), "%Y%m%d%H%M")
    with db_cursor() as cur:
        cur.execute("SELECT 1 FROM tcg_orders WHERE order_number = %s", (order,))
        if not cur.fetchone():
            return {"found": len(refunds), "saved": 0, "note": "order not tracked"}
        for r in refunds:
            cur.execute("""INSERT INTO tcg_order_refund_details (order_number, refund_date, amount, kind, note, items, source_file, captured_at)
                           VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                           ON CONFLICT (order_number, refund_date, amount) DO UPDATE SET
                               kind = EXCLUDED.kind, note = EXCLUDED.note, items = EXCLUDED.items,
                               source_file = EXCLUDED.source_file, captured_at = EXCLUDED.captured_at
                           WHERE tcg_order_refund_details.captured_at <= EXCLUDED.captured_at""",
                        (order, r["date"], r["amount"], r["kind"], r["note"], json.dumps(r["items"]), name, captured))
    return {"found": len(refunds), "saved": len(refunds)}


def backfill(inbox: str = DEFAULT_INBOX, dry_run: bool = False) -> dict:
    """Read every thread page already in the inbox (oldest first, so the newest capture wins)."""
    files = sorted((os.path.join(inbox, f) for f in os.listdir(inbox) if THREAD_FILE_RE.match(f)), key=os.path.getmtime)
    tot = {"files": len(files), "with_refund": 0, "refunds": 0}
    for f in files:
        st = ingest_refund_details(f, dry_run)
        if st.get("found"):
            tot["with_refund"] += 1
            tot["refunds"] += st["found"]
    return tot


class RefundPageError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def clean_html(el) -> str:
    """Remove everything that could run code or call out: scripts, frames, forms, handlers, javascript: links."""
    for t in el.find_all("form"):               # ASP.NET pages wrap the whole thread in a form: keep what is inside, drop the form itself
        t.unwrap()
    for t in el.find_all(["script", "iframe", "object", "embed", "link", "style", "base", "meta", "noscript", "button", "input", "select", "textarea"]):
        t.decompose()
    for t in el.find_all(True):
        for a in list(t.attrs):
            if a.lower().startswith("on") or a.lower() in ("style", "srcdoc"):
                del t.attrs[a]
        for a in ("href", "src"):
            v = t.get(a)
            if v is None:
                continue
            v = v.strip()
            if re.match(r"(?i)\s*(javascript|data|vbscript):", v):
                del t.attrs[a]
            elif v.startswith("//"):
                t[a] = "https:" + v
            elif v.startswith("/"):
                t[a] = "https://www.tcgplayer.com" + v
        if t.name == "a" and t.get("href"):
            t["target"], t["rel"] = "_blank", "noopener noreferrer"
    return str(el)


_CSS = """
body{font-family:Arial,Helvetica,sans-serif;margin:0;background:#f4f4f4;color:#222;font-size:14px}
.cbm-bar{background:#222;color:#fff;padding:10px 16px;font-size:13px}.cbm-bar b{color:#ffcf66}
.cbm-wrap{max-width:1000px;margin:14px auto;padding:12px 16px;background:#fff}
table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:5px 8px;text-align:left;vertical-align:top}
.messageCenterTitle{font-weight:bold;margin-top:14px;font-size:16px}a{color:#0b5cad}
"""


def refund_page_html(order_number: str, inbox: str = DEFAULT_INBOX) -> str:
    """The saved Order Refund thread page for one order, cleaned and standalone (scripts removed + a CSP that forbids them)."""
    order_number = (order_number or "").strip().upper()
    if not re.fullmatch(ORDER_RE, order_number):
        raise RefundPageError(400, "not an order number")
    with db_cursor() as cur:
        cur.execute("""SELECT d.source_file, o.seller FROM tcg_order_refund_details d JOIN tcg_orders o ON o.order_number = d.order_number
                       WHERE d.order_number = %s ORDER BY d.captured_at DESC LIMIT 1""", (order_number,))
        row = cur.fetchone()
    if not row:
        raise RefundPageError(404, "No saved refund page for this order yet (Grok has not saved its Order Refund message).")
    base = os.path.realpath(inbox)
    path = os.path.realpath(os.path.join(base, os.path.basename(row["source_file"])))      # never leaves the inbox folder
    if os.path.dirname(path) != base or not os.path.isfile(path):
        raise RefundPageError(404, f"The saved file {os.path.basename(row['source_file'])} is no longer in the Dropbox folder.")
    with open(path, encoding="utf-8", errors="replace") as fh:
        soup = BeautifulSoup(fh.read(), "html.parser")
    best = None
    for tag in soup.find_all(True):                         # the smallest block that holds both the thread and the refund box
        t = tag.get_text(" ", strip=True)
        if "Order Number" in t and HEAD_RE.search(t) and (best is None or len(t) < len(best.get_text(" ", strip=True))):
            best = tag
    if best is None:
        raise RefundPageError(404, "The saved page no longer contains the refund details.")
    seen = dt.datetime.fromtimestamp(os.path.getmtime(path)).strftime("%b %d, %Y %I:%M %p")
    csp = "default-src 'none'; img-src https: data:; style-src 'unsafe-inline'; font-src https: data:"
    bar = (f"<div class='cbm-bar'>Saved refund page for order <b>{order_number}</b> ({row['seller'] or ''}) &middot; "
           f"from {os.path.basename(path)}, saved {seen}. This is what TCGplayer showed then, not the live page.</div>")
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>Refund {order_number}</title>"
            f"<meta http-equiv='Content-Security-Policy' content=\"{csp}\"><style>{_CSS}</style></head>"
            f"<body>{bar}<div class='cbm-wrap'>{clean_html(best)}</div></body></html>")
