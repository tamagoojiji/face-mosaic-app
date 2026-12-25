"""運営が停止した人（年内無料・登録済み）に 1/1 の請求が起きない。Stripe で消せなければ停止しない。"""

import json
import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import tests.test_enroll as E  # noqa: E402
from app import config, db, main  # noqa: E402
from app.services import discord, enroll, quota  # noqa: E402
from tests.test_enroll import START, clock, jst, register, signup, st, user, webhook  # noqa: E402,F401


@pytest.fixture
def admin(st, clock, monkeypatch):  # noqa: F811
    E.N[0] += 1
    a = db.create_user(line_user_id=f"Uadmin{E.N[0]}", display_name="運営", role="admin", ig_asked_at=1, agreed_at=1)
    c = TestClient(main.app)
    c.cookies.set(config.COOKIE_NAME, main._serializer().dumps({"uid": a["id"]}), domain=E.HOST)
    c.said = []
    monkeypatch.setattr(discord, "send", lambda ch, text, *x, **k: c.said.append((ch, text)))
    return c


def set_status(admin, c, status):
    u = user(c)  # 画面は全部の項目を送ってくる
    return admin.post(f"/admin/api/users/{c.uid}", json={"plan": u["plan"], "hq": bool(u["hq"]), "role": u["role"], "status": status})


def new_year(st, clock):  # noqa: F811
    clock.t = START + 5
    for _ in range(2):
        enroll.charge_due()
        enroll.sweep_orphan_subs()


@pytest.mark.parametrize("choice", ["standard", "premium", "ticket"])
def test_stop_before_start_is_not_charged(st, clock, admin, choice):  # noqa: F811
    c = signup()
    register(c, st, choice, clock)
    cus, subs = user(c)["stripe_customer_id"], list(st.subs.values())
    st.pushed.clear()
    clock.t = jst(2026, 12, 31, 23, 59, 59)
    r = set_status(admin, c, "stopped")
    assert r.status_code == 200, r.text
    u = user(c)
    assert u["status"] == "stopped" and db.enrollment(c.uid)["state"] == "canceled" and u["plan"] == "free"
    assert not st.subs and st.cards[cus] == [] and not st.pushed  # 停止した人に「このまま使えます」とは送らない
    assert "取りやめました" in admin.said[-1][1]
    for s in subs:
        assert webhook("customer.subscription.deleted", s, clock.t).status_code == 200
    new_year(st, clock)
    assert st.due(cus) == 0 and st.charged(cus) == 0 and user(c)["status"] == "stopped"


def test_stripe_down_does_not_stop_silently(st, clock, admin):  # noqa: F811
    c = signup()
    register(c, st, "standard", clock)
    before = (user(c), dict(db.enrollment(c.uid), updated_at=0))
    st.fail = {"Subscription_cancel"}
    admin.said.clear()
    r = set_status(admin, c, "stopped")
    assert r.status_code == 502 and "停止していません" in r.json()["detail"]
    assert (user(c), dict(db.enrollment(c.uid), updated_at=0)) == before
    assert [ch for ch, _ in admin.said] == ["alerts"]
    st.fail = set()
    assert set_status(admin, c, "stopped").status_code == 200 and not st.subs


def test_choose_again_after_unstop(st, clock, admin):  # noqa: F811
    c = signup()
    register(c, st, "premium", clock)
    set_status(admin, c, "stopped")
    assert set_status(admin, c, "active").status_code == 200
    cus = user(c)["stripe_customer_id"]
    assert st.due(cus) == 0 and quota.blocked(user(c)) is None  # 解いただけでは請求は戻らない・年内は使える
    e = c.get("/api/enroll").json()
    assert e["state"] == "canceled" and e["editable"]
    clock.t += 1
    register(c, st, "standard", clock)
    assert db.enrollment(c.uid)["state"] == "ready" and st.due(cus) == 300


def test_card_registered_while_stopped_is_rejected(st, clock, admin):  # noqa: F811
    """カードを入れている途中の人を停止した → 後から届いた登録で契約を作らない。"""
    c = signup()
    assert c.post("/api/enroll/checkout", json={"choice": "standard"}).status_code == 200
    obj = st.finish_card(list(st.sessions)[-1])
    assert set_status(admin, c, "stopped").status_code == 200
    assert webhook("checkout.session.completed", obj, clock.t).status_code == 200
    assert not st.subs and st.cards[user(c)["stripe_customer_id"]] == []


def test_card_registered_at_the_same_moment(st, clock, admin, monkeypatch):  # noqa: F811
    """停止とカード登録の反映が同時 → 反映が終わるのを待ってから取りやめる。"""
    c = signup()
    assert c.post("/api/enroll/checkout", json={"choice": "standard"}).status_code == 200
    obj = st.finish_card(list(st.sessions)[-1])
    real, started, go = enroll._apply_choice, threading.Event(), threading.Event()

    def slow(*a):
        started.set()
        go.wait(5)
        return real(*a)
    monkeypatch.setattr(enroll, "_apply_choice", slow)
    t1 = threading.Thread(target=lambda: webhook("checkout.session.completed", obj, clock.t))
    t1.start()
    assert started.wait(5)
    t2 = threading.Thread(target=lambda: set_status(admin, c, "stopped"))
    t2.start()
    t2.join(0.5)
    go.set()
    t1.join(5), t2.join(5)
    assert user(c)["status"] == "stopped" and not st.subs and db.enrollment(c.uid)["state"] == "canceled"


def test_other_changes_do_not_cancel(st, clock, admin):  # noqa: F811
    c, free = signup(), signup()
    register(c, st, "standard", clock)
    r = admin.post(f"/admin/api/users/{c.uid}", json={"role": "tester", "tester_until_date": "2026-12-30"})
    assert r.status_code == 200 and db.enrollment(c.uid)["state"] == "ready" and len(st.subs) == 1
    assert set_status(admin, free, "stopped").status_code == 200 and user(free)["status"] == "stopped"  # 登録していない人
    with db.connect() as con:
        d = con.execute("SELECT detail FROM audit_log WHERE action='admin.user_update' AND target=?", (f"user:{free.uid}",)).fetchone()
    assert json.loads(d["detail"]) == {"status": ["active", "stopped"]}


def test_started_person_is_as_before(st, clock, admin):  # noqa: F811
    """すでに月額が始まっている人の停止は、今までどおり（契約は残る＝請求は続く。この変更の対象外）。"""
    c = signup()
    register(c, st, "standard", clock)
    clock.t = START + 7200
    sub = dict(st.subs[user(c)["stripe_subscription_id"]], status="active", current_period_end=jst(2027, 2, 1))
    webhook("customer.subscription.updated", sub, clock.t)
    assert set_status(admin, c, "stopped").status_code == 200
    assert len(st.subs) == 1 and user(c)["stripe_subscription_id"] and db.enrollment(c.uid)["state"] == "started"
