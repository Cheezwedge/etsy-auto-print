"""Custom labels: change quantities, quote, and never buy without confirm."""

import pytest

from etsy_auto_print import cli
from etsy_auto_print.custom_label import (
    ConfirmRequired,
    buy_custom,
    parse_qty_overrides,
    parse_request,
    plan_custom,
    quantities_from_receipt,
    quote_custom,
    receipt_with_quantities,
)
from etsy_auto_print.labels import LabelError, Labeler, compute_parcel, plan_parcel
from etsy_auto_print.printer import FilePrinter
from etsy_auto_print.store import Store
from tests.test_labels import FakeShippo, RATES, label_config


CONFIG = """
[etsy]
keystring = "k"
shared_secret = "s"

[printer]
backend = "file"
outbox = "outbox"

[labels]
enabled = true
shippo_token = "shippo_test_fake"
default_parcel = "small"

[labels.ship_from]
name = "Shop"
street1 = "1 St"
city = "Portland"
state = "OR"
zip = "97201"
country = "US"
email = "shop@example.com"

[labels.parcels.small]
length_in = 8.0
width_in = 4.0
height_in = 1.5
packaging_oz = 0.5
max_items = 1

[labels.parcels.medium]
length_in = 10.0
width_in = 6.0
height_in = 2.0
packaging_oz = 1.0
max_items = 4

[labels.item_weights_oz]
STAND-WAL = 9.5
MUG-1 = 14.0

[labels.item_parcels]
STAND-WAL = "small"
MUG-1 = "small"
"""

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
    def __init__(self):
        super().__init__()
        self.refunded = []
        self.shipments = []

    def create_shipment(self, address_from, address_to, parcel):
        self.shipments.append(parcel)
        return {"rates": RATES}

    def buy_label(self, rate_object_id, file_type, metadata=""):
        self.buy_calls += 1
        self.last_metadata = metadata
        n = self.buy_calls
        return {
            "status": "SUCCESS",
            "object_id": f"txn{n}",
            "tracking_number": f"9400TEST{n}",
            "tracking_url_provider": f"https://tools.usps.com/track?9400TEST{n}",
            "label_url": f"https://example.com/label{n}.pdf",
        }

    def create_refund(self, transaction_object_id):
        self.refunded.append(transaction_object_id)
        return {"object_id": "rf1", "status": "QUEUED", "transaction": transaction_object_id}


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "orders.db")
    store.register(RECEIPT)
    return store


@pytest.fixture
def printer(tmp_path):
    return FilePrinter(tmp_path / "outbox")


def custom_config():
    return label_config(
        parcels={
            "small": {"length_in": 8, "width_in": 4, "height_in": 1.5,
                      "packaging_oz": 0.5, "max_items": 1},
            "medium": {"length_in": 10, "width_in": 6, "height_in": 2,
                       "packaging_oz": 1.0, "max_items": 4},
        },
        item_parcels={"STAND-WAL": "small", "MUG-1": "small"},
        default_parcel="small",
        item_weights_oz={"STAND-WAL": 9.5, "MUG-1": 14.0},
    )


def make_labeler(store, printer, client=None):
    return Labeler(custom_config(), store, printer, client or CountingShippo())


# --- weight and box -------------------------------------------------------


def test_custom_quantity_steps_up_the_box_and_adds_its_empty_weight():
    receipt = receipt_with_quantities(RECEIPT, {"STAND-WAL": 2})
    cfg = custom_config()
    plan = plan_parcel(receipt, cfg)
    assert plan.preset == "medium"
    # 2 x 9.5 product + medium box 1.0, not the small box's 0.5
    assert plan.item_weight_oz == 19.0
    assert plan.packaging_oz == 1.0
    assert plan.total_oz == 20.0
    assert compute_parcel(receipt, cfg)["weight"] == 20.0


def test_custom_quantity_of_one_stays_in_the_small_box():
    cfg = custom_config()
    plan = plan_custom(RECEIPT, cfg, parse_request(RECEIPT, cfg))
    assert plan.preset == "small"
    assert plan.total_oz == 10.0  # 9.5 + 0.5


def test_adding_a_catalog_sku_is_included_in_the_weight():
    cfg = custom_config()
    request = parse_request(RECEIPT, cfg, overrides={"MUG-1": 1})
    plan = plan_custom(RECEIPT, cfg, request)
    # 1 stand + 1 mug = 2 items, so the small box steps up to medium.
    assert plan.preset == "medium"
    assert plan.item_weight_oz == 9.5 + 14.0
    assert plan.total_oz == 24.5


def test_box_override_skips_the_automatic_step_up():
    cfg = custom_config()
    request = parse_request(RECEIPT, cfg, overrides={"STAND-WAL": 2}, box="small")
    plan = plan_custom(RECEIPT, cfg, request)
    assert plan.preset == "small"
    assert plan.packaging_oz == 0.5
    assert plan.total_oz == 19.5


def test_weight_override_is_what_shippo_is_told():
    cfg = custom_config()
    request = parse_request(RECEIPT, cfg, weight_oz=22)
    plan = plan_custom(RECEIPT, cfg, request)
    assert plan.computed_oz == 10.0
    assert plan.total_oz == 22.0
    assert plan.as_shippo()["weight"] == 22.0


def test_zero_quantity_drops_the_sku_and_all_zero_is_refused():
    cfg = custom_config()
    with pytest.raises(LabelError, match="at least one item"):
        parse_request(RECEIPT, cfg, overrides={"STAND-WAL": 0})


def test_unknown_sku_is_refused():
    cfg = custom_config()
    with pytest.raises(LabelError, match="not on this order"):
        parse_request(RECEIPT, cfg, overrides={"NOPE": 1})


def test_qty_override_parser():
    assert parse_qty_overrides(["STAND-WAL=2", "MUG-1=0"]) == {
        "STAND-WAL": 2, "MUG-1": 0,
    }
    with pytest.raises(LabelError, match="SKU=qty"):
        parse_qty_overrides(["STAND-WAL"])


def test_order_quantities_prefill_from_the_receipt():
    assert quantities_from_receipt(RECEIPT) == {"STAND-WAL": 1}


# --- never buy without confirm --------------------------------------------


def test_quote_never_buys_postage(store, printer):
    client = CountingShippo()
    labeler = make_labeler(store, printer, client)
    request = parse_request(RECEIPT, labeler.config, overrides={"STAND-WAL": 2})
    quote = quote_custom(RECEIPT, store, labeler, request)
    assert quote.amount == "5.50"
    assert quote.plan.preset == "medium"
    assert client.buy_calls == 0
    assert store.get_label(12345) is None


def test_buy_without_confirm_never_buys_postage(store, printer):
    client = CountingShippo()
    labeler = make_labeler(store, printer, client)
    request = parse_request(RECEIPT, labeler.config, overrides={"STAND-WAL": 2})
    with pytest.raises(ConfirmRequired, match="not confirmed"):
        buy_custom(RECEIPT, store, printer, labeler, request, confirm=False)
    assert client.buy_calls == 0
    assert store.get_label(12345) is None


def test_confirmed_buy_purchases_prints_and_records_history(store, printer, tmp_path):
    client = CountingShippo()
    labeler = make_labeler(store, printer, client)
    request = parse_request(RECEIPT, labeler.config, overrides={"STAND-WAL": 2})
    result = buy_custom(RECEIPT, store, printer, labeler, request, confirm=True)
    assert client.buy_calls == 1
    assert client.last_metadata == "Etsy order #12345 custom"
    label = store.get_label(12345)
    assert label["tracking_number"] == "9400TEST1"
    assert label["weight_oz"] == 20.0
    history = store.label_history(12345)
    assert len(history) == 1
    assert history[0]["kind"] == "custom"
    assert (tmp_path / "outbox" / "label-12345.pdf").exists()
    assert result.destination


def test_a_second_custom_label_replaces_the_reprint_target(store, printer):
    client = CountingShippo()
    labeler = make_labeler(store, printer, client)
    first = parse_request(RECEIPT, labeler.config)
    buy_custom(RECEIPT, store, printer, labeler, first, confirm=True)
    second = parse_request(RECEIPT, labeler.config, overrides={"STAND-WAL": 2})
    buy_custom(RECEIPT, store, printer, labeler, second, confirm=True)
    assert client.buy_calls == 2
    current = store.get_label(12345)
    assert current["tracking_number"] == "9400TEST2"
    history = store.label_history(12345)
    assert [row["tracking_number"] for row in history] == ["9400TEST1", "9400TEST2"]
    # Reprint reads the current row, which is the newest purchase.
    assert current["label_url"] == "https://example.com/label2.pdf"


def test_refund_of_the_previous_label_is_opt_in(store, printer):
    client = CountingShippo()
    labeler = make_labeler(store, printer, client)
    buy_custom(
        RECEIPT, store, printer, labeler,
        parse_request(RECEIPT, labeler.config), confirm=True,
    )
    buy_custom(
        RECEIPT, store, printer, labeler,
        parse_request(RECEIPT, labeler.config, overrides={"STAND-WAL": 2}),
        confirm=True,
    )
    assert client.refunded == []
    buy_custom(
        RECEIPT, store, printer, labeler,
        parse_request(
            RECEIPT, labeler.config, overrides={"STAND-WAL": 3}, refund_previous=True
        ),
        confirm=True,
    )
    assert client.refunded == ["txn2"]
    history = store.label_history(12345)
    assert history[1]["refund_status"] == "QUEUED"


def test_waiting_order_custom_label_stops_the_automatic_purchase(store, printer):
    store.transition(12345, "waiting", "holding")
    client = CountingShippo()
    labeler = make_labeler(store, printer, client)
    request = parse_request(RECEIPT, labeler.config, overrides={"STAND-WAL": 2})
    buy_custom(RECEIPT, store, printer, labeler, request, confirm=True)
    assert store.get_label(12345) is not None
    assert store.get(12345)["state"] == "label_printed"
    # The automatic path must not buy again.
    from etsy_auto_print.pipeline import advance_order
    store.update_receipt(RECEIPT)
    advance_order(RECEIPT, store, printer, labeler)
    assert client.buy_calls == 1


def test_reprint_after_custom_label_buys_nothing(store, printer):
    client = CountingShippo()
    labeler = make_labeler(store, printer, client)
    buy_custom(
        RECEIPT, store, printer, labeler,
        parse_request(RECEIPT, labeler.config, overrides={"STAND-WAL": 2}),
        confirm=True,
    )
    downloads_before = client.buy_calls
    labeler._print(12345)
    assert client.buy_calls == downloads_before == 1


# --- CLI ------------------------------------------------------------------


@pytest.fixture
def app(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text(CONFIG)
    monkeypatch.chdir(tmp_path)
    store = Store(tmp_path / "orders.db")
    store.register(RECEIPT)
    store.close()
    shippo = CountingShippo()
    monkeypatch.setattr(cli, "make_client", lambda token, allow_live=False: shippo)

    def no_etsy(config):
        raise cli.AuthError("no")

    monkeypatch.setattr(cli, "_build_client", no_etsy)
    return tmp_path, shippo


def test_cli_without_confirm_quotes_and_buys_nothing(app, capsys):
    tmp_path, shippo = app
    code = cli.main(["-c", str(tmp_path / "config.toml"), "custom-label", "12345", "STAND-WAL=2"])
    assert code == 0
    assert shippo.buy_calls == 0
    out = capsys.readouterr().out
    assert "5.50" in out
    assert "Postage was not bought" in out
    assert "medium" in out


def test_cli_confirm_buys_once(app):
    tmp_path, shippo = app
    code = cli.main([
        "-c", str(tmp_path / "config.toml"),
        "custom-label", "12345", "STAND-WAL=2", "--confirm",
    ])
    assert code == 0
    assert shippo.buy_calls == 1
    store = Store(tmp_path / "orders.db")
    assert store.get_label(12345)["tracking_number"] == "9400TEST1"
    store.close()


# --- dashboard ------------------------------------------------------------


@pytest.fixture
def dash(tmp_path, monkeypatch):
    pytest.importorskip("flask")
    from etsy_auto_print.dashboard import create_app

    (tmp_path / "config.toml").write_text(CONFIG)
    store = Store(tmp_path / "orders.db")
    store.register(RECEIPT)
    store.close()
    shippo = CountingShippo()
    monkeypatch.setattr(
        "etsy_auto_print.dashboard.make_client",
        lambda token, allow_live=False: shippo,
    )
    client = create_app(tmp_path / "config.toml").test_client()
    return client, shippo, tmp_path


def test_orders_page_offers_custom_label(dash):
    client, shippo, _ = dash
    text = client.get("/orders").get_data(as_text=True)
    assert "Custom label" in text
    assert "/orders/12345/custom-label" in text
    assert shippo.buy_calls == 0


def test_custom_label_form_is_prefilled_and_shows_weight(dash):
    client, shippo, _ = dash
    text = client.get("/orders/12345/custom-label").get_data(as_text=True)
    assert "STAND-WAL" in text
    assert 'value="1"' in text
    assert "10 oz in small" in text
    assert "Get Shippo rate" in text
    assert shippo.buy_calls == 0


def test_dashboard_quote_does_not_buy(dash):
    client, shippo, _ = dash
    text = client.post(
        "/orders/12345/custom-label",
        data={"sku": "STAND-WAL", "qty": "2", "action": "quote"},
    ).get_data(as_text=True)
    assert shippo.buy_calls == 0
    assert "5.50" in text
    assert "I confirm buying new postage for 5.50" in text
    assert "medium" in text


def test_dashboard_buy_without_confirm_does_not_buy(dash):
    client, shippo, _ = dash
    text = client.post(
        "/orders/12345/custom-label",
        data={
            "sku": "STAND-WAL",
            "qty": "2",
            "action": "buy",
            "expect_amount": "5.50",
        },
    ).get_data(as_text=True)
    assert shippo.buy_calls == 0
    assert "Confirm buying" in text


def test_dashboard_confirmed_buy_purchases(dash):
    client, shippo, tmp_path = dash
    resp = client.post(
        "/orders/12345/custom-label",
        data={
            "sku": "STAND-WAL",
            "qty": "2",
            "action": "buy",
            "confirm": "1",
            "expect_amount": "5.50",
        },
        follow_redirects=True,
    )
    assert shippo.buy_calls == 1
    text = resp.get_data(as_text=True)
    assert "Bought custom label for order #12345" in text
    store = Store(tmp_path / "orders.db")
    assert store.get_label(12345) is not None
    store.close()
