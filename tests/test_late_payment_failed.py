"""支払い失敗の通知が、支払い済みの通知より後に届いても、払った人を止めない。"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pytest  # noqa: E402
import stripe  # noqa: E402

import tests.test_enroll as E  # noqa: E402
from app import db  # noqa: E402
from app.services import quota  # noqa: E402
from tests.test_enroll import clock, jst, st, webhook  # noqa: E402,F401

FEB, MAR = jst(2027, 2, 1), jst(2027, 3, 1)


@pytest.fixture
def s(st, clock, monkeypatch):  # noqa: F811
    """月額の人。s.now は Stripe にある請求書と契約の、いまの状態。"""
    E.N[0] += 1
    n = E.N[0]
    clock.t = FEB + 3700
    u = db.create_user(line_user_id=f"Ulate{n}", display_name="x", trial_ends_at=1.0)
    db.update_user(u["id"], plan="standard", sub_status="active", stripe_subscription_id=f"sub_l{n}", stripe_customer_id=f"cus_l{n}",
                   stripe_price_plan="price_std", current_period_end=MAR)

    class S:
        now = {"feb": "open", "mar": "open", "sub": "active"}
        pushed = st.pushed

        def user(self):
            return db.get_user(u["id"])

        def sub(self, status):
            return {"id": f"sub_l{n}", "object": "subscription", "customer": f"cus_l{n}", "status": status, "cancel_at_period_end": False,
                    "current_period_end": MAR, "items": {"data": [{"id": "si_1", "price": {"id": "price_std"}}]}}

        def invoice(self, typ, month, status):
            return webhook(typ, {"id": f"in_{month}_{n}", "object": "invoice", "status": status, "billing_reason": "subscription_cycle",
                                 "parent": {"subscription_details": {"subscription": f"sub_l{n}"}}}, clock.t)

        def updated(self, status):
            return webhook("customer.subscription.updated", self.sub(status), clock.t)
    x = S()
    x.now = dict(S.now)
    o = lambda d: stripe.StripeObject.construct_from(d, "k")  # noqa: E731
    x.down = False

    def retrieve(iid, **kw):
        if x.down:
            raise stripe.APIConnectionError("down")
        return o({"id": iid, "object": "invoice", "status": x.now[iid.split("_")[1]]})
    monkeypatch.setattr(stripe.Invoice, "retrieve", retrieve)
    monkeypatch.setattr(stripe.Subscription, "retrieve", lambda sid, **kw: o(x.sub(x.now["sub"])))
    return x


def test_failed_after_paid_is_ignored(s):
    s.now["feb"] = "paid"
    assert s.invoice("invoice.paid", "feb", "paid").status_code == 200
    before = s.user()
    assert s.invoice("invoice.payment_failed", "feb", "open").status_code == 200  # 中身は失敗した時点の open のまま
    assert s.user() == before and quota.blocked(s.user()) is None
    assert not s.pushed  # 「お支払いが確認できません」も送らない


def test_old_month_failure_is_ignored(s):
    """2月分は払い終えて3月になってから、2月分の失敗の通知が届いた。"""
    s.now.update(feb="paid", mar="paid")
    s.invoice("invoice.paid", "mar", "paid")
    s.invoice("invoice.payment_failed", "feb", "open")
    assert quota.blocked(s.user()) is None and s.user()["past_due_since"] is None


def test_late_past_due_update_is_ignored(s):
    """「未払いになった」という契約の通知が、払ったあとに届いた。"""
    s.now["feb"] = "paid"
    s.invoice("invoice.paid", "feb", "paid")
    s.updated("past_due")
    assert quota.blocked(s.user()) is None and s.user()["sub_status"] == "active"


def test_real_failure_still_blocks(s):
    s.now["sub"] = "past_due"
    s.invoice("invoice.payment_failed", "feb", "open")
    s.updated("past_due")
    assert quota.blocked(s.user()) == "past_due" and [k for k, _ in s.pushed] == ["payment_failed"]
    s.now.update(feb="paid", sub="active")
    s.invoice("invoice.paid", "feb", "paid")
    assert quota.blocked(s.user()) is None


def test_stripe_down_is_retried(s):
    """確かめられないときは決めずにエラーを返す → Stripe が同じ通知をもう一度送ってくる。"""
    s.down = True
    before = s.user()
    with pytest.raises(stripe.APIConnectionError):
        s.invoice("invoice.payment_failed", "feb", "open")
    assert s.user() == before
