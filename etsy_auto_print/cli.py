"""Command-line interface.

    etsy-auto-print auth              one-time browser OAuth consent
    etsy-auto-print poll              single poll pass
    etsy-auto-print run               poll forever (systemd target)
    etsy-auto-print status            show every order and its state
    etsy-auto-print check             health-check every connection
    etsy-auto-print show ID           full detail + event history for one order
    etsy-auto-print reprint ID        re-render + re-print a slip (un-holds)
    etsy-auto-print reprint last      re-print the most recent packing slip
    etsy-auto-print reprint-label ID  re-print an already-purchased label
    etsy-auto-print reprint-label last  the most recently purchased/printed label
    etsy-auto-print test-slip         print a sample slip with fake data
    etsy-auto-print products          configured SKUs, weights and boxes
    etsy-auto-print listings          check live listings against those SKUs
    etsy-auto-print test-order        one fake order, slip + label, end to end
    etsy-auto-print print-label FILE  print a label bought elsewhere
    etsy-auto-print mark-shipped      tell Etsy printed orders shipped today
    etsy-auto-print print-now ID      buy postage and print a waiting order now
    etsy-auto-print skip ID           drop a waiting order without buying postage
    etsy-auto-print refund ID         request postage back on an unused label
    etsy-auto-print custom-label ID [SKU=qty ...]
                                      quote a custom label; --confirm buys it
    etsy-auto-print update            pull, install, restart poller and dashboard
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import tempfile
import time
from pathlib import Path
from datetime import datetime

from . import checks, stock
from .about import running_version, version_label
from .update import request_stop, serve_until_stopped
from .auth import AuthError, TokenStore, authorize
from .config import Config, ConfigError, load_config
from .etsy import EtsyApiError, EtsyClient
from .custom_label import (
    ConfirmRequired,
    buy_custom,
    format_quote,
    parse_qty_overrides,
    parse_request,
    quote_custom,
)
from .labels import (
    LabelError,
    Labeler,
    build_address_to,
    compute_parcel,
    format_ounces,
    label_metadata,
    pick_rate,
    required_service,
)
from .notify import Notifier
from .pipeline import (
    StockWatcher,
    advance_order,
    delay_phrase,
    describe_delay,
    format_countdown,
    poll_once,
    post_tracking,
    print_now_order,
    release_timestamp,
    reprint,
    skip_waiting_order,
)
from .pdf2zpl import PdfConvertError
from .printer import FilePrinter, PrintError, get_printer, prepare_for_label_queue
from .shippo import ShippoError, make_client
from .slip import render_packing_slip
from .store import Store
from .zpl import render_slip_zpl

SAMPLE_RECEIPT = {
    "receipt_id": 999999999,
    "name": "Jane Sample",
    # A real, deliverable address: carriers reject invented streets even in
    # test mode, and they do it at purchase time rather than when quoting.
    "first_line": "215 Clayton St",
    "second_line": "",
    "city": "San Francisco",
    "state": "CA",
    "zip": "94117",
    "country_iso": "US",
    "created_timestamp": int(time.time()),
    "is_gift": True,
    "gift_message": "Happy birthday!",
    "message_from_buyer": "Please ship after the 20th.",
    "grandtotal": {"amount": 3450, "divisor": 100, "currency_code": "USD"},
    "transactions": [
        {
            "title": "Hand-thrown ceramic mug",
            "quantity": 2,
            "sku": "MUG-BLUE-12OZ",
            "variations": [{"formatted_name": "Color", "formatted_value": "Ocean Blue"}],
        }
    ],
}


def _build_client(config) -> EtsyClient:
    tokens = TokenStore(config)
    if not tokens.authorized:
        raise AuthError("Not authorized yet — run: etsy-auto-print auth")
    return EtsyClient(config, tokens)


def _build_labeler(config: Config, store: Store, printer) -> Labeler | None:
    if not config.labels.enabled:
        return None
    client = make_client(config.labels.token, config.labels.allow_live)
    if client.is_test:
        logging.info("Shippo TEST mode: labels are fake and free")
    labeler = Labeler(config.labels, store, printer, client)
    labeler.approve_base_url = config.approve_base_url
    return labeler


def _build_notifier(config: Config) -> Notifier:
    return Notifier(config.ntfy_url, config.pushover_user_key,
                    config.pushover_api_token, on_order=config.notify_on_order)


def cmd_auth(config, args) -> int:
    authorize(config, open_browser=not args.no_browser)
    client = _build_client(config)
    me = client.get_me()
    print(f"Connected: user {me.get('user_id')}, shop {client.shop_id}")
    return 0


def cmd_update(config, args) -> int:
    """Re-exec update.sh so there is one update path."""
    script = Path(__file__).resolve().parent.parent / "update.sh"
    if not os.access(script, os.X_OK):
        print(f"Update script is missing or not executable: {script}", file=sys.stderr)
        return 1
    extra = ["--dry-run"] if args.dry_run else []
    try:
        os.execv(script, [str(script), *extra])
    except OSError as exc:
        print(f"Could not run {script}: {exc}", file=sys.stderr)
        return 1


def cmd_poll(config, args) -> int:
    client = _build_client(config)
    store = Store(config.db_path)
    printer = get_printer(config)
    labeler = _build_labeler(config, store, printer)
    notifier = _build_notifier(config)
    watcher = StockWatcher(config.stock, store, notifier)
    n = poll_once(
        client, store, printer, labeler, notifier, watcher,
        config_delay_minutes=config.label_delay_minutes,
    )
    print(f"{n} order(s) made progress.")
    return 0


def cmd_run(config, args) -> int:
    client = _build_client(config)
    store = Store(config.db_path)
    printer = get_printer(config)
    labeler = _build_labeler(config, store, printer)
    notifier = _build_notifier(config)
    watcher = StockWatcher(config.stock, store, notifier)
    # Recorded so `check` can tell when a `git pull` hasn't been followed by
    # a restart: the files are new, but this process still runs the old code.
    store.set_meta("poller_version", running_version())
    delay_amount, delay_unit, delay_seconds = describe_delay(
        store, config.label_delay_minutes
    )
    delay_text = "off" if delay_seconds == 0 else delay_phrase(delay_amount, delay_unit)
    notify_channels = ", ".join(
        c for c in (
            "ntfy" if config.ntfy_url else None,
            "Pushover" if config.pushover_user_key and config.pushover_api_token else None,
        ) if c
    ) or "log only"
    logging.info(
        "etsy-auto-print %s: polling every %ss (printer: %s, labels: %s, "
        "notify: %s, mark shipped: %s, label delay: %s). Ctrl-C to stop.",
        running_version(),
        config.poll_interval,
        config.printer_backend,
        "on" if labeler else "off",
        notify_channels,
        config.labels.mark_shipped if labeler else "n/a",
        delay_text,
    )
    # SIGTERM is how `update` and `systemctl restart` stop this process.
    # Finish the poll already in progress — that is the purchase and the
    # print — and do not start another. A second signal stops immediately.
    stop = {"flag": False, "signal": None}

    def _on_signal(signum, _frame):
        request_stop(stop, signum)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    def _poll():
        try:
            poll_once(
                client, store, printer, labeler, notifier, watcher,
                config_delay_minutes=config.label_delay_minutes,
            )
        except (EtsyApiError, AuthError) as exc:
            # Transient API failures shouldn't kill the service; the next
            # poll retries and nothing is lost (state lives in SQLite).
            logging.error("Poll failed: %s", exc)

    serve_until_stopped(_poll, config.poll_interval, lambda: stop["flag"])
    if stop["flag"]:
        logging.info(
            "Stopped after the current poll (signal %s). A purchase already "
            "started stays claimed, so it is not bought twice.",
            stop["signal"],
        )
    return 0


def cmd_status(config, args) -> int:
    store = Store(config.db_path)
    orders = store.all_orders()
    if not orders:
        print("No orders recorded yet.")
        return 0
    print(f"{'ORDER':<14}{'STATE':<18}{'BUYER':<24}{'UPDATED':<18}NOTE")
    _, _, delay_seconds = describe_delay(store, config.label_delay_minutes)
    status_now = time.time()
    for row in orders:
        updated = datetime.fromtimestamp(row["updated_at"]).strftime("%m-%d %H:%M")
        note = row["error"] or ""
        if not note and row["state"] == "waiting":
            remaining = int(release_timestamp(row, delay_seconds) - status_now)
            note = "prints " + ("due now" if remaining <= 0 else format_countdown(remaining))
        elif not note and row["state"] == "releasing":
            note = "buying postage and printing"
        print(
            f"{row['receipt_id']:<14}{row['state']:<18}"
            f"{(row['buyer_name'] or '?')[:22]:<24}{updated:<18}{note}"
        )
    held = store.in_state("held")
    if held:
        print(f"\n{len(held)} order(s) HELD and need attention (see 'show', then 'reprint').")
    return 0


_CHECK_MARK = {checks.OK: "ok  ", checks.WARN: "warn", checks.FAIL: "FAIL"}


def cmd_check(config, args) -> int:
    """Run every health check — the dashboard's Status page, over SSH.

    Exit code 1 if anything failed, so it can drive a shortcut or a cron
    alert without parsing the output.
    """
    print(f"etsy-auto-print {version_label()}\n")
    results = checks.run_all(config)
    for check in results:
        print(f"[{_CHECK_MARK[check.state]}] {check.name}: {check.detail}")
        for key, value in check.facts.items():
            print(f"           {key}: {value}")
        if check.hint and check.state != checks.OK:
            print(f"           -> {check.hint}")
    failed = [c.name for c in results if c.state == checks.FAIL]
    if failed:
        print(f"\n{len(failed)} check(s) failing: {', '.join(failed)}")
        return 1
    return 0


def cmd_show(config, args) -> int:
    store = Store(config.db_path)
    row = store.get(args.receipt_id)
    if row is None:
        print(f"Order #{args.receipt_id} not found.", file=sys.stderr)
        return 1
    print(f"Order #{row['receipt_id']}  state={row['state']}  buyer={row['buyer_name']}")
    if row["error"]:
        print(f"Held because: {row['error']}")
    label = store.get_label(args.receipt_id)
    if label:
        test = " [TEST]" if label["is_test"] else ""
        print(
            f"Label: {label['carrier']} {label['service']} "
            f"{label['amount']} {label['currency']}{test}\n"
            f"Tracking: {label['tracking_number']}  {label['tracking_url']}"
        )
    history = store.label_history(args.receipt_id)
    if len(history) > 1:
        print("Labels bought:")
        for item in history:
            test = " [TEST]" if item["is_test"] else ""
            refund = f"  refund {item['refund_status']}" if item["refund_status"] else ""
            print(
                f"  {item['kind']}: {item['carrier']} {item['service']} "
                f"{item['amount']} {item['currency']}  {item['tracking_number']}"
                f"{test}{refund}"
            )
    print("\nHistory:")
    for ev in store.events(args.receipt_id):
        at = datetime.fromtimestamp(ev["at"]).strftime("%Y-%m-%d %H:%M:%S")
        print(f"  {at}  {ev['from_state'] or '-':>14} -> {ev['to_state']:<14} {ev['note']}")
    receipt = store.get_receipt_json(args.receipt_id)
    if receipt:
        print("\n" + render_packing_slip(receipt))
    return 0


def order_id_or_last(value: str) -> int | str:
    """An order id, or the word ``last`` for the most recent one."""
    if value.lower() == "last":
        return "last"
    try:
        return int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid order id {value!r}: expected an integer or 'last'"
        ) from None


def _order_phrase(store: Store, receipt_id: int) -> str:
    row = store.get(receipt_id)
    buyer = (row["buyer_name"] or "").strip() if row is not None else ""
    if buyer:
        return f"order #{receipt_id} ({buyer})"
    return f"order #{receipt_id}"


def _resolve_last(store: Store, ref: int | str, *, kind: str) -> int | None:
    """Turn ``last`` into a receipt id. Prints an error and returns None."""
    if ref != "last":
        return int(ref)
    if kind == "label":
        row = store.latest_label()
        if row is None:
            print("No purchased label yet — nothing to reprint.", file=sys.stderr)
            return None
    else:
        row = store.latest_slip()
        if row is None:
            print(
                "No packing slip has been printed yet — nothing to reprint.",
                file=sys.stderr,
            )
            return None
    return int(row["receipt_id"])


def cmd_reprint(config, args) -> int:
    store = Store(config.db_path)
    printer = get_printer(config)
    receipt_id = _resolve_last(store, args.receipt_id, kind="slip")
    if receipt_id is None:
        return 1
    try:
        destination = reprint(receipt_id, store, printer)
    except KeyError as exc:
        print(exc, file=sys.stderr)
        return 1
    except PrintError as exc:
        print(f"Slip reprint failed: {exc}", file=sys.stderr)
        return 1
    if args.receipt_id == "last":
        print(f"Reprinted slip for {_order_phrase(store, receipt_id)} -> {destination}")
    else:
        print(f"Reprinted -> {destination}")
    return 0


def cmd_test_slip(config, args) -> int:
    printer = get_printer(config)
    destination = printer.print_slip(
        "packing-slip-SAMPLE",
        render_packing_slip(SAMPLE_RECEIPT),
        render_slip_zpl(SAMPLE_RECEIPT),
    )
    print(f"Sample slip -> {destination}")
    if config.slip_format == "zpl":
        print("Rendered as ZPL for the label printer (printer.slip_format = \"zpl\").")
    return 0


def cmd_products(config, args) -> int:
    """List the SKUs the shop is configured for, and what each ships as."""
    labels = config.labels
    if not labels.item_weights_oz:
        print("No products configured.")
        print("Add SKUs and weights on the dashboard's Products tab, or in "
              "[labels.item_weights_oz] / the items CSV.")
        return 1
    default = labels.default_parcel or (
        next(iter(labels.parcels)) if len(labels.parcels) == 1 else None
    )
    print(f"{'SKU':<28}{'ITEM OZ':<12}{'LABEL OZ':<12}BOX")
    for sku in sorted(labels.item_weights_oz):
        preset = labels.item_parcels.get(sku) or default or "(unset — will hold)"
        box = labels.parcels.get(preset) if isinstance(preset, str) else None
        item = labels.item_weights_oz[sku]
        if box:
            label_oz = format_ounces(item + box["packaging_oz"])
            dims = f"{preset}  {box['length_in']}x{box['width_in']}x{box['height_in']} in"
        else:
            label_oz = "—"
            dims = preset
        print(f"{sku[:26]:<28}{item:<12}{label_oz:<12}{dims}")
    print(
        f"\n{len(labels.item_weights_oz)} product(s). Item oz is per item SOLD — "
        "for a multi-pack listing that's the whole pack, not one unit."
        "\nLabel oz is one item plus that box's empty weight. A larger order "
        "may step up to another box, which brings its own empty weight."
    )
    return 0


def _is_download_listing(listing: dict) -> bool:
    """An instant-download listing, which never needs a SKU or a label.

    `listing_type` is the documented v3 field ("physical", "download",
    "both"); the others are older//alternate spellings kept because getting
    this wrong is silent. "both" ships something, so it is not a download.

    Anything unrecognised counts as physical: wrongly skipping a real
    listing hides exactly the problem this check exists to find.
    """
    return (
        listing.get("listing_type") == "download"
        or listing.get("is_digital") is True
        or listing.get("type") == "download"
    )


def cmd_listings(config, args) -> int:
    """Cross-check every buyable listing against the configured SKUs.

    The pre-flight for a live shop. Everything else can be tested with fake
    orders, but nothing else answers "is what I actually listed something
    this program can ship?" — and the way that fails is a real buyer waiting
    while their order sits held.
    """
    client = _build_client(config)
    listings, complete = client.get_all_listings()
    if not listings:
        print("No active listings — nothing can be ordered yet.")
        return 0

    known = config.labels.item_weights_oz
    # Exact match is what compute_parcel does, so exact match is what gets
    # checked. A SKU that differs only by case or spacing is the failure
    # most worth naming, because it looks right in both places.
    loose = {sku.strip().casefold(): sku for sku in known}

    problems = 0
    digital = []
    for listing in sorted(listings, key=lambda listing: listing.get("title", "")):
        title = (listing.get("title") or "?")[:60]
        skus = [s for s in (listing.get("skus") or []) if s and s.strip()]
        if _is_download_listing(listing):
            # Nothing is packed or posted, so a missing SKU is correct here,
            # not an oversight. Flagging it would train you to ignore the
            # one check whose whole job is catching a missing SKU.
            digital.append(title)
            continue
        level, why = stock.level_for(listing, config.stock.low_threshold)
        if level == stock.OUT:
            problems += 1
            # A sold-out listing used to vanish from this report entirely,
            # so it read "safe to take an order" while nobody could buy.
            print(f"  STOCK {title}\n          nobody can buy this: {why}")
            continue
        if not skus:
            problems += 1
            # Show what Etsy called it. If a download still lands here, this
            # line names the field value to match on instead of guessing at
            # the schema a second time.
            kind = listing.get("listing_type") or listing.get("type") or "not reported"
            print(f"  HOLD  {title}\n          no SKU set on this listing "
                  f"(Etsy calls it: {kind})")
            continue
        for sku in skus:
            if sku in known:
                note = f"  — {why}" if level == stock.LOW else ""
                qty = listing.get("quantity")
                stocked = f", qty {qty}" if isinstance(qty, int) else ""
                print(f"  ok    {title}\n          {sku}  "
                      f"({known[sku]} oz{stocked}){note}")
            elif near := loose.get(sku.strip().casefold()):
                problems += 1
                print(f"  HOLD  {title}\n          {sku!r} — you have {near!r}, "
                      "which differs only by case or spacing")
            else:
                problems += 1
                print(f"  HOLD  {title}\n          {sku!r} has no weight configured")

    if digital:
        print(f"\n{len(digital)} digital listing(s) — no label needed, skipped:")
        for title in digital:
            print(f"  {title}")
        print("Orders for these complete on their own; nothing prints.")

    listed = {s for listing in listings for s in (listing.get("skus") or []) if s}
    if unsold := sorted(set(known) - listed):
        print(f"\nConfigured but not on any active listing: {', '.join(unsold)}")
        print("Harmless — retired variations, or listings still in draft.")

    if not complete:
        print("\nOnly active listings were visible — a sold-out listing is "
              "\ninvisible to this token. Re-run `etsy-auto-print auth` to grant "
              "\nlistings_r and see them.")

    if problems:
        print(f"\n{problems} problem(s). Each one either HOLDS the order or "
              "stops it being placed at all.")
        print("Fix the SKU on the Etsy listing, or add it on the dashboard's "
              "Products tab, then re-run.")
        return 1
    print(f"\n{len(listings)} active listing(s), every SKU has a weight. "
          "Safe to take an order.")
    return 0


_PRINTABLE = {"pdf": "pdf", "png": "png", "zpl": "zpl", "txt": "zpl"}


def cmd_print_label(config, args) -> int:
    """Send a label file straight to the label printer.

    For labels this program didn't buy — an international one bought through
    Etsy because it fills in the customs form, or a re-download from the
    Shippo dashboard. Uses the same queue and the same raw/rendered choice
    the pipeline uses, so the output matches what a normal order produces.
    """
    path = Path(args.path)
    if not path.is_file():
        print(f"No such file: {path}", file=sys.stderr)
        return 1
    ext = path.suffix.lstrip(".").lower()
    if ext not in _PRINTABLE:
        print(
            f"Don't know how to print {path.suffix or 'a file with no extension'!r} — "
            f"expected one of: {', '.join(sorted(set(_PRINTABLE)))}",
            file=sys.stderr,
        )
        return 1

    data = path.read_bytes()
    if not data:
        print(f"{path} is empty.", file=sys.stderr)
        return 1

    try:
        data, ext, note = prepare_for_label_queue(data, ext, config)
    except PdfConvertError as exc:
        print(f"Could not prepare {path.name} for the label printer: {exc}",
              file=sys.stderr)
        return 1

    if note:
        print(note)
    else:
        print(f"Sending as {ext.upper()} unchanged "
              f"(labels.file_type = {config.labels.file_type!r})")

    printer = get_printer(config)
    for copy in range(max(1, args.copies)):
        try:
            destination = printer.print_bytes(path.stem, data, ext)
        except PrintError as exc:
            print(f"Print failed: {exc}", file=sys.stderr)
            return 1
        print(f"{path.name} -> {destination}")
    return 0


def cmd_test_order(config, args) -> int:
    """Run one fake order through the real pipeline: slip, then label.

    Unlike test-slip and test-label, this goes through advance_order — the
    same code a live order takes — so what comes out of the printer is
    exactly what an unattended order would produce, in the same order.
    """
    client = None
    if config.labels.enabled:
        client = make_client(config.labels.token, config.labels.allow_live)
        if not client.is_test:
            print(
                "Refusing: test-order requires a shippo_test_ token — with a live "
                "token this would buy real postage for a fake address.",
                file=sys.stderr,
            )
            return 1

    # Use SKUs you actually sell where possible: that exercises the real
    # weight and box lookup instead of only proving the printer works.
    known = sorted(config.labels.item_weights_oz)
    skus = args.sku or ([known[0]] if known else [""])
    unknown = [s for s in skus if s and s not in config.labels.item_weights_oz]
    if unknown:
        # Naming the SKUs you *do* have turns "expect a hold" into something
        # you can act on — usually the answer is a typo or a docs placeholder.
        print(f"{', '.join(repr(s) for s in unknown)} not in your product list.")
        if known:
            listed = ", ".join(known[:10]) + (" ..." if len(known) > 10 else "")
            print(f"You have: {listed}")
            print("Expect a hold. Run `etsy-auto-print products` for the full list.")
        else:
            print(
                "Your product list is empty — add SKUs and weights on the "
                "dashboard's Products tab first."
            )

    qty = max(1, args.qty)
    receipt = {
        **SAMPLE_RECEIPT,
        "transactions": [
            {
                "title": f"Test order item ({sku or 'no SKU configured'})",
                "quantity": qty,
                "sku": sku,
                "variations": [],
            }
            for sku in skus
        ],
    }
    listed = ", ".join(f"{qty} x {s}" for s in skus if s)
    print(
        f"Fake order #{receipt['receipt_id']}"
        + (f": {listed}" if listed else " (no SKU — weights not exercised)")
    )

    # Work out the parcel before anything reaches the printer. A real order
    # prints its slip and then holds — you want the paperwork either way — but
    # a test order that cannot possibly finish should not cost a label.
    if config.labels.enabled:
        try:
            parcel = compute_parcel(receipt, config.labels)
        except LabelError as exc:
            print(f"\nNothing printed — this order would be held:\n  {exc}",
                  file=sys.stderr)
            return 1
        # Printed up front so the number you came for survives whatever
        # happens next — a failed purchase shouldn't hide it.
        print(
            f"Declared to the carrier: {parcel['weight']} oz in a "
            f"{parcel['length']} x {parcel['width']} x {parcel['height']} in box"
        )

    # Mirror the configured slip format so the file is what the printer would
    # have received, not a different rendering of it.
    printer = (
        FilePrinter(config.outbox, slip_zpl=config.slip_format == "zpl")
        if args.no_print else get_printer(config)
    )
    if args.no_print:
        print(f"Not printing — output goes to {config.outbox}/")

    # A temporary database keeps the fake order out of `status` and out of the
    # idempotency records that protect real orders.
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "test-orders.db")
        labeler = Labeler(config.labels, store, printer, client) if client else None
        store.register(receipt)
        # No Etsy client is passed, so nothing is ever posted to your shop.
        advance_order(receipt, store, printer, labeler)

        row = store.get(receipt["receipt_id"])
        print()
        for ev in store.events(receipt["receipt_id"]):
            print(f"  {ev['from_state'] or '-':>14} -> {ev['to_state']:<16}{ev['note']}")
        print()
        if row["state"] == "held":
            print(f"HELD: {row['error']}", file=sys.stderr)
            return 1

    if not config.labels.enabled:
        print("Labels are disabled, so only the slip printed "
              "(set [labels] enabled = true to test both).")
    elif config.slip_format == "zpl":
        print("Two labels should have printed: the pick slip, then the shipping "
              "label. They come out paired like this for every real order.")
    else:
        print("The shipping label printed. The slip went to "
              f"{'the slip queue' if config.slip_queue else 'the outbox as a file'} — "
              'set printer.slip_format = "zpl" to print it on the label printer.')
    return 0


def cmd_test_notify(config, args) -> int:
    if not config.ntfy_url and not (config.pushover_user_key and config.pushover_api_token):
        print(
            "No notification channel is configured — set notify.ntfy_url and/or "
            "notify.pushover_user_key + notify.pushover_api_token in config.toml.",
            file=sys.stderr,
        )
        return 1
    _build_notifier(config).send("etsy-auto-print test", "Notifications are working. This is a test.")
    channels = ", ".join(
        c for c in (
            "ntfy" if config.ntfy_url else None,
            "Pushover" if config.pushover_user_key and config.pushover_api_token else None,
        ) if c
    )
    print(f"Sent a test notification via: {channels}")
    return 0


# Fields whose values are buyer PII. Redaction replaces the value but keeps
# null/empty/present distinguishable, so the response *shape* stays readable
# (e.g. whether Etsy populated shipping_method at all).
_PII_FIELDS = frozenset({
    "name", "first_line", "second_line", "city", "zip", "formatted_address",
    "buyer_email", "seller_email", "buyer_user_id", "message_from_buyer",
    "message_from_seller", "message_from_payment", "gift_message",
    "gift_sender", "gift_wrap_price",
})


def _redact(value, key=None):
    if isinstance(value, dict):
        return {k: _redact(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if key in _PII_FIELDS and value not in (None, "", 0):
        return f"<redacted {type(value).__name__}>"
    return value


def _raw_dashboard_password(config_path: str | None) -> str | None:
    """dashboard.password read without validating the rest of the file.

    Used when the config doesn't load: a broken [labels] section must not
    silently drop the password off a dashboard bound to the network.
    """
    import tomllib

    try:
        with open(config_path or "config.toml", "rb") as handle:
            return tomllib.load(handle).get("dashboard", {}).get("password") or None
    except (OSError, tomllib.TOMLDecodeError):
        return None


def cmd_dashboard(config, args) -> int:
    """Serve the local web dashboard."""
    try:
        from .dashboard import create_app
    except ImportError:
        print(
            "The dashboard needs Flask. Install it with:\n"
            '  pip install -e ".[dashboard]"',
            file=sys.stderr,
        )
        return 1

    # config is None when the file on disk doesn't load — the case the
    # dashboard exists to fix. The password still has to be honored, so read
    # it straight out of the TOML rather than skipping the check.
    password = args.password or (
        config.dashboard_password if config else _raw_dashboard_password(args.config)
    )
    if args.host not in ("127.0.0.1", "localhost") and not password:
        print(
            f"Refusing to serve on {args.host} without a password.\n\n"
            "This page shows API tokens that can spend real money, so exposing it\n"
            "to the network unprotected is not safe. Either:\n"
            "  • set dashboard.password in config.toml (or pass --password), or\n"
            "  • leave the default localhost binding and tunnel in:\n"
            f"      ssh -L {args.port}:localhost:{args.port} <user>@<pi>\n"
            f"    then open http://localhost:{args.port}",
            file=sys.stderr,
        )
        return 1

    app = create_app(Path(args.config or "config.toml"), password)
    where = "this machine only" if args.host in ("127.0.0.1", "localhost") else "the local network"
    logging.info("Dashboard on http://%s:%s (reachable from %s)", args.host, args.port, where)
    if args.host in ("127.0.0.1", "localhost"):
        logging.info(
            "Headless? From your laptop: ssh -L %s:localhost:%s <user>@<this-host>",
            args.port, args.port,
        )
    app.run(host=args.host, port=args.port, debug=False)
    return 0


def _marked_shipped_at(receipt: dict):
    """When Etsy was told this order shipped, if it has been."""
    stamps = [
        s.get("shipment_notification_timestamp") or s.get("created_timestamp")
        for s in receipt.get("shipments") or []
    ] + [t.get("shipped_timestamp") for t in receipt.get("transactions") or []]
    stamps = [s for s in stamps if isinstance(s, (int, float)) and s > 0]
    return datetime.fromtimestamp(min(stamps)) if stamps else None


def cmd_ship_by(config, args) -> int:
    """Show the ship-by date Etsy reports for recent orders, with evidence.

    Everything that waits before telling Etsy "shipped" is capped by this
    date, so it has to be there *and* be read correctly. Each line shows the
    raw value Etsy sent and its UTC reading, so a timezone slip is visible,
    and orders whose ship-by is the day they were placed are called out —
    for those, nothing can wait.
    """
    from datetime import timezone

    from .shipdate import etsy_ship_by

    client = _build_client(config)
    receipts = client.get_recent_receipts(limit=args.limit)
    if not receipts:
        print("No orders in this shop yet — nothing to check.")
        return 0

    missing = same_day = 0
    for receipt in receipts:
        rid = receipt.get("receipt_id", "?")
        txns = receipt.get("transactions") or []
        stamp = receipt.get("created_timestamp") or receipt.get("create_timestamp")
        placed = datetime.fromtimestamp(stamp).date() if stamp else None
        placed_text = f"{placed:%a %b %d}" if placed else "?"
        status = str(receipt.get("status") or "")
        deadline = etsy_ship_by(receipt)

        shipped_at = _marked_shipped_at(receipt)
        if shipped_at is not None or receipt.get("is_shipped") is True:
            # Once shipped, Etsy's expected_ship_date follows the actual ship
            # day, so it says nothing about the deadline. What it does show
            # is how long after placing the order Etsy was told.
            placed_at = datetime.fromtimestamp(stamp) if stamp else None
            when = f"{shipped_at:%a %b %d %H:%M}" if shipped_at else "?"
            gap = ""
            if placed_at and shipped_at:
                minutes = int((shipped_at - placed_at).total_seconds() // 60)
                gap = (f"  ({minutes} min after placed)" if minutes < 120
                       else f"  ({minutes // 60} h after placed)")
            placed_when = f"{placed_at:%a %b %d %H:%M}" if placed_at else "?"
            print(f"  shipped   #{rid}  placed {placed_when}  Etsy told {when}{gap}")
            continue

        if deadline:
            raw = min(t["expected_ship_date"] for t in txns
                      if isinstance(t.get("expected_ship_date"), (int, float))
                      and t["expected_ship_date"] > 0)
            utc = datetime.fromtimestamp(raw, tz=timezone.utc)
            flag = ""
            if placed and deadline <= placed:
                same_day += 1
                flag = "  <- same day as placed"
            print(f"  ok        #{rid}  placed {placed_text}  ship by "
                  f"{deadline:%a %b %d}{flag}")
            print(f"            Etsy sent {raw} = {utc:%Y-%m-%d %H:%M} UTC")
        elif txns and all(t.get("is_digital") for t in txns):
            print(f"  digital   #{rid}  placed {placed_text}  nothing to ship")
        elif "cancel" in status.lower() or "refund" in status.lower():
            print(f"  {status.lower()[:9]:<9} #{rid}  placed {placed_text}  "
                  "not shipping — no ship-by needed")
        elif any("expected_ship_date" in t for t in txns):
            missing += 1
            print(f"  EMPTY     #{rid}  placed {placed_text}  expected_ship_date "
                  f"is present but blank (status: {status or 'unknown'})")
        else:
            missing += 1
            seen = sorted({key for t in txns for key in t if "ship" in key.lower()}
                          | {key for key in receipt if "ship" in key.lower()})
            print(f"  MISSING   #{rid}  placed {placed_text}  no ship-by field")
            print(f"            ship-related fields Etsy sent: {', '.join(seen) or 'none'}")

    print()
    if same_day:
        print(
            f"{same_day} order(s) must ship the same day they were placed, "
            "according to Etsy.\nFor those, nothing can wait: telling Etsy "
            "any later would count as a late shipment, so both "
            "next_business_day and carrier_scan tell Etsy immediately.\n"
            "If that isn't how you work, check the processing time on your "
            "Etsy shipping profile — or tell me what Etsy shows as \"Ship by\" "
            "for one of these orders, in case this is being misread."
        )
    if missing:
        print(f"{missing} open order(s) had no usable ship-by date; those fall "
              "back to the next business day.")
        return 1
    if not same_day and not missing:
        print("Only orders not yet shipped show a real ship-by deadline — Etsy "
              "rewrites it once an order ships.\nIf the open orders above look "
              'right, it\'s safe to use mark_shipped = "carrier_scan".')
    return 0


def cmd_track(config, args) -> int:
    """What Shippo says about a parcel right now — i.e. has USPS scanned it?

    carrier_scan tells Etsy "shipped" the moment this reads TRANSIT or
    later. Checking it on a real parcel is how to know that works, rather
    than trusting that it does.
    """
    from .shipdate import CARRIER_HAS_IT

    store = Store(config.db_path)
    label = store.get_label(args.receipt_id)
    if label is None:
        print(f"No label recorded for order #{args.receipt_id}.", file=sys.stderr)
        return 1
    if label["is_test"]:
        print("Test label — Shippo never updates tracking for those.")
        return 0
    client = make_client(config.labels.token, config.labels.allow_live)
    try:
        status = client.tracking_status(label["carrier"], label["tracking_number"])
    except ShippoError as exc:
        print(f"Couldn't ask Shippo: {exc}", file=sys.stderr)
        return 1
    scanned = status in CARRIER_HAS_IT
    print(f"#{args.receipt_id}  {label['carrier']} {label['tracking_number']}")
    print(f"Shippo status: {status}")
    print("USPS has it — carrier_scan would tell Etsy now." if scanned else
          "Not scanned yet — carrier_scan keeps waiting (up to the ship-by date).")
    return 0


def cmd_dump_receipt(config, args) -> int:
    """Print the raw JSON Etsy returns for a receipt (for inspection/debugging)."""
    import json

    client = _build_client(config)
    if args.receipt_id:
        receipts = [client.get_receipt(args.receipt_id)]
    else:
        receipts = client.get_recent_receipts(limit=args.limit)
        if not receipts:
            print("No receipts found in this shop at all.", file=sys.stderr)
            return 1

    for receipt in receipts:
        data = receipt if args.raw else _redact(receipt)
        print(json.dumps(data, indent=2, sort_keys=True))
        print()

    if not args.raw:
        print(
            "# Buyer details are redacted; pass --raw to see them. Redacted values "
            "still show whether Etsy populated the field (null vs <redacted>).",
            file=sys.stderr,
        )
    return 0


def cmd_print_now(config, args) -> int:
    """Buy postage and print one waiting order, without the rest of the delay."""
    store = Store(config.db_path)
    printer = get_printer(config)
    labeler = _build_labeler(config, store, printer)
    try:
        etsy = _build_client(config)
    except AuthError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    try:
        ok, message = print_now_order(
            args.receipt_id, store, printer, labeler, etsy, _build_notifier(config),
            config_delay_minutes=config.label_delay_minutes,
        )
    except (KeyError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(message)
    return 0 if ok else 1


def cmd_skip(config, args) -> int:
    """Drop a waiting order. Postage is not bought."""
    store = Store(config.db_path)
    try:
        note = skip_waiting_order(store, args.receipt_id)
    except (KeyError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Order #{args.receipt_id}: {note}")
    return 0


def cmd_retry(config, args) -> int:
    """Re-run the pipeline for a held order after fixing the cause."""
    store = Store(config.db_path)
    printer = get_printer(config)
    labeler = _build_labeler(config, store, printer)
    receipt = store.get_receipt_json(args.receipt_id)
    if receipt is None:
        print(f"Order #{args.receipt_id} not found.", file=sys.stderr)
        return 1
    row = store.get(args.receipt_id)
    if row["state"] == "held":
        # Resume from the furthest completed step.
        events = [e["to_state"] for e in store.events(args.receipt_id)]
        if "label_printed" in events and store.get_label(args.receipt_id):
            resume = "label_printed"
        elif store.get_label(args.receipt_id):
            resume = "label_purchased"
        elif "slip_printed" in events:
            resume = "slip_printed"
        else:
            resume = "new"
        store.transition(args.receipt_id, resume, "manual retry")
    try:
        etsy = _build_client(config)
    except AuthError:
        etsy = None  # slip/label steps still work without Etsy auth
    if advance_order(receipt, store, printer, labeler, etsy, _build_notifier(config)):
        print(f"Order #{args.receipt_id} advanced to {store.get(args.receipt_id)['state']}.")
        return 0
    print(f"Order #{args.receipt_id} did not advance (state: {store.get(args.receipt_id)['state']}).")
    return 1


def cmd_reprint_label(config, args) -> int:
    """Re-send an already-purchased label. Never buys postage."""
    store = Store(config.db_path)
    printer = get_printer(config)
    labeler = _build_labeler(config, store, printer)
    if labeler is None:
        print("Labels are not enabled in config.toml.", file=sys.stderr)
        return 1
    receipt_id = _resolve_last(store, args.receipt_id, kind="label")
    if receipt_id is None:
        return 1
    if store.get_label(receipt_id) is None:
        print(f"No purchased label for order #{receipt_id}.", file=sys.stderr)
        return 1
    destination = labeler._print(receipt_id)
    print(f"Reprinted label for {_order_phrase(store, receipt_id)} -> {destination}")
    return 0


def cmd_clear_attempt(config, args) -> int:
    store = Store(config.db_path)
    if not store.label_attempted(args.receipt_id):
        print(f"No pending purchase attempt for order #{args.receipt_id}.")
        return 0
    store.clear_label_attempt(args.receipt_id)
    print(
        f"Cleared. Only do this after confirming in the Shippo dashboard that "
        f"order #{args.receipt_id} was NOT charged.\n"
        f"Every purchase is tagged, so search the dashboard for: "
        f"{label_metadata(args.receipt_id)}\n"
        f"If a charge IS there, do not retry — the label exists. Print it from "
        f"Shippo, or refund it there and then retry."
    )
    return 0


def cmd_quote(config, args) -> int:
    """Show available rates for an order without buying anything."""
    store = Store(config.db_path)
    if not config.labels.enabled:
        print("Labels are not enabled in config.toml.", file=sys.stderr)
        return 1
    receipt = store.get_receipt_json(args.receipt_id)
    if receipt is None:
        print(f"Order #{args.receipt_id} not found.", file=sys.stderr)
        return 1
    client = make_client(config.labels.token, config.labels.allow_live)
    parcel = compute_parcel(receipt, config.labels)
    shipment = client.create_shipment(
        config.labels.ship_from, build_address_to(receipt), parcel
    )
    rates = shipment.get("rates", [])
    if not rates:
        print("No rates returned.")
        return 1
    service = required_service(receipt, config.labels)
    chosen = pick_rate(rates, config.labels.allowed_providers, service)
    print(f"Parcel: {parcel['weight']} oz  ({'TEST' if client.is_test else 'LIVE'})")
    if service:
        print(f"Buyer's shipping service requires: {service}")
    _print_rates(rates, chosen)
    return 0


def _columns(rows: list[tuple[str, ...]], gap: str = "  ") -> list[str]:
    """Pad columns to their own widest cell, so nothing ever runs together.

    Fixed widths silently fail on the long names — a 46-character token in a
    44-wide column butts straight against the next field, which is exactly
    where the international service levels live.
    """
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))] if rows else []
    return [
        gap.join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip()
        for row in rows
    ]


def _print_rates(rates: list[dict], chosen: dict | None = None) -> None:
    rows = []
    for r in sorted(rates, key=lambda r: float(r["amount"])):
        level = r.get("servicelevel", {})
        rows.append((
            f"{r['amount']:>7} {r['currency']}",
            r.get("provider", ""),
            level.get("name", ""),
            level.get("token", ""),
            f"~{r['estimated_days']}d" if r.get("estimated_days") else "",
            " <== would buy" if chosen and r["object_id"] == chosen["object_id"] else "",
        ))
    for line in _columns(rows):
        print(f"  {line}")


# A real, deliverable international address, so the international service
# tokens can be verified too — three of Etsy's six services are international
# and none of them appear in a domestic quote.
SAMPLE_ADDRESS_INTL = {
    "name": "Sample Recipient",
    "street1": "290 Bremner Blvd",
    "city": "Toronto",
    "state": "ON",
    "zip": "M5V 3L9",
    "country": "CA",
}


def cmd_services(config, args) -> int:
    """List the service tokens your Shippo account actually quotes.

    Shippo's published docs are the wrong source for this: they describe the
    catalogue, not what your account is enabled for, and tokens have been
    retired before (usps_first and usps_parcel_select went away in 2023). The
    rates your own account returns are the ground truth, so ask it.
    """
    if not config.labels.enabled:
        print("Labels are not enabled in config.toml.", file=sys.stderr)
        return 1
    client = make_client(config.labels.token, config.labels.allow_live)
    parcel = {
        "length": config.labels.parcel["length_in"],
        "width": config.labels.parcel["width_in"],
        "height": config.labels.parcel["height_in"],
        "distance_unit": "in",
        "weight": args.weight_oz,
        "mass_unit": "oz",
    }

    destinations = [
        ("Domestic", build_address_to(SAMPLE_RECEIPT)),
        ("International", SAMPLE_ADDRESS_INTL),
    ]
    quoted: dict[str, str] = {}          # token -> display name
    for label, address in destinations:
        where = f"{address['city']}, {address.get('state') or address['country']}"
        print(f"\n{label} — {args.weight_oz} oz to {where} "
              f"({'TEST' if client.is_test else 'LIVE'}):\n")
        try:
            rates = client.create_shipment(
                config.labels.ship_from, address, parcel
            ).get("rates", [])
        except ShippoError as exc:
            print(f"  no quote: {exc}"[:300])
            continue
        if not rates:
            print("  no rates returned")
            continue
        _print_rates(rates)
        for rate in rates:
            level = rate.get("servicelevel", {})
            if level.get("token"):
                quoted[level["token"]] = level.get("name", "")

    if not quoted:
        print("\nNothing quoted — check [labels.ship_from] and your Shippo account.")
        return 1

    # The point of the exercise: is every token the shipping-service map
    # points at something this account can actually buy?
    print("\n[labels.service_map] targets:")
    mapped = sorted(config.labels.service_map.items())
    missing = [(name, token) for name, token in mapped if token not in quoted]
    rows = [("ok" if token in quoted else "???", token, f"<- {name}")
            for name, token in sorted(mapped, key=lambda nt: nt[1] not in quoted)]
    for line in _columns(rows):
        print(f"  {line}")
    if missing:
        print(
            "\n'???' means the token was not quoted for either sample above. That "
            "\nmay just be this weight or destination — but if a buyer picks that "
            "\nservice and it still isn't quoted, the order HOLDS rather than "
            "\nshipping the wrong thing. Worth checking before you rely on it."
        )
    print(
        "\nThe third column of each rate table is the Shippo service token: the "
        "\nright-hand side of [labels.service_map] in config.toml."
    )
    return 0


def _read_scans(stream) -> list[int]:
    """Order numbers typed or scanned one per line, until a blank line.

    A USB barcode scanner is a keyboard that types the pick slip's barcode —
    the order number — and presses Enter, so scanning parcels at the door
    needs nothing more than this.
    """
    print("Scan each parcel's pick slip (or type the order number). "
          "Blank line to finish.")
    ids = []
    for line in stream:
        line = line.strip()
        if not line:
            break
        digits = "".join(ch for ch in line if ch.isdigit())
        if not digits:
            print(f"  {line!r} isn't an order number — skipped")
            continue
        ids.append(int(digits))
        print(f"  #{digits}")
    return ids


def cmd_mark_shipped(config, args) -> int:
    """Tell Etsy now, for parcels going out before their scheduled day.

    By default Etsy hears on the next business day after the label prints,
    because that's when a parcel usually reaches the post office. On days it
    goes the same day, this skips the wait so the buyer's estimate is right.
    """
    client = _build_client(config)
    store = Store(config.db_path)
    if args.all:
        ids = [row["receipt_id"] for row in store.in_state("label_printed")]
    elif args.receipt_ids:
        ids = args.receipt_ids
    else:
        ids = _read_scans(sys.stdin)

    if not ids:
        print("Nothing waiting to be marked shipped.")
        return 0

    failures = 0
    for rid in ids:
        row = store.get(rid)
        if row is None:
            print(f"#{rid}: not an order this program knows about")
            failures += 1
            continue
        if row["state"] != "label_printed":
            print(f"#{rid}: {row['state']} — nothing to mark")
            continue
        result = post_tracking(rid, store, client, "marked shipped by hand")
        if result is True:
            print(f"#{rid}: Etsy told it shipped today")
        elif result is None:
            print(f"#{rid}: test label — never sent to Etsy")
        else:
            print(f"#{rid}: {result}")
            failures += 1
    return 1 if failures else 0


def cmd_custom_label(config, args) -> int:
    """Quote a custom-quantity label, and buy it only with --confirm."""
    store = Store(config.db_path)
    if not config.labels.enabled:
        print("Labels are not enabled in config.toml.", file=sys.stderr)
        return 1
    receipt = store.get_receipt_json(args.receipt_id)
    if receipt is None:
        print(f"Order #{args.receipt_id} not found.", file=sys.stderr)
        return 1
    printer = get_printer(config)
    labeler = _build_labeler(config, store, printer)
    if labeler is None:
        print("Labels are not enabled in config.toml.", file=sys.stderr)
        return 1
    try:
        overrides = parse_qty_overrides(args.quantities)
        request = parse_request(
            receipt,
            config.labels,
            overrides=overrides,
            box=args.box,
            weight_oz=args.weight_oz,
            refund_previous=args.refund_previous,
        )
        quote = quote_custom(receipt, store, labeler, request)
    except LabelError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(format_quote(quote))
    if not args.confirm:
        print("Postage was not bought. Re-run with --confirm to buy this label.")
        return 0

    try:
        etsy = _build_client(config)
    except AuthError:
        etsy = None
    try:
        result = buy_custom(
            receipt,
            store,
            printer,
            labeler,
            request,
            confirm=True,
            expect_amount=args.expect_amount or quote.amount,
            etsy=etsy,
        )
    except (LabelError, ConfirmRequired) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Bought and printed custom label -> {result.destination}")
    for note in result.notes:
        print(note)
    return 0


def cmd_refund(config, args) -> int:
    """Ask Shippo for the postage back on a label that will never be used.

    Not automatic and not instant: since April 2024 Shippo stops refunding
    unused USPS labels on its own, the request must land within 90 days of
    purchase, and it is rejected outright once the carrier has scanned the
    parcel. So this is a deliberate command, never something the poller does.
    """
    store = Store(config.db_path)
    if not config.labels.enabled:
        print("Labels are not enabled in config.toml.", file=sys.stderr)
        return 1
    label = store.get_label(args.receipt_id)
    if label is None:
        print(f"No label purchased for order #{args.receipt_id}.", file=sys.stderr)
        return 1
    if not label["object_id"]:
        print(
            f"Order #{args.receipt_id} has a label row with no Shippo transaction "
            "id, so there is nothing to refund by API. Refund it from the Shippo "
            "dashboard instead.",
            file=sys.stderr,
        )
        return 1

    client = make_client(config.labels.token, config.labels.allow_live)
    if bool(label["is_test"]) != client.is_test:
        # Test and live objects are separate universes in Shippo: the other
        # mode's token gets a 404 for this transaction. Say so plainly rather
        # than let it surface as "not found".
        bought, now = ("TEST", "LIVE") if label["is_test"] else ("LIVE", "TEST")
        print(
            f"Order #{args.receipt_id}'s label was bought with a {bought} token but "
            f"labels.shippo_token is now {now}. Shippo keeps the two apart, so this "
            "refund cannot be requested with the current token.",
            file=sys.stderr,
        )
        return 1
    if label["is_test"]:
        print("TEST mode: Shippo always reports success and never invoices.")

    print(f"Requesting refund of {label['amount']} {label['currency']} "
          f"({label['carrier']} {label['service']}, {label['tracking_number']})")
    try:
        refund = client.create_refund(label["object_id"])
    except ShippoError as exc:
        print(f"Refund request failed: {exc}", file=sys.stderr)
        return 1

    status = refund.get("status", "?")
    print(f"Status: {status}")
    print({
        "QUEUED": "Shippo is processing the request.",
        "PENDING": "Waiting on carrier tracking data — up to 14 days.",
        "SUCCESS": "Accepted. It lands as a credit on your next Shippo invoice.",
        "ERROR": "Rejected — the label was already used or scanned.",
    }.get(status, "Check the Shippo dashboard for the outcome."))
    if status != "ERROR":
        print("Do not ship this parcel with that label; a refunded label is rejected.")
    store.note(args.receipt_id, f"Shippo refund requested: {status}")
    store.mark_label_refund(label["object_id"], status)
    return 0


# Derived so the two sample paths can't drift apart again.
SAMPLE_ADDRESS_TO = build_address_to(SAMPLE_RECEIPT)


def cmd_test_label(config, args) -> int:
    """Buy and print a TEST label end-to-end, without touching the order db."""
    if not config.labels.enabled:
        print("Labels are not enabled in config.toml.", file=sys.stderr)
        return 1
    client = make_client(config.labels.token, config.labels.allow_live)
    if not client.is_test:
        print("Refusing: test-label requires a shippo_test_ token.", file=sys.stderr)
        return 1
    printer = get_printer(config)
    parcel = {
        "length": config.labels.parcel["length_in"],
        "width": config.labels.parcel["width_in"],
        "height": config.labels.parcel["height_in"],
        "distance_unit": "in",
        "weight": config.labels.parcel["packaging_oz"] + 8,
        "mass_unit": "oz",
    }
    shipment = client.create_shipment(config.labels.ship_from, SAMPLE_ADDRESS_TO, parcel)
    rate = pick_rate(shipment.get("rates", []), config.labels.allowed_providers)
    print(f"Buying TEST label: {rate['provider']} {rate['servicelevel']['name']} "
          f"{rate['amount']} {rate['currency']}")
    txn = client.buy_label(rate["object_id"], config.labels.file_type)
    if txn.get("status") != "SUCCESS":
        msgs = "; ".join(m.get("text", str(m)) for m in txn.get("messages", []))
        print(f"Purchase failed: {msgs or txn.get('status')}", file=sys.stderr)
        return 1
    ext = {"ZPLII": "zpl", "PNG": "png"}.get(config.labels.file_type, "pdf")
    destination = printer.print_bytes("label-TEST", client.download(txn["label_url"]), ext)
    print(f"Tracking (test): {txn.get('tracking_number')}")
    print(f"Label -> {destination}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="etsy-auto-print",
        description="Automatic packing slips (phase 1) for Etsy orders.",
    )
    parser.add_argument("-c", "--config", default=None, help="path to config.toml")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("auth", help="run the one-time OAuth consent flow")
    p.add_argument("--no-browser", action="store_true", help="print the URL instead of opening a browser")
    p.set_defaults(func=cmd_auth)

    sub.add_parser("poll", help="check for new orders once").set_defaults(func=cmd_poll)
    sub.add_parser("run", help="poll continuously").set_defaults(func=cmd_run)
    p = sub.add_parser(
        "update",
        help="pull the latest code, install dependencies, restart poller and dashboard",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would be pulled, installed, and restarted",
    )
    p.set_defaults(func=cmd_update, needs_config=False)
    sub.add_parser("status", help="list orders and states").set_defaults(func=cmd_status)
    sub.add_parser(
        "check", help="health-check every connection (Etsy, Shippo, printer, ...)"
    ).set_defaults(func=cmd_check)

    p = sub.add_parser("show", help="details + history for one order")
    p.add_argument("receipt_id", type=int)
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("reprint", help="re-print a packing slip")
    p.add_argument(
        "receipt_id",
        type=order_id_or_last,
        help="order id, or 'last' for the most recently printed slip",
    )
    p.set_defaults(func=cmd_reprint)

    sub.add_parser("test-slip", help="print a sample slip with fake data").set_defaults(
        func=cmd_test_slip
    )
    sub.add_parser("test-label", help="buy + print a Shippo TEST label").set_defaults(
        func=cmd_test_label
    )

    sub.add_parser(
        "products", help="list your configured SKUs, weights and boxes"
    ).set_defaults(func=cmd_products)

    sub.add_parser(
        "listings", help="check every live Etsy listing has a SKU you can ship"
    ).set_defaults(func=cmd_listings)

    p = sub.add_parser(
        "print-label", help="send a PDF/PNG/ZPL label file to the label printer"
    )
    p.add_argument("path", help="the label file, e.g. one downloaded from Etsy")
    p.add_argument("--copies", type=int, default=1)
    p.set_defaults(func=cmd_print_label)

    p = sub.add_parser(
        "test-order",
        help="run one fake order through the whole pipeline (slip + label)",
    )
    p.add_argument(
        "--sku", action="append",
        help="test a specific product; repeat it to test a multi-item order",
    )
    p.add_argument(
        "--qty", type=int, default=1,
        help="quantity of each SKU (default 1) — checks weight scaling and box capacity",
    )
    p.add_argument(
        "--no-print", action="store_true",
        help="write the slip and label to the outbox instead of the printer",
    )
    p.set_defaults(func=cmd_test_order)
    sub.add_parser("test-notify", help="send a test ntfy notification").set_defaults(
        func=cmd_test_notify
    )

    p = sub.add_parser("retry", help="re-run the pipeline for a held order")
    p.add_argument("receipt_id", type=int)
    p.set_defaults(func=cmd_retry)

    p = sub.add_parser(
        "print-now", help="buy postage and print a waiting order immediately"
    )
    p.add_argument("receipt_id", type=int)
    p.set_defaults(func=cmd_print_now)

    p = sub.add_parser(
        "skip", help="drop a waiting order without buying postage"
    )
    p.add_argument("receipt_id", type=int)
    p.set_defaults(func=cmd_skip)

    p = sub.add_parser(
        "reprint-label",
        help="re-print an already-purchased label (never buys postage)",
    )
    p.add_argument(
        "receipt_id",
        type=order_id_or_last,
        help="order id, or 'last' for the most recently purchased or printed label",
    )
    p.set_defaults(func=cmd_reprint_label)

    p = sub.add_parser(
        "services", help="list Shippo service tokens for [labels.service_map]"
    )
    p.add_argument(
        "--weight-oz", type=float, default=16.0,
        help="parcel weight to quote (default 16); services vary by weight",
    )
    p.set_defaults(func=cmd_services)

    p = sub.add_parser("quote", help="show shipping rates for an order (no purchase)")
    p.add_argument("receipt_id", type=int)
    p.set_defaults(func=cmd_quote)

    p = sub.add_parser("dashboard", help="serve the local web dashboard")
    p.add_argument("--host", default="127.0.0.1",
                   help="bind address (default localhost; 0.0.0.0 needs a password)")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--password", default=None, help="overrides dashboard.password in config")
    # The dashboard is how a bad config gets fixed, so it must start with one.
    p.set_defaults(func=cmd_dashboard, needs_config=False)

    p = sub.add_parser(
        "dump-receipt", help="print the raw JSON Etsy returns for recent order(s)"
    )
    p.add_argument("receipt_id", type=int, nargs="?", help="specific order; default: most recent")
    p.add_argument("--limit", type=int, default=1, help="how many recent receipts (default 1)")
    p.add_argument("--raw", action="store_true", help="include buyer PII (default: redacted)")
    p.set_defaults(func=cmd_dump_receipt)

    p = sub.add_parser(
        "clear-attempt", help="clear a stuck purchase-attempt marker (see docs first)"
    )
    p.add_argument("receipt_id", type=int)
    p.set_defaults(func=cmd_clear_attempt)

    p = sub.add_parser("track", help="has USPS scanned this order's parcel yet?")
    p.add_argument("receipt_id", type=int)
    p.set_defaults(func=cmd_track)

    p = sub.add_parser(
        "ship-by", help="check Etsy's ship-by date is readable on recent orders"
    )
    p.add_argument("--limit", type=int, default=10,
                   help="how many recent orders to check (default 10)")
    p.set_defaults(func=cmd_ship_by)

    p = sub.add_parser(
        "mark-shipped",
        help="tell Etsy a printed order shipped today, instead of next business day",
    )
    p.add_argument("receipt_ids", type=int, nargs="*",
                   help="order numbers; omit to scan pick slips one per line")
    p.add_argument("--all", action="store_true",
                   help="every order that's printed and waiting")
    p.set_defaults(func=cmd_mark_shipped)

    p = sub.add_parser(
        "refund", help="request postage back on an unused label (within 90 days)"
    )
    p.add_argument("receipt_id", type=int)
    p.set_defaults(func=cmd_refund)

    p = sub.add_parser(
        "custom-label",
        help="quote or buy a label for custom quantities (needs --confirm to buy)",
    )
    p.add_argument("receipt_id", type=int)
    p.add_argument(
        "quantities",
        nargs="*",
        help="SKU=qty overrides, for example MUG-1=2. Unlisted SKUs keep the order quantity.",
    )
    p.add_argument("--box", default=None, help="packaging preset to use instead of the automatic box")
    p.add_argument(
        "--weight-oz",
        default=None,
        help="total label weight in ounces, instead of items plus box",
    )
    p.add_argument(
        "--refund-previous",
        action="store_true",
        help="after buying, ask Shippo to refund the previous unused label",
    )
    p.add_argument(
        "--confirm",
        action="store_true",
        help="buy the quoted postage. Without this flag the command only quotes.",
    )
    p.add_argument(
        "--expect-amount",
        default=None,
        help="refuse to buy if the rate is no longer this amount",
    )
    p.set_defaults(func=cmd_custom_label)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    try:
        try:
            config = load_config(args.config)
        except ConfigError as exc:
            if getattr(args, "needs_config", True):
                raise
            # A command that repairs the config can't be gated on the config
            # being repaired. Say what's wrong and carry on without one.
            print(f"Config problem: {exc}\n", file=sys.stderr)
            print(
                "Starting anyway so you can fix it — the Config tab edits the "
                "file directly and doesn't need it to load.\n",
                file=sys.stderr,
            )
            config = None
        return args.func(config, args)
    except (ConfigError, AuthError, EtsyApiError, LabelError, ShippoError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
