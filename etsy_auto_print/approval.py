"""Manual approval before a shipping label is bought.

In approval mode the poller quotes Shippo and waits. Postage is bought only
after the owner approves that quoted price, from the dashboard or from a
single-use signed link. A second tap, an expired link, or a changed rate
never spends money.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import dataclass

from .labels import LabelError, Labeler, format_ounces, plan_parcel
from .pipeline import pack_list
from .store import Store

log = logging.getLogger("etsy-auto-print")

_SECRET_META = "approval_hmac_secret"


class ApprovalError(LabelError):
    """The owner still has to act, or the approval cannot be used."""


class PriceChanged(ApprovalError):
    """The carrier quoted a different price than the one that was approved."""

    def __init__(self, old_amount: str, new_amount: str, currency: str, new_url: str = ""):
        self.old_amount = old_amount
        self.new_amount = new_amount
        self.currency = currency
        self.new_url = new_url
        super().__init__(
            f"the rate changed from {old_amount} to {new_amount} {currency} "
            "— postage was not bought. Confirm the new price."
        )


@dataclass
class ApprovalView:
    receipt_id: int
    buyer: str
    items: str
    parcel: str
    provider: str
    service: str
    amount: str
    currency: str
    expires_at: float
    status: str


def approval_secret(store: Store) -> str:
    secret = store.get_meta(_SECRET_META)
    if secret:
        return secret
    secret = secrets.token_hex(32)
    store.set_meta(_SECRET_META, secret)
    return secret


def _hash_token(secret: str, receipt_id: int, amount: str, expires_at: int, nonce: str) -> str:
    payload = f"{receipt_id}|{amount}|{expires_at}|{nonce}".encode()
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def mint_token(store: Store, receipt_id: int, amount: str, expires_at: float) -> str:
    """A single-use token bound to this order, price, and expiry."""
    nonce = secrets.token_urlsafe(24)
    expires = int(expires_at)
    signature = _hash_token(approval_secret(store), receipt_id, amount, expires, nonce)
    return f"{nonce}.{expires}.{signature}"


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def parse_token(token: str) -> tuple[str, int, str] | None:
    parts = (token or "").split(".")
    if len(parts) != 3:
        return None
    nonce, expires_text, signature = parts
    try:
        expires = int(expires_text)
    except ValueError:
        return None
    if not nonce or not signature:
        return None
    return nonce, expires, signature


def token_matches(
    store: Store, receipt_id: int, amount: str, token: str, now: float | None = None
) -> bool:
    parsed = parse_token(token)
    if parsed is None:
        return False
    nonce, expires, signature = parsed
    now = time.time() if now is None else now
    if expires <= now:
        return False
    expected = _hash_token(approval_secret(store), receipt_id, amount, expires, nonce)
    return hmac.compare_digest(expected, signature)


def approve_url(base_url: str | None, receipt_id: int, token: str) -> str:
    if not base_url:
        return ""
    return f"{base_url.rstrip('/')}/approve/{receipt_id}?token={token}"


def notification_text(receipt: dict, plan, rate: dict, url: str = "") -> tuple[str, str]:
    buyer = receipt.get("name") or "Buyer"
    title = f"Approve label for order #{receipt['receipt_id']}"
    lines = [
        buyer,
        pack_list(receipt),
        (
            f"{format_ounces(plan.total_oz)} oz in {plan.preset} "
            f"({format_ounces(plan.item_weight_oz)} product + "
            f"{format_ounces(plan.packaging_oz)} box)"
        ),
        (
            f"{rate.get('provider', '')} "
            f"{(rate.get('servicelevel') or {}).get('name', '')} · "
            f"{rate.get('amount', '')} {rate.get('currency', 'USD')}"
        ).strip(),
        "Nothing is bought until you approve.",
    ]
    if url:
        lines.append(url)
    else:
        lines.append("Open the Orders tab on the dashboard to approve or reject.")
    return title, "\n".join(line for line in lines if line)


def prepare_approval(
    receipt: dict,
    store: Store,
    labeler: Labeler,
    notifier=None,
    *,
    base_url: str | None = None,
    link_hours: int = 24,
    now: float | None = None,
) -> str:
    """Quote the label and wait. Never buys postage. Returns the approve URL."""
    now = time.time() if now is None else now
    rid = receipt["receipt_id"]
    if store.get_label(rid) is not None:
        return ""
    plan = plan_parcel(receipt, labeler.config)
    parcel = plan.as_shippo()
    rate = labeler.quote_rate(receipt, parcel)
    amount = str(rate.get("amount") or "")
    expires_at = now + max(1, int(link_hours)) * 3600
    token = mint_token(store, rid, amount, expires_at)
    store.save_approval(
        rid,
        amount=amount,
        currency=str(rate.get("currency") or "USD"),
        provider=str(rate.get("provider") or ""),
        service=str((rate.get("servicelevel") or {}).get("name") or ""),
        service_token=str((rate.get("servicelevel") or {}).get("token") or ""),
        rate_object_id=str(rate.get("object_id") or ""),
        weight_oz=parcel["weight"],
        length_in=parcel["length"],
        width_in=parcel["width"],
        height_in=parcel["height"],
        preset=plan.preset,
        token_hash=token_hash(token),
        expires_at=expires_at,
        created_at=now,
    )
    state = store.get(rid)["state"]
    note = (
        f"awaiting approval: {rate.get('provider')} "
        f"{(rate.get('servicelevel') or {}).get('name')} "
        f"{amount} {rate.get('currency', 'USD')}"
    )
    if state != "awaiting_approval":
        store.transition(rid, "awaiting_approval", note)
    else:
        store.note(rid, note)
    url = approve_url(base_url, rid, token)
    title, message = notification_text(receipt, plan, rate, url)
    log.info("Order #%s: %s", rid, note)
    if notifier:
        notifier.send_approval(title, message, url)
    return url


def approval_view(store: Store, receipt: dict) -> ApprovalView | None:
    row = store.get_approval(receipt["receipt_id"])
    if row is None:
        return None
    plan_text = ""
    if row["weight_oz"] is not None and row["preset"]:
        plan_text = f"{format_ounces(row['weight_oz'])} oz in {row['preset']}"
    return ApprovalView(
        receipt_id=receipt["receipt_id"],
        buyer=receipt.get("name") or "",
        items=pack_list(receipt),
        parcel=plan_text,
        provider=row["provider"],
        service=row["service"],
        amount=row["amount"],
        currency=row["currency"],
        expires_at=float(row["expires_at"]),
        status=row["status"],
    )


def _refresh_quote_if_changed(
    receipt: dict,
    store: Store,
    labeler: Labeler,
    approval,
    notifier,
    base_url: str | None,
    link_hours: int,
    now: float,
) -> None:
    plan = plan_parcel(receipt, labeler.config)
    rate = labeler.quote_rate(receipt, plan.as_shippo())
    new_amount = str(rate.get("amount") or "")
    if new_amount == str(approval["amount"]):
        return
    new_url = prepare_approval(
        receipt, store, labeler, notifier,
        base_url=base_url, link_hours=link_hours, now=now,
    )
    raise PriceChanged(
        str(approval["amount"]), new_amount, str(rate.get("currency") or "USD"), new_url
    )


def approve_purchase(
    receipt: dict,
    store: Store,
    printer,
    labeler: Labeler,
    *,
    token: str | None = None,
    confirm_amount: str | None = None,
    dashboard: bool = False,
    notifier=None,
    base_url: str | None = None,
    link_hours: int = 24,
    now: float | None = None,
) -> str:
    """Buy and print after a valid approval. Never buys twice."""
    now = time.time() if now is None else now
    rid = receipt["receipt_id"]
    if store.get_label(rid) is not None:
        if store.get(rid)["state"] in ("label_purchased", "awaiting_approval"):
            labeler._print(rid)
        return "already purchased"
    approval = store.get_approval(rid)
    if approval is None or approval["status"] != "pending":
        raise ApprovalError(f"order #{rid} is not awaiting approval")
    if float(approval["expires_at"]) <= now:
        store.close_approval(rid, "expired")
        raise ApprovalError("this approval link has expired — open the order and approve again")
    if confirm_amount is not None and str(confirm_amount).strip() != str(approval["amount"]):
        raise ApprovalError(
            f"confirm the current price {approval['amount']} {approval['currency']} "
            "before postage is bought"
        )
    if token:
        if not token_matches(store, rid, str(approval["amount"]), token, now):
            raise ApprovalError("this approval link is invalid or has expired")
        if token_hash(token) != approval["token_hash"]:
            raise ApprovalError("this approval link has already been replaced")
    elif not dashboard:
        raise ApprovalError("approval token missing")

    _refresh_quote_if_changed(
        receipt, store, labeler, approval, notifier, base_url, link_hours, now
    )

    if token:
        consumed = store.consume_approval(rid, token_hash(token), now)
    else:
        consumed = store.consume_approval_dashboard(rid, now)
    if not consumed:
        if store.get_label(rid) is not None:
            return "already purchased"
        raise ApprovalError("this approval was already used")

    # Re-quote after claiming so the purchase uses a live rate object, then
    # buy through the existing purchase path. The approval claim and the
    # label-attempt claim together stop a double tap from paying twice.
    try:
        labeler.purchase_approved(receipt, expect_amount=str(approval["amount"]))
        destination = labeler._print(rid)
    except LabelError:
        # The approval was consumed so a retry cannot silently buy. Put the
        # order back in awaiting_approval with a fresh quote if nothing was
        # charged; a leftover attempt still blocks a second purchase.
        if store.get_label(rid) is None and not store.label_attempted(rid):
            prepare_approval(
                receipt, store, labeler, notifier,
                base_url=base_url, link_hours=link_hours, now=now,
            )
        raise
    store.note(rid, f"approved label -> {destination}")
    return destination


def reject_approval(store: Store, receipt_id: int) -> str:
    if store.get_label(receipt_id) is not None or store.label_attempted(receipt_id):
        raise ApprovalError(
            f"order #{receipt_id} already has a label or a purchase in progress"
        )
    store.close_approval(receipt_id, "rejected")
    note = "rejected — postage not purchased"
    if not store.transition_if(
        receipt_id, ("awaiting_approval", "slip_printed", "waiting", "new"), "done", note
    ):
        current = store.get(receipt_id)["state"]
        raise ApprovalError(f"order #{receipt_id} is {current}, not awaiting approval")
    return note


def remind_pending(
    store: Store,
    notifier,
    *,
    reminder_minutes: int,
    base_url: str | None,
    now: float | None = None,
) -> int:
    """Send one reminder for each approval that has waited long enough."""
    if reminder_minutes <= 0 or notifier is None:
        return 0
    now = time.time() if now is None else now
    sent = 0
    for row in store.pending_approvals():
        if row["reminded_at"] is not None:
            continue
        if now < float(row["created_at"]) + reminder_minutes * 60:
            continue
        if float(row["expires_at"]) <= now:
            store.close_approval(row["receipt_id"], "expired")
            continue
        receipt = store.get_receipt_json(row["receipt_id"]) or {
            "receipt_id": row["receipt_id"], "name": "?", "transactions": []
        }
        title = f"Still waiting: approve label for order #{row['receipt_id']}"
        message = (
            f"{receipt.get('name') or 'Buyer'}\n"
            f"{row['provider']} {row['service']} · {row['amount']} {row['currency']}\n"
            "Nothing has been bought. Open the dashboard to approve or reject."
        )
        notifier.send_approval(title, message, "")
        store.mark_approval_reminded(row["receipt_id"], now)
        sent += 1
    return sent
