"""Custom shipping labels: ship a different quantity than the buyer ordered.

The automatic pipeline sizes and weighs a label from the Etsy order. This
module lets the owner change those quantities (and optionally the box or
the total weight), quote the rate, and — only after an explicit confirm —
buy NEW postage, print it, and keep the previous label in history.

Nothing here buys postage unless ``confirm`` is true. Reprinting never
comes through this path.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field

from .labels import (
    LabelError,
    Labeler,
    format_ounces,
    plan_parcel,
)
from .etsy import EtsyApiError
from .pipeline import STALE_RELEASE_SECONDS, post_tracking
from .printer import Printer, PrintError
from .shippo import ShippoError
from .slip import render_packing_slip
from .store import Store
from .zpl import render_slip_zpl

log = logging.getLogger("etsy-auto-print")


class ConfirmRequired(LabelError):
    """A purchase was requested without the explicit confirm step."""


@dataclass
class CustomRequest:
    quantities: dict[str, int]
    box: str | None = None
    weight_oz: float | None = None
    refund_previous: bool = False


@dataclass
class CustomQuote:
    receipt_id: int
    plan: object
    parcel: dict
    rate: dict
    request: CustomRequest
    existing_label: dict | None = None
    computed_oz: float = 0.0

    @property
    def amount(self) -> str:
        return str(self.rate.get("amount") or "")

    @property
    def currency(self) -> str:
        return str(self.rate.get("currency") or "USD")

    @property
    def service_name(self) -> str:
        return str((self.rate.get("servicelevel") or {}).get("name") or "")

    @property
    def provider(self) -> str:
        return str(self.rate.get("provider") or "")

    def summary_lines(self) -> list[str]:
        plan = self.plan
        lines = [
            f"Box: {plan.preset} "
            f"({format_ounces(plan.length_in)}x{format_ounces(plan.width_in)}"
            f"x{format_ounces(plan.height_in)} in)",
            f"Weight: {format_ounces(plan.total_oz)} oz "
            f"({format_ounces(plan.item_weight_oz)} product + "
            f"{format_ounces(plan.packaging_oz)} box)",
        ]
        if plan.weight_override_oz is not None:
            lines.append(
                f"Weight override: {format_ounces(plan.weight_override_oz)} oz "
                f"(computed {format_ounces(plan.computed_oz)} oz)"
            )
        lines.append(
            f"Rate: {self.provider} {self.service_name} "
            f"{self.amount} {self.currency}".strip()
        )
        if self.existing_label:
            prev = self.existing_label
            lines.append(
                f"This buys NEW postage. The current label is "
                f"{prev.get('carrier', '')} {prev.get('service', '')} "
                f"{prev.get('amount', '')} {prev.get('currency', '')} "
                f"({prev.get('tracking_number', '')}).".replace("  ", " ")
            )
        else:
            lines.append("This buys NEW postage.")
        return lines


@dataclass
class CustomResult:
    quote: CustomQuote
    destination: str
    refund_status: str = ""
    notes: list[str] = field(default_factory=list)


def physical_transactions(receipt: dict) -> list[dict]:
    return [
        txn for txn in (receipt.get("transactions") or [])
        if txn.get("is_digital") is not True
    ]


def quantities_from_receipt(receipt: dict) -> dict[str, int]:
    """SKU -> quantity on the order. Same SKU on two lines is summed."""
    quantities: dict[str, int] = {}
    for txn in physical_transactions(receipt):
        sku = txn.get("sku") or ""
        qty = txn.get("quantity", 1)
        try:
            qty = int(qty)
        except (TypeError, ValueError):
            qty = 1
        quantities[sku] = quantities.get(sku, 0) + max(qty, 0)
    return quantities


def titles_from_receipt(receipt: dict) -> dict[str, str]:
    titles: dict[str, str] = {}
    for txn in physical_transactions(receipt):
        sku = txn.get("sku") or ""
        if sku not in titles:
            titles[sku] = txn.get("title") or sku or "item"
    return titles


def parse_qty_overrides(pairs: list[str]) -> dict[str, int]:
    """Parse ``SKU=qty`` arguments. Quantity 0 drops that SKU."""
    overrides: dict[str, int] = {}
    for raw in pairs:
        if "=" not in raw:
            raise LabelError(
                f"quantity override {raw!r} must look like SKU=qty, for example MUG-1=2"
            )
        sku, _, qty_text = raw.partition("=")
        sku = sku.strip()
        try:
            qty = int(qty_text.strip())
        except ValueError as exc:
            raise LabelError(f"quantity for {sku!r} must be a whole number") from exc
        if qty < 0:
            raise LabelError(f"quantity for {sku!r} cannot be negative")
        overrides[sku] = qty
    return overrides


def merge_quantities(
    receipt: dict, overrides: dict[str, int] | None, catalog: dict
) -> dict[str, int]:
    """Order quantities with overrides applied. Extra SKUs must be in the catalog
    or already on the order."""
    quantities = quantities_from_receipt(receipt)
    known = set(quantities) | {str(sku) for sku in catalog}
    for sku, qty in (overrides or {}).items():
        if sku not in known:
            raise LabelError(
                f"SKU {sku!r} is not on this order or in the product catalog"
            )
        quantities[sku] = qty
    shipping = {sku: qty for sku, qty in quantities.items() if qty > 0}
    if not shipping:
        raise LabelError("custom label needs at least one item with quantity 1 or more")
    return quantities


def receipt_with_quantities(
    receipt: dict, quantities: dict[str, int], catalog_titles: dict[str, str] | None = None
) -> dict:
    """A receipt whose transactions match the custom quantities.

    Address, shipping upgrade and buyer details stay as they were: only what
    goes in the box changes.
    """
    titles = titles_from_receipt(receipt)
    if catalog_titles:
        for sku, title in catalog_titles.items():
            titles.setdefault(sku, title)
    transactions = []
    for sku, qty in quantities.items():
        if qty <= 0:
            continue
        transactions.append({
            "sku": sku,
            "quantity": qty,
            "title": titles.get(sku) or sku or "item",
        })
    # Keep the original shipping method / upgrade so the same service is bought.
    upgrades = {}
    methods = {}
    for txn in physical_transactions(receipt):
        sku = txn.get("sku") or ""
        if txn.get("shipping_upgrade"):
            upgrades[sku] = txn.get("shipping_upgrade")
        if txn.get("shipping_method"):
            methods[sku] = txn.get("shipping_method")
    fallback_upgrade = next(iter(upgrades.values()), None)
    fallback_method = next(iter(methods.values()), None)
    for txn in transactions:
        sku = txn["sku"]
        if sku in upgrades or fallback_upgrade:
            txn["shipping_upgrade"] = upgrades.get(sku) or fallback_upgrade
        if sku in methods or fallback_method:
            txn["shipping_method"] = methods.get(sku) or fallback_method
    custom = dict(receipt)
    custom["transactions"] = transactions
    return custom


def parse_request(
    receipt: dict,
    label_config,
    *,
    overrides: dict[str, int] | None = None,
    box: str | None = None,
    weight_oz: float | str | None = None,
    refund_previous: bool = False,
) -> CustomRequest:
    quantities = merge_quantities(receipt, overrides, label_config.item_weights_oz)
    box_name = (box or "").strip() or None
    weight = None
    if weight_oz is not None and str(weight_oz).strip() != "":
        try:
            weight = float(weight_oz)
        except (TypeError, ValueError) as exc:
            raise LabelError("weight override must be a number of ounces") from exc
    return CustomRequest(
        quantities=quantities,
        box=box_name,
        weight_oz=weight,
        refund_previous=bool(refund_previous),
    )


def plan_custom(receipt: dict, label_config, request: CustomRequest):
    custom = receipt_with_quantities(receipt, request.quantities)
    return plan_parcel(
        custom,
        label_config,
        box_override=request.box,
        weight_override_oz=request.weight_oz,
    )


def quote_custom(
    receipt: dict,
    store: Store,
    labeler: Labeler,
    request: CustomRequest,
) -> CustomQuote:
    """Box, weight and Shippo rate for a custom shipment. Never buys postage."""
    plan = plan_custom(receipt, labeler.config, request)
    parcel = plan.as_shippo()
    custom_receipt = receipt_with_quantities(receipt, request.quantities)
    rate = labeler.quote_rate(custom_receipt, parcel)
    existing = store.get_label(receipt["receipt_id"])
    return CustomQuote(
        receipt_id=receipt["receipt_id"],
        plan=plan,
        parcel=parcel,
        rate=rate,
        request=request,
        existing_label=dict(existing) if existing is not None else None,
        computed_oz=plan.computed_oz,
    )


def _refuse_if_unshippable(receipt: dict) -> None:
    status = str(receipt.get("status") or "").lower()
    if "cancel" in status:
        raise LabelError(f"order is cancelled — Etsy status is {receipt.get('status')!r}")
    if "refund" in status:
        raise LabelError(f"order is refunded — Etsy status is {receipt.get('status')!r}")


def _fresh_receipt(etsy, store: Store, rid: int, fallback: dict) -> dict:
    if etsy is None or not hasattr(etsy, "get_receipt"):
        return fallback
    try:
        fresh = etsy.get_receipt(rid)
    except EtsyApiError as exc:
        raise LabelError(
            f"could not re-check the order before buying postage ({exc})"
        ) from exc
    if not isinstance(fresh, dict):
        raise LabelError("could not re-check the order before buying postage")
    if "receipt_id" not in fresh:
        fresh = {**fresh, "receipt_id": rid}
    store.update_receipt(fresh)
    return fresh


def _claim_if_waiting(store: Store, rid: int, now: float) -> None:
    row = store.get(rid)
    state = row["state"]
    if state in ("new", "waiting"):
        if not store.claim_releasing(rid, "custom label — buying instead of the automatic one"):
            raise LabelError(f"order #{rid} is already being printed")
        return
    if state == "releasing":
        if not store.claim_stale_release(rid, now - STALE_RELEASE_SECONDS):
            raise LabelError(f"order #{rid} is already being printed")


def _ensure_slip(store: Store, printer: Printer, receipt: dict) -> None:
    rid = receipt["receipt_id"]
    events = [e["to_state"] for e in store.events(rid)]
    if "slip_printed" in events:
        return
    try:
        destination = printer.print_slip(
            f"packing-slip-{rid}",
            render_packing_slip(receipt),
            render_slip_zpl(receipt),
        )
    except PrintError as exc:
        raise LabelError(str(exc)) from exc
    state = store.get(rid)["state"]
    if state in ("new", "waiting", "releasing", "held", "awaiting_approval"):
        store.transition(rid, "slip_printed", f"slip -> {destination}")
    else:
        store.note(rid, f"slip -> {destination}")
    log.info("Order #%s: packing slip -> %s", rid, destination)


def _refund_previous(store: Store, labeler: Labeler, previous: dict, rid: int) -> str:
    object_id = previous.get("object_id") or ""
    if not object_id:
        return "no Shippo transaction id on the previous label"
    if bool(previous.get("is_test")) != labeler.client.is_test:
        return "previous label was bought in the other Shippo mode"
    try:
        refund = labeler.client.create_refund(object_id)
    except ShippoError as exc:
        store.note(rid, f"Shippo refund of previous label failed: {exc}")
        return f"refund request failed: {exc}"
    status = str(refund.get("status") or "?")
    store.mark_label_refund(object_id, status)
    store.note(rid, f"Shippo refund requested for previous label: {status}")
    return status


def buy_custom(
    receipt: dict,
    store: Store,
    printer: Printer,
    labeler: Labeler,
    request: CustomRequest,
    *,
    confirm: bool,
    expect_amount: str | None = None,
    etsy=None,
    now: float | None = None,
) -> CustomResult:
    """Buy, print, and record a custom label.

    ``confirm`` must be true. A quote, a form preview, or a missing flag
    never reaches Shippo's purchase call.
    """
    if not confirm:
        raise ConfirmRequired(
            "custom label was not confirmed — postage was not bought. "
            "Re-run with --confirm after checking the quoted cost."
        )

    now = time.time() if now is None else now
    rid = receipt["receipt_id"]
    row = store.get(rid)
    if row is None:
        raise LabelError(f"order #{rid} is not in the local database")
    if store.label_attempted(rid) and store.get_label(rid) is None:
        raise LabelError(
            "a previous label purchase attempt did not record a result — "
            f"search the Shippo dashboard for the order tag before retrying "
            "(clear with: etsy-auto-print clear-attempt)"
        )

    receipt = _fresh_receipt(etsy, store, rid, receipt)
    _refuse_if_unshippable(receipt)
    # Already shipped or already labeled is allowed: a custom label is how
    # a replacement is bought. Cancelled and refunded orders are not.

    quote = quote_custom(receipt, store, labeler, request)
    if expect_amount is not None and str(expect_amount).strip():
        quoted = quote.amount
        if quoted != str(expect_amount).strip():
            raise LabelError(
                f"the rate changed from {expect_amount} to {quoted} {quote.currency} "
                "— postage was not bought. Confirm the new cost."
            )

    previous = dict(store.get_label(rid)) if store.get_label(rid) is not None else None
    already_posted = row["state"] in ("tracking_posted", "done")

    _claim_if_waiting(store, rid, now)
    try:
        _ensure_slip(store, printer, receipt)
        custom_receipt = receipt_with_quantities(receipt, request.quantities)
        labeler.buy_custom_label(
            custom_receipt,
            quote.rate,
            quote.parcel,
            quantities_json=json.dumps(request.quantities, sort_keys=True),
        )
        destination = labeler._print(rid)
        if store.get_approval(rid) is not None:
            store.close_approval(rid, "approved")
    except LabelError as exc:
        current = store.get(rid)
        if current is not None and current["state"] not in ("held", "done"):
            store.hold(rid, str(exc))
        raise

    notes = [f"custom label -> {destination}"]
    refund_status = ""
    if request.refund_previous and previous is not None:
        refund_status = _refund_previous(store, labeler, previous, rid)
        notes.append(f"previous label refund: {refund_status}")
    elif previous is not None:
        notes.append(
            "previous label was not refunded. Tick the refund box next time, "
            "or refund that unused label from the Shippo dashboard. "
            f"`etsy-auto-print refund {rid}` refunds the newest label only."
        )

    if already_posted and etsy is not None:
        label = store.get_label(rid)
        if label is not None and not label["is_test"]:
            result = post_tracking(rid, store, etsy, "custom label replaced the previous tracking")
            if result is True:
                notes.append("new tracking posted to Etsy")
            elif isinstance(result, str):
                store.hold(rid, result)
                raise LabelError(result)

    return CustomResult(
        quote=quote,
        destination=destination,
        refund_status=refund_status,
        notes=notes,
    )


def format_quote(quote: CustomQuote) -> str:
    lines = [f"Custom label for order #{quote.receipt_id}"]
    qty = ", ".join(
        f"{sku or '(no sku)'} x{n}"
        for sku, n in quote.request.quantities.items()
        if n > 0
    )
    lines.append(f"Items: {qty}")
    lines.extend(quote.summary_lines())
    lines.append(
        f"Confirm to buy {quote.amount} {quote.currency}. Nothing is bought until then."
    )
    return "\n".join(lines)
