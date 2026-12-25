"""払えなかった人は、猶予（7日）が切れても払うまで使えない。払ったら使える。自分で解約した人は最後の日まで使える。"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pytest  # noqa: E402
import stripe  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import tests.test_enroll as E  # noqa: E402
from app import config, db, main  # noqa: E402
from app.services import monitor, quota  # noqa: E402
from tests.test_enroll import clock, jst, st, webhook  # noqa: E402,F401

JAN, FEB, MAR = jst(2027, 1, 1), jst(2027, 2, 1), jst(2027, 3, 1)


@pytest.fixture
def sub(st, clock, monkeypatch):  # noqa: F811
    """2/1 の更新で払えなかった人。s.stripe は Stripe にある契約、s.send で Stripe の通知を送る。"""
    monkeypatch.setitem(monitor.STATE, "past_due_at", 0.0)
    E.N[0] += 1
    n = E.N[0]
    clock.t = jst(2027, 1, 15)
    u = db.create_user(line_user_id=f"Uunpaid{n}", display_name="x", trial_ends_at=JAN, ig_asked_at=1, agreed_at=1)
    db.update_user(u["id"], plan="standard", sub_status="active", stripe_subscription_id=f"sub_u{n}", stripe_customer_id=f"cus_u{n}",
                   stripe_price_plan="price_std", current_period_end=FEB)

    class S:
        uid = u["id"]
        stripe = {"id": f"sub_u{n}", "object": "subscription", "customer": f"cus_u{n}", "status": "active",
                  "cancel_at_period_end": False,
                  "items": {"data": [{"id": "si_1", "price": {"id": "price_std"}, "current_period_end": FEB}]}}
        invoice = {"id": f"in_{n}", "object": "invoice", "status": "open", "billing_reason": "subscription_cycle", "created": int(FEB),
                   "parent": {"subscription_details": {"subscription": f"sub_u{n}"}}}
        mods = []

        def user(self):
            return db.get_user(self.uid)

        def client(self):
            c = TestClient(main.app)
            c.cookies.set(config.COOKIE_NAME, main._serializer().dumps({"uid": self.uid}), domain=E.HOST)
            return c

        def updated(self, **kw):
            self.stripe.update(kw)
            assert webhook("customer.subscription.updated", self.stripe, clock.t).status_code == 200

        def fail(self):
            self.stripe["items"]["data"][0]["current_period_end"] = MAR
            self.updated(status="past_due")
            assert webhook("invoice.payment_failed", self.invoice, clock.t).status_code == 200

        def pay(self, updated_first=False):
            self.invoice["status"] = "paid"
            paid = lambda: webhook("invoice.paid", self.invoice, clock.t)  # noqa: E731
            if updated_first:
                self.updated(status="active")
                paid()
            else:
                paid()
                self.updated(status="active")
    s = S()

    def modify(sid, **kw):
        s.mods.append(kw)
        s.stripe.update(kw)
        return stripe.StripeObject.construct_from(s.stripe, "k")
    o = lambda d: stripe.StripeObject.construct_from(d, "k")  # noqa: E731
    monkeypatch.setattr(stripe.Subscription, "modify", modify)
    monkeypatch.setattr(stripe.Subscription, "retrieve", lambda sid, **kw: o(s.stripe))
    monkeypatch.setattr(stripe.Invoice, "retrieve", lambda iid, **kw: o(s.invoice))
    return s


def expire(sub, clock):  # noqa: F811
    clock.t = FEB + 3700
    sub.fail()
    clock.t += 7 * 86400 + 60
    monitor.check_past_due()
    assert sub.mods == [{"cancel_at_period_end": True}]
    sub.updated()  # 解約の予約を付けたことの通知（status は past_due のまま）


def test_unpaid_stays_blocked_after_grace(sub, clock):  # noqa: F811
    expire(sub, clock)
    for t in (clock.t, FEB + 20 * 86400, MAR - 1):
        clock.t = t
        monitor.check_past_due()
        u = sub.user()
        assert quota.blocked(u) == "past_due" and quota.check_image(u) and quota.check_video(u, 10)
    assert len(sub.mods) == 1  # 1時間ごとに何度も予約しない
    c = sub.client()
    assert c.get("/api/me").json()["blocked"] == "past_due"  # ホームは「支払い方法を更新する」のまま
    assert c.post("/api/billing/resume").status_code == 400  # 払わずに解約の取り消しで使えるようにはならない
    clock.t = MAR + 5
    webhook("customer.subscription.deleted", dict(sub.stripe, status="canceled"), clock.t)
    assert sub.user()["withdraw_reason"] == "past_due_expired"


@pytest.mark.parametrize("updated_first", [False, True])
def test_usable_after_paying_late(sub, clock, updated_first):  # noqa: F811
    expire(sub, clock)
    clock.t += 86400
    sub.pay(updated_first)
    u = sub.user()
    assert quota.blocked(u) is None and u["sub_status"] == "canceling" and u["past_due_since"] is None
    monitor.STATE["past_due_at"] = 0
    clock.t += 10 * 86400
    monitor.check_past_due()
    assert quota.blocked(sub.user()) is None and len(sub.mods) == 1
    assert sub.client().post("/api/billing/resume").status_code == 200  # 続けたい人は解約を取り消せる
    assert sub.user()["sub_status"] == "active"


def test_paid_within_grace(sub, clock):  # noqa: F811
    clock.t = FEB + 3700
    sub.fail()
    assert quota.blocked(sub.user()) == "past_due"
    clock.t += 3 * 86400
    sub.pay()
    clock.t += 10 * 86400
    monitor.check_past_due()
    assert quota.blocked(sub.user()) is None and sub.user()["sub_status"] == "active" and not sub.mods


def test_own_cancel_is_usable_until_last_day(sub, clock):  # noqa: F811
    assert sub.client().post("/api/billing/cancel").status_code == 200
    sub.updated()
    clock.t = FEB - 1
    monitor.check_past_due()
    u = sub.user()
    assert u["sub_status"] == "canceling" and quota.blocked(u) is None and quota.check_video(u, 10) is None
    clock.t = FEB + 5
    webhook("customer.subscription.deleted", dict(sub.stripe, status="canceled"), clock.t)
    assert sub.user()["withdraw_reason"] == "sub_ended"
