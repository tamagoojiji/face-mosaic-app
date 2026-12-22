"""scripts/stripe_setup.py: 何度実行しても商品が増えない・金額が違う既存の価格は使わない。ネットワークは使わない。"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
# test_billing.py と同じ環境（config は最初に読んだファイルの値で固まるため、そろえておく）
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="fm-test-"))
os.environ.setdefault("STRIPE_WEBHOOK_SECRET", "whsec_test")
os.environ.setdefault("STRIPE_SECRET_KEY", "sk_test_dummy")

import pytest  # noqa: E402
import stripe  # noqa: E402

from app import db  # noqa: E402
from scripts import stripe_setup  # noqa: E402


def obj(d):
    return stripe.StripeObject.construct_from(d, "k")


@pytest.fixture
def prices(monkeypatch):
    db.init()
    before = db.all_settings()
    made = {}

    def create(currency, unit_amount, lookup_key, product_data, idempotency_key, recurring=None):
        assert lookup_key not in made
        made[lookup_key] = {"id": "price_" + lookup_key, "currency": currency, "unit_amount": unit_amount,
                            "recurring": recurring, "product": "prod_x"}
        return obj(made[lookup_key])
    monkeypatch.setattr(stripe.Price, "create", create)
    monkeypatch.setattr(stripe.Price, "list", lambda lookup_keys, **kw: obj(
        {"object": "list", "data": [made[k] for k in lookup_keys if k in made]}))
    monkeypatch.setattr(stripe.Product, "retrieve", lambda pid: {"active": False})
    monkeypatch.setattr(stripe.WebhookEndpoint, "modify", lambda i, enabled_events: {"id": i, "enabled_events": enabled_events})
    monkeypatch.setattr(stripe.billing_portal.Configuration, "create", lambda **kw: {"id": "bpc_x"})
    monkeypatch.setattr(stripe.billing_portal.Configuration, "modify", lambda i, **kw: None)
    yield made
    with db.connect() as con:
        con.execute("DELETE FROM settings WHERE key LIKE 'stripe_%'")
    for k, v in before.items():
        db.set_setting(k, v)


def test_run_twice_makes_each_price_once(prices, capsys):
    assert stripe_setup.run() == 0 and "価格の作成 4 件" in capsys.readouterr().out
    assert {k: (p["unit_amount"], bool(p["recurring"])) for k, p in prices.items()} == {
        "fm_standard_300": (300, True), "fm_premium_500": (500, True), "fm_hq_500": (500, True), "fm_ticket10_200": (200, False)}
    assert stripe_setup.run() == 0 and "価格の作成 0 件" in capsys.readouterr().out
    assert len(prices) == 4 and db.get_setting("stripe_price_ticket") == "price_fm_ticket10_200"


def test_wrong_existing_price_stops(prices):
    prices["fm_standard_300"] = {"id": "price_bad", "currency": "jpy", "unit_amount": 980,
                                 "recurring": {"interval": "month"}, "product": "prod_x"}
    with pytest.raises(SystemExit):
        stripe_setup.run()
    assert db.get_setting("stripe_price_standard") != "price_bad"
