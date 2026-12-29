"""Label purchase and printing (phase 2).

Turns an Etsy receipt into a purchased, printed shipping label via Shippo:

    address -> validate -> parcel (from config presets) -> rates ->
    cheapest allowed rate -> buy -> download -> print

Anything that can't be resolved automatically raises LabelError, and the
pipeline holds the order for human review instead of guessing. Purchases are
guarded twice: the labels table records completed purchases (never buy twice)
and the attempts table records purchases *in flight*, so a crash between
"charged by Shippo" and "recorded locally" can never silently double-buy.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .config import normalize_service
from .printer import Printer, PrintError
from .shippo import ShippoClient, ShippoError
from .store import Store

log = logging.getLogger("etsy-auto-print")

_EXT_BY_FILE_TYPE = {"ZPLII": "zpl", "PNG": "png"}


class LabelError(Exception):
    """A holdable failure: the order needs a human, not a retry loop."""


def build_address_to(receipt: dict) -> dict:
    missing = [k for k in ("name", "first_line", "city", "zip", "country_iso") if not receipt.get(k)]
    if missing:
        raise LabelError(f"receipt is missing address fields: {', '.join(missing)}")
    return {
        "name": receipt["name"],
        "street1": receipt["first_line"],
        "street2": receipt.get("second_line") or "",
        "city": receipt["city"],
        "state": receipt.get("state") or "",
        "zip": receipt["zip"],
        "country": receipt["country_iso"],
    }


def _preset_for_sku(sku: str, title: str, label_config) -> str:
    name = label_config.item_parcels.get(sku) or label_config.default_parcel
    if name is None:
        if len(label_config.parcels) == 1:
            return next(iter(label_config.parcels))
        raise LabelError(
            f"no box size configured for SKU {sku!r} ({title}) — "
            "add it to [labels.item_parcels] or set labels.default_parcel"
        )
    if name not in label_config.parcels:
        raise LabelError(f"SKU {sku!r} ({title}) maps to unknown parcel preset {name!r}")
    return name


def _volume(box: dict) -> float:
    return box["length_in"] * box["width_in"] * box["height_in"]


def _holds(box: dict, item_count: int) -> bool:
    """A preset with no max_items declares no limit, so it holds anything."""
    limit = box.get("max_items")
    return limit is None or limit >= item_count


@dataclass(frozen=True)
class ParcelPlan:
    """The one box an order ships in, and how its label weight was built.

    ``total_oz`` is the product weights plus this box's empty weight. The
    dict sent to Shippo is ``as_shippo()`` — dimensions and that total, and
    nothing else.
    """

    preset: str
    length_in: float
    width_in: float
    height_in: float
    packaging_oz: float
    item_weight_oz: float
    # When set, this is the weight sent to Shippo instead of items + box.
    # The computed figures stay on the plan so the form can still show them.
    weight_override_oz: float | None = None

    @property
    def computed_oz(self) -> float:
        return self.packaging_oz + self.item_weight_oz

    @property
    def total_oz(self) -> float:
        if self.weight_override_oz is not None:
            return self.weight_override_oz
        return self.computed_oz

    def as_shippo(self) -> dict:
        return {
            "length": self.length_in,
            "width": self.width_in,
            "height": self.height_in,
            "distance_unit": "in",
            "weight": round(self.total_oz, 2),
            "mass_unit": "oz",
        }


def plan_parcel(
    receipt: dict,
    label_config,
    *,
    box_override: str | None = None,
    weight_override_oz: float | None = None,
) -> ParcelPlan:
    """One box per order. Each item is mapped to a parcel preset (by SKU, or
    the shop's default/only preset); if an order mixes items that map to
    different presets, everything ships in the single largest one by volume.
    Weight sums every item's own weight (x quantity) into that box.

    Box *dimensions* don't scale with quantity — five mugs don't fit in a
    one-mug box. A preset can declare max_items; when an order exceeds it we
    step up to the smallest configured box that does hold that many, and hold
    the order only when nothing does. Never ship a label whose dimensions are
    a lie, but don't hold an order the shop already owns a box for either.

    The empty weight added is always the box that was actually chosen,
    including after a step-up or a mixed-order promotion — not the box the
    first SKU mapped to.

    ``box_override`` is a custom-label choice: that box is used as named,
    with no automatic step-up. ``weight_override_oz`` replaces the computed
    total sent to Shippo; the item and box weights are still calculated.
    """
    transactions = receipt.get("transactions", [])
    presets_used: set[str] = set()
    item_weight_total = 0.0
    item_count = 0

    for txn in transactions:
        sku = txn.get("sku") or ""
        qty = txn.get("quantity", 1)
        title = txn.get("title", "?")[:40]
        item_count += qty

        preset_name = _preset_for_sku(sku, title, label_config)
        presets_used.add(preset_name)

        preset = label_config.parcels[preset_name]
        weight = label_config.item_weights_oz.get(sku, preset.get("default_item_oz"))
        if weight is None:
            raise LabelError(
                f"no weight configured for SKU {sku!r} ({title}) — add it to "
                f"[labels.item_weights_oz], the items CSV, or set default_item_oz "
                f"on the {preset_name!r} parcel"
            )
        item_weight_total += weight * qty

    if box_override:
        if box_override not in label_config.parcels:
            raise LabelError(
                f"unknown box {box_override!r} — pick one of: "
                f"{', '.join(sorted(label_config.parcels))}"
            )
        chosen = box_override
        box = label_config.parcels[chosen]
    else:
        if presets_used:
            chosen = max(presets_used, key=lambda n: _volume(label_config.parcels[n]))
        else:
            chosen = label_config.default_parcel or next(iter(label_config.parcels))
        box = label_config.parcels[chosen]

        max_items = box.get("max_items")
        if max_items is not None and item_count > max_items:
            bigger = [
                (n, b) for n, b in label_config.parcels.items()
                if _volume(b) > _volume(box) and _holds(b, item_count)
            ]
            if not bigger:
                raise LabelError(
                    f"order has {item_count} items but the {chosen!r} box holds "
                    f"max_items = {max_items}, and no larger box is configured that "
                    f"holds {item_count} — pack it manually, add a bigger "
                    f"[labels.parcels.<name>], or raise max_items if they do fit"
                )
            # Smallest box that actually holds the order: stepping straight to the
            # largest would overpay on dimensional weight for a two-pack.
            outgrown, chosen = chosen, min(bigger, key=lambda nb: _volume(nb[1]))[0]
            box = label_config.parcels[chosen]
            log.info(
                "Order has %d items, more than the %r box holds (%d) — using %r",
                item_count, outgrown, max_items, chosen,
            )

    if weight_override_oz is not None:
        try:
            weight_override_oz = float(weight_override_oz)
        except (TypeError, ValueError) as exc:
            raise LabelError("weight override must be a number of ounces") from exc
        if weight_override_oz <= 0:
            raise LabelError("weight override must be greater than 0 oz")

    return ParcelPlan(
        preset=chosen,
        length_in=box["length_in"],
        width_in=box["width_in"],
        height_in=box["height_in"],
        packaging_oz=box["packaging_oz"],
        item_weight_oz=item_weight_total,
        weight_override_oz=weight_override_oz,
    )


def compute_parcel(
    receipt: dict,
    label_config,
    *,
    box_override: str | None = None,
    weight_override_oz: float | None = None,
) -> dict:
    """The Shippo parcel for this order. See plan_parcel for how the box
    and the weight are chosen."""
    return plan_parcel(
        receipt,
        label_config,
        box_override=box_override,
        weight_override_oz=weight_override_oz,
    ).as_shippo()


def format_ounces(ounces: float) -> str:
    """A short ounce figure: 17, 1.8, 15.5."""
    rounded = round(float(ounces), 2)
    if abs(rounded - round(rounded)) < 1e-9:
        return str(int(round(rounded)))
    return f"{rounded:.2f}".rstrip("0").rstrip(".")


def _service_names(receipt: dict) -> tuple[set[str], set[str]]:
    """Shipping services named on the order, if any.

    Both live on the transaction, not the receipt: `shipping_upgrade` is what
    the buyer paid extra for (null unless they chose an upgrade), and
    `shipping_method` is the profile's service.
    """
    upgrades, methods = set(), set()
    for txn in receipt.get("transactions", []):
        if (upgrade := (txn.get("shipping_upgrade") or "").strip()):
            upgrades.add(upgrade)
        if (method := (txn.get("shipping_method") or "").strip()):
            methods.add(method)
    return upgrades, methods


def required_service(receipt: dict, label_config) -> str | None:
    """The Shippo service token this order must ship with, or None for "any".

    The asymmetry here is deliberate. An *upgrade* is money the buyer paid for
    a named service, so an upgrade we can't translate holds the order rather
    than quietly shipping something slower. A *method* is just the profile's
    standard service, which is populated on ordinary orders — holding on one
    we don't recognise would stop every order in the shop, so an unmapped
    method falls back to today's behavior (cheapest allowed rate).
    """
    upgrades, methods = _service_names(receipt)

    if len(upgrades) > 1:
        raise LabelError(
            "order has items with different shipping upgrades "
            f"({', '.join(sorted(upgrades))}) — one package can only ship one "
            "way, so split it manually"
        )

    if upgrades:
        name = next(iter(upgrades))
        token = label_config.service_map.get(normalize_service(name))
        if token:
            return token
        if label_config.hold_unmapped_upgrade:
            raise LabelError(
                f"buyer paid for shipping upgrade {name!r}, which is not in "
                f"[labels.service_map] — add a line mapping it to a Shippo "
                f"service (see: etsy-auto-print services), or set "
                f"labels.hold_unmapped_upgrade = false to ship the cheapest "
                f"rate anyway"
            )
        log.warning("Unmapped shipping upgrade %r — buying cheapest rate", name)
        return None

    # No upgrade: honor the standard service only when we recognise it.
    for name in sorted(methods):
        if token := label_config.service_map.get(normalize_service(name)):
            return token
    return None


def label_metadata(receipt_id: int) -> str:
    """The searchable tag Shippo stores against the charge for an order.

    Recoverable both ways: printed by `clear-attempt` so you know what to
    search the Shippo dashboard for, and stored on the transaction so the
    search finds it.
    """
    return f"Etsy order #{receipt_id}"


def custom_label_metadata(receipt_id: int) -> str:
    """Shippo tag for a custom (possibly replacement) label on an order."""
    return f"Etsy order #{receipt_id} custom"


def pick_rate(
    rates: list[dict], allowed_providers: list[str], service_token: str | None = None
) -> dict:
    candidates = [
        r
        for r in rates
        if not allowed_providers or r.get("provider") in allowed_providers
    ]
    if not candidates:
        providers = sorted({r.get("provider", "?") for r in rates})
        raise LabelError(
            f"no rates from allowed providers {allowed_providers} "
            f"(available: {providers or 'none'})"
        )

    if service_token:
        exact = [
            r for r in candidates
            if r.get("servicelevel", {}).get("token") == service_token
        ]
        if not exact:
            available = sorted(
                r.get("servicelevel", {}).get("token", "?") for r in candidates
            )
            raise LabelError(
                f"the order requires {service_token!r} but the carrier did not "
                f"quote it for this package (available: {', '.join(available)}) "
                "— the parcel may be too heavy or large for that service"
            )
        candidates = exact

    return min(candidates, key=lambda r: float(r["amount"]))


class Labeler:
    def __init__(self, label_config, store: Store, printer: Printer, client: ShippoClient):
        self.config = label_config
        self.store = store
        self.printer = printer
        self.client = client

    def advance(self, receipt: dict) -> None:
        """Drive one order from slip_printed to label_printed."""
        rid = receipt["receipt_id"]
        if self.store.get_label(rid) is None:
            if getattr(self.config, "purchase_mode", "automatic") == "approval":
                raise LabelError(
                    "approval required — postage was not bought. "
                    "Approve the quoted label on the dashboard or from the notification."
                )
            self._purchase(receipt)
        self._print(rid)

    def purchase_approved(self, receipt: dict, expect_amount: str | None = None) -> None:
        """Buy after the owner approved. Still never buys a second label."""
        rid = receipt["receipt_id"]
        if self.store.get_label(rid) is None:
            self._purchase(receipt, expect_amount=expect_amount)

    def _purchase(self, receipt: dict, expect_amount: str | None = None) -> None:
        rid = receipt["receipt_id"]
        address_to = build_address_to(receipt)
        if address_to["country"] != self.config.ship_from.get("country", "US"):
            # Stop here rather than let the carrier reject it. Shippo can buy
            # international labels, but only with a customs declaration, and
            # that needs per-item data (description, value, country of origin)
            # nobody can invent. Failing at the carrier instead reads like a
            # bug and burns an address-validation and shipment call first.
            raise LabelError(
                f"international order to {address_to['country']} — this program "
                "cannot buy it, because customs declarations are not configured. "
                "Buy this one on Etsy (Etsy fills in the customs form from the "
                "order), then it will close out here on its own."
            )
        try:
            created = self.client.create_address(address_to, validate=True)
        except ShippoError as exc:
            raise LabelError(f"address validation call failed: {exc}") from exc
        validation = created.get("validation_results") or {}
        if validation.get("is_valid") is False:
            msgs = "; ".join(m.get("text", "") for m in validation.get("messages", []))
            # A test token has no real address data behind it, so it reports
            # perfectly good addresses as invalid. Blocking on that would mean
            # no test order could ever reach the label step — and a test label
            # is never shipped to anyone, so there is nothing to protect.
            if self.client.is_test:
                log.warning(
                    "Order #%s: address validation says %s — ignoring, because a "
                    "TEST token cannot validate addresses. This check is live "
                    "in production.",
                    rid, msgs or "invalid",
                )
            elif not self.config.validate_addresses:
                log.warning(
                    "Order #%s: address validation says %s — continuing anyway "
                    "(labels.validate_addresses = false)", rid, msgs or "invalid",
                )
            else:
                raise LabelError(
                    f"address failed validation: {msgs or 'no details'} — check the "
                    "buyer's address on Etsy. If it is genuinely deliverable and "
                    "the carrier just doesn't recognise it (common for new builds "
                    "and rural routes), set labels.validate_addresses = false"
                )

        parcel = compute_parcel(receipt, self.config)
        rate = self._rate_for(receipt, address_to, parcel)
        if expect_amount is not None and str(rate.get("amount") or "") != str(expect_amount):
            raise LabelError(
                f"the rate changed from {expect_amount} to {rate.get('amount')} "
                f"{rate.get('currency', 'USD')} — postage was not bought. "
                "Confirm the new price."
            )
        log.info(
            "Order #%s: buying %s %s at %s %s (%.2f oz)%s",
            rid,
            rate.get("provider"),
            rate.get("servicelevel", {}).get("name"),
            rate.get("amount"),
            rate.get("currency"),
            parcel["weight"],
            " [TEST]" if self.client.is_test else "",
        )

        # Record intent *before* money moves, result immediately after.
        # claim, not a check-then-insert: the poller and "Print now" are
        # different processes and both can reach this line together.
        if not self.store.claim_label_attempt(rid):
            if self.store.get_label(rid) is not None:
                return
            raise LabelError(
                "a previous label purchase attempt did not record a result — "
                f"search the Shippo dashboard for {label_metadata(rid)!r} to see "
                "whether it was charged, before retrying "
                "(clear with: etsy-auto-print clear-attempt)"
            )
        try:
            # The tag is what makes a Shippo charge identifiable after the
            # fact: without it the dashboard shows a row of near-identical
            # USPS charges, and "was order #123 already bought?" — the exact
            # question a crashed attempt leaves behind — is unanswerable.
            txn = self.client.buy_label(
                rate["object_id"],
                self.config.file_type,
                metadata=label_metadata(rid),
            )
        except ShippoError as exc:
            raise LabelError(f"label purchase failed: {exc}") from exc
        if txn.get("status") != "SUCCESS":
            msgs = "; ".join(
                m.get("text", str(m)) for m in txn.get("messages", [])
            )
            raise LabelError(f"label purchase not successful: {msgs or txn.get('status')}")

        self.store.save_label(
            rid,
            object_id=txn.get("object_id", ""),
            carrier=rate.get("provider", ""),
            service=rate.get("servicelevel", {}).get("name", ""),
            service_token=rate.get("servicelevel", {}).get("token", ""),
            amount=rate.get("amount", ""),
            currency=rate.get("currency", ""),
            tracking_number=txn.get("tracking_number", ""),
            tracking_url=txn.get("tracking_url_provider", ""),
            label_url=txn.get("label_url", ""),
            # What the carrier was actually told the package is; sent to Etsy
            # with the tracking number so its shipment record matches.
            weight_oz=parcel["weight"],
            length_in=parcel["length"],
            width_in=parcel["width"],
            height_in=parcel["height"],
            is_test=self.client.is_test,
        )
        self.store.clear_label_attempt(rid)
        self.store.transition(
            rid,
            "label_purchased",
            f"{rate.get('provider')} {rate.get('servicelevel', {}).get('name')} "
            f"{rate.get('amount')} {rate.get('currency')}"
            + (" [TEST]" if self.client.is_test else ""),
        )

    def quote_rate(self, receipt: dict, parcel: dict) -> dict:
        """The rate a purchase would buy. Creates a Shippo shipment; never buys."""
        address_to = self._checked_address(receipt)
        return self._rate_for(receipt, address_to, parcel)

    def buy_custom_label(
        self,
        receipt: dict,
        rate: dict,
        parcel: dict,
        *,
        quantities_json: str = "",
    ) -> None:
        """Buy a new label for this order, even if one was already purchased.

        The caller must already have confirmed the cost. This method does not
        ask; it only refuses a leftover purchase attempt, same as auto-buy.
        """
        rid = receipt["receipt_id"]
        replacing = self.store.get_label(rid) is not None
        if not self.store.claim_label_attempt(rid):
            raise LabelError(
                "a previous label purchase attempt did not record a result — "
                f"search the Shippo dashboard for {label_metadata(rid)!r} to see "
                "whether it was charged, before retrying "
                "(clear with: etsy-auto-print clear-attempt)"
            )
        try:
            txn = self.client.buy_label(
                rate["object_id"],
                self.config.file_type,
                metadata=custom_label_metadata(rid),
            )
        except ShippoError as exc:
            raise LabelError(f"label purchase failed: {exc}") from exc
        if txn.get("status") != "SUCCESS":
            msgs = "; ".join(
                m.get("text", str(m)) for m in txn.get("messages", [])
            )
            raise LabelError(f"label purchase not successful: {msgs or txn.get('status')}")

        self.store.save_label(
            rid,
            object_id=txn.get("object_id", ""),
            carrier=rate.get("provider", ""),
            service=rate.get("servicelevel", {}).get("name", ""),
            service_token=rate.get("servicelevel", {}).get("token", ""),
            amount=rate.get("amount", ""),
            currency=rate.get("currency", ""),
            tracking_number=txn.get("tracking_number", ""),
            tracking_url=txn.get("tracking_url_provider", ""),
            label_url=txn.get("label_url", ""),
            weight_oz=parcel["weight"],
            length_in=parcel["length"],
            width_in=parcel["width"],
            height_in=parcel["height"],
            is_test=self.client.is_test,
            kind="custom",
            quantities_json=quantities_json,
        )
        self.store.clear_label_attempt(rid)
        note = (
            f"custom label {rate.get('provider')} "
            f"{rate.get('servicelevel', {}).get('name')} "
            f"{rate.get('amount')} {rate.get('currency')}"
            + (" [TEST]" if self.client.is_test else "")
        )
        state = self.store.get(rid)["state"]
        if replacing or state in ("label_purchased", "label_printed", "tracking_posted", "done"):
            # Keep a finished order finished until the new label is printed.
            # The purchase itself is recorded on the current label row.
            self.store.note(rid, note)
        else:
            self.store.transition(rid, "label_purchased", note)

    def _checked_address(self, receipt: dict) -> dict:
        rid = receipt["receipt_id"]
        address_to = build_address_to(receipt)
        if address_to["country"] != self.config.ship_from.get("country", "US"):
            raise LabelError(
                f"international order to {address_to['country']} — this program "
                "cannot buy it, because customs declarations are not configured. "
                "Buy this one on Etsy (Etsy fills in the customs form from the "
                "order), then it will close out here on its own."
            )
        try:
            created = self.client.create_address(address_to, validate=True)
        except ShippoError as exc:
            raise LabelError(f"address validation call failed: {exc}") from exc
        validation = created.get("validation_results") or {}
        if validation.get("is_valid") is False:
            msgs = "; ".join(m.get("text", "") for m in validation.get("messages", []))
            if self.client.is_test:
                log.warning(
                    "Order #%s: address validation says %s — ignoring, because a "
                    "TEST token cannot validate addresses. This check is live "
                    "in production.",
                    rid, msgs or "invalid",
                )
            elif not self.config.validate_addresses:
                log.warning(
                    "Order #%s: address validation says %s — continuing anyway "
                    "(labels.validate_addresses = false)", rid, msgs or "invalid",
                )
            else:
                raise LabelError(
                    f"address failed validation: {msgs or 'no details'} — check the "
                    "buyer's address on Etsy. If it is genuinely deliverable and "
                    "the carrier just doesn't recognise it (common for new builds "
                    "and rural routes), set labels.validate_addresses = false"
                )
        return address_to

    def _rate_for(self, receipt: dict, address_to: dict, parcel: dict) -> dict:
        service = required_service(receipt, self.config)
        try:
            shipment = self.client.create_shipment(self.config.ship_from, address_to, parcel)
        except ShippoError as exc:
            raise LabelError(f"shipment creation failed: {exc}") from exc
        return pick_rate(shipment.get("rates", []), self.config.allowed_providers, service)

    def _print(self, rid: int) -> str:
        """Send the label already saved for this order to the printer.

        Downloads and prints. Never purchases. Returns where it was sent.
        """
        label = self.store.get_label(rid)
        if label is None:
            raise LabelError(f"no purchased label for order #{rid}")
        ext = _EXT_BY_FILE_TYPE.get(self.config.file_type, "pdf")
        try:
            data = self.client.download(label["label_url"])
            destination = self.printer.print_bytes(f"label-{rid}", data, ext)
        except (ShippoError, PrintError) as exc:
            raise LabelError(f"label print failed (already purchased!): {exc}") from exc
        note = f"label -> {destination}"
        state = self.store.get(rid)["state"]
        # A finished order must stay finished. Walking it back to
        # label_printed makes the next poll post tracking to Etsy again.
        # The event is still recorded, with the same note the first print uses.
        if state in ("tracking_posted", "done"):
            self.store.note(rid, note)
        else:
            self.store.transition(rid, "label_printed", note)
        log.info("Order #%s: label -> %s", rid, destination)
        return destination
