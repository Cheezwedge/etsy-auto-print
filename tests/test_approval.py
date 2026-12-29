"""Approval mode: quote first, buy only after a single-use approval."""

import time

import pytest

from etsy_auto_print.approval import (
    ApprovalError,
    PriceChanged,
    approve_purchase,
    mint_token,
    prepare_approval,
    reject_approval,
    remind_pending,
)
from etsy_auto_print.config import load_config
from etsy_auto_print.labels import LabelError, Labeler
from etsy_auto_print.pipeline import advance_order, poll_once
from etsy_auto_print.printer import FilePrinter
from etsy_auto_print.store import Store
from tests.test_labels import FakeShippo, RATES, label_config


RECEIPT = {
    "receipt_id": 12345,
    "name": "Alex Buyer",
    "first_line": "42 Test Lane",
    "second_line": "",
    "city": "Denver",
    "state": "CO",
    "zip": "80202",
    "country_iso": "US",
    "transactions": [
        {"title": "Walnut phone stand", "quantity": 1, "sku": "STAND-WAL"},
    ],
}


class CountingShippo(FakeShippo):
    def __init__(self, amount="5.50"):
        super().__init__()
        self.amount = amount
        self.shipments = 0

    def create_shipment(self, address_from, address_to, parcel):
        self.shipments += 1
        rates = [dict(RATES[0], amount=self.amount)]
        return {"rates": rates}


class FakeEtsy:
    def __init__(self, receipts):
        self.receipts = receipts

    def get_open_receipts(self):
        return self.receipts

    def get_receipt(self, receipt_id):
        return self.receipts[0]


class Notes:
    def __init__(self):
        self.sent = []

    def send_approval(self, title, message, url=""):
        self.sent.append((title, message, url))

    def send_order_ready(self, title, message):
        pass

    def send(self, title, message):
        pass


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "orders.db")
    store.register(RECEIPT)
    return store


@pytest.fixture
def printer(tmp_path):
    return FilePrinter(tmp_path / "outbox")


def approval_labeler(store, printer, client=None):
    cfg = label_config(purchase_mode="approval")
    return Labeler(cfg, store, printer, client or CountingShippo())


def test_approval_mode_quotes_and_does_not_buy(store, printer):
    client = CountingShippo()
    labeler = approval_labeler(store, printer, client)
    notes = Notes()
    assert advance_order(RECEIPT, store, printer, labeler, notifier=notes) is True
    assert store.get(12345)["state"] == "awaiting_approval"
    assert store.get_label(12345) is None
    assert client.buy_calls == 0
    assert client.shipments >= 1
    assert notes.sent
    assert "5.50" in notes.sent[0][1]
    assert "Alex Buyer" in notes.sent[0][1]


def test_automatic_mode_still_buys(store, printer):
    client = CountingShippo()
    labeler = Labeler(label_config(), store, printer, client)
    advance_order(RECEIPT, store, printer, labeler)
    assert client.buy_calls == 1
    assert store.get_label(12345) is not None


def test_labeler_advance_refuses_to_buy_in_approval_mode(store, printer):
    store.transition(12345, "slip_printed", "slip")
    client = CountingShippo()
    labeler = approval_labeler(store, printer, client)
    with pytest.raises(LabelError, match="approval required"):
        labeler.advance(RECEIPT)
    assert client.buy_calls == 0


def test_approve_buys_once(store, printer):
    client = CountingShippo()
    labeler = approval_labeler(store, printer, client)
    advance_order(RECEIPT, store, printer, labeler)
    approval = store.get_approval(12345)
    token = mint_token(store, 12345, approval["amount"], approval["expires_at"])
    # The minted token must match the stored hash from prepare.
    # prepare stored its own token; mint a matching one by using the saved hash path.
    # Use dashboard approval instead, which does not need the original raw token.
    destination = approve_purchase(
        RECEIPT, store, printer, labeler,
        confirm_amount="5.50", dashboard=True,
    )
    assert client.buy_calls == 1
    assert store.get_label(12345) is not None
    assert destination
    again = approve_purchase(
        RECEIPT, store, printer, labeler,
        confirm_amount="5.50", dashboard=True,
    )
    assert again == "already purchased"
    assert client.buy_calls == 1


def test_phone_token_is_single_use(store, printer):
    client = CountingShippo()
    labeler = approval_labeler(store, printer, client)
    url = prepare_approval(
        RECEIPT, store, labeler, base_url="https://labels.example",
    )
    token = url.split("token=", 1)[1]
    approve_purchase(
        RECEIPT, store, printer, labeler,
        token=token, confirm_amount="5.50",
    )
    assert client.buy_calls == 1
    again = approve_purchase(
        RECEIPT, store, printer, labeler,
        token=token, confirm_amount="5.50",
    )
    assert again == "already purchased"
    assert client.buy_calls == 1


def test_expired_token_does_not_buy(store, printer):
    client = CountingShippo()
    labeler = approval_labeler(store, printer, client)
    now = time.time()
    url = prepare_approval(
        RECEIPT, store, labeler, now=now, link_hours=1,
        base_url="https://labels.example",
    )
    token = url.split("token=", 1)[1]
    with pytest.raises(ApprovalError, match="expired"):
        approve_purchase(
            RECEIPT, store, printer, labeler,
            token=token, confirm_amount="5.50", now=now + 3601,
        )
    assert client.buy_calls == 0


def test_token_for_another_price_does_not_buy(store, printer):
    client = CountingShippo()
    labeler = approval_labeler(store, printer, client)
    prepare_approval(RECEIPT, store, labeler)
    approval = store.get_approval(12345)
    bad = mint_token(store, 12345, "9.99", approval["expires_at"])
    with pytest.raises(ApprovalError, match="invalid"):
        approve_purchase(
            RECEIPT, store, printer, labeler,
            token=bad, confirm_amount="5.50",
        )
    assert client.buy_calls == 0


def test_rate_change_requires_confirmation_again(store, printer):
    client = CountingShippo("5.50")
    labeler = approval_labeler(store, printer, client)
    prepare_approval(RECEIPT, store, labeler)
    client.amount = "6.85"
    with pytest.raises(PriceChanged, match="6.85"):
        approve_purchase(
            RECEIPT, store, printer, labeler,
            confirm_amount="5.50", dashboard=True,
        )
    assert client.buy_calls == 0
    assert store.get_approval(12345)["amount"] == "6.85"
    approve_purchase(
        RECEIPT, store, printer, labeler,
        confirm_amount="6.85", dashboard=True,
    )
    assert client.buy_calls == 1


def test_dashboard_and_link_cannot_both_buy(store, printer):
    client = CountingShippo()
    labeler = approval_labeler(store, printer, client)
    url = prepare_approval(
        RECEIPT, store, labeler, base_url="https://labels.example",
    )
    token = url.split("token=", 1)[1]
    approve_purchase(
        RECEIPT, store, printer, labeler,
        confirm_amount="5.50", dashboard=True,
    )
    again = approve_purchase(
        RECEIPT, store, printer, labeler,
        token=token, confirm_amount="5.50",
    )
    assert again == "already purchased"
    assert client.buy_calls == 1


def test_reject_buys_nothing(store, printer):
    client = CountingShippo()
    labeler = approval_labeler(store, printer, client)
    advance_order(RECEIPT, store, printer, labeler)
    reject_approval(store, 12345)
    assert store.get(12345)["state"] == "done"
    assert client.buy_calls == 0
    assert store.get_label(12345) is None


def test_reminder_is_sent_once(store, printer):
    client = CountingShippo()
    labeler = approval_labeler(store, printer, client)
    notes = Notes()
    now = time.time()
    prepare_approval(RECEIPT, store, labeler, notes, now=now)
    assert remind_pending(
        store, notes, reminder_minutes=30, base_url=None, now=now + 10
    ) == 0
    assert remind_pending(
        store, notes, reminder_minutes=30, base_url=None, now=now + 31 * 60
    ) == 1
    assert remind_pending(
        store, notes, reminder_minutes=30, base_url=None, now=now + 60 * 60
    ) == 0


def test_poll_in_approval_mode_does_not_buy(store, printer):
    client = CountingShippo()
    labeler = approval_labeler(store, printer, client)
    etsy = FakeEtsy([RECEIPT])
    poll_once(etsy, store, printer, labeler, delay_seconds=0)
    assert store.get(12345)["state"] == "awaiting_approval"
    assert client.buy_calls == 0


def test_env_pushover_keys_override_config(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(
        '[etsy]\nkeystring = "k"\nshared_secret = "s"\n'
        '[notify]\npushover_user_key = "file-user"\npushover_api_token = "file-token"\n'
    )
    monkeypatch.setenv("PUSHOVER_USER_KEY", "env-user")
    monkeypatch.setenv("PUSHOVER_API_TOKEN", "env-token")
    config = load_config(path)
    assert config.pushover_user_key == "env-user"
    assert config.pushover_api_token == "env-token"


def test_default_purchase_mode_is_automatic(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[etsy]\nkeystring = "k"\nshared_secret = "s"\n')
    assert load_config(path).labels.purchase_mode == "automatic"
