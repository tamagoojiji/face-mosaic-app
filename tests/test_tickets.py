"""チケット（消費・期限・戻し・購入・1/1 の自動購入）、1日の上限、解約後の扱い、LINE 通知の上限、事前の知らせ。ネットワークは使わない。"""

import json
import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from tests import test_enroll as E  # noqa: E402  （偽の Stripe・時計・登録の手順を共用）
from tests.test_enroll import START, clock, jst, register, signup, st, user, webhook  # noqa: E402,F401
from app import db, main  # noqa: E402
from app.services import billing, discord, enroll, notify, quota, retention  # noqa: E402
from worker import run  # noqa: E402

PUSH = notify.push_user  # st が差し替える前の本物


@pytest.fixture
def person(st, clock):  # noqa: F811
    """お試しが終わった通常の利用者（2027/1/10 12:00）。"""
    clock.t = jst(2027, 1, 10, 12)

    def make(**cols):
        E.N[0] += 1
        u = db.create_user(line_user_id=f"Utk{E.N[0]}_{int(E.time.time())}", display_name="t", ig_asked_at=1, agreed_at=1,
                           **{"trial_ends_at": clock.t - 86400, **cols})
        return db.get_user(u["id"])
    return make


def lot(u, n, exp, **kw):
    return db.add_ticket_lot(u["id"], n, exp, kw.pop("source", "admin"), **kw)


def remains(u):
    return [r["remaining"] for r in sorted(db.ticket_lots(u["id"]), key=lambda r: r["id"])]


def video(u, sec=60.0, status="queued"):
    E.N[0] += 1
    jid = f"tkjob{E.N[0]:07d}"
    db.insert_job(jid, kind="video", status="uploading", bytes=1, user_id=u["id"])
    quota.count_video(db.get_job(jid), sec, status=status)
    return db.get_job(jid)


def photo(u):
    E.N[0] += 1
    jid = f"tkpic{E.N[0]:07d}"
    db.insert_job(jid, kind="image", status="awaiting_pick", bytes=1, user_id=u["id"])
    quota.count_image(u["id"], jid)
    return db.get_job(jid)


# ---------------------------------------------------------------- 使う順番・期限・戻し

def test_nearest_expiry_first_and_costs(person, clock):
    u = person()
    lot(u, 10, clock.t + 50 * 86400)
    lot(u, 4, clock.t + 5 * 86400)
    assert quota.quote(u, "video", 60) == {"msg": None, "tickets": 3, "balance": 14}
    video(u)
    assert remains(u) == [10, 1]
    video(u)  # 期限の近い1枚＋次の2枚
    assert remains(u) == [8, 0]
    photo(u)
    assert remains(u) == [7, 0]


def test_expired_tickets_are_not_used(person, clock):
    u = person()
    lot(u, 10, clock.t + 60)
    clock.t += 59
    assert quota.blocked(u) is None and db.ticket_balance(u["id"]) == 10
    clock.t += 1  # 期限の時刻ちょうどから使えない
    assert db.ticket_balance(u["id"]) == 0 and quota.blocked(u) == "trial_expired"
    with pytest.raises(quota.OverQuota):
        video(u)
    assert remains(u) == [10]


def test_expiry_is_end_of_90th_day(clock):
    assert quota.ticket_expiry(jst(2027, 1, 1, 0, 0)) == jst(2027, 4, 2)  # 4/1 の終わりまで
    assert quota.ticket_expiry(jst(2027, 1, 1, 23, 59)) == jst(2027, 4, 2)


def test_plan_quota_before_tickets(person, clock):
    u = person(plan="standard", sub_status="active", stripe_subscription_id=None)
    lot(u, 10, clock.t + 86400)
    for _ in range(10):
        assert not video(u)["ticket_count"]
    assert remains(u) == [10]
    j = video(u)
    assert j["ticket_count"] == 3 and remains(u) == [7]
    assert db.get_usage(u["id"], "2027-01")["video_count"] == 10  # チケットの分は枠に数えない


def test_not_enough_tickets_message(person, clock):
    u = person()
    lot(u, 2, clock.t + 86400)
    msg = quota.check_video(u, 60)
    assert "残り 2 枚" in msg and "3 枚要ります" in msg and quota.check_image(u) is None


def test_video_length_limit_with_tickets(person, clock):
    u = person()
    lot(u, 10, clock.t + 86400)
    assert "1本3分までです" in quota.check_video(u, 181) and quota.check_video(u, 180) is None


@pytest.mark.parametrize("how", ["prepare", "export", "idle"])
def test_refund_once_to_same_lots(person, clock, st, how):  # noqa: F811
    u = person()
    lot(u, 2, clock.t + 5 * 86400)
    lot(u, 10, clock.t + 50 * 86400)
    j = video(u)
    assert remains(u) == [0, 9]
    if how == "idle":
        db.update_job(j["id"], status="awaiting_pick", expires_at=clock.t - 1)
        retention.cleanup_expired(clock.t)
    else:
        f = run.fail_prepare if how == "prepare" else (lambda jid, _m, e: run.fail_export(jid, e))
        f(j["id"], "x", RuntimeError("x"))
        f(j["id"], "x", RuntimeError("x"))  # 2回目は戻さない
    assert remains(u) == [2, 10]
    assert quota.refund_video(db.get_job(j["id"])) == ""


def test_failed_notice_text(person, clock):
    u = person()
    lot(u, 3, clock.t + 86400)
    j = video(u)
    j["_refunded"] = quota.refund_video(j)
    assert "使ったチケット3枚は戻しました" in notify.message("failed", j, "理由")
    v = person(plan="standard")
    k = video(v)
    k["_refunded"] = quota.refund_video(k)
    assert "消費した分数は戻しました" in notify.message("failed", k, "理由")
    assert db.get_daily(v["id"], "2027-01-10")["video_count"] == 0


def _race(n, fn):
    ok, ng, gate = [], [], threading.Barrier(n)

    def go(i):
        gate.wait()
        try:
            ok.append(fn(i))
        except quota.OverQuota:
            ng.append(i)
    ts = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    return len(ok), len(ng)


def test_concurrent_tickets_never_negative(person, clock):
    u = person()
    lot(u, 4, clock.t + 86400)
    lot(u, 6, clock.t + 2 * 86400)
    jobs = []
    for i in range(8):
        jid = f"race{E.N[0]}v{i:05d}"
        db.insert_job(jid, kind="video", status="uploading", bytes=1, user_id=u["id"])
        jobs.append(jid)
    assert _race(8, lambda i: quota.count_video(db.get_job(jobs[i]), 60.0, status="queued")) == (3, 5)  # 10枚 ÷ 3枚
    assert sum(remains(u)) == 1 and min(remains(u)) >= 0
    with db.connect() as con:
        assert con.execute("SELECT SUM(count) FROM ticket_uses WHERE user_id=?", (u["id"],)).fetchone()[0] == 9
    assert sum(1 for i in jobs if db.get_job(i)["status"] == "queued") == 3


def test_concurrent_plan_quota(person):
    u = person(plan="standard")
    db.add_usage(u["id"], "2027-01", videos=9)
    jobs = [f"raceq{E.N[0]}v{i:04d}" for i in range(6)]
    for j in jobs:
        db.insert_job(j, kind="video", status="uploading", bytes=1, user_id=u["id"])
    assert _race(6, lambda i: quota.count_video(db.get_job(jobs[i]), 60.0)) == (1, 5)
    assert db.get_usage(u["id"], "2027-01")["video_count"] == 10


def test_ticket_job_can_finish_after_last_ticket(person, clock):
    """最後のチケットで送った動画は、残り0枚になっても書き出せる。高画質にはならない。"""
    u = person()
    lot(u, 3, clock.t + 86400)
    j = video(u, status="awaiting_review")
    assert quota.blocked(u) == "trial_expired" and quota.job_blocked(u, j) is None
    assert quota.job_blocked(u, dict(j, ticket_count=None)) == "trial_expired"
    c = _client(u)
    r = c.post(f"/api/jobs/{j['id']}/review", json={"keep": [], "blur": []})
    assert r.status_code == 410, r.text  # 403（利用停止）ではなく、試験用に解析結果が無いだけ
    db.update_user(u["id"], plan="premium", hq=1)
    assert main._hq_ready(db.get_job(j["id"])) is False


def _client(u):
    c = E.TestClient(main.app)
    c.cookies.set(E.config.COOKIE_NAME, main._serializer().dumps({"uid": u["id"]}), domain=E.HOST)
    return c


# ---------------------------------------------------------------- 1日の上限（プレミアム）と 0:00

def test_daily_limits_and_midnight(person, clock):
    clock.t = jst(2027, 1, 10, 23, 59, 59)
    for kind in ("images", "videos", "video_sec"):
        u = person(plan="premium", sub_status="active")
        if kind == "images":
            for _ in range(100):
                photo(u)
            send = photo
        elif kind == "videos":
            for _ in range(20):
                video(u, 10)
            send = lambda x: video(x, 10)  # noqa: E731
        else:
            for _ in range(10):
                video(u, 180)  # 合計30分
            send = lambda x: video(x, 10)  # noqa: E731
        with pytest.raises(quota.OverQuota) as e:
            send(u)
        assert "0:00 に戻ります" in str(e.value)
        clock.t = jst(2027, 1, 11)
        send(u)
        assert db.get_daily(u["id"], "2027-01-11")["image_count" if kind == "images" else "video_count"] == 1
        clock.t = jst(2027, 1, 10, 23, 59, 59)


def test_daily_seconds_partial(person):
    u = person(plan="premium", sub_status="active")
    for _ in range(9):
        video(u, 180)
    video(u, 120)
    assert "今日の動画の残りは 1分" in quota.check_video(u, 90) and quota.check_video(u, 60) is None
    assert quota.plan_video_sec(u) == 60


def test_daily_refund_goes_back_to_counted_day(person, clock):
    clock.t = jst(2027, 1, 31, 23, 59)
    u = person(plan="premium", sub_status="active")
    j = video(u, 100)
    clock.t = jst(2027, 2, 1, 0, 5)
    quota.refund_video(j)
    assert db.get_daily(u["id"], "2027-01-31")["video_count"] == 0 and db.get_usage(u["id"], "2027-01")["video_count"] == 0
    assert db.get_usage(u["id"], "2027-02")["video_count"] == 0


def test_trial_boundary(person, clock):
    u = person(trial_ends_at=clock.t + 1)
    assert quota.blocked(u) is None
    clock.t += 1  # 期限ちょうどから使えない（年内無料は 1/1 0:00:00）
    assert quota.blocked(u) == "trial_expired"


# ---------------------------------------------------------------- 手動の購入

def _buy(c, st):  # noqa: F811
    r = c.post("/api/billing/tickets")
    assert r.status_code == 200, r.text
    return dict(st.sessions[list(st.sessions)[-1]], payment_status="paid", amount_total=200, payment_intent=st.id("pi"))


def test_purchase_grants_once_only_when_paid(person, clock, st):  # noqa: F811
    db.set_setting("billing_start", "2027-01-05")
    u = person()
    c = _client(u)
    s = _buy(c, st)
    assert "90日" in s["custom_text"]["submit"]["message"]
    # 戻り先の画面を開いただけでは付かない
    assert c.get(f"/api/billing/tickets/{s['id']}").json()["granted"] is False and db.ticket_balance(u["id"]) == 0
    # 未払い → 付かない
    assert webhook("checkout.session.completed", dict(s, payment_status="unpaid"), clock.t).status_code == 200
    assert db.ticket_balance(u["id"]) == 0
    # 支払い済み → 10枚。同じ event・別の event の再送でも1回だけ
    for eid in ("evt_buy", "evt_buy", "evt_buy2"):
        assert webhook("checkout.session.completed", s, clock.t, eid=eid).status_code == 200
    assert db.ticket_balance(u["id"]) == 10 and c.get(f"/api/billing/tickets/{s['id']}").json()["granted"] is True
    row = db.ticket_lots(u["id"])[0]
    assert row["amount_yen"] == 200 and row["pay_ref"] == s["id"] and row["expires_at"] == jst(2027, 4, 11)
    assert quota.blocked(u) is None and c.get("/api/me").json()["ticket_only"] is True
    # 他人の購入は見えない・署名が違えば付かない
    assert _client(person()).get(f"/api/billing/tickets/{s['id']}").json()["granted"] is False
    bad = E.TestClient(main.app).post("/stripe/webhook", content=json.dumps({}), headers={"Stripe-Signature": "t=1,v1=x"})
    assert bad.status_code == 400
    db.set_setting("billing_start", "")


def test_other_products_payment_is_ignored(person, clock):
    u = person()
    s = {"id": "cs_other", "object": "checkout.session", "mode": "payment", "payment_status": "paid", "amount_total": 999,
         "client_reference_id": str(u["id"]), "metadata": {}}
    assert webhook("checkout.session.completed", s, clock.t).status_code == 200
    v = db.get_user(u["id"])
    assert db.ticket_balance(u["id"]) == 0 and v["sub_status"] is None and v["plan"] == "free"


def test_purchase_gate(person, clock):
    c = _client(person())
    db.set_setting("billing_start", "")
    assert c.post("/api/billing/tickets").status_code == 403
    db.set_setting("billing_start", "2027-01-11")
    clock.t = jst(2027, 1, 10, 23, 59, 59)
    assert c.post("/api/billing/tickets").status_code == 403
    clock.t = jst(2027, 1, 11)
    assert c.post("/api/billing/tickets").status_code == 200
    p = _client(person(plan="standard", sub_status="past_due"))
    assert p.post("/api/billing/tickets").status_code == 400
    db.set_setting("billing_start", "")


# ---------------------------------------------------------------- 1/1 の自動購入

def test_auto_purchase_once(st, clock):  # noqa: F811
    c = signup()
    register(c, st, "ticket", clock)
    cus = user(c)["stripe_customer_id"]
    clock.t = START - 1
    assert enroll.charge_due() == 0 and st.charged(cus) == 0
    clock.t = START
    assert enroll.charge_due() == 1
    for dt in (0, 1, 60, 86400, 40 * 86400):  # 何度動いても1回だけ
        clock.t = START + dt
        enroll.charge_due()
    assert st.charged(cus) == 200 and len(st.pis) == 1
    clock.t = START + 60
    assert db.ticket_balance(c.uid) == 10 and db.enrollment(c.uid)["state"] == "started"
    assert db.ticket_lots(c.uid)[0]["expires_at"] == jst(2027, 4, 2) and quota.blocked(user(c)) is None
    assert st.cards[cus] == []  # もう自動では使わない
    assert ("ticket", [t for k, t in st.pushed if k == "ticket"][-1]) == st.pushed[-1] and "200円" in st.pushed[-1][1]


def test_auto_purchase_concurrent(st, clock):  # noqa: F811
    c = signup()
    register(c, st, "ticket", clock)
    clock.t = START + 5
    ts = [threading.Thread(target=enroll.charge_due) for _ in range(5)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(st.pis) == 1 and db.ticket_balance(c.uid) == 10


@pytest.mark.parametrize("code", ["card_declined", "authentication_required"])
def test_auto_purchase_failure(st, clock, code):  # noqa: F811
    c = signup()
    register(c, st, "ticket", clock)
    cus = user(c)["stripe_customer_id"]
    st.card_result = code
    clock.t = START + 5
    enroll.charge_due()
    e = db.enrollment(c.uid)
    assert e["state"] == "charge_failed" and e["charge_error"] == code and db.ticket_balance(c.uid) == 0
    assert "チケットは付いていません" in st.pushed[-1][1] and "プランとチケット" in st.pushed[-1][1]
    assert all(p["status"] == "canceled" for p in st.pis.values())  # あとから成立しない
    st.card_result = None
    clock.t += 86400
    enroll.charge_due()  # 自動でやり直さない
    assert st.charged(cus) == 0 and len(st.pis) == 1 and quota.blocked(user(c)) == "trial_expired"


def test_auto_purchase_reply_lost(st, clock):  # noqa: F811
    """決済は成立したのに応答が届かなかった → 次の回に見つけて付ける（もう一度は請求しない）。"""
    c = signup()
    register(c, st, "ticket", clock)
    st.lost_reply = True
    clock.t = START + 5
    enroll.charge_due()
    assert db.enrollment(c.uid)["state"] == "charging" and db.ticket_balance(c.uid) == 0
    st.lost_reply = False
    clock.t += 60
    enroll.charge_due()  # 5分たつまで触らない
    assert db.enrollment(c.uid)["state"] == "charging"
    clock.t += 300
    enroll.charge_due()
    assert db.ticket_balance(c.uid) == 10 and len(st.pis) == 1 and db.enrollment(c.uid)["state"] == "started"


def test_late_result_keeps_card_of_new_subscription(st, clock):  # noqa: F811
    """結果待ちの間に本人が月額を契約した → チケットは付けるが、契約のカードは外さない。"""
    c = signup()
    register(c, st, "ticket", clock)
    st.lost_reply = True
    clock.t = START + 5
    enroll.charge_due()
    db.update_user(c.uid, stripe_subscription_id="sub_manual", plan="standard", sub_status="active")
    clock.t += 400
    enroll.charge_due()
    assert db.ticket_balance(c.uid) == 10 and len(st.cards[user(c)["stripe_customer_id"]]) == 1
    db.update_user(c.uid, stripe_subscription_id=None)


def test_auto_purchase_crash_before_done(st, clock, monkeypatch):  # noqa: F811
    """チケットを付けた直後に落ちた → 次の回に、付け直さず移行済みにする。"""
    c = signup()
    register(c, st, "ticket", clock)
    clock.t = START + 5
    real = db.update_enrollment
    monkeypatch.setattr(db, "update_enrollment", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("落ちた")))
    enroll.charge_due()
    monkeypatch.setattr(db, "update_enrollment", real)
    assert db.enrollment(c.uid)["state"] == "charging" and db.ticket_balance(c.uid) == 10
    clock.t += 400
    enroll.charge_due()
    assert db.ticket_balance(c.uid) == 10 and len(st.pis) == 1 and db.enrollment(c.uid)["state"] == "started"


def test_no_charge_for_canceled_changed_withdrawn_stopped(st, clock):  # noqa: F811
    people = [signup() for _ in range(5)]
    for c in people:
        register(c, st, "ticket", clock)
    people[0].post("/api/enroll/cancel")
    people[1].post("/api/enroll/change", json={"choice": "standard"})
    main.withdraw_user(user(people[2]), "unused")
    db.update_user(people[3].uid, status="stopped")
    clock.t = START + 5
    enroll.charge_due()
    paid = [st.charged(user(c)["stripe_customer_id"]) for c in people]
    assert paid == [0, 0, 0, 0, 200]


# ---------------------------------------------------------------- 事前の知らせ・契約の突き合わせ

def test_notice_once_from_1228(st, clock):  # noqa: F811
    a, b, late, stop = signup(), signup(), signup(), signup()
    for c, ch in ((a, "standard"), (b, "ticket"), (stop, "standard")):
        register(c, st, ch, clock)
    stop.post("/api/enroll/cancel")
    st.pushed.clear()
    clock.t = jst(2026, 12, 28, 9, 59)
    enroll.send_notices()
    assert not st.pushed and a.get("/api/me").json()["enroll"]["notice"] is True
    early = signup()
    register(early, st, "ticket", clock)  # 28日の 0:00〜10:00 に登録した人にも送らない（登録のときに読んでいる）
    clock.t = jst(2026, 12, 28, 10)
    register(late, st, "standard", clock)  # この日に登録した人は、登録のときに読んでいる
    st.pushed.clear()
    for _ in range(3):
        enroll.send_notices()
    texts = [t for _k, t in st.pushed]
    assert len(texts) == 2 and all("取りやめ" in t and "12月31日まで" in t for t in texts)
    assert "月300円" in texts[0] and "200円" in texts[1] and "1回だけ" in texts[1]
    assert stop.get("/api/me").json()["enroll"]["notice"] is False


def test_sweep_removes_subscription_not_in_db(st, clock):  # noqa: F811
    c = signup()
    register(c, st, "ticket", clock)
    cus = user(c)["stripe_customer_id"]
    st.Subscription_create(customer=cus, items=[{"price": "price_std"}], metadata={"kind": "enroll"}, trial_end=int(START), off_session=True)
    assert st.due(cus) == 300
    assert enroll.sweep_orphan_subs() == 1 and st.due(cus) == 0
    assert enroll.sweep_orphan_subs() == 0  # 同じ日は1回
    for left in (3600, 1200, 60):  # 直前の2時間は10分ごと
        clock.t = START - left
        st.Subscription_create(customer=cus, items=[{"price": "price_std"}], metadata={"kind": "enroll"}, trial_end=int(START), off_session=True)
        assert enroll.sweep_orphan_subs() == 1 and enroll.sweep_orphan_subs() == 0
    sid = st.Subscription_create(customer=cus, items=[{"price": "price_std"}], metadata={"kind": "enroll"}, trial_end=int(START), off_session=True)["id"]
    clock.t = START + 600  # 1/1 に始まってしまった分も、請求が確定する前に消す
    st.subs[sid]["status"] = "active"
    assert enroll.sweep_orphan_subs() == 1 and not st.subs


# ---------------------------------------------------------------- 解約のあと・退会

def _subscribed(person, clock, end):
    E.N[0] += 1
    return person(plan="standard", sub_status="active", stripe_subscription_id=f"sub_c{E.N[0]}", stripe_customer_id=f"cus_c{E.N[0]}",
                  current_period_end=end)


def test_last_day_is_day_before_renewal(person, clock, st, monkeypatch):  # noqa: F811
    """1/10 契約 → 2/2 解約 → 2/9 まで。29〜31日の契約で更新日が月末になった月も、その前日。"""
    for end, last in ((jst(2027, 2, 10, 14, 30), "2月9日"), (jst(2027, 2, 1), "1月31日"), (jst(2027, 2, 28, 12), "2月27日"),
                      (jst(2027, 3, 31, 9), "3月30日"), (jst(2028, 2, 29, 23), "2月28日")):
        assert billing._md(billing.last_day_ts(end)) == last
    end = jst(2027, 2, 10, 14, 30)
    u = _subscribed(person, clock, end)
    clock.t = jst(2027, 2, 2)
    monkeypatch.setattr(E.stripe.Subscription, "modify", lambda *a, **k: None)
    billing.cancel_at_period_end(u)
    assert "2月9日まで" in st.pushed[-1][1]
    assert _client(u).get("/api/me").json()["period_last"] == end - 86400
    clock.t = end - 1
    assert quota.blocked(db.get_user(u["id"])) is None


@pytest.mark.parametrize("left", [0, 5])
def test_subscription_end_with_or_without_tickets(person, clock, st, left):  # noqa: F811
    u = _subscribed(person, clock, clock.t)
    if left:
        lot(u, left, clock.t + 86400)
    lot(u, 7, clock.t - 1)  # 期限切れは数えない
    assert webhook("customer.subscription.deleted", {"id": u["stripe_subscription_id"], "object": "subscription",
                                                     "customer": u["stripe_customer_id"]}, clock.t).status_code == 200
    v = db.get_user(u["id"])
    if not left:
        assert v["status"] == "withdrawn"
        return
    assert v["status"] == "active" and v["plan"] == "free" and v["sub_status"] is None and v["stripe_subscription_id"] is None
    assert quota.trial_over(v) and quota.blocked(v) is None and quota.quote(v, "image")["tickets"] == 1  # 無料の枠は付かない
    assert "5枚" in st.pushed[-1][1]
    lots = db.ticket_lots(v["id"], usable_at=clock.t)
    assert sum(r["remaining"] for r in lots) == 5


def test_withdraw_voids_tickets(person, clock):
    u = person()
    lot(u, 10, clock.t + 86400)
    main.withdraw_user(u, "unused")
    assert db.ticket_balance(u["id"]) == 0 and db.ticket_lots(u["id"])[0]["revoked"] == 10
    main.reactivate_user(db.get_user(u["id"]), "戻った人")
    assert db.ticket_balance(u["id"]) == 0


# ---------------------------------------------------------------- LINE 通知の上限

@pytest.fixture
def line(monkeypatch):
    sent = []

    class R:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(notify.urllib.request, "urlopen", lambda req, **k: sent.append(json.loads(req.data)) or R())
    db.upsert_channel(1, name="①", kind="notify", access_token="t")
    yield sent
    with db.connect() as con:
        con.execute("DELETE FROM line_channels")
    db.set_setting("line_monthly_cap", "30")


def test_line_monthly_cap(person, clock, st, line, monkeypatch):  # noqa: F811
    db.set_setting("line_monthly_cap", "3")
    u = person(line_channel_no=1, plan="standard")
    job = {"id": "x", "user_id": u["id"], "status": "awaiting_pick"}
    assert [PUSH("ready", u, job) for _ in range(5)] == [True, True, True, False, False]
    assert len(line) == 3 and _client(u).get("/api/me").json()["line_capped"] is True
    assert PUSH("payment_failed", u) is True and PUSH("enroll", u, text="1/1 の請求") is True  # 大事な通知は送る
    assert PUSH("done", u, job) is False
    clock.t = jst(2027, 2, 1)
    assert PUSH("done", u, job) is True and _client(u).get("/api/me").json()["line_capped"] is False


def test_line_failure_is_not_counted(person, line, monkeypatch):
    u = person(line_channel_no=1)
    monkeypatch.setattr(notify.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    assert PUSH("ready", u, {"id": "x", "status": "awaiting_pick"}) is False
    assert db.line_count(u["id"], "2027-01") == 0


# ---------------------------------------------------------------- 管理画面・送る前の表示

def test_admin_add_and_revoke(person, clock, st):  # noqa: F811
    adm = _client(person(role="admin"))
    u = person()
    url = f"/admin/api/users/{u['id']}/tickets"
    assert adm.post(url, json={"count": 5}).status_code == 400  # 理由が要る
    assert adm.post(url, json={"count": 0, "note": "x"}).status_code == 400
    d = adm.post(url, json={"count": 5, "note": "おわび"}).json()
    lid = d["ticket_lots"][0]["id"]
    assert d["user"]["tickets"] == 5 and d["ticket_lots"][0]["source"] == "admin"
    assert adm.post(f"{url}/{lid}/revoke", json={"count": 6, "note": "x"}).status_code == 409
    clock.t += 1
    d = adm.post(f"{url}/{lid}/revoke", json={"count": 2, "note": "まちがい"}).json()
    assert d["user"]["tickets"] == 3 and [a["action"] for a in d["audit"]][:2] == ["admin.ticket_revoke", "admin.ticket_add"]
    other = person()
    assert adm.post(f"/admin/api/users/{other['id']}/tickets/{lid}/revoke", json={"count": 1, "note": "x"}).status_code == 409
    assert _client(u).post(url, json={"count": 5, "note": "自分で"}).status_code == 404
    row = next(x for x in adm.get("/admin/api/users").json()["users"] if x["id"] == u["id"])
    assert row["tickets"] == 3 and row["contract"] == "チケットのみ"


def test_admin_new_settings(person):
    adm = _client(person(role="admin"))
    post = lambda **b: adm.post("/admin/api/settings", json=b)  # noqa: E731
    assert post(billing_start="2027-02-30").status_code == 400
    assert post(line_monthly_cap="-1").status_code == 400
    assert post(signup_free_until="2027-01-05", free_period_end="2026-12-31").status_code == 400
    assert post(billing_start="2027-01-05", line_monthly_cap="20").status_code == 200
    assert quota.billing_open() and quota.line_cap() == 20
    assert post(billing_start="", line_monthly_cap="30").status_code == 200


def test_config_shows_cost_before_sending(person, clock):
    u = person()
    lot(u, 10, clock.t + 86400)
    d = _client(u).get("/api/config").json()
    assert (d["plan_video_sec"], d["tickets"], d["ticket_image"], d["ticket_cost"], d["video_block"]) == (0, 10, 1, 3, None)
    v = person(plan="standard")
    d = _client(v).get("/api/config").json()
    assert d["plan_video_sec"] is None and d["ticket_image"] == 0


def test_migration_adds_columns(monkeypatch, tmp_path):
    """第1段階の DB（enrollments に列が無い・jobs に usage_day が無い）から起動できる。"""
    monkeypatch.setattr(E.config, "DATA_DIR", str(tmp_path))
    with db.connect() as con:
        con.executescript(db.SCHEMA)
        con.execute("INSERT INTO enrollments (user_id, state, choice, start_at, created_at, updated_at) VALUES (1,'ready','ticket',?,1,1)", (START,))
        con.execute("INSERT INTO jobs (id, kind, status, created_at) VALUES ('old1', 'video', 'done', ?)", (jst(2026, 12, 1),))
        for t in ("ticket_lots", "ticket_uses", "usage_daily", "line_sent"):
            con.execute(f"DROP TABLE {t}")
    db.init()
    db.init()
    assert db.enrollment(1)["noticed_at"] is None and db.get_job("old1")["usage_day"] is None
    assert db.ticket_balance(1) == 0


def test_refund_of_job_counted_before_update(person, clock):
    """更新前に数えた動画（usage_month が無い）は、これまでどおり作った月へ戻す。"""
    u = person(plan="standard")
    db.insert_job("oldcount0001", kind="video", status="queued", user_id=u["id"], usage_sec=60.0)
    db.update_job("oldcount0001", created_at=jst(2026, 12, 31, 23))
    db.add_usage(u["id"], "2026-12", seconds=60, videos=1)
    assert quota.refund_video(db.get_job("oldcount0001")) and db.get_usage(u["id"], "2026-12")["video_count"] == 0
