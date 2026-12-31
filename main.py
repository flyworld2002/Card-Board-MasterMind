#!/usr/bin/env python3

"""
main.py — Card Inventory Tool

Import:
  python3 main.py --tcgplayer-html order.html   # import HTML to staging
  python3 main.py --tcgplayer-html ~/orders/ --dry-run  # dry run a folder
  python3 main.py --manual                      # manual purchase entry
  python3 main.py --excel-staging cards.xlsx     # spreadsheet -> staging (see docs/plans/card_import_template.xlsx)
  python3 main.py --ebay-import                 # import active eBay listings -> staging
  python3 main.py --ebay-import --dry-run       # preview without writing to DB
  python3 main.py --ebay-verify                 # verify eBay credentials only

Staging workflow:
  python3 main.py --review        # review staged items, fix conditions/qty/price
  python3 main.py --approve       # push approved items to inventory
  python3 main.py --approve-all   # push ALL pending items to inventory

Images:
  python3 main.py --upload-image photo.jpg --search "Charizard"

Reports:
  python3 main.py --stock         # current inventory summary

Market prices:
  python3 main.py --refresh-market-prices --set "Pitch Black"
  python3 main.py --refresh-market-prices --card-id UUID

Planned listings that go live by themselves (web app's Release schedule page):
  python3 main.py --release-tick [--dry-run]                 # what Task Scheduler runs

Weekly price refresh (settings on the web app's Price Refresh page):
  python3 main.py --price-refresh-tick                       # what Task Scheduler runs
  python3 main.py --price-refresh-run --set "Stellar Crown" --dry-run   # simulate, no writes
  python3 main.py --price-refresh-run [--set NAME]           # real run now
  python3 main.py --price-refresh-message [--send]           # report for the latest run
"""

import argparse
import sys

def cmd_tcgplayer_html(args):
    from importer.tcgplayer_html import import_from_html
    import_from_html(args.tcgplayer_html, dry_run=args.dry_run,
                     only_order=getattr(args, "order", None))

def cmd_manual(args):
    from importer.manual import manual_import
    manual_import()

def cmd_excel_staging(args):
    from importer.excel_staging import import_from_excel
    import_from_excel(args.excel_staging, dry_run=args.dry_run)

def cmd_review(args):
    from importer.staging_workflow import review_staging
    review_staging()

def cmd_approve(args):
    from importer.staging_workflow import approve_staging
    approve_staging()

def cmd_approve_order(args):
    from importer.staging_workflow import approve_order
    approve_order(args.approve_order)

def cmd_approve_all(args):
    from importer.staging_workflow import approve_all_staging
    approve_all_staging()

def cmd_upload_image(args):
    from importer.image_upload import upload_own_image
    upload_own_image(
        image_path  = args.upload_image,
        card_id     = getattr(args, "card_id", None),
        search_name = getattr(args, "search", None),
    )

def cmd_fix_variant(args):
    from db.connection import db_cursor

    name    = args.fix_variant
    number  = getattr(args, "number", None)
    variant = getattr(args, "variant", None)

    if not variant:
        print("Error: --variant required. e.g. --variant 'reverse_holo' or 'poke_ball'")
        return

    # Map a single --variant token onto the right seven-axis column.
    FOIL_TYPES    = {"non_holo", "holo", "reverse_holo"}
    FOIL_PATTERNS = {"poke_ball", "master_ball", "friend_ball", "love_ball",
                     "quick_ball", "dusk_ball", "team_rocket", "energy_symbol"}
    TEXTURES      = {"cosmos", "hd_cosmos", "galaxy_cosmos"}
    MATERIALS     = {"metal"}
    SIZES         = {"jumbo"}
    STAMPS        = {"1st_edition", "pokemon_center", "prerelease",
                     "pokemon_day", "mega_evolution", "set_stamp"}
    SOURCES       = {"deck_exclusive", "product_exclusive", "box_topper", "stamp_promo"}

    v = variant.strip().lower()
    col = None
    for colname, valset in (("foil_type", FOIL_TYPES), ("foil_pattern", FOIL_PATTERNS),
                            ("texture", TEXTURES), ("material", MATERIALS),
                            ("size", SIZES), ("stamp_type", STAMPS),
                            ("source_type", SOURCES)):
        if v in valset:
            col = colname
            break

    if not col:
        print(f"Error: '{variant}' is not a recognized axis value.")
        print("  foil_type:    non_holo, holo, reverse_holo")
        print("  foil_pattern: poke_ball, master_ball, friend_ball, love_ball, "
              "quick_ball, dusk_ball, team_rocket, energy_symbol")
        print("  texture:      cosmos, hd_cosmos, galaxy_cosmos")
        print("  material:     metal    |  size: jumbo")
        print("  stamp_type:   1st_edition, pokemon_center, prerelease, "
              "pokemon_day, mega_evolution, set_stamp")
        print("  source_type:  deck_exclusive, product_exclusive, box_topper, stamp_promo")
        return

    with db_cursor() as cur:
        query = f"""
            UPDATE card_variants cv
               SET {col} = %s
              FROM card_master cm
             WHERE cv.card_id = cm.id
               AND cm.name = %s
        """
        params = [v, name]
        if number:
            query  += " AND cm.card_number = %s"
            params.append(number)
        cur.execute(query, params)
        count = cur.rowcount
        print(f"Updated {count} variant row(s) for {name}" +
              (f" #{number}" if number else "") +
              f" -> {col}={v}")

def _variant_label(r: dict) -> str:
    """Build a display label from the seven axes (skip blanks)."""
    DISPLAY = {
        "non_holo": "Non-Holo", "holo": "Holo", "reverse_holo": "Reverse Holo",
        "poke_ball": "Poke Ball", "master_ball": "Master Ball",
        "friend_ball": "Friend Ball", "love_ball": "Love Ball",
        "quick_ball": "Quick Ball", "dusk_ball": "Dusk Ball",
        "team_rocket": "Team Rocket", "energy_symbol": "Energy Symbol",
        "cosmos": "Cosmos", "hd_cosmos": "HD Cosmos", "galaxy_cosmos": "Galaxy Cosmos",
        "metal": "Metal", "jumbo": "Jumbo",
        "1st_edition": "1st Edition", "pokemon_center": "Pokemon Center",
        "prerelease": "Prerelease", "pokemon_day": "Pokemon Day",
        "mega_evolution": "Mega Evolution", "set_stamp": "Set Stamp",
        "deck_exclusive": "Deck Exclusive", "product_exclusive": "Product Exclusive",
        "box_topper": "Box Topper", "stamp_promo": "Stamp Promo",
    }
    parts = []
    for key in ("foil_type", "foil_pattern", "texture", "material", "size",
                "variant_stamp_type", "variant_source_type"):
        val = r.get(key)
        if val:
            parts.append(DISPLAY.get(val, val))
    return " · ".join(parts) if parts else "-"


def cmd_stock(args):
    from db.connection import get_stock_summary
    rows = get_stock_summary()
    if not rows:
        print("No inventory found.")
        return

    header = "\n" + f"{'Card':<30} {'Set':<22} {'Number':<10} {'Variant':<30} {'Cond':<18} {'Qty':>4} {'Cost':>7} {'List':>7} {'Market':>8}"
    print(header)
    print("-" * 140)

    for r in rows:
        variant_str = _variant_label(r)
        market      = r.get('market_price')
        num         = str(r.get('display_number') or r.get('card_number') or '-')
        print(
            f"{str(r['card_name']):<30} "
            f"{str(r['set_name']):<22} "
            f"{num:<10} "
            f"{variant_str:<30} "
            f"{str(r['condition']):<18} "
            f"{r['qty_available']:>4} "
            f"{'$' + '{:.2f}'.format(r['avg_cost_basis'] or 0):>7} "
            f"{'$' + '{:.2f}'.format(r['asking_price']) if r['asking_price'] else '-':>7} "
            f"{'$' + '{:.2f}'.format(market) if market else '-':>8}"
        )
    print("\nTotal: " + str(len(rows)) + " row(s)")

# ── eBay commands ─────────────────────────────────────────────────────────────

def cmd_ebay_verify(args):
    """Quick credential check — no DB writes."""
    from importer.ebay_auth import verify_credentials
    ok = verify_credentials(account_num=args.account)
    if not ok:
        print("\nFix your .env credentials and try again.")
        sys.exit(1)

def cmd_ebay_import(args):
    """Fetch all active eBay listings -> staging table."""
    from importer.ebay import import_from_ebay
    import_from_ebay(dry_run=args.dry_run, account_num=args.account)

def cmd_ebay_item(args):
    from importer.ebay import import_single_item
    import_single_item(args.ebay_item, dry_run=args.dry_run, no_api=getattr(args, 'no_api', False),
                       account_num=args.account)

def cmd_ebay_export(args):
    from importer.ebay import export_listings_to_csv
    export_listings_to_csv(
        no_api=getattr(args, 'no_api', False),
        item_id=getattr(args, 'export_item', None)
    )

def cmd_ebay_pullorders(args):
    from importer.ebay_orders import pull_orders
    needs_attention = pull_orders(
        account_num=args.account,
        since_str=getattr(args, 'since', None),
        until_str=getattr(args, 'until', None),
        order_ids=getattr(args, 'order_id', None),
        dry_run=args.dry_run,
        paid_since_str=getattr(args, 'paid_since', None),
        quiet=getattr(args, 'quiet', False),
    )
    if needs_attention:
        sys.exit(1)

def cmd_ebay_neworders(args):
    from importer.ebay_orders_new import compare_orders
    compare_orders(since_str=args.since, quiet=args.quiet)

def cmd_ebay_backfill_orderids(args):
    from importer.ebay_orders import backfill_order_ids
    backfill_order_ids(
        account_num=args.account,
        since_str=getattr(args, 'since', None),
        until_str=getattr(args, 'until', None),
        dry_run=args.dry_run,
    )

def cmd_ebay_set_label_cost(args):
    from importer.ebay_syncfees import set_label_cost
    set_label_cost(
        order_id=args.order_id[0] if args.order_id else None,
        amount=args.amount,
        account_num=args.account,
        is_return_label=getattr(args, 'return_label', False),
        dry_run=args.dry_run,
    )

def cmd_ebay_syncfees(args):
    from importer.ebay_syncfees import sync_fees
    since_str = getattr(args, 'since', None)
    since_days = getattr(args, 'since_days', None)
    if not since_str and since_days:
        from datetime import datetime, timedelta, timezone
        since_str = (datetime.now(timezone.utc) - timedelta(days=since_days)).strftime('%Y-%m-%dT%H:%M:%S')
    sync_fees(
        account_num=args.account,
        since_str=since_str,
        until_str=getattr(args, 'until', None),
        order_ids=getattr(args, 'order_id', None),
        dry_run=args.dry_run,
    )

def cmd_ebay_pullpicking(args):
    from importer.ebay_picking import pull_picking
    import sys as _sys
    # --account only narrows the pull when explicitly passed; the default
    # behavior is ALL accounts with a refresh token in .env.
    account_nums = [args.account] if "--account" in _sys.argv else None
    pull_picking(
        account_nums=account_nums,
        dry_run=args.dry_run,
        quiet=getattr(args, 'quiet', False),
    )

def cmd_ebay_fulfillment_test(args):
    from importer.ebay_finances import test_fetch_order
    test_fetch_order(order_id=args.fin_order, account_num=args.account)

def cmd_ebay_finances_test(args):
    from importer.ebay_finances import test_fetch_transactions
    test_fetch_transactions(order_id=args.fin_order, account_num=args.account)

def cmd_ebay_reconcile(args):
    from importer.ebay_reconcile import reconcile_listings
    reconcile_listings(account_num=args.account, fix=getattr(args, 'fix', False))

def cmd_ebay_recalc_prices(args):
    from importer.ebay_listing_sync import recalc
    recalc(account_num=args.account, item_id=getattr(args, 'item_id', None),
           card_query=getattr(args, 'card', None), dry_run=args.dry_run,
           quiet=args.quiet, allow_decreases=getattr(args, 'allow_decreases', False))

# The commands that change a listing use eBay's new Listing API since 2026-12-27
# (ebay_push_new / ebay_create_new / ebay_revise_new). The new functions only
# preview unless told otherwise, so dry_run is always passed.
# To go back: git show c06fc1b:main.py (same commands on the old API).
def _ebay_change(command, func, **kwargs):
    from importer.ebay_push_new import PushError
    try:
        result = func(**kwargs)
    except PushError as e:
        raise SystemExit(f"{command}: nothing sent: {e}")
    if result.get("error"):
        raise SystemExit(f"{command} failed: {result['error']}")
    return result

def cmd_ebay_pushprices(args):
    from importer.ebay_push_new import push_prices
    if not args.listing_id:
        raise SystemExit("--ebay-pushprices requires --listing-id")
    s = _ebay_change("--ebay-pushprices", push_prices, listing_id=args.listing_id,
                     account_num=args.account, dry_run=args.dry_run, quiet=args.quiet)
    if s["stopped"] or s["still_broken"]:
        raise SystemExit(f"--ebay-pushprices: {s['still_broken']} card(s) not right"
                         f"{', STOPPED: read logs/ebay_push_new_STOP.txt' if s['stopped'] else ''}\n  "
                         + "\n  ".join(s["warnings"]))

def cmd_ebay_push_card(args):
    from importer.ebay_push_new import push_card
    if not args.row_id:
        raise SystemExit("--ebay-push-card requires --row-id")
    _ebay_change("--ebay-push-card", push_card, row_id=args.row_id,
                 account_num=args.account, dry_run=args.dry_run, quiet=args.quiet)

def cmd_ebay_remove_card(args):
    from importer.ebay_push_new import remove_card
    if not args.row_id:
        raise SystemExit("--ebay-remove-card requires --row-id")
    _ebay_change("--ebay-remove-card", remove_card, row_id=args.row_id,
                 account_num=args.account, dry_run=args.dry_run, quiet=args.quiet)

def cmd_ebay_stage_picture(args):
    from importer.ebay_pushprices import stage_card_picture
    if not args.row_id:
        raise SystemExit("--ebay-stage-picture requires --row-id")
    if not args.image_url:
        raise SystemExit("--ebay-stage-picture requires --image-url")
    result = stage_card_picture(row_id=args.row_id, source_url=args.image_url,
                                 account_num=args.account, quiet=args.quiet)
    if result.get("error"):
        raise SystemExit(f"--ebay-stage-picture failed: {result['error']}")

def cmd_ebay_revise_qty(args):
    from importer.ebay_push_new import revise_single_variation_qty
    if not args.platform_listing_id:
        raise SystemExit("--ebay-revise-qty requires --platform-listing-id")
    if args.qty is None:
        raise SystemExit("--ebay-revise-qty requires --qty")
    result = _ebay_change("--ebay-revise-qty", revise_single_variation_qty,
                          platform_listing_id=args.platform_listing_id, new_qty=args.qty,
                          account_num=args.account, dry_run=args.dry_run, quiet=args.quiet)
    for r in result.get("results", []):
        if r.get("error"):
            raise SystemExit(f"--ebay-revise-qty failed: {r['error']}")

def cmd_ebay_list_policies(args):
    from importer.ebay_create_listing import list_business_policies
    policies = list_business_policies(account_num=args.account)
    for kind in ("payment", "return", "shipping"):
        print(f"\n{kind.title()} profiles:")
        for pr in policies[kind]:
            print(f"  {pr['profile_id']}  {pr['profile_name']}")

def cmd_ebay_clone_listing_metadata(args):
    from importer.ebay_create_listing import clone_listing_metadata
    if not args.template_id:
        raise SystemExit("--ebay-clone-listing-metadata requires --template-id")
    if not args.from_listing_id:
        raise SystemExit("--ebay-clone-listing-metadata requires --from-listing-id")
    result = clone_listing_metadata(template_id=args.template_id,
                                     source_listing_id=args.from_listing_id,
                                     account_num=args.account)
    print(result)

def cmd_ebay_set_listing_metadata(args):
    import json
    from importer.ebay_create_listing import set_manual_listing_metadata
    if not args.template_id:
        raise SystemExit("--ebay-set-listing-metadata requires --template-id")
    if not args.metadata_json:
        raise SystemExit("--ebay-set-listing-metadata requires --metadata-json")
    fields = json.loads(args.metadata_json)
    result = set_manual_listing_metadata(template_id=args.template_id, **fields)
    print(result)

def cmd_ebay_revise_listing_metadata(args):
    import json
    from importer.ebay_revise_new import revise_listing_metadata
    if not args.template_id:
        raise SystemExit("--ebay-revise-listing-metadata requires --template-id")
    if not args.metadata_json:
        raise SystemExit("--ebay-revise-listing-metadata requires --metadata-json")
    fields = json.loads(args.metadata_json)
    result = _ebay_change("--ebay-revise-listing-metadata", revise_listing_metadata,
                          template_id=args.template_id, account_num=args.account,
                          dry_run=args.dry_run, **fields)
    print(result)

def cmd_ebay_preview_new_listing(args):
    from importer.ebay_create_listing import preview_new_listing
    if not args.template_id:
        raise SystemExit("--ebay-preview-new-listing requires --template-id")
    result = preview_new_listing(template_id=args.template_id, account_num=args.account)
    if result.get("error"):
        raise SystemExit(f"--ebay-preview-new-listing failed: {result['error']}")
    print(f"Template: {result['template_name']}")
    if result["missing_metadata"]:
        print(f"Missing metadata: {', '.join(result['missing_metadata'])}")
    print(f"Ready: {len(result['ready'])}")
    for r in result["ready"]:
        print(f"  {r['card_name']} #{r['card_number']}: ${r['resolved_price']:.2f} x{r['available_qty']}")
    print(f"Not ready: {len(result['not_ready'])}")
    for r in result["not_ready"]:
        print(f"  {r['card_name']} #{r['card_number']}: {r['reason']}")

def cmd_ebay_create_listing(args):
    from importer.ebay_create_new import create_listing, settle_unfinished
    from importer.ebay_push_new import push_missing_photos
    if not args.template_id:
        raise SystemExit("--ebay-create-listing requires --template-id")
    if not args.dry_run:
        # an earlier try without a clear answer from eBay comes first, so there is never a second listing
        unfinished = settle_unfinished(args.template_id, args.account)
        if unfinished:
            raise SystemExit(f"--ebay-create-listing: {unfinished}")
    result = _ebay_change("--ebay-create-listing", create_listing, template_id=args.template_id,
                          account_num=args.account, dry_run=args.dry_run)
    for c in result.pop("cards", []):
        print(f"  {c['name']}: ${c['price']:.2f} x{c['qty']}, {len(c['pictures'])} picture(s)")
    print(result)
    if result.get("created") and any("picture(s) on eBay" in w for w in result["wrong"]):
        _ebay_change("--ebay-create-listing (pictures)", push_missing_photos,
                     listing_id=result["listing_id"], account_num=args.account, dry_run=False)

def cmd_refresh_market_prices(args):
    from importer.market_price_refresh import refresh_market_prices
    if not args.set and not args.card_id:
        raise SystemExit("--refresh-market-prices requires --set or --card-id")
    if args.set and args.card_id:
        raise SystemExit("--refresh-market-prices takes --set or --card-id, not both")
    result = refresh_market_prices(set_name=args.set, card_id=args.card_id, dry_run=args.dry_run)
    print(result)

def cmd_tcg_orders_process(args):
    import json
    from importer.tcg_orders import process_inbox
    summary = process_inbox(dry_run=args.dry_run)
    exported = {"exported": 0, "unknown": 0}
    if not args.dry_run:
        # a Sync also writes any approved seller messages for Grok (and flags ones Grok never answered)
        from importer.tcg_outbox import export_approved
        try:
            exported = export_approved()
        except Exception as e:
            print(f"could not write approved messages for Grok: {e}")
    # one machine-readable line for the desktop API's Sync button
    print("SYNC_SUMMARY " + json.dumps({
        "files": summary.get("files", 0), "kinds": dict(summary.get("kinds", {})),
        "new_messages": summary.get("new_messages", 0), "followups": summary.get("followups"),
        "results": summary.get("results", 0), "exported": exported.get("exported", 0),
        "unknown": exported.get("unknown", 0), "settling": summary.get("settling", 0), "error": summary.get("error")}), flush=True)
    if not args.dry_run:
        # keep the TCGplayer catalogue fresh: refresh it in this daily run once it is a week old
        from db.connection import db_cursor
        with db_cursor() as cur:
            cur.execute("SELECT max(synced_at) < now() - interval '7 days' AS stale FROM tcg_catalog_groups")
            stale = cur.fetchone()["stale"]
        if stale:
            # Takes a few minutes, so it runs as its own background process: a sync (including the automatic
            # ones from the web app) must never wait for it. A lock file keeps two from running at once.
            import os, subprocess, sys, time
            lock = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "tcg_catalog.lock")
            os.makedirs(os.path.dirname(lock), exist_ok=True)
            if not (os.path.exists(lock) and time.time() - os.path.getmtime(lock) < 30 * 60):
                open(lock, "w").write(str(time.time()))
                log = open(os.path.join(os.path.dirname(lock), "tcg_catalog.log"), "a", encoding="utf-8")
                flags = (getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0
                subprocess.Popen([sys.executable, os.path.abspath(__file__), "--tcg-catalog-sync"], stdout=log, stderr=log,
                                 cwd=os.path.dirname(os.path.abspath(__file__)), creationflags=flags,
                                 env=dict(os.environ, PYTHONUTF8="1"))
                print("catalogue is a week old: refreshing it in the background", flush=True)
        # a set was tied (or re-tied) on the Catalog page: re-run only the matching step, in the background too
        with db_cursor() as cur:
            cur.execute("""SELECT requested_at IS NOT NULL AND requested_at > COALESCE(started_at, '-infinity') AS due
                           FROM tcg_catalog_remap WHERE id = 1""")
            row = cur.fetchone()
        if row and row["due"]:
            import os, subprocess, sys
            logdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
            os.makedirs(logdir, exist_ok=True)
            log = open(os.path.join(logdir, "tcg_catalog.log"), "a", encoding="utf-8")
            flags = (getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0
            with db_cursor() as cur:          # mark it started first, so the next sync does not start a second one
                cur.execute("UPDATE tcg_catalog_remap SET started_at = now() WHERE id = 1")
            subprocess.Popen([sys.executable, os.path.abspath(__file__), "--tcg-catalog-map"], stdout=log, stderr=log,
                             cwd=os.path.dirname(os.path.abspath(__file__)), creationflags=flags,
                             env=dict(os.environ, PYTHONUTF8="1"))
            print("a set was tied on the Catalog page: linking its cards in the background", flush=True)

def cmd_tcg_messages_export(args):
    import json
    from importer.tcg_outbox import export_approved
    print("EXPORT_SUMMARY " + json.dumps(export_approved(dry_run=args.dry_run)), flush=True)

def cmd_tcg_catalog_sync(args):
    from importer.tcg_catalog import run
    run(force=args.force, dry_run=args.dry_run)

def cmd_tcg_catalog_map(args):
    """Only the matching step of the catalogue sync (no download): run after a set is tied on the Catalog page."""
    import json
    from db.connection import db_cursor
    from importer.tcg_catalog import map_catalog
    with db_cursor() as cur:
        cur.execute("UPDATE tcg_catalog_remap SET started_at = now() WHERE id = 1")
    m = map_catalog(dry_run=args.dry_run)
    note = json.dumps({k: v for k, v in m.items() if k != "unmapped_sets"})
    print(note, flush=True)
    if not args.dry_run:
        with db_cursor() as cur:
            cur.execute("UPDATE tcg_catalog_remap SET done_at = now(), note = %s WHERE id = 1", (note,))

def cmd_tcg_orders_status(args):
    from importer.tcg_orders import status_report
    status_report()

def cmd_release_tick(args):
    from importer.release_go_live import tick
    tick(dry_run=args.dry_run)


def cmd_price_refresh_tick(args):
    from importer.price_refresh_job import tick
    tick()

def cmd_price_refresh_run(args):
    from importer.price_refresh_job import run_manual
    run_manual(set_name=args.set, simulate=args.dry_run, use_browser=not args.no_browser,
               push_ebay=not args.no_push, force=args.force)

def cmd_price_refresh_message(args):
    from importer.price_refresh_job import message_cmd
    message_cmd(send=args.send)

def cmd_ebay_sync_descriptions(args):
    import os
    from db.connection import db_cursor
    from importer.ebay_descriptions import resolve_sync_scope
    from importer.ebay_revise_new import sync_description

    scopes_given = sum(bool(x) for x in (args.template_id, args.set, args.era, args.all))
    if scopes_given != 1:
        raise SystemExit("--ebay-sync-descriptions requires exactly one of "
                          "--template-id / --set / --era / --all")

    with db_cursor() as cur:
        template_ids = resolve_sync_scope(cur, template_id=args.template_id, set_name=args.set,
                                           era=args.era, all_scope=args.all)

    if not template_ids:
        print("No live templates matched that scope.")
        return

    if args.dry_run:
        os.makedirs("dry_run_descriptions", exist_ok=True)

    changed_count = skipped_count = error_count = 0
    for template_id in template_ids:
        try:
            result = sync_description(template_id=template_id, account_num=args.account,
                                       dry_run=args.dry_run)
        except Exception as e:
            error_count += 1
            print(f"  {template_id}: ERROR — {e}")
            continue

        if result.get("error"):
            error_count += 1
            print(f"  {template_id}: ERROR — {result['error']}")
        elif not result.get("changed"):
            skipped_count += 1
            print(f"  {template_id}: unchanged, skipped")
        else:
            changed_count += 1
            status = "would push" if args.dry_run else "pushed"
            print(f"  {template_id}: {status}")
            if args.dry_run:
                path = os.path.join("dry_run_descriptions", f"{template_id}.html")
                with open(path, "w", encoding="utf-8") as f:
                    f.write(result["rendered_html"])
                print(f"    -> {path}")

    print(f"\n{changed_count} changed, {skipped_count} unchanged, {error_count} errors "
          f"(of {len(template_ids)} templates in scope).")

def cmd_ebay_backfill_nav_images(args):
    from importer.ebay_descriptions import backfill_nav_images
    result = backfill_nav_images(account_num=args.account, force=args.force)
    print(f"Filled: {len(result['filled'])}")
    print(f"Skipped (no picture found): {len(result['skipped_no_picture'])}")
    if result["errors"]:
        print(f"Errors: {len(result['errors'])}")
        for e in result["errors"]:
            print(f"  {e['template_id']}: {e['error']}")

def cmd_ebay_backfill_card_photos(args):
    from importer.card_photos import backfill_card_photos_from_ebay
    result = backfill_card_photos_from_ebay(account_num=args.account, listing_id=args.listing_id,
                                             force=args.force, dry_run=args.dry_run)
    label = "Would fill" if args.dry_run else "Filled"
    print(f"Listings fetched: {result['listings_fetched']} / {result['listings_total']}")
    print(f"{label}: {len(result['filled'])}")
    print(f"Skipped (no VariationSpecificPictureSet match): {len(result['skipped_no_match'])}")
    if result["errors"]:
        print(f"Errors: {len(result['errors'])}")
        for e in result["errors"]:
            print(f"  {e['listing_id']} ({e['row_id']}): {e['error']}")

def cmd_ebay_adopt_untracked_variations(args):
    from importer.ebay_pushprices import adopt_untracked_live_variations
    if not args.listing_id:
        print("--listing-id is required")
        return
    result = adopt_untracked_live_variations(listing_id=args.listing_id, account_num=args.account,
                                              dry_run=args.dry_run)
    if "error" in result:
        print(f"Error: {result['error']}")
        return
    label = "Would adopt" if args.dry_run else "Adopted"
    print(f"Untracked live variations checked: {result['checked']}")
    print(f"{label}: {len(result['adopted'])}")
    for a in result["adopted"]:
        print(f"  {a['variation_name']!r} -> {a['card_name']} (qty {a['quantity']}, ${a['price']})")
    if result["unmatched"]:
        print(f"Unmatched (needs manual review, nothing written): {len(result['unmatched'])}")
        for u in result["unmatched"]:
            print(f"  {u['variation_name']!r} — parsed as #{u['card_number']} {u['card_name']} ({u['set_name']})")
    if result.get("duplicate_variant"):
        print(f"Already tracked under different eBay text (skipped, nothing written): {len(result['duplicate_variant'])}")
        for d in result["duplicate_variant"]:
            print(f"  {d['variation_name']!r} — same variant already tracked as {d['already_tracked_as']!r}")
    if result["errors"]:
        print(f"Errors: {len(result['errors'])}")
        for e in result["errors"]:
            print(f"  {e['variation_name']!r}: {e['error']}")

# ══════════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(
        description="Card inventory tool",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__
    )

    group = parser.add_mutually_exclusive_group(required=True)

    group.add_argument("--tcgplayer-html", metavar="PATH",
        help="Import TCGPlayer saved HTML file or folder -> staging")
    group.add_argument("--manual", action="store_true",
        help="Manually enter a purchase")
    group.add_argument("--excel-staging", metavar="PATH",
        help="Import a filled-out spreadsheet (see "
             "docs/plans/card_import_template.xlsx) -> staging. Auto-matches "
             "by set + card number; creates a new card_master row directly "
             "(no API call) when nothing matches. Use --dry-run to preview.")
    group.add_argument("--review", action="store_true",
        help="Review and fix staged items interactively")
    group.add_argument("--approve", action="store_true",
        help="Push approved staging items to inventory")
    group.add_argument("--approve-all", action="store_true",
        help="Approve and push ALL pending staging items to inventory")
    group.add_argument("--approve-order", metavar="ORDER_NUM",
        help="Approve and push a specific order to inventory")
    group.add_argument("--upload-image", metavar="FILE",
        help="Upload your own card photo to Cloudflare R2")
    group.add_argument("--stock", action="store_true",
        help="Show current inventory summary")
    group.add_argument("--fix-variant", metavar="CARD_NAME",
        help="Fix variant for a card. Use with --number and --variant")

    # ── New eBay flags ────────────────────────────────────────────────────────
    group.add_argument("--ebay-import", action="store_true",
        help="Import active eBay listings -> staging (use --dry-run to preview)")
    group.add_argument("--ebay-verify", action="store_true",
        help="Verify eBay API credentials without importing anything")
    group.add_argument("--ebay-item", metavar="ITEM_ID",
        help="Import a single eBay listing by item ID -> staging")
    group.add_argument("--ebay-export", action="store_true",
    help=(
        "Export all active eBay listings to CSV for review. "
        "No DB writes. "
        "Default: calls Pokemon TCG API to match cards. "
        "Use --no-api for instant export without API calls."
    ))
    group.add_argument("--ebay-neworders", action="store_true",
        help="Compare eBay's new order API with the old one (both accounts; never records sales). Use with --since, --quiet")
    group.add_argument("--ebay-pullorders", action="store_true",
        help="Pull eBay orders and record sales (use --dry-run to preview)")
    group.add_argument("--ebay-backfill-orderids", action="store_true",
        help="One-time: re-fetch orders and set real eBay OrderID on historical "
             "sales rows, matching on order_line_item_id "
             "(use with --since/--until/--account/--dry-run)")
    group.add_argument("--ebay-reconcile", action="store_true",
        help="Diff platform_listings against eBay's live quantities (use --fix to apply eBay's numbers)")
    group.add_argument("--ebay-set-label-cost", action="store_true",
        help="Manually set label_cost (or --return-label for return_label_cost) "
             "on one order's sale_orders row, for cases where eBay's Finances "
             "API never posts a SHIPPING_LABEL transaction. Requires --order-id "
             "and --amount; the order must already have been synced once via "
             "--ebay-syncfees so the header row exists.")
    group.add_argument("--ebay-syncfees", action="store_true",
        help="Sync real fee/discount/refund/buyer data from eBay's Finances + "
             "Fulfillment APIs into sale_orders / sale_line_item_fees. Targets "
             "orders from --since/--until, or specific --order-id(s). Use "
             "--dry-run to preview without writing.")
    group.add_argument("--ebay-pullpicking", action="store_true",
        help="Snapshot paid-but-unshipped orders into picking_queue for the "
             "Picking tab (all accounts by default; --account N to narrow)")
    group.add_argument("--ebay-finances-test", action="store_true",
        help="One-time connectivity test for the Finances API OAuth setup — "
             "fetches real transactions for --fin-order and prints the raw "
             "response. No DB writes.")
    group.add_argument("--ebay-fulfillment-test", action="store_true",
        help="Connectivity test for the Fulfillment API (getOrder) — fetches "
             "pricingSummary (discount, shipping charged) for --fin-order. "
             "Requires a refresh token consented with sell.fulfillment scope.")
    group.add_argument("--ebay-recalc-prices", action="store_true",
        help="Recalculate list_price for sync-enabled platform_listings rows "
             "(DB-only, never calls eBay). Scope with --item-id or --card; "
             "use --dry-run to preview. See docs/plans/ebay-listing-sync.md.")
    group.add_argument("--ebay-pushprices", action="store_true",
        help="Push resolved prices/quantities for one listing via the Listing "
             "Pricing System (resolve_listing_prices() RPC) — see "
             "docs/plans/listing-pricing-system.md. Requires --listing-id. "
             "Only sends cards whose price or quantity on eBay is not right, "
             "and adds queued cards that have quantity (250 at most). Use "
             "--dry-run to preview.")
    group.add_argument("--ebay-push-card", action="store_true",
        help="Push ONE queued roster row live as a brand-new variation on its "
             "listing — does not touch any other variation's price/qty. "
             "Requires --row-id (listing_card_assignments.id). Use --dry-run "
             "to preview. See docs/plans/listing-pricing-system.md.")
    group.add_argument("--ebay-remove-card", action="store_true",
        help="Pull ONE active roster row's variation off its live listing — "
             "does not touch any other variation's price/qty. Roster row goes "
             "back to 'queued', can be pushed live again later. Requires "
             "--row-id. Use --dry-run to preview. See "
             "docs/plans/listing-pricing-system.md.")
    group.add_argument("--ebay-stage-picture", action="store_true",
        help="Upload an image to eBay's own hosting (EPS) right now and stage "
             "it on a QUEUED roster row (listing_card_assignments.eps_picture_url) "
             "— attached automatically the next time that row is pushed live. "
             "Requires --row-id and --image-url. See "
             "docs/plans/listing-pricing-system.md.")
    group.add_argument("--ebay-revise-qty", action="store_true",
        help="Directly revise ONE existing live variation's quantity (price "
             "untouched) — works with or without a listing_templates row, since "
             "it only needs data already on the platform_listings row itself. "
             "Built for balancing a card's shared inventory across listings. "
             "Requires --platform-listing-id and --qty. Use --dry-run to "
             "preview. See docs/plans/listing-pricing-system.md.")
    group.add_argument("--ebay-list-policies", action="store_true",
        help="List the account's configured eBay Business Policies (payment/"
             "return/shipping profile IDs) via GetUserPreferences — read-only, "
             "for filling in listing metadata manually. See "
             "docs/plans/listing-pricing-system.md.")
    group.add_argument("--ebay-clone-listing-metadata", action="store_true",
        help="Copy listing-level metadata (category, description, location, "
             "duration, business policies) from an existing live listing onto "
             "a template that doesn't have a listing_id yet, via GetItem. "
             "Requires --template-id and --from-listing-id. Read-only against "
             "eBay; writes only listing_templates. See "
             "docs/plans/listing-pricing-system.md.")
    group.add_argument("--ebay-set-listing-metadata", action="store_true",
        help="Set listing-level metadata by hand instead of cloning. Requires "
             "--template-id and --metadata-json (a JSON object with any of: "
             "category_id, title, description_html, item_location, "
             "item_country, item_postal_code, listing_duration, condition_id, "
             "payment_policy_id, return_policy_id, shipping_policy_id, sku, "
             "condition_descriptor_value, item_specifics (an object, e.g. "
             "{\"Game\": \"Pokemon TCG\"}) — see --ebay-list-policies for "
             "valid policy IDs. No eBay call, writes only listing_templates.")
    group.add_argument("--ebay-revise-listing-metadata", action="store_true",
        help="Revise listing-level metadata on a listing that's ALREADY LIVE, "
             "via the new Listing API — the mirror image of "
             "--ebay-set-listing-metadata for after the fact instead of before "
             "creation. Requires --template-id (must already have a "
             "listing_id) and --metadata-json (same fields as "
             "--ebay-set-listing-metadata). eBay commonly restricts changing "
             "ListingDuration/ConditionID post-listing — not pre-validated "
             "here, a rejection surfaces as a normal eBay error. Use "
             "--dry-run to build and inspect the request without sending it.")
    group.add_argument("--ebay-preview-new-listing", action="store_true",
        help="Show which of a template's queued cards are ready to go into a "
             "brand-new listing right now vs. not (and why), plus any missing "
             "required metadata — read-only, no eBay call. Requires "
             "--template-id. See docs/plans/listing-pricing-system.md.")
    group.add_argument("--ebay-create-listing", action="store_true",
        help="Create a genuinely NEW eBay listing (new Listing API) from a "
             "template's ready queued roster in one batch — the template must "
             "not already have a listing_id (use --ebay-pushprices for an "
             "existing listing instead) and must have complete metadata (see "
             "--ebay-clone-listing-metadata / --ebay-set-listing-metadata). "
             "Requires --template-id. With --dry-run eBay only checks the "
             "listing, nothing is created. See "
             "docs/plans/listing-pricing-system.md.")
    group.add_argument("--refresh-market-prices", action="store_true",
        help="Refresh market_prices from the Pokemon TCG API, scoped to one "
             "set (--set NAME) or one card (--card-id UUID). Set-scoped runs "
             "skip any card whose variants were all already refreshed today. "
             "Use --dry-run to list which cards would be refreshed without "
             "calling the API. See docs/plans/listing-pricing-system.md.")
    group.add_argument("--tcg-orders-process", action="store_true",
        help="Read new TCGplayer order-list pages from the Dropbox inbox into "
             "the order tracker (importer/tcg_orders.py). Run by Task Scheduler; "
             "--dry-run parses without writing.")
    group.add_argument("--tcg-catalog-sync", action="store_true",
        help="Copy the TCGplayer Pokemon catalogue (tcgcsv.com) into the tcg_catalog_* "
             "tables and link each card product to our exact variant (importer/tcg_catalog.py). "
             "--force re-fetches every set.")
    group.add_argument("--tcg-catalog-map", action="store_true",
        help="Re-run only the matching step of --tcg-catalog-sync (no download), e.g. after a TCGplayer set "
             "was tied to one of our sets on the Catalog page. Started by the inbox sync when requested.")
    group.add_argument("--tcg-messages-export", action="store_true",
        help="Write approved seller messages to the Dropbox outbox for Grok "
             "(importer/tcg_outbox.py; called by the desktop API's Approve button).")
    group.add_argument("--tcg-orders-status", action="store_true",
        help="Print tracker counts and the open (on-order) TCGplayer orders.")
    group.add_argument("--release-tick", action="store_true",
                       help="Put approved listings of the Release schedule live once their date and time have come (Task Scheduler, every 5 minutes); --dry-run only shows them")
    group.add_argument("--price-refresh-tick", action="store_true",
        help="Scheduled weekly price refresh (importer/price_refresh_job.py). "
             "Run every few minutes by Task Scheduler: starts today's "
             "scheduled sets once the start time has passed, then pushes to "
             "eBay per the settings on the web app's Price Refresh page. "
             "Does nothing when disabled or when a run is already going.")
    group.add_argument("--price-refresh-message", action="store_true",
        help="Print the short report for the latest finished price refresh "
             "run; with --send, also email it (needs PRICE_REFRESH_SMTP_* "
             "in .env, see importer/price_refresh_job.py).")
    group.add_argument("--price-refresh-run", action="store_true",
        help="Run the weekly price refresh now for one set (--set NAME) or "
             "for today's scheduled sets. Applies the hold-for-approval "
             "guard and pushes to eBay in the configured push mode. With "
             "--dry-run nothing is written or pushed; it only prints what "
             "the run would do. --no-browser skips the Chrome step that "
             "reads reverse holos.")
    group.add_argument("--ebay-sync-descriptions", action="store_true",
        help="Render each in-scope template's description_html against "
             "current DB state (family strip / era hub-and-spoke / era "
             "index nav tokens, migration 020) and push via "
             "the new Listing API if it differs from what was last pushed "
             "(sha256 hash-gated — unchanged templates are skipped, not "
             "re-sent). Exactly one scope: --template-id / --set NAME / "
             "--era SERIES / --all. --dry-run renders and writes each "
             "would-be description to ./dry_run_descriptions/, never "
             "touches eBay or the DB. One template's failure doesn't abort "
             "the rest of the batch. See docs/plans/listing-pricing-system.md.")
    group.add_argument("--ebay-backfill-nav-images", action="store_true",
        help="For every live template with a NULL nav_image_url, fetches "
             "its listing's first eBay-hosted gallery photo via GetItem and "
             "saves it — one-time backfill for the description nav system "
             "(migration 020), re-runnable (only fills NULLs). --force "
             "re-fetches and overwrites every live template's nav_image_url "
             "regardless. See docs/plans/listing-pricing-system.md.")
    group.add_argument("--ebay-backfill-card-photos", action="store_true",
        help="For every active roster row with no card_photo_id, fetches "
             "its listing's VariationSpecificPictureSet via GetItem (one "
             "call per unique listing, not per card) and seeds a "
             "card_photos row from the picture already live on eBay for "
             "that exact variation — one-time backfill for the per-copy "
             "photo library (card_photos, migration 041), re-runnable "
             "(only fills NULLs). --force re-derives and overwrites every "
             "active row's card_photo_id regardless. --listing-id scopes "
             "to one eBay listing. --dry-run reads and matches but writes "
             "nothing. See docs/plans/listing-pricing-system.md.")
    group.add_argument("--ebay-adopt-untracked-variations", action="store_true",
        help="For one --listing-id, finds live eBay <Variation> entries "
             "with NO platform_listings row at all (added directly "
             "through eBay's own tools, never pushed through this app) "
             "and adopts them into the roster: matches each via the same "
             "fetch_item_variations()/lookup_card_for_ebay() pipeline "
             "--ebay-import uses, then inserts platform_listings + "
             "listing_card_assignments + ebay_listing_map rows reflecting "
             "what's already live (no eBay Revise call — nothing changes "
             "on eBay itself). Unmatched variations are reported, not "
             "guessed. --dry-run matches but writes nothing. Re-runnable "
             "— already-tracked variations are left untouched. See "
             "docs/plans/listing-pricing-system.md.")

    # ── Shared optional flags ─────────────────────────────────────────────────
    parser.add_argument("--dry-run", action="store_true",
        help="Parse only, no DB writes")
    parser.add_argument("--quiet", action="store_true",
        help="Minimal output — one summary line, full detail only if issues need attention "
             "(for --ebay-pullorders; intended for scheduled/unattended runs)")
    parser.add_argument("--no-api", action="store_true",
        help="Skip API calls during dry run — just show parsed eBay data")
    parser.add_argument("--order", metavar="ORDER_NUM",
        help="Only process this specific order number")
    parser.add_argument("--since", metavar="DATE",
        help="Start of pull window, e.g. 2026-07-01 (for --ebay-pullorders)")
    parser.add_argument("--until", metavar="DATE",
        help="End of pull window, e.g. 2026-07-03 (for --ebay-pullorders)")
    parser.add_argument("--order-id", metavar="ORDER_ID", action="append", default=None,
        help="Targeted eBay order ID to pull (repeatable, for --ebay-pullorders)")
    parser.add_argument("--fix", action="store_true",
        help="Apply eBay's numbers as truth (for --ebay-reconcile)")
    parser.add_argument("--fin-order", metavar="ORDER_ID",
        help="Real eBay order ID to test the Finances API against (for --ebay-finances-test)")
    parser.add_argument("--since-days", metavar="N", type=int,
        help="Alternative to --since: sync/pull orders from the last N days "
             "(rolling window, computed at run time — useful for a daily "
             "scheduled job so it doesn't need external date math). For --ebay-syncfees.")
    parser.add_argument("--amount", metavar="DOLLARS", type=float,
        help="Dollar amount to set (for --ebay-set-label-cost)")
    parser.add_argument("--return-label", action="store_true",
        help="Target return_label_cost instead of label_cost (for --ebay-set-label-cost)")
    parser.add_argument("--paid-since", metavar="DATE",
        help="Only record sales paid on/after this date, e.g. 2026-07-03T00:00:00 "
             "(for --ebay-pullorders). Persists across future runs once set; "
             "protects existing inventory from sales that predate your import.")
    parser.add_argument("--export-item", metavar="ITEM_ID",
        help="Export a single eBay listing by item ID (use with --ebay-export)")
    parser.add_argument("--number", metavar="CARD_NUM",
        help="Card number for --fix-variant")
    parser.add_argument("--variant", metavar="VARIANT",
        help="Correct variant for --fix-variant")
    parser.add_argument("--card-id", metavar="UUID",
        help="Card UUID (for --upload-image / --refresh-market-prices)")
    parser.add_argument("--search", metavar="NAME",
        help="Card name search (for --upload-image)")
    parser.add_argument("--account", metavar="N", type=int, default=1,
        help="eBay account number to use, e.g. --account 2 (matches EBAY_ACCOUNT_{N}_* in .env). Defaults to 1.")
    parser.add_argument("--item-id", metavar="ITEM_ID",
        help="Scope to one eBay listing (for --ebay-recalc-prices). "
             "Must already have sync_enabled=true — a disabled listing is skipped even "
             "when explicitly targeted.")
    parser.add_argument("--card", metavar="NAME",
        help="Scope to one card by name, across whichever sync-enabled listings hold it "
             "(for --ebay-recalc-prices).")
    parser.add_argument("--allow-decreases", action="store_true",
        help="Bypass the never-lower price guard (for --ebay-recalc-prices).")
    parser.add_argument("--listing-id", metavar="ITEM_ID",
        help="eBay ItemID to push (for --ebay-pushprices).")
    parser.add_argument("--row-id", metavar="UUID",
        help="listing_card_assignments.id of the roster row to act on "
             "(for --ebay-push-card / --ebay-remove-card / --ebay-stage-picture).")
    parser.add_argument("--image-url", metavar="URL",
        help="Source image URL to fetch and upload to eBay's EPS "
             "(for --ebay-stage-picture).")
    parser.add_argument("--platform-listing-id", metavar="UUID",
        help="platform_listings.id of the live variation to revise "
             "(for --ebay-revise-qty).")
    parser.add_argument("--qty", type=int,
        help="New quantity to set (for --ebay-revise-qty).")
    parser.add_argument("--set", metavar="NAME",
        help="Set name to scope to (for --refresh-market-prices / --price-refresh-run).")
    parser.add_argument("--send", action="store_true",
        help="Email the report (for --price-refresh-message).")
    parser.add_argument("--no-push", action="store_true",
        help="Refresh market prices but send nothing to eBay "
             "(for --price-refresh-run). The changes stay pending and go out "
             "with the next run that pushes those listings.")
    parser.add_argument("--no-browser", action="store_true",
        help="Skip the Chrome step that reads reverse holo prices "
             "(for --price-refresh-run).")
    parser.add_argument("--template-id", metavar="UUID",
        help="listing_templates.id to act on (for --ebay-clone-listing-metadata / "
             "--ebay-set-listing-metadata / --ebay-preview-new-listing / "
             "--ebay-create-listing).")
    parser.add_argument("--from-listing-id", metavar="ITEM_ID",
        help="Existing eBay ItemID to clone listing metadata from "
             "(for --ebay-clone-listing-metadata).")
    parser.add_argument("--metadata-json", metavar="JSON",
        help="JSON object of listing-metadata fields to set "
             "(for --ebay-set-listing-metadata).")
    parser.add_argument("--era", metavar="SERIES",
        help="card_sets.series to scope to, e.g. 'Scarlet & Violet' "
             "(for --ebay-sync-descriptions).")
    parser.add_argument("--all", action="store_true",
        help="Scope to every live template (for --ebay-sync-descriptions).")
    parser.add_argument("--force", action="store_true",
        help="Re-fetch/overwrite even already-filled values "
             "(for --ebay-backfill-nav-images). With --price-refresh-run: "
             "also reprice cards already priced today.")

    args = parser.parse_args()

    if args.tcgplayer_html:
        cmd_tcgplayer_html(args)
    elif args.manual:
        cmd_manual(args)
    elif args.excel_staging:
        cmd_excel_staging(args)
    elif args.review:
        cmd_review(args)
    elif args.approve:
        cmd_approve(args)
    elif args.approve_all:
        cmd_approve_all(args)
    elif args.approve_order:
        cmd_approve_order(args)
    elif args.upload_image:
        cmd_upload_image(args)
    elif args.stock:
        cmd_stock(args)
    elif args.fix_variant:
        cmd_fix_variant(args)
    elif args.ebay_import:
        cmd_ebay_import(args)
    elif args.ebay_verify:
        cmd_ebay_verify(args)
    elif args.ebay_item:
        cmd_ebay_item(args)    
    elif args.ebay_export:
        cmd_ebay_export(args)
    elif args.ebay_neworders:
        cmd_ebay_neworders(args)
    elif args.ebay_pullorders:
        cmd_ebay_pullorders(args)
    elif args.ebay_backfill_orderids:
        cmd_ebay_backfill_orderids(args)
    elif args.ebay_reconcile:
        cmd_ebay_reconcile(args)
    elif args.ebay_set_label_cost:
        cmd_ebay_set_label_cost(args)
    elif args.ebay_syncfees:
        cmd_ebay_syncfees(args)
    elif args.ebay_pullpicking:
        cmd_ebay_pullpicking(args)
    elif args.ebay_finances_test:
        cmd_ebay_finances_test(args)
    elif args.ebay_fulfillment_test:
        cmd_ebay_fulfillment_test(args)
    elif args.ebay_recalc_prices:
        cmd_ebay_recalc_prices(args)
    elif args.ebay_pushprices:
        cmd_ebay_pushprices(args)
    elif args.ebay_push_card:
        cmd_ebay_push_card(args)
    elif args.ebay_remove_card:
        cmd_ebay_remove_card(args)
    elif args.ebay_stage_picture:
        cmd_ebay_stage_picture(args)
    elif args.ebay_revise_qty:
        cmd_ebay_revise_qty(args)
    elif args.ebay_list_policies:
        cmd_ebay_list_policies(args)
    elif args.ebay_clone_listing_metadata:
        cmd_ebay_clone_listing_metadata(args)
    elif args.ebay_set_listing_metadata:
        cmd_ebay_set_listing_metadata(args)
    elif args.ebay_revise_listing_metadata:
        cmd_ebay_revise_listing_metadata(args)
    elif args.ebay_preview_new_listing:
        cmd_ebay_preview_new_listing(args)
    elif args.ebay_create_listing:
        cmd_ebay_create_listing(args)
    elif args.refresh_market_prices:
        cmd_refresh_market_prices(args)
    elif args.tcg_orders_process:
        cmd_tcg_orders_process(args)
    elif args.tcg_catalog_sync:
        cmd_tcg_catalog_sync(args)
    elif args.tcg_catalog_map:
        cmd_tcg_catalog_map(args)
    elif args.tcg_messages_export:
        cmd_tcg_messages_export(args)
    elif args.tcg_orders_status:
        cmd_tcg_orders_status(args)
    elif args.release_tick:
        cmd_release_tick(args)
    elif args.price_refresh_tick:
        cmd_price_refresh_tick(args)
    elif args.price_refresh_run:
        cmd_price_refresh_run(args)
    elif args.price_refresh_message:
        cmd_price_refresh_message(args)
    elif args.ebay_sync_descriptions:
        cmd_ebay_sync_descriptions(args)
    elif args.ebay_backfill_nav_images:
        cmd_ebay_backfill_nav_images(args)
    elif args.ebay_backfill_card_photos:
        cmd_ebay_backfill_card_photos(args)
    elif args.ebay_adopt_untracked_variations:
        cmd_ebay_adopt_untracked_variations(args)
if __name__ == "__main__":
    main()
