"""お金まわりの守り: 古い決済画面・二重の契約・未払い・退会後の支払い・登録の途中落ち・黙ったチケット消費。ネットワークは使わない。"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from tests import test_enroll as E  # noqa: E402
from tests.test_enroll import START, clock, jst, register, signup, st, user, webhook  # noqa: E402,F401
from tests.test_tickets import _buy, _client, lot, person, photo, video  # noqa: E402,F401
from app import db, main  # noqa: E402
from app.services import billing, discord, enroll, quota, retention, review  # noqa: E402
from scripts import settings as cli  # noqa: E402

DONE = "checkout.session.completed"
REAL_STOP = enroll._stop_sub


@pytest.fixture
def alerts(monkeypatch):
    seen = []
    monkeypatch.setattr(discord, "alert", seen.append)
    return seen


@pytest.fixture
def opened(st):  # noqa: F811
    """手動の購入を受け付けている状態。"""
    db.set_setting("billing_start", "2026-12-26")
    yield st
    db.set_setting("billing_start", "")


def _start(c, st, choice):  # noqa: F811
    assert c.post("/api/enroll/checkout", json={"choice": choice}).status_code == 200
    return list(st.sessions)[-1]


def _sub(c, st, plan="standard"):  # noqa: F811
    r = c.post("/api/billing/checkout", json={"plan": plan})
    return r, list(st.sessions)[-1]


# ---------------------------------------------------------------- 年内無料のカード登録

@pytest.mark.parametrize("old_first", [True, False])
def test_old_card_page_never_overwrites_new_choice(st, clock, old_first):  # noqa: F811
    """2つの画面を開いた: 古いほうが先に届いても後に届いても、最後に開いた画面の選択だけが残る。"""
    c = signup()
    old = _start(c, st, "standard")
    new = _start(c, st, "ticket")
    assert st.sessions[old]["status"] == "expired"  # Stripe の側でも払えなくする
    a, b = st.finish_card(old), st.finish_card(new)
    for obj in ((a, b) if old_first else (b, a)):
        assert webhook(DONE, obj, clock.t).status_code == 200
    e, cus = db.enrollment(c.uid), user(c)["stripe_customer_id"]
    assert e["state"] == "ready" and e["choice"] == "ticket" and not st.subs and st.due(cus) == 0
    assert st.cards[cus] == [st.default[cus]]  # 使わないカードは残さない


def test_old_card_page_keeps_card_of_running_plan(st, clock):  # noqa: F811
    """1/1 に始まったあとで古い画面の登録が届いても、契約中のカードを外さない。"""
    c = signup()
    clock.t = jst(2026, 12, 31, 23, 50)
    st.fail.add("Session_expire")  # 無効にする連絡が Stripe に届かなかった
    old = _start(c, st, "ticket")
    register(c, st, "standard", clock)
    cus = user(c)["stripe_customer_id"]
    card = st.default[cus]
    clock.t = START + 60
    assert webhook(DONE, st.finish_card(old), clock.t).status_code == 200
    assert st.cards[cus] == [card] and len(st.subs) == 1 and db.enrollment(c.uid)["choice"] == "standard"


def test_signup_and_enrollment_are_written_together(st, clock, monkeypatch):  # noqa: F811
    """登録の途中で落ちたら、利用者だけが残る（＝カード登録なしで使える人になる）ことがない。"""
    def boom(*a):
        raise RuntimeError("落ちた")
    old = signup()
    main.withdraw_user(user(old), "unused")
    monkeypatch.setattr(db, "_start_enrollment_in", boom)
    with pytest.raises(RuntimeError):
        signup(line="Uguard_crash")
    assert db.user_by("line_user_id", "Uguard_crash") is None
    with pytest.raises(RuntimeError):
        signup(line=old.line)
    assert user(old)["status"] == "withdrawn"


def test_failed_card_removal_is_retried(st, clock, alerts):  # noqa: F811
    c = signup()
    register(c, st, "ticket", clock)
    cus = user(c)["stripe_customer_id"]
    st.fail.add("PaymentMethod_detach")
    assert c.post("/api/enroll/cancel").status_code == 200
    enroll.retry_forget_cards()
    assert len(st.cards[cus]) == 1 and len(alerts) == 1  # やり直しのたびには知らせない
    st.fail.clear()
    enroll.retry_forget_cards()
    assert st.cards[cus] == [] and not user(c)["forget_card"]


def test_card_retry_spares_someone_subscribing(st, clock):  # noqa: F811
    c = signup()
    register(c, st, "ticket", clock)
    cus = user(c)["stripe_customer_id"]
    st.fail.add("PaymentMethod_detach")
    c.post("/api/enroll/cancel")
    st.fail.clear()
    _start(c, st, "standard")  # 登録し直しの途中 → 入れたばかりのカードを外さない
    enroll.retry_forget_cards()
    assert len(st.cards[cus]) == 1
    clock.t += 90001  # 途中でやめたまま1日過ぎた
    enroll.retry_forget_cards()
    assert st.cards[cus] == []


# ---------------------------------------------------------------- 月額の手動の申し込み

def test_second_subscription_page_closes_first(opened, person):  # noqa: F811
    c = _client(person())
    _, a = _sub(c, opened)
    _, b = _sub(c, opened, "premium")
    assert opened.sessions[a]["status"] == "expired" and "status" not in opened.sessions[b]


def test_paid_but_not_reflected_blocks_second_page(opened, person, clock):  # noqa: F811
    u = person()
    c = _client(u)
    _, a = _sub(c, opened)
    obj = opened.finish_sub(a)  # 払い終えたが Webhook がまだ
    r, _ = _sub(c, opened, "premium")
    assert r.status_code == 409 and len(opened.subs) == 1
    assert webhook(DONE, obj, clock.t).status_code == 200
    assert db.get_user(u["id"])["plan"] == "standard" and _sub(c, opened)[0].status_code == 400


def test_stripe_down_opens_no_second_page(opened, person):  # noqa: F811
    c = _client(person())
    _sub(c, opened)
    opened.fail.add("Session_expire")
    n = len(opened.sessions)
    r, _ = _sub(c, opened, "premium")
    assert r.status_code == 502 and len(opened.sessions) == n


def test_two_paid_pages_keep_one_subscription(opened, person, clock, alerts):  # noqa: F811
    u = person()
    c = _client(u)
    _, a = _sub(c, opened)
    first = opened.finish_sub(a)
    assert webhook(DONE, first, clock.t).status_code == 200
    second = opened.finish_sub(a)  # 同じ人の別の契約が届いた
    assert webhook(DONE, dict(second, id="cs_guard_2"), clock.t).status_code == 200
    v = db.get_user(u["id"])
    assert list(opened.subs) == [first["subscription"]] == [v["stripe_subscription_id"]] and "返金" in alerts[-1]
    # 同じ契約の再送では何も消さない
    assert webhook(DONE, first, clock.t).status_code == 200 and len(opened.subs) == 1


@pytest.mark.parametrize("status", ["unpaid", "incomplete"])
def test_unpaid_subscription_is_not_active(opened, person, clock, alerts, status):  # noqa: F811
    u = person()
    _, a = _sub(_client(u), opened)
    obj = opened.finish_sub(a, status="incomplete")
    if status == "incomplete":
        obj["payment_status"] = "paid"
    assert webhook(DONE, obj, clock.t).status_code == 200
    v = db.get_user(u["id"])
    assert v["plan"] == "free" and v["sub_status"] is None and quota.blocked(v) == "trial_expired" and alerts


@pytest.mark.parametrize("rejoin", [False, True])
def test_subscription_paid_after_withdraw_is_stopped(opened, person, clock, alerts, rejoin):  # noqa: F811
    u = person()
    _, a = _sub(_client(u), opened)
    opened.fail.add("Session_expire")
    main.withdraw_user(db.get_user(u["id"]), "unused")
    opened.fail.clear()
    if rejoin:  # 登録し直しても、退会前に開いた画面の申し込みは生き返らない
        signup(line=u["line_user_id"])
    assert webhook(DONE, opened.finish_sub(a), clock.t).status_code == 200
    v = db.get_user(u["id"])
    assert not opened.subs and v["stripe_subscription_id"] is None and v["plan"] == "free" and "返金" in alerts[-1]


# ---------------------------------------------------------------- チケット

def test_ticket_page_is_closed_on_withdraw(opened, person, clock, alerts):  # noqa: F811
    u = person()
    s = _buy(_client(u), opened)
    main.withdraw_user(db.get_user(u["id"]), "unused")
    assert opened.sessions[s["id"]]["status"] == "expired"
    assert webhook(DONE, s, clock.t).status_code == 200  # それでも支払いが届いたら、付けずに返金を促す
    assert db.ticket_balance(u["id"]) == 0 and "返金" in alerts[-1]


def test_ticket_page_from_before_withdraw_is_not_granted_after_rejoin(opened, person, clock, alerts):  # noqa: F811
    u = person()
    s = _buy(_client(u), opened)
    old = dict(s, id="cs_guard_unknown", created=int(clock.t))  # この仕組みの前に開いた画面（控えが無い）
    clock.t += 60
    opened.fail.add("Session_expire")
    main.withdraw_user(db.get_user(u["id"]), "unused")
    clock.t += 60
    signup(line=u["line_user_id"])
    for x in (s, old):
        assert webhook(DONE, x, clock.t).status_code == 200
        assert db.ticket_balance(u["id"]) == 0 and "返金" in alerts[-1]


def test_no_page_is_opened_after_withdraw(opened, person):  # noqa: F811
    """ボタンを押した処理が、退会のあとに順番が回ってきた。"""
    u = person()
    main.withdraw_user(db.get_user(u["id"]), "unused")
    n = len(opened.sessions)
    for fn in (lambda: billing.ticket_checkout_url(u, "x"), lambda: billing.checkout_url(u, "standard", False, "x")):
        with pytest.raises(billing.CheckoutPending):
            fn()
    assert len(opened.sessions) == n


def test_failed_video_is_refunded_even_if_worker_died(person, clock):  # noqa: F811
    u = person()
    lot(u, 10, clock.t + 86400)
    j = video(u)
    db.update_job(j["id"], status="failed", expires_at=clock.t - 1)  # 戻す直前に落ちた
    retention.cleanup_expired(clock.t)
    assert db.ticket_balance(u["id"]) == 10
    retention.cleanup_expired(clock.t)
    assert db.ticket_balance(u["id"]) == 10


def test_image_plan_with_tickets_can_send_video(person, clock):  # noqa: F811
    u = person(plan="image", sub_status="active")
    lot(u, 3, clock.t + 86400)
    v = _client(u).get("/api/config").json()
    assert v["max_video_sec"] == 180 and v["video_block"] is None and v["plan_video_sec"] == 0


@pytest.mark.parametrize("late", [False, True])
def test_crash_between_subscription_and_enrollment(st, clock, monkeypatch, late):  # noqa: F811
    """購読を users に書いたあと、登録済みにする前に落ちた。年内の再送なら続きから、1/1 を過ぎたら契約ごと消す。"""
    c = signup()
    clock.t = jst(2026, 12, 31, 23, 50)
    obj = st.finish_card(_start(c, st, "standard"))
    real = db.update_enrollment

    def boom(*a, **k):
        raise RuntimeError("落ちた")
    monkeypatch.setattr(db, "update_enrollment", boom)
    with pytest.raises(RuntimeError):
        webhook(DONE, obj, clock.t, eid=f"evt_mid_{late}")
    monkeypatch.setattr(db, "update_enrollment", real)
    assert len(st.subs) == 1
    clock.t = START + 60 if late else clock.t + 60
    assert webhook(DONE, obj, clock.t, eid=f"evt_mid_{late}").status_code == 200
    u = user(c)
    if late:
        assert not st.subs and u["stripe_subscription_id"] is None and u["plan"] == "free" and st.cards[u["stripe_customer_id"]] == []
    else:
        assert list(st.subs) == [u["stripe_subscription_id"]] and db.enrollment(c.uid)["state"] == "ready"


def test_auto_ticket_keeps_card_while_subscribing(opened, clock):  # noqa: F811
    """1/1 のチケット決済の結果待ちの間に月額を申し込んだ（通知はまだ）→ そのカードを外さない。"""
    c = signup()
    register(c, opened, "ticket", clock)
    cus = user(c)["stripe_customer_id"]
    clock.t = START + 60
    opened.lost_reply = True
    enroll.charge_due()
    # 手動の画面は作れない（下の試験）が、万一あっても守る
    s = opened.Session_create(mode="subscription", customer=cus, metadata={"user_id": str(c.uid), "plan": "standard"},
                              line_items=[{"price": "price_std"}], allowed_payment_method_types=["card"], stripe_version="x")
    db.add_checkout(s["id"], c.uid, "sub")
    obj = opened.finish_sub(s["id"])
    clock.t += enroll.RETRY_SEC + 1
    assert enroll.charge_due() == 1 and db.ticket_balance(c.uid) == 10 and opened.charged(cus) == 200
    enroll.retry_forget_cards()
    assert len(opened.cards[cus]) == 1
    assert webhook(DONE, obj, clock.t).status_code == 200
    enroll.retry_forget_cards()
    assert len(opened.cards[cus]) == 1 and not user(c)["forget_card"]


def test_failed_cancel_on_withdraw_is_retried(opened, person, clock, alerts):  # noqa: F811
    u = person()
    _, a = _sub(_client(u), opened)
    webhook(DONE, opened.finish_sub(a), clock.t)
    opened.fail.add("Subscription_cancel")
    main.withdraw_user(db.get_user(u["id"]), "unused")
    billing.retry_cancels()
    assert len(opened.subs) == 1 and db.get_user(u["id"])["status"] == "withdrawn"
    opened.fail.clear()
    billing.retry_cancels()
    assert not opened.subs and db.get_user(u["id"])["cancel_sub"] is None


def test_withdraw_waits_for_cancel(st, clock):  # noqa: F811
    """本人の退会: 契約を止められないうちは退会を終わらせない（退会したのに 1/1 に請求される、を防ぐ）。"""
    c = signup()
    register(c, st, "standard", clock)
    n = len(st.pushed)
    st.fail.add("Subscription_cancel")
    r = c.post("/api/me/withdraw", json={"reason": "unused"})
    u = user(c)
    assert r.status_code == 502 and u["status"] == "active" and u["stripe_subscription_id"] and u["cancel_sub"] is None
    assert len(st.pushed) == n and db.enrollment(c.uid)["state"] == "ready"
    st.fail.clear()
    assert c.post("/api/me/withdraw", json={"reason": "unused"}).status_code == 200
    assert not st.subs and user(c)["status"] == "withdrawn"


def test_old_subscription_page_during_free_period_is_stopped(opened, clock, alerts):  # noqa: F811
    """年内無料になる前に開いた月額の画面（控えなし）が 1/1 のあとに届いた → 選んだチケットと二重に請求しない。"""
    c = signup()
    register(c, opened, "ticket", clock)
    old = opened.Session_create(mode="subscription", customer=user(c)["stripe_customer_id"], metadata={"user_id": str(c.uid), "plan": "video_b"},
                                line_items=[{"price": "price_std"}], allowed_payment_method_types=["card"], stripe_version="x", created=int(clock.t))
    clock.t = START + 60
    assert webhook(DONE, opened.finish_sub(old["id"]), clock.t).status_code == 200
    assert not opened.subs and user(c)["plan"] == "free" and "返金" in alerts[-1]


def test_cleanup_finishes_after_second_crash(st, clock):  # noqa: F811
    """期限後の後始末で、契約を消した直後にまた落ちた → 次の回で DB も元に戻る（契約の無い有料プランが残らない）。"""
    c = signup()
    clock.t = jst(2026, 12, 31, 23, 50)
    obj = st.finish_card(_start(c, st, "standard"))
    db.update_user(c.uid, plan="standard", sub_status="trialing", stripe_subscription_id="sub_gone")
    clock.t = START + 60
    assert webhook(DONE, obj, clock.t).status_code == 200
    u = user(c)
    assert u["plan"] == "free" and u["stripe_subscription_id"] is None and quota.blocked(u) == "trial_expired"


def test_card_kept_while_stripe_has_subscription(st, clock):  # noqa: F811
    """契約の通知が1日以上届いていない → Stripe に契約があるので、カードを外さない。"""
    c = signup()
    register(c, st, "ticket", clock)
    cus = user(c)["stripe_customer_id"]
    st.subs["sub_unseen"] = {"id": "sub_unseen", "customer": cus, "status": "active", "metadata": {}}
    db.update_user(c.uid, forget_card=1)
    clock.t += 200000
    enroll.retry_forget_cards()
    assert len(st.cards[cus]) == 1
    del st.subs["sub_unseen"]
    enroll.retry_forget_cards()
    assert st.cards[cus] == []


def _crash(monkeypatch, name, fn):
    """db.<name> の所で落ちたことにする。"""
    real = getattr(db, name)

    def boom(*a, **k):
        raise RuntimeError("落ちた")
    monkeypatch.setattr(db, name, boom)
    with pytest.raises(RuntimeError):
        fn()
    monkeypatch.setattr(db, name, real)


@pytest.mark.parametrize("name", ["update_user", "update_enrollment"])
@pytest.mark.parametrize("frm,to", [("ticket", "standard"), ("standard", "ticket"), ("standard", "premium")])
def test_crash_while_changing_never_charges_twice(st, clock, monkeypatch, frm, to, name):  # noqa: F811
    """選び直しの途中で落ちた → 1/1 の請求は、どちらか1つか 0 円。画面の表示とも食い違わない。"""
    c = signup()
    register(c, st, frm, clock)
    _crash(monkeypatch, name, lambda: enroll.change(user(c), to))
    clock.t = START - 300
    enroll.sweep_orphan_subs()
    e, u, cus = db.enrollment(c.uid), user(c), user(c)["stripe_customer_id"]
    due = st.due(cus)
    clock.t = START + 60
    enroll.charge_due()
    enroll.sweep_orphan_subs()
    assert st.due(cus) == due and (due == 0 or st.charged(cus) == 0)
    if e["state"] == "ready" and e["choice"] == "ticket":
        assert st.charged(cus) == 200 and not st.subs
    elif e["state"] == "ready":
        assert list(st.subs) == [u["stripe_subscription_id"]]
    else:
        assert e["state"] == "canceled" and st.charged(cus) == due == 0 and u["stripe_subscription_id"] is None


def test_change_works_after_subscription_vanished(st, clock):  # noqa: F811
    c = signup()
    register(c, st, "standard", clock)
    st.subs.clear()
    assert c.post("/api/enroll/change", json={"choice": "premium"}).status_code == 200
    assert list(st.subs) == [user(c)["stripe_subscription_id"]] and st.due(user(c)["stripe_customer_id"]) == 500


def test_crash_while_canceling(st, clock, monkeypatch):  # noqa: F811
    """取りやめの途中で落ちた → 契約の終わりの通知が 1/1 に届いても退会にならず、取りやめで終わる。"""
    c = signup()
    register(c, st, "standard", clock)
    clock.t = START - 60
    sub = dict(st.subs[user(c)["stripe_subscription_id"]])
    _crash(monkeypatch, "update_user", lambda: enroll.cancel(user(c)))
    assert not st.subs
    clock.t = START + 60
    assert webhook("customer.subscription.deleted", sub, clock.t).status_code == 200
    u = user(c)
    assert u["status"] == "active" and u["stripe_subscription_id"] is None and db.enrollment(c.uid)["state"] == "canceled"


@pytest.mark.parametrize("back", [3300, 86400 * 3])
def test_cancel_is_finished_after_long_stop(st, clock, monkeypatch, back):  # noqa: F811
    """取りやめと書いた直後に止まり、1/1 の 0:55 や数日後に起動した → 契約を残さない。"""
    c = signup()
    register(c, st, "standard", clock)
    enroll.sweep_orphan_subs()
    clock.t = START - 1

    def boom(*a):
        raise RuntimeError("落ちた")
    monkeypatch.setattr(enroll, "_stop_sub", boom)
    with pytest.raises(RuntimeError):
        enroll.cancel(user(c))
    monkeypatch.setattr(enroll, "_stop_sub", REAL_STOP)
    assert len(st.subs) == 1
    clock.t = START + back
    assert enroll.sweep_orphan_subs() == 1 and not st.subs and user(c)["stripe_subscription_id"] is None


def test_no_manual_purchase_until_auto_ticket_is_done(opened, clock):  # noqa: F811
    """1/1 0:00 の直後、自動購入が動く前や結果待ちの間に手動で買えると二重になる。"""
    c = signup()
    register(c, opened, "ticket", clock)
    n, cus = len(opened.sessions), user(c)["stripe_customer_id"]
    clock.t = START + 5
    assert _sub(c, opened)[0].status_code == 409 and c.post("/api/billing/tickets").status_code == 409
    opened.lost_reply = True
    enroll.charge_due()  # 結果が分からない
    assert c.post("/api/billing/tickets").status_code == 409 and len(opened.sessions) == n
    clock.t += enroll.RETRY_SEC + 1
    assert enroll.charge_due() == 1 and opened.charged(cus) == 200
    assert c.post("/api/billing/tickets").status_code == 200  # 終わったら買い足せる


@pytest.mark.parametrize("state", ["ready", "charging"])
@pytest.mark.parametrize("path,body", [("/api/billing/checkout", {"plan": "standard"}), ("/api/billing/checkout", {"plan": "premium", "hq": True}),
                                       ("/api/billing/tickets", None), ("/api/enroll/checkout", {"choice": "standard"}),
                                       ("/api/enroll/change", {"choice": "standard"}), ("/api/billing/change", {"plan": "standard"})])
def test_every_purchase_entry_refuses_during_auto_ticket(opened, clock, path, body, state):  # noqa: F811
    """1/1 の自動購入がこれから・結果待ちの人は、どの入口からも決済画面も契約も作れない。"""
    c = signup()
    register(c, opened, "ticket", clock)
    clock.t = START + 5
    db.update_enrollment(c.uid, state=state)
    n = len(opened.sessions)
    r = c.post(path, json=body)
    assert 400 <= r.status_code < 500, r.text
    assert len(opened.sessions) == n and not opened.subs and db.enrollment(c.uid)["state"] == state


@pytest.mark.parametrize("state", ["ready", "charging"])
def test_purchase_page_rechecks_state_in_lock(opened, clock, state):  # noqa: F811
    """入口を通り抜けたあとに状態が変わっていても、画面を作る直前（ロックの中）で断る。"""
    c = signup()
    register(c, opened, "ticket", clock)
    clock.t = START + 5
    db.update_enrollment(c.uid, state=state)
    n = len(opened.sessions)
    for fn in (lambda: billing.checkout_url(user(c), "standard", False, "x"), lambda: billing.ticket_checkout_url(user(c), "x")):
        with pytest.raises(billing.CheckoutPending):
            fn()
    assert len(opened.sessions) == n


def test_checkout_is_created_only_in_known_places():
    """決済画面を作る所が増えたら、上の2つの試験に入口を足す。"""
    n = {}
    for d, _, fs in os.walk(os.path.join(ROOT, "app")):
        for f in fs:
            if f.endswith(".py"):
                with open(os.path.join(d, f), encoding="utf-8") as fp:
                    k = fp.read().count("checkout.Session.create(")
                if k:
                    n[f] = k
    assert n == {"billing.py": 2, "enroll.py": 1}


def test_auto_ticket_stops_leftover_subscription_first(st, clock, monkeypatch):  # noqa: F811
    """チケットの人に月額の契約が残っていた → 決済の前に契約を消す。消せないうちは決済しない。"""
    c = signup()
    register(c, st, "ticket", clock)
    cus = user(c)["stripe_customer_id"]
    st.Subscription_create(customer=cus, items=[{"price": "price_std"}], metadata={"kind": "enroll"}, trial_end=int(START), off_session=True)
    assert len(st.subs) == 1
    clock.t = START + 60
    st.fail.add("Subscription_cancel")
    assert enroll.charge_due() == 0 and st.charged(cus) == 0
    st.fail.clear()
    clock.t += enroll.RETRY_SEC + 1
    assert enroll.charge_due() == 1 and st.charged(cus) == 200 and not st.subs
    assert user(c)["stripe_subscription_id"] is None and st.cards[cus] == []


def test_sweep_restores_price_shown_on_screen(st, clock):  # noqa: F811
    c = signup()
    register(c, st, "standard", clock)
    u = user(c)
    st.subs[u["stripe_subscription_id"]]["items"]["data"][0]["price"] = {"id": "price_pre"}  # 変更の途中で落ちて価格だけ変わった
    enroll.sweep_orphan_subs()
    assert st.due(u["stripe_customer_id"]) == 300 and user(c)["plan"] == "standard"


@pytest.mark.parametrize("name", ["update_user", "update_enrollment"])
@pytest.mark.parametrize("frm,to", [("ticket", "standard"), ("standard", "ticket")])
def test_crash_while_changing_and_long_stop(st, clock, monkeypatch, frm, to, name):  # noqa: F811
    """選び直しの途中で落ち、Stripe が初回を請求したあと（1/1 2:00）まで止まっていた → それでも請求は1つまで。"""
    c = signup()
    register(c, st, frm, clock)
    clock.t = START - 30
    _crash(monkeypatch, name, lambda: enroll.change(user(c), to))
    cus = user(c)["stripe_customer_id"]
    monthly = st.due(cus)  # Stripe が請求してしまう額
    clock.t = START + 7200
    enroll.charge_due()
    enroll.sweep_orphan_subs()
    assert monthly == 0 or st.charged(cus) == 0


def test_stripe_down_keeps_old_choice(st, clock):  # noqa: F811
    c = signup()
    register(c, st, "ticket", clock)
    st.fail.add("Subscription_create")
    assert c.post("/api/enroll/change", json={"choice": "standard"}).status_code >= 400
    assert db.enrollment(c.uid)["choice"] == "ticket" and not st.subs


def test_sweep_keeps_manual_subscription(opened, clock, monkeypatch):  # noqa: F811
    """チケットへの変更の途中で落ちて契約なしのまま 1/1 を過ぎ、本人が手動で契約した → その契約を消さない。"""
    c = signup()
    register(c, opened, "standard", clock)
    _crash(monkeypatch, "update_enrollment", lambda: enroll.change(user(c), "ticket"))
    clock.t = START + 60
    r, a = _sub(c, opened)
    assert r.status_code == 200, r.text
    assert webhook(DONE, dict(opened.finish_sub(a), created=int(clock.t)), clock.t).status_code == 200
    sub = user(c)["stripe_subscription_id"]
    for _ in range(3):
        clock.t += 700
        enroll.sweep_orphan_subs()
    u = user(c)
    assert list(opened.subs) == [sub] == [u["stripe_subscription_id"]] and u["plan"] == "standard" and u["sub_status"] == "active"
    assert db.enrollment(c.uid)["state"] == "canceled"


def test_double_click_adds_hq_once(person, clock, monkeypatch):  # noqa: F811
    seen = []
    u = person(plan="standard", sub_status="active", stripe_subscription_id="sub_hq", stripe_customer_id="cus_hq")
    items = [{"id": "si_1", "price": {"id": "price_std"}}]
    monkeypatch.setattr(billing.stripe.Subscription, "retrieve", lambda *a, **k: {"id": "sub_hq", "items": {"data": items}})
    monkeypatch.setattr(billing.stripe.Subscription, "modify", lambda *a, **k: seen.append(k["items"]))
    monkeypatch.setattr(billing, "_last_update_invoice", lambda *a: None)
    for _ in range(2):  # 2回目は、1回目の前に読んだ古い利用者の情報で来る
        billing.change(u, "standard", True)
        items.append({"id": "si_2", "price": {"id": "price_hq"}}) if len(items) == 1 else None
    assert len(seen) == 1


def test_withdraw_without_key_does_not_finish(st, clock, monkeypatch):  # noqa: F811
    c = signup()
    register(c, st, "standard", clock)
    monkeypatch.setattr(billing, "_api", lambda: False)
    assert c.post("/api/me/withdraw", json={"reason": "unused"}).status_code == 502 and user(c)["status"] == "active"


def test_refund_during_withdraw_does_not_revive_tickets(person, clock, monkeypatch):  # noqa: F811
    u = person()
    lot(u, 10, clock.t + 86400)
    j = video(u)
    real = db.delete_jobs_of

    def slow(uid):
        quota.refund_video(j)  # 退会の途中で、worker が失敗した分を戻した
        return real(uid)
    monkeypatch.setattr(db, "delete_jobs_of", slow)
    main.withdraw_user(db.get_user(u["id"]), "unused")
    assert db.ticket_balance(u["id"]) == 0


def test_nothing_is_spent_after_withdraw(person, clock):  # noqa: F811
    u = person()
    lot(u, 10, clock.t + 86400)
    db.update_user(u["id"], status="withdrawn")
    for fn in (photo, video):
        with pytest.raises(quota.OverQuota):
            fn(u)
    assert db.ticket_balance(u["id"]) == 10


def _photo_api(monkeypatch):
    monkeypatch.setattr(main.photo, "prepare", lambda raw, src, view, **k: {"faces": [], "warn": None, "width": 8, "height": 8, "sec": 0.0})

    def send(c, **data):
        return c.post("/api/photos", files={"file": ("a.jpg", b"x", "image/jpeg")}, data=data)
    return send


def test_photo_never_uses_tickets_silently(person, clock, monkeypatch):  # noqa: F811
    send = _photo_api(monkeypatch)
    u = person(plan="standard", sub_status="active")
    lot(u, 10, clock.t + 86400)
    c = _client(u)
    for _ in range(49):
        photo(u)
    assert send(c).status_code == 200 and db.ticket_balance(u["id"]) == 10  # 50枚目は枠
    r = send(c)
    assert r.status_code == 409 and "チケットを1枚" in r.json()["detail"] and db.ticket_balance(u["id"]) == 10
    r = send(c, use_tickets="1")
    assert r.status_code == 200 and r.json()["status"] == "awaiting_pick" and db.ticket_balance(u["id"]) == 9


def test_photo_race_for_last_quota(person, clock, monkeypatch):  # noqa: F811
    """確認したあと、数える直前に別の画面が最後の1枚を使った。"""
    send = _photo_api(monkeypatch)
    u = person(plan="standard", sub_status="active")
    lot(u, 10, clock.t + 86400)
    for _ in range(50):
        photo(u)
    monkeypatch.setattr(quota, "quote", lambda *a, **k: {"msg": None, "tickets": 0, "balance": 10})
    n = len(db.user_jobs(u["id"]))
    assert send(_client(u)).status_code == 409
    assert db.ticket_balance(u["id"]) == 10 and len(db.user_jobs(u["id"])) == n


def test_video_asks_before_using_tickets(person, clock, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main.vengine, "probe", lambda p: {"duration": 30.0, "out_width": 8, "out_height": 8, "fps": 30.0})
    u = person()
    lot(u, 10, clock.t + 86400)
    c = _client(u)
    up = c.post("/api/uploads", json={"bytes": 4, "duration": 30}).json()
    assert c.put(f"/api/uploads/{up['id']}/parts/0", content=b"abcd").status_code == 200
    r = c.post(f"/api/uploads/{up['id']}/complete")
    assert r.status_code == 409 and r.json()["need_tickets"] == 3 and r.json()["balance"] == 10
    assert db.get_job(up["id"])["status"] == "uploading" and db.ticket_balance(u["id"]) == 10  # 届いた分は残る
    r = c.post(f"/api/uploads/{up['id']}/complete", json={"use_tickets": True})
    assert r.status_code == 200 and r.json()["status"] == "queued" and db.ticket_balance(u["id"]) == 7
    assert c.post(f"/api/uploads/{up['id']}/complete", json={"use_tickets": True}).status_code >= 400
    assert db.ticket_balance(u["id"]) == 7


@pytest.mark.parametrize("ok,left", [(None, 10), (1, 9)])
def test_approved_photo_is_counted_with_status(person, clock, monkeypatch, ok, left):  # noqa: F811
    """運営の ⭕: 数えるのに失敗したら選択待ちにもならない。チケットは本人が選んでいたときだけ使う。"""
    monkeypatch.setattr(main.photo, "prepare", lambda raw, src, view, **k: {"faces": [], "width": 8, "height": 8})
    monkeypatch.setattr(review, "_close", lambda *a: None)
    monkeypatch.setattr(review.notify, "push", lambda *a, **k: None)
    u = person()
    lot(u, 10, clock.t + 86400)
    E.N[0] += 1
    jid = f"gdpic{E.N[0]:07d}"
    os.makedirs(review.job_dir(jid), exist_ok=True)
    with open(os.path.join(review.job_dir(jid), "hold.bin"), "wb") as f:
        f.write(b"x")
    db.insert_job(jid, kind="image", status="nsfw_review", bytes=1, user_id=u["id"], ticket_ok=ok)
    real = quota.count_image

    def boom(*a, **k):
        raise RuntimeError("落ちた")
    monkeypatch.setattr(quota, "count_image", boom)
    with pytest.raises(RuntimeError):
        review.approve(db.get_job(jid))
    assert db.get_job(jid)["status"] == "nsfw_review"
    monkeypatch.setattr(quota, "count_image", real)
    review.approve(db.get_job(jid))
    assert db.get_job(jid)["status"] == "awaiting_pick" and db.ticket_balance(u["id"]) == left


# ---------------------------------------------------------------- 設定の書き間違い

def test_signup_deadline_cannot_pass_free_period(st):  # noqa: F811
    assert cli.bad_value("signup_free_until", "2027-01-01") and cli.bad_value("free_period_end", "2026-12-24")
    assert cli.bad_value("free_period_end", "")
    assert cli.bad_value("signup_free_until", "2026-12-31") is None and cli.bad_value("signup_free_until", "") is None
