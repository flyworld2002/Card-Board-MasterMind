r"""
picking_api.py — tiny local HTTP endpoint so the web frontend can
trigger live eBay actions (picking pull, price/qty pushes, market price
refresh jobs) from the browser.

Runs on the always-on Windows desktop. As of 2026-08, reachable over
Tailscale (not just the home LAN) at the desktop's stable Tailscale
hostname, and served over HTTPS using a Tailscale-issued cert — the
frontend itself is now hosted on Cloudflare Pages over HTTPS
(https://card-board-mastermind-webinvmanagement.pages.dev), and browsers
block an HTTPS page from calling a plain-HTTP endpoint (mixed content),
so this can no longer serve plain HTTP. The frontend calls it with a
shared-secret header; each endpoint runs the corresponding importer
function and returns a summary — this service never serves card data
itself, everything else still goes through Supabase directly.
Exception: the Scans page's pictures (scan files stay on this PC).

.env additions:
    PICKING_API_TOKEN=<any long random string>   # required
    PICKING_API_PORT=8765                        # optional, default 8765
    PICKING_API_SSL_CERTFILE=<path to .crt>      # optional, only used by
    PICKING_API_SSL_KEYFILE=<path to .key>       # `python picking_api.py` directly —
                                                  # the real scheduled-task launch
                                                  # (run_picking_api.bat) passes
                                                  # --ssl-certfile/--ssl-keyfile on
                                                  # the uvicorn command line instead.

Run (from the project root, same venv as main.py):
    uvicorn picking_api:app --host 0.0.0.0 --port 8765 \
        --ssl-certfile desktop-tu1m2fc.tail2c58d7.ts.net.crt \
        --ssl-keyfile desktop-tu1m2fc.tail2c58d7.ts.net.key

Windows one-time setup:
  1. Add PICKING_API_TOKEN to the desktop's .env (generate one, e.g.:
       python -c "import secrets; print(secrets.token_urlsafe(32))"
     — the SAME value goes into the frontend's PICKING_API_TOKEN config).
  2. Firewall rule (admin PowerShell):
       netsh advfirewall firewall add rule name="CBM Picking API" dir=in action=allow protocol=TCP localport=8765
  3. Auto-start on logon — run_picking_api.bat + Task Scheduler:
       schtasks /create /tn "CBMPickingAPI" /tr "C:\path\to\run_picking_api.bat" /sc onlogon /ru "%USERNAME%"
  4. Install Tailscale on the desktop (`winget install Tailscale.Tailscale`),
     log in, enable "HTTPS Certificates" for the tailnet at
     https://login.tailscale.com/admin/dns, then provision the cert:
       tailscale cert desktop-tu1m2fc.tail2c58d7.ts.net
     Re-run that command to renew if the cert ever expires (Tailscale
     auto-renews in the background while tailscaled is running, so this
     should rarely be needed by hand). NEVER commit the resulting .crt/.key
     files — *.crt and *.key are gitignored project-wide for this reason.

Security model: shared-secret header over HTTPS on a private Tailscale
network (not the public internet) — only devices logged into this
specific tailnet can even reach the hostname at all. The endpoints do
real writes now (price/qty pushes, market price refresh), so this is a
step up from the original "read-only refresh" threat model the shared-
secret-only design first assumed — worth keeping in mind if more
destructive actions get added later.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from uuid import UUID

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from importer.ebay_picking import pull_picking
from importer.ebay_pushprices import (
    stage_card_picture,
    stage_nav_image, pull_live_listing_state,
)
# Push (prices and quantities), Balance Qty, the photo push and adding/removing one card use eBay's new Listing API
# since 2026-12-26. To go back: import these six from importer.ebay_pushprices.
from importer.ebay_push_new import (
    push_prices,
    revise_single_variation_qty, revise_multiple_variation_qty, push_card_photo_live,
    push_card as push_single_card_live, remove_card as remove_single_card_live,
    push_missing_photos,
)
# Creating a listing too. To go back: git show 71389f0:picking_api.py (import, create_listing_endpoint).
from importer.ebay_create_new import create_listing, settle_unfinished
from importer.ebay_create_listing import (
    list_business_policies, clone_listing_metadata, set_manual_listing_metadata,
    preview_new_listing, ALL_METADATA_FIELDS,
)
# Push metadata live and Push description too. To go back: git show 3afb7cf:picking_api.py (imports).
from importer.ebay_revise_new import revise_listing_metadata, sync_description
from importer.ebay_descriptions import (
    preview_description, list_description_sections,
    list_description_sections_full, create_description_section,
    update_description_section, delete_description_section,
)
from importer.job_runner import start_job, get_job, list_jobs
from importer.market_price_refresh import refresh_market_prices
from importer.excel_staging import import_from_excel
from importer.tcgplayer_html import import_from_html
from importer.card_photos import list_card_photos, create_card_photo, assign_card_photo
from importer.scan_files import rename_sent_scans

load_dotenv()

API_TOKEN = os.getenv("PICKING_API_TOKEN")
if not API_TOKEN:
    raise EnvironmentError("PICKING_API_TOKEN missing from .env — refusing to start without auth.")

app = FastAPI(title="CBM Picking API", docs_url=None, redoc_url=None)

# The SPA is served from a different origin (Supabase-hosted / file / dev
# server), so the browser needs CORS clearance to call this. Origins are
# not a security boundary here — the token header is — so allow all.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST"],
    allow_headers=["x-picking-token", "content-type"],
)

# One pull at a time. If a second refresh arrives while one is running,
# it waits for the lock and then runs — by that point it's a cheap,
# nearly-instant re-pull, and both callers get a complete fresh snapshot.
_pull_lock = threading.Lock()

# Everything that changes a live listing takes turns (one shared lock since
# 2026-12-26): the new-API functions read the listing back after a change and
# stop when anything else on it changed, so another button changing the same
# listing in those seconds would look like a mistake.
_change_listing_lock = threading.Lock()
_push_prices_lock = _change_listing_lock
_push_card_lock = _change_listing_lock
_remove_card_lock = _change_listing_lock
_push_card_photo_lock = _change_listing_lock
_revise_qty_lock = _change_listing_lock
_revise_metadata_lock = _change_listing_lock

# Own lock — staging a picture (an EPS upload) shouldn't
# queue behind any of the other actions.
_stage_picture_lock = threading.Lock()

# Own lock, same reasoning — a nav-image EPS upload is unrelated to
# per-card picture staging and shouldn't queue behind it.
_stage_nav_image_lock = threading.Lock()

# Creating a brand-new listing is its own action and touches no other
# listing — own lock.
_create_listing_lock = threading.Lock()


class PushPricesRequest(BaseModel):
    listing_id: str
    account_num: int = 1
    dry_run: bool = False


class PushCardRequest(BaseModel):
    row_id: str
    account_num: int = 1
    dry_run: bool = False


class RemoveCardRequest(BaseModel):
    row_id: str
    account_num: int = 1
    dry_run: bool = False


class StagePictureRequest(BaseModel):
    row_id: str
    image_url: str
    account_num: int = 1


class StageNavImageRequest(BaseModel):
    template_id: str
    image_url: str
    account_num: int = 1


class CardPhotoDetailInput(BaseModel):
    source_url: str
    label: str | None = None


class CreateCardPhotoRequest(BaseModel):
    variant_id: str
    front_source_url: str
    label: str | None = None
    additional: list[CardPhotoDetailInput] = []
    source_finish_kind: str | None = None
    account_num: int = 1


class AssignCardPhotoRequest(BaseModel):
    row_id: str
    card_photo_id: str


class PushCardPhotoRequest(BaseModel):
    row_id: str
    account_num: int = 1
    dry_run: bool = False


class ReviseQtyRequest(BaseModel):
    platform_listing_id: str
    new_qty: int
    new_price: float | None = None
    account_num: int = 1
    dry_run: bool = False


class ReviseQtyBatchItem(BaseModel):
    platform_listing_id: str
    new_qty: int
    new_price: float | None = None


class ReviseQtyBatchRequest(BaseModel):
    listing_id: str
    changes: list[ReviseQtyBatchItem]
    account_num: int = 1
    dry_run: bool = False


class PullLiveListingRequest(BaseModel):
    listing_id: str
    account_num: int = 1


class MarketPriceRefreshRequest(BaseModel):
    set_name: str | None = None
    card_id: str | None = None


class CloneListingMetadataRequest(BaseModel):
    template_id: str
    source_listing_id: str
    account_num: int = 1


class SetListingMetadataRequest(BaseModel):
    template_id: str
    category_id: str | None = None
    title: str | None = None
    description_html: str | None = None
    item_location: str | None = None
    item_country: str | None = None
    item_postal_code: str | None = None
    listing_duration: str | None = None
    condition_id: str | None = None
    payment_policy_id: str | None = None
    return_policy_id: str | None = None
    shipping_policy_id: str | None = None
    sku: str | None = None
    condition_descriptor_value: str | None = None
    item_specifics: dict | None = None


class ReviseListingMetadataRequest(BaseModel):
    template_id: str
    account_num: int = 1
    dry_run: bool = False
    category_id: str | None = None
    title: str | None = None
    description_html: str | None = None
    item_location: str | None = None
    item_country: str | None = None
    item_postal_code: str | None = None
    listing_duration: str | None = None
    condition_id: str | None = None
    payment_policy_id: str | None = None
    return_policy_id: str | None = None
    shipping_policy_id: str | None = None
    sku: str | None = None
    condition_descriptor_value: str | None = None
    item_specifics: dict | None = None


class CreateListingRequest(BaseModel):
    template_id: str
    account_num: int = 1
    dry_run: bool = False


class DescriptionPreviewRequest(BaseModel):
    description_html: str | None = None  # draft from the textarea; falls back to the stored source


class DescriptionSyncRequest(BaseModel):
    account_num: int = 1
    dry_run: bool = False


class DescriptionSectionCreateRequest(BaseModel):
    key: str
    label: str
    kind: str = "static"
    html: str | None = None
    sort_order: int = 0
    repeat_rule: str | None = None
    layout: str | None = None
    item_template_html: str | None = None
    item_template_current_html: str | None = None
    title: str | None = None
    subtitle: str | None = None


class DescriptionSectionUpdateRequest(BaseModel):
    key: str | None = None
    label: str | None = None
    html: str | None = None
    kind: str | None = None
    sort_order: int | None = None
    repeat_rule: str | None = None
    layout: str | None = None
    item_template_html: str | None = None
    item_template_current_html: str | None = None
    title: str | None = None
    subtitle: str | None = None


# ── TCGplayer seller messages (see docs/plans/tcg-seller-messages.md) ─────────
# Each button runs the matching main.py command in its own process, so a later change to the
# importer code takes effect without restarting this service. One at a time: a second click while
# one is running gets a 409 ("busy") instead of piling up.
_tcg_msg_lock = threading.Lock()
_REPO_DIR = Path(__file__).resolve().parent


def _run_main_command(flag: str, summary_prefix: str, timeout: int = 420) -> dict:
    if not _tcg_msg_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="another message sync is running, try again in a minute")
    try:
        env = dict(os.environ, PYTHONUTF8="1")
        try:
            proc = subprocess.run([sys.executable, "main.py", flag], cwd=str(_REPO_DIR), env=env,
                                  capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail=f"{flag} took longer than {timeout} s")
        lines = (proc.stdout or "").splitlines()
        summary = None
        for line in reversed(lines):
            if line.startswith(summary_prefix + " "):
                summary = json.loads(line[len(summary_prefix) + 1:])
                break
        if proc.returncode != 0 or summary is None:
            tail = "\n".join((lines + (proc.stderr or "").splitlines())[-8:])
            raise HTTPException(status_code=502, detail=f"{flag} failed (exit {proc.returncode}): {tail[-600:]}")
        return {"ok": True, "summary": summary, "log_tail": lines[-12:]}
    finally:
        _tcg_msg_lock.release()


@app.post("/api/tcg/messages/sync")
def tcg_messages_sync(x_picking_token: str = Header(default="")):
    """Read whatever Grok saved in the Dropbox inbox (orders, message pages) and rewrite follow_up.txt."""
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    return _run_main_command("--tcg-orders-process", "SYNC_SUMMARY")


@app.post("/api/tcg/messages/export")
def tcg_messages_export(x_picking_token: str = Header(default="")):
    """Write approved seller messages to the Dropbox outbox for Grok to send."""
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    return _run_main_command("--tcg-messages-export", "EXPORT_SUMMARY")


@app.post("/api/picking/refresh")
def refresh(x_picking_token: str = Header(default="")):
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    with _pull_lock:
        try:
            summary = pull_picking(quiet=True)
        except Exception as e:
            # Surface the real reason to the frontend banner instead of a bare 500.
            raise HTTPException(status_code=502, detail=f"pull failed: {e}")

    return summary


@app.post("/api/push-prices")
def push_prices_endpoint(body: PushPricesRequest, x_picking_token: str = Header(default="")):
    """
    Listing Pricing System (docs/plans/listing-pricing-system.md) push
    endpoint — same auth as /api/picking/refresh. Resolution always comes
    from the resolve_listing_prices() Postgres RPC; this endpoint just
    triggers the CLI's push_prices(), which diffs against pushed_*
    columns and sends only the changed variations.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    with _push_prices_lock:
        try:
            summary = push_prices(listing_id=body.listing_id, account_num=body.account_num,
                                   dry_run=body.dry_run, quiet=True)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"push failed: {e}")

    return summary


@app.post("/api/push-card")
def push_card_endpoint(body: PushCardRequest, x_picking_token: str = Header(default="")):
    """
    Pushes ONE queued roster row (listing_card_assignments.id) live as a
    brand-new variation on its listing — does not touch any other
    variation's price/qty. Same auth as /api/push-prices, separate lock.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    with _push_card_lock:
        try:
            result = push_single_card_live(row_id=body.row_id, account_num=body.account_num,
                                            dry_run=body.dry_run, quiet=True)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"push failed: {e}")

    return result


@app.post("/api/remove-card")
def remove_card_endpoint(body: RemoveCardRequest, x_picking_token: str = Header(default="")):
    """
    Pulls ONE active roster row's variation off its live listing — the
    reverse of /api/push-card. Roster row goes back to 'queued', not
    deleted. Same auth as the other push/remove endpoints, own lock.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    with _remove_card_lock:
        try:
            result = remove_single_card_live(row_id=body.row_id, account_num=body.account_num,
                                              dry_run=body.dry_run, quiet=True)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"remove failed: {e}")

    return result


@app.post("/api/stage-card-picture")
def stage_card_picture_endpoint(body: StagePictureRequest, x_picking_token: str = Header(default="")):
    """
    Uploads body.image_url to eBay's own hosting (EPS) right now and
    stages the resulting URL on a QUEUED roster row — attached
    automatically the next time that row actually gets pushed live.
    No R2/card_master involvement — this only ever touches eBay's own
    image hosting. Same auth as the other endpoints, own lock.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    with _stage_picture_lock:
        try:
            result = stage_card_picture(row_id=body.row_id, source_url=body.image_url,
                                         account_num=body.account_num, quiet=True)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"picture upload failed: {e}")

    return result


@app.post("/api/stage-card-picture-file")
async def stage_card_picture_file_endpoint(
    row_id: str = Form(...),
    account_num: int = Form(1),
    file: UploadFile = File(...),
    x_picking_token: str = Header(default=""),
):
    """
    Same as /api/stage-card-picture but for a directly-uploaded local
    file instead of a URL — a separate route because FastAPI can't mix a
    JSON body with multipart Form/File params on one endpoint. Uploads
    file bytes straight to EPS, no download step.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    image_bytes = await file.read()

    with _stage_picture_lock:
        try:
            result = stage_card_picture(row_id=row_id, image_bytes=image_bytes,
                                         filename=file.filename or "card.jpg",
                                         account_num=account_num, quiet=True)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"picture upload failed: {e}")

    return result


@app.get("/api/tcg/refund-html/{order_number}")
def tcg_refund_html_endpoint(order_number: str, x_picking_token: str = Header(default="")):
    """
    The saved "Order Refund" message page for one order (what got refunded, the seller's note), cleaned the same way
    as the order page: scripts removed and a Content-Security-Policy that forbids them. Reads only the TCGplayer inbox folder.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    from fastapi.responses import HTMLResponse
    from importer.tcg_refunds import refund_page_html, RefundPageError
    try:
        html = refund_page_html(order_number)
    except RefundPageError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    return HTMLResponse(html, headers={
        "Content-Security-Policy": "default-src 'none'; img-src https: data:; style-src 'unsafe-inline'; font-src https: data:; sandbox",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


@app.get("/api/tcg/order-html/{order_number}")
def tcg_order_html_endpoint(order_number: str, x_picking_token: str = Header(default="")):
    """
    The saved TCGplayer page block for one order (from the Dropbox copy Grok saved), cleaned so it is safe to show:
    scripts removed and a Content-Security-Policy that forbids them. Only order files inside the TCGplayer inbox
    folder are ever read; the Incoming page opens this from its "refunded" link.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    from fastapi.responses import HTMLResponse
    from importer.tcg_orders import order_html, OrderHtmlError
    try:
        html = order_html(order_number)
    except OrderHtmlError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    return HTMLResponse(html, headers={
        "Content-Security-Policy": "default-src 'none'; img-src https: data:; style-src 'unsafe-inline'; font-src https: data:; sandbox",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


@app.get("/api/card-photos/{variant_id}")
def list_card_photos_endpoint(variant_id: str, x_picking_token: str = Header(default="")):
    """
    Every existing photo group for one card_variants row (migration 041) —
    what the "Manage photos" modal offers to reuse instead of uploading
    again. Pure read, no lock needed.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    return {"variant_id": variant_id, "photos": list_card_photos(variant_id)}


@app.post("/api/card-photos")
def create_card_photo_endpoint(body: CreateCardPhotoRequest, x_picking_token: str = Header(default="")):
    """
    Uploads the front photo (+ every photo in body.additional) to EPS and
    creates a new card_photos group — same "shouldn't queue behind other
    actions" reasoning as /api/stage-card-picture, reuses its lock since
    this is the same class of action (an EPS upload).
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    with _stage_picture_lock:
        result = create_card_photo(
            variant_id=body.variant_id,
            front_source_url=body.front_source_url,
            label=body.label,
            additional=[{"source_url": d.source_url, "label": d.label} for d in body.additional],
            source_finish_kind=body.source_finish_kind,
            account_num=body.account_num,
        )
    if not result.get("created"):
        raise HTTPException(status_code=502, detail=result.get("error", "photo group creation failed"))
    return result


@app.post("/api/card-photos-file")
async def create_card_photo_file_endpoint(
    variant_id: str = Form(...),
    label: str = Form(None),
    source_finish_kind: str = Form(None),
    account_num: int = Form(1),
    front_url: str = Form(None),
    front_file: UploadFile = File(None),
    additional_urls: list[str] = Form([]),
    additional_url_labels: list[str] = Form([]),
    additional_files: list[UploadFile] = File([]),
    additional_file_labels: list[str] = Form([]),
    x_picking_token: str = Header(default=""),
):
    """
    Same as /api/card-photos but for direct file uploads (mirrors the
    /api/stage-card-picture vs /api/stage-card-picture-file split, for
    the same reason — FastAPI can't mix a JSON body with multipart
    Form/File params on one endpoint). Used whenever ANY photo in the
    group is an uploaded file rather than a URL — front and every
    additional photo can each independently be a URL or a file.
    additional_urls/additional_files are two separate parallel-labeled
    lists (this endpoint's multipart shape can't preserve one interleaved
    UI row order across File and Form fields), concatenated URLs-then-
    files into card_photo_details — sort_order isn't otherwise meaningful
    beyond "front first, extras after."
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    if not front_url and front_file is None:
        raise HTTPException(status_code=400, detail="must provide front_url or front_file")

    front_bytes = await front_file.read() if front_file is not None else None
    front_filename = front_file.filename if front_file is not None else None

    additional = []
    for i, url in enumerate(additional_urls):
        additional.append({
            "source_url": url,
            "label": additional_url_labels[i] if i < len(additional_url_labels) else None,
        })
    for i, f in enumerate(additional_files):
        additional.append({
            "image_bytes": await f.read(),
            "filename": f.filename,
            "label": additional_file_labels[i] if i < len(additional_file_labels) else None,
        })

    with _stage_picture_lock:
        result = create_card_photo(
            variant_id=variant_id,
            front_source_url=front_url,
            front_bytes=front_bytes,
            front_filename=front_filename,
            label=label,
            additional=additional,
            source_finish_kind=source_finish_kind,
            account_num=account_num,
        )
    if not result.get("created"):
        raise HTTPException(status_code=502, detail=result.get("error", "photo group creation failed"))
    return result


@app.post("/api/assign-card-photo")
def assign_card_photo_endpoint(body: AssignCardPhotoRequest, x_picking_token: str = Header(default="")):
    """
    Points a queued roster row at an existing card_photos group — no EPS
    call at all, so no lock needed (a plain, fast single-row update)."""
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    result = assign_card_photo(row_id=body.row_id, card_photo_id=body.card_photo_id)
    if not result.get("assigned"):
        raise HTTPException(status_code=400, detail=result.get("error", "assignment failed"))
    return result


@app.post("/api/push-card-photo")
def push_card_photo_endpoint(body: PushCardPhotoRequest, x_picking_token: str = Header(default="")):
    """
    Revises ONLY the picture set for one already-'active' roster row's
    live variation — reassigning card_photo_id via /api/assign-card-photo
    alone doesn't touch eBay; this is what actually makes it live. Same
    auth as the other push endpoints, own lock.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    with _push_card_photo_lock:
        try:
            result = push_card_photo_live(row_id=body.row_id, account_num=body.account_num,
                                           dry_run=body.dry_run, quiet=True)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"push failed: {e}")

    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.post("/api/upload-nav-image")
def upload_nav_image_endpoint(body: StageNavImageRequest, x_picking_token: str = Header(default="")):
    """
    Uploads body.image_url to eBay's own hosting (EPS) right now and
    writes the resulting URL straight onto listing_templates.nav_image_url
    — takes effect immediately on the next description render/preview, no
    push required. Same auth as the other endpoints, own lock.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    with _stage_nav_image_lock:
        try:
            result = stage_nav_image(template_id=body.template_id, source_url=body.image_url,
                                      account_num=body.account_num, quiet=True)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"nav image upload failed: {e}")

    return result


@app.post("/api/upload-nav-image-file")
async def upload_nav_image_file_endpoint(
    template_id: str = Form(...),
    account_num: int = Form(1),
    file: UploadFile = File(...),
    x_picking_token: str = Header(default=""),
):
    """
    Same as /api/upload-nav-image but for a directly-uploaded local file
    instead of a URL — a separate route because FastAPI can't mix a JSON
    body with multipart Form/File params on one endpoint.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    image_bytes = await file.read()

    with _stage_nav_image_lock:
        try:
            result = stage_nav_image(template_id=template_id, image_bytes=image_bytes,
                                      filename=file.filename or "nav.jpg",
                                      account_num=account_num, quiet=True)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"nav image upload failed: {e}")

    return result


@app.post("/api/revise-variation-qty")
def revise_variation_qty_endpoint(body: ReviseQtyRequest, x_picking_token: str = Header(default="")):
    """
    Directly revises ONE existing live variation's quantity, no template
    required — built for "Balance Qty" (redistributing a card's shared
    inventory across every listing that currently offers it, including
    ones never onboarded into a listing_templates row). Same auth as the
    other endpoints, own lock.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    with _revise_qty_lock:
        try:
            result = revise_single_variation_qty(platform_listing_id=body.platform_listing_id,
                                                  new_qty=body.new_qty, account_num=body.account_num,
                                                  dry_run=body.dry_run, quiet=True,
                                                  new_price=body.new_price)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"revise failed: {e}")

    return result


@app.post("/api/revise-variation-qty-batch")
def revise_variation_qty_batch_endpoint(body: ReviseQtyBatchRequest, x_picking_token: str = Header(default="")):
    """
    Revises MULTIPLE variations' quantities on ONE listing in a single
    live eBay call — built for group-level "Balance Qty", where several
    cards in a group can share the same listing. Same auth/lock as the
    single-variation endpoint above; see revise_multiple_variation_qty()
    for why this exists as a separate call rather than looping the
    single-variation one.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    with _revise_qty_lock:
        try:
            result = revise_multiple_variation_qty(
                listing_id=body.listing_id,
                changes=[c.dict() for c in body.changes],
                account_num=body.account_num,
                dry_run=body.dry_run,
                quiet=True,
            )
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"revise failed: {e}")

    return result


@app.post("/api/pull-live-listing")
def pull_live_listing_endpoint(body: PullLiveListingRequest, x_picking_token: str = Header(default="")):
    """
    Whole-listing read-only refresh — one GetItem call corrects every
    tracked row's pushed_price/pushed_qty/quantity_listed to match what's
    actually live. Same lock as the revise endpoints.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    with _revise_qty_lock:
        try:
            result = pull_live_listing_state(
                listing_id=body.listing_id,
                account_num=body.account_num,
                quiet=True,
            )
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"pull failed: {e}")

    if result.get("error"):
        raise HTTPException(status_code=502, detail=result["error"])
    return result


@app.get("/api/business-policies")
def business_policies_endpoint(account_num: int = 1, x_picking_token: str = Header(default="")):
    """
    Lists the account's configured eBay Business Policies (payment/return/
    shipping profile IDs) via GetUserPreferences — for the manual listing-
    metadata entry path. Read-only against eBay, no lock needed.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    try:
        return list_business_policies(account_num=account_num)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"fetch failed: {e}")


@app.post("/api/listing-metadata/clone")
def clone_listing_metadata_endpoint(body: CloneListingMetadataRequest,
                                     x_picking_token: str = Header(default="")):
    """
    Copies listing-level metadata (category, description, location,
    duration, business policies) from an existing live listing onto a
    template that doesn't have a listing_id yet, via GetItem. Read-only
    against eBay; writes only listing_templates. No lock — a plain DB
    update after one read, same risk profile as any other Configuration
    edit elsewhere in this app.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    try:
        return clone_listing_metadata(template_id=body.template_id,
                                       source_listing_id=body.source_listing_id,
                                       account_num=_account_num_for_template(body.template_id, body.account_num))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"clone failed: {e}")


@app.post("/api/listing-metadata/manual")
def set_listing_metadata_endpoint(body: SetListingMetadataRequest,
                                   x_picking_token: str = Header(default="")):
    """Sets listing-level metadata by hand instead of cloning — same
    columns the clone endpoint writes. No eBay call, partial updates
    allowed (only non-null fields in the request are written)."""
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    fields = {k: v for k, v in body.model_dump().items()
              if k in ALL_METADATA_FIELDS and v is not None}
    return set_manual_listing_metadata(template_id=body.template_id, **fields)


@app.post("/api/listing-metadata/revise")
def revise_listing_metadata_endpoint(body: ReviseListingMetadataRequest,
                                      x_picking_token: str = Header(default="")):
    """
    Revises listing-level metadata on a listing that's ALREADY LIVE (new
    Listing API) — the mirror image of /api/listing-metadata/manual for
    after the fact instead of before creation. Only what differs from eBay
    is sent, then the listing is read back. The description goes out
    rendered, a saved SKU is ignored, and item specifics that are only on
    eBay stay. body.dry_run returns changed_on_ebay (the fields that would
    change) without sending anything.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    fields = {k: v for k, v in body.model_dump().items()
              if k in ALL_METADATA_FIELDS and v is not None}

    with _revise_metadata_lock:
        try:
            result = revise_listing_metadata(template_id=body.template_id,
                                              account_num=_account_num_for_template(body.template_id, body.account_num),
                                              dry_run=body.dry_run, **fields)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"revise failed: {e}")

    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.get("/api/preview-new-listing/{template_id}")
def preview_new_listing_endpoint(template_id: str, account_num: int = 1,
                                  x_picking_token: str = Header(default="")):
    """
    Which of a template's queued cards are ready to go into a brand-new
    listing right now vs. not (and why), plus any missing required
    metadata. Read-only, no eBay call — pure DB read via
    resolve_listing_prices()'s p_template_id path (migration 016).
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    result = preview_new_listing(template_id=template_id, account_num=account_num)
    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.post("/api/create-listing")
def create_listing_endpoint(body: CreateListingRequest, background_tasks: BackgroundTasks,
                             x_picking_token: str = Header(default="")):
    """
    Creates a genuinely NEW eBay listing (new Listing API) from a
    template's ready queued roster in one batch — the first-ever write
    to eBay for a listing that doesn't exist yet, as opposed to every
    other endpoint in this file, which only ever revises one that
    already does. Own lock, same reasoning as every other write endpoint
    here. With dry_run eBay only checks the listing; nothing is created.

    All pictures go in the same call (since 2026-12-26) and the listing is
    read back. "wrong" lists what is not as planned; when pictures are among
    it they are sent again in one background change.

    A create that got no clear answer from eBay (timeout) is settled first
    when the button is pressed again, so there is never a second listing.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    with _create_listing_lock:
        try:
            unfinished = settle_unfinished(body.template_id, body.account_num)
            result = {"error": unfinished} if unfinished else create_listing(
                template_id=body.template_id, account_num=body.account_num, dry_run=body.dry_run)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"create failed: {e}")

    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])

    if result.get("created") and any("picture(s) on eBay" in w for w in result["wrong"]):
        background_tasks.add_task(_send_missing_photos, result["listing_id"], body.account_num)
        result["pictures_scheduled"] = True

    return result


def _send_missing_photos(listing_id: str, account_num: int) -> None:
    with _push_card_photo_lock:
        push_missing_photos(listing_id, account_num, dry_run=False)


@app.get("/api/description-presets")
def description_presets_endpoint(x_picking_token: str = Header(default="")):
    """
    { key: {label, html, kind} } — the module library (description_sections,
    migration 021, module-builder shapes added in migration 029: kind=
    'static'/'repeater'/'single') for the Listing pricing page's visual
    builder and the Configuration module-library UI, editable without a
    deploy. Single-source: the frontend just inserts what it's given, same
    principle as rendering.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    return list_description_sections()


@app.get("/api/description-sections")
def list_description_sections_endpoint(x_picking_token: str = Header(default="")):
    """Full rows (module-builder columns included, migration 029) for the
    module library UI — list/description-presets' trimmed shape is for
    the insert dropdowns, this is for CRUD."""
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    return list_description_sections_full()


@app.post("/api/description-sections")
def create_description_section_endpoint(body: DescriptionSectionCreateRequest,
                                          x_picking_token: str = Header(default="")):
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    try:
        return create_description_section(
            key=body.key, label=body.label, kind=body.kind, html=body.html, sort_order=body.sort_order,
            repeat_rule=body.repeat_rule, layout=body.layout, item_template_html=body.item_template_html,
            item_template_current_html=body.item_template_current_html, title=body.title,
            subtitle=body.subtitle,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"create failed: {e}")


@app.put("/api/description-sections/{section_id}")
def update_description_section_endpoint(section_id: str, body: DescriptionSectionUpdateRequest,
                                          x_picking_token: str = Header(default="")):
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    fields = {k: v for k, v in body.model_dump().items() if v is not None}
    try:
        result = update_description_section(section_id, **fields)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"update failed: {e}")
    if result.get("error"):
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@app.delete("/api/description-sections/{section_id}")
def delete_description_section_endpoint(section_id: str, x_picking_token: str = Header(default="")):
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    result = delete_description_section(section_id)
    if not result["deleted"]:
        raise HTTPException(status_code=404, detail="no such section")
    return result


@app.post("/api/description-preview/{template_id}")
def description_preview_endpoint(template_id: str, body: DescriptionPreviewRequest,
                                  x_picking_token: str = Header(default="")):
    """
    Renders the description-nav tokens ({{family_nav}}, {{era_hub_link}},
    {{era_nav}}, {{era_index}}, {{set_name}}, {{series_name}}) against
    current DB state. Accepting body.description_html lets the UI preview
    an UNSAVED textarea edit before committing it — falls back to the
    template's stored source when omitted. Read-only — no DB writes, no
    eBay call. Deliberately separate from /api/description-sync: this
    never touches pushed_description_hash or eBay.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    result = preview_description(template_id=template_id, source_html=body.description_html)
    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.post("/api/description-sync/{template_id}")
def description_sync_endpoint(template_id: str, body: DescriptionSyncRequest,
                                x_picking_token: str = Header(default="")):
    """
    Renders the template's description_html against current DB state and,
    if it differs from what was last pushed (sha256 hash-gated), pushes it
    live (new Listing API). body.dry_run returns {changed,
    rendered_html} without touching eBay or the DB, so the UI confirm
    dialog can show what's about to go live. Shares _revise_metadata_lock
    with /api/listing-metadata/revise rather than its own lock — both
    change the same listing and the same listing_templates row, so they
    need to be mutually exclusive with EACH OTHER, not just with
    themselves, to avoid a lost-update race. Deliberately NOT reusing
    /api/listing-metadata/revise — that endpoint's semantics write
    description_html back, which is correct for hand-edited fields and
    wrong for rendered output (description_html is the authored SOURCE,
    never the rendered result).
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    with _revise_metadata_lock:
        try:
            result = sync_description(template_id=template_id,
                                       account_num=_account_num_for_template(template_id, body.account_num),
                                       dry_run=body.dry_run)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"description sync failed: {e}")

    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.post("/api/jobs/market-price-refresh")
def market_price_refresh_endpoint(body: MarketPriceRefreshRequest, x_picking_token: str = Header(default="")):
    """
    Starts a market-price refresh job (docs/plans/listing-pricing-system.md)
    on a background thread and returns immediately with a job_id — the
    underlying Pokemon TCG API call is slow (per-card round trips, up to
    15 in flight at once), so this is not meant to be awaited like the
    other endpoints in this file. Poll GET /api/jobs/{job_id} for
    progress. No lock: unlike the eBay-write endpoints above, concurrent
    refresh jobs (e.g. for two different sets) don't contend with
    anything and are fine to run at once.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    if not body.set_name and not body.card_id:
        raise HTTPException(status_code=400, detail="set_name or card_id is required")
    if body.set_name and body.card_id:
        raise HTTPException(status_code=400, detail="pass set_name or card_id, not both")

    label = f"Market prices — {body.set_name}" if body.set_name else "Market prices — 1 card"
    job_id = start_job(
        "market_price_refresh", label, refresh_market_prices,
        set_name=body.set_name, card_id=body.card_id,
    )
    return {"job_id": job_id}


def _run_excel_import_and_cleanup(job_id, path, dry_run):
    """job_runner.start_job() target — deletes the temp upload once the
    import finishes (success or failure) so uploads don't pile up on disk."""
    try:
        return import_from_excel(path, dry_run=dry_run, verbose=False, job_id=job_id)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


@app.post("/api/jobs/excel-import")
async def excel_import_endpoint(
    file: UploadFile = File(...),
    dry_run: bool = Form(False),
    x_picking_token: str = Header(default=""),
):
    """
    Uploads a filled-out spreadsheet (docs/plans/card_import_template.xlsx
    format) and runs it through the same Excel-to-staging importer as
    --excel-staging, on a background thread — resolution does live
    PokemonTCG API calls for anything not already in the local catalog,
    which can take a while for a big sheet, so this returns a job_id
    immediately instead of blocking the request. Poll GET /api/jobs/{job_id}
    for progress, same convention as /api/jobs/market-price-refresh.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    contents = await file.read()
    suffix = Path(file.filename or "upload.xlsx").suffix or ".xlsx"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    tmp.write(contents)
    tmp.close()

    label = f"Excel import — {file.filename or 'upload.xlsx'}"
    job_id = start_job("excel_import", label, _run_excel_import_and_cleanup,
                        path=tmp.name, dry_run=dry_run)
    return {"job_id": job_id}


def _run_tcgplayer_html_import_and_cleanup(job_id, path, dry_run):
    """job_runner.start_job() target — deletes the temp upload once the
    import finishes (success or failure), same cleanup pattern as
    _run_excel_import_and_cleanup."""
    try:
        return import_from_html(path, dry_run=dry_run, verbose=False, job_id=job_id)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


@app.post("/api/jobs/tcgplayer-html-import")
async def tcgplayer_html_import_endpoint(
    file: UploadFile = File(...),
    dry_run: bool = Form(True),
    x_picking_token: str = Header(default=""),
):
    """
    Uploads a saved TCGPlayer order confirmation page (File > Save Page As
    > Webpage, HTML only) and runs it through the same HTML-to-staging
    importer as --tcgplayer-html, on a background thread — matching does
    live PokemonTCG API calls, which can be slow/flaky, so this returns a
    job_id immediately instead of blocking the request. Poll GET
    /api/jobs/{job_id} for progress, same convention as
    /api/jobs/excel-import.
    """
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")

    contents = await file.read()
    suffix = Path(file.filename or "order.html").suffix or ".html"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    tmp.write(contents)
    tmp.close()

    label = f"TCGPlayer import — {file.filename or 'order.html'}"
    job_id = start_job("tcgplayer_html_import", label, _run_tcgplayer_html_import_and_cleanup,
                        path=tmp.name, dry_run=dry_run)
    return {"job_id": job_id}


@app.get("/api/jobs")
def list_jobs_endpoint(x_picking_token: str = Header(default="")):
    """Generic job list for the Jobs page — every job type started via
    start_job() shows up here automatically."""
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    return {"jobs": list_jobs()}


@app.get("/api/jobs/{job_id}")
def get_job_endpoint(job_id: str, x_picking_token: str = Header(default="")):
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    return job


def _account_num_for_template(template_id: str, requested: int) -> int:
    """The eBay account that owns a template's listing, from
    listing_templates.account (a name) mapped through the .env accounts.
    The template is the source of truth: a client that sends the wrong
    account_num (stale browser code, a default of 1) would otherwise get
    "not the seller" from eBay. Falls back to `requested` when the template
    or its account name can't be resolved."""
    try:
        from db.connection import db_cursor
        from importer.ebay_auth import list_accounts
        with db_cursor() as cur:
            cur.execute("SELECT account FROM listing_templates WHERE id = %s", (template_id,))
            row = cur.fetchone()
        name = (row["account"] if isinstance(row, dict) else row[0]) if row else None
        for a in list_accounts():
            if a["name"] == name:
                return a["account_num"]
    except Exception:
        pass
    return requested


@app.get("/api/accounts")
def accounts_endpoint(x_picking_token: str = Header(default="")):
    """Configured eBay accounts as [{account_num, name}] (names only, no
    credentials). The Listing pricing page maps a template's `account` name
    to the account_num that every eBay-writing endpoint here requires."""
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    from importer.ebay_auth import list_accounts
    return {"accounts": list_accounts()}


# Scan pictures for the web app's Scans page. The scans stay on this PC (no online copies);
# this only hands out a smaller JPEG of a file that is really inside card-scans/.
_SCANS_DIR = Path(__file__).resolve().parent.parent / "card-scans"
_REF_DIR = Path(__file__).resolve().parent.parent / "card-recognition" / "data" / "images"


def _small_jpeg(folder: Path, name: str, size: int, suffixes: set[str], box: str = ""):
    import io
    from fastapi.responses import Response
    from PIL import Image, ImageOps
    folder = folder.resolve()
    try:
        path = (folder / name).resolve()
        ok = path.is_relative_to(folder) and path.suffix.lower() in suffixes and path.is_file()
    except (OSError, ValueError):
        ok = False
    if not ok:
        raise HTTPException(status_code=404, detail="picture not found on the PC")
    size = max(100, min(size, 2000))
    x0, y0, x1, y1 = 0.0, 0.0, 1.0, 1.0            # the part to show, as parts of the picture
    if box:
        try:
            x0, y0, x1, y1 = (float(v) for v in box.split(","))
        except ValueError:
            raise HTTPException(status_code=422, detail="bad box")
        if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
            raise HTTPException(status_code=422, detail="bad box")
    try:
        with Image.open(path) as im:
            need = int(size / max(x1 - x0, y1 - y0))
            im.draft("RGB", (need, need))          # decodes big JPEGs much faster
            im = ImageOps.exif_transpose(im).convert("RGB")
            if box:
                w, h = im.size
                im = im.crop((int(x0 * w), int(y0 * h), max(int(x1 * w), int(x0 * w) + 1), max(int(y1 * h), int(y0 * h) + 1)))
            im.thumbnail((size, size))
            out = io.BytesIO()
            im.save(out, "JPEG", quality=85)
    except OSError:
        raise HTTPException(status_code=422, detail="this picture file cannot be opened")
    return Response(out.getvalue(), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/scan-picture")
def scan_picture_endpoint(path: str, size: int = 500, box: str = "", x_picking_token: str = Header(default="")):
    """One scan, by card_scans.file_path (below card-scans/); box "left,top,right,bottom" (0 to 1) shows only the card."""
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    return _small_jpeg(_SCANS_DIR, path, size, {".jpg", ".jpeg", ".png", ".tif", ".tiff"}, box)


@app.post("/api/scan-names/{batch_id}")
def scan_names_endpoint(batch_id: UUID, x_picking_token: str = Header(default="")):
    """Give the files of the sent cards of one stack a readable name."""
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    return rename_sent_scans(str(batch_id))


@app.get("/api/scan-reference/{ref_id}")
def scan_reference_endpoint(ref_id: str, size: int = 500, x_picking_token: str = Header(default="")):
    """The recognition program's own reference picture (e.g. "mep-19"), for cards without a picture in the database."""
    if x_picking_token != API_TOKEN:
        raise HTTPException(status_code=401, detail="bad token")
    import re
    name = f"{ref_id.rsplit('-', 1)[0]}/{re.sub(r'[^A-Za-z0-9_-]', '_', ref_id)}.img"
    return _small_jpeg(_REF_DIR, name, size, {".img"})


@app.get("/api/picking/health")
def health():
    """No auth — lets the frontend distinguish 'endpoint down' (show stale
    banner) from 'pull failed' (show error) without spending a pull."""
    return {"ok": True}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        app, host="0.0.0.0", port=int(os.getenv("PICKING_API_PORT", "8765")),
        ssl_certfile=os.getenv("PICKING_API_SSL_CERTFILE"),
        ssl_keyfile=os.getenv("PICKING_API_SSL_KEYFILE"),
    )
