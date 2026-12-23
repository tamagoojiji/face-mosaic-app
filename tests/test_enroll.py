"""年内無料の人の選択・カード登録・変更・取りやめと、登録日・無料の最終日の境目。Stripe は状態を持つ偽物（ネットワークは使わない）。"""

import datetime
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
# test_billing.py と同じ環境（config は最初に読んだファイルの値で固まるため、そろえておく）
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="fm-test-"))
os.environ.setdefault("STRIPE_WEBHOOK_SECRET", "whsec_test")
os.environ.setdefault("STRIPE_SECRET_KEY", "sk_test_dummy")
for k in ("LINE_MSG_CHANNEL_ACCESS_TOKEN", "DISCORD_WEBHOOK_ALERTS", "DISCORD_WEBHOOK_REPORTS", "DISCORD_WEBHOOK_USAGE",
          "APP_BASE_URL"):
    os.environ.pop(k, None)

import pytest  # noqa: E402
import stripe  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import config, db, main  # noqa: E402
from app.services import billing, discord, enroll, notify, quota  # noqa: E402

PRICES = {"standard": "price_std", "premium": "price_pre", "hq": "price_hq", "ticket": "price_tk"}
YEN = {"price_std": 300, "price_pre": 500, "price_tk": 200}


def jst(*a):
    return datetime.datetime(*a, tzinfo=quota.JST).timestamp()


START = jst(2027, 1, 1)
HOST = "testserver.local"


class FakeStripe:
    """使う API だけの Stripe。subs は生きている購読、cards は顧客に付いているカード。"""

    def __init__(self, mp, clock):
        self.clock = clock
        self.subs, self.cards, self.default, self.sessions, self.setups, self.idem = {}, {}, {}, {}, {}, {}
        self.fail, self.pis, self.card_result = set(), {}, None  # card_result: 断るときの Stripe のコード
        self.lost_reply = False  # 決済は成立したのに、応答だけ届かない
        o = lambda d: stripe.StripeObject.construct_from(d, "k")  # noqa: E731
        for cls, name in ((stripe.Customer, "create"), (stripe.Customer, "modify"), (stripe.checkout.Session, "create"),
                          (stripe.checkout.Session, "expire"), (stripe.checkout.Session, "retrieve"),
                          (stripe.SetupIntent, "retrieve"), (stripe.Subscription, "create"),
                          (stripe.Subscription, "retrieve"), (stripe.Subscription, "modify"),
                          (stripe.Subscription, "cancel"), (stripe.PaymentMethod, "list"),
                          (stripe.PaymentMethod, "detach"), (stripe.Customer, "retrieve"), (stripe.Subscription, "list"),
                          (stripe.PaymentIntent, "create"), (stripe.PaymentIntent, "list"), (stripe.PaymentIntent, "cancel")):
            key = f"{cls.__name__}_{name}"

            def call(*a, _k=key, **kw):
                if _k in self.fail:
                    raise stripe.APIConnectionError("down")
                ik = kw.pop("idempotency_key", None)
                if ik and ik in self.idem:
                    params, res = self.idem[ik]
                    assert params == kw, "同じ idempotency_key で中身が違う"
                    return o(res)
                res = getattr(self, _k)(*a, **kw)
                if ik:
                    self.idem[ik] = (kw, res)
                return o(res)
            mp.setattr(cls, name, call)

    def id(self, p):
        N[0] += 1  # 試験をまたいで重ならない ID（DB は共用）
        return f"{p}_enr{N[0]}"

    def Customer_create(self, metadata):
        cid = self.id("cus")
        self.cards[cid] = []
        return {"id": cid, "object": "customer"}

    def Customer_modify(self, cid, invoice_settings):
        assert invoice_settings["default_payment_method"] in self.cards[cid]
        self.default[cid] = invoice_settings["default_payment_method"]
        return {"id": cid, "object": "customer"}

    def Customer_retrieve(self, cid):
        return {"id": cid, "object": "customer", "invoice_settings": {"default_payment_method": self.default.get(cid)}}

    def Subscription_list(self, customer, limit):
        return {"object": "list", "data": [s for s in self.subs.values() if s["customer"] == customer]}

    def PaymentIntent_list(self, customer, limit):
        return {"object": "list", "data": [p for p in self.pis.values() if p["customer"] == customer]}

    def PaymentIntent_create(self, **kw):
        assert kw["off_session"] and kw["confirm"] and kw["payment_method"] in self.cards[kw["customer"]]
        assert kw["automatic_payment_methods"] == {"enabled": True, "allow_redirects": "never"}
        pi = {"id": self.id("pi"), "object": "payment_intent", "status": "succeeded", "customer": kw["customer"],
              "amount": kw["amount"], "amount_received": kw["amount"], "metadata": kw["metadata"]}
        self.pis[pi["id"]] = pi
        if self.card_result:
            pi.update(status="requires_payment_method", amount_received=0, last_payment_error={"code": self.card_result})
            raise stripe.CardError("declined", None, self.card_result)
        if self.lost_reply:
            raise stripe.APIConnectionError("応答が届かない")
        return pi

    def PaymentIntent_cancel(self, pid):
        self.pis[pid]["status"] = "canceled"
        return self.pis[pid]

    def charged(self, cid):
        return sum(p["amount_received"] for p in self.pis.values() if p["customer"] == cid and p["status"] == "succeeded")

    def Session_expire(self, sid):
        if self.sessions[sid].get("status", "open") != "open":
            raise stripe.InvalidRequestError("Only Checkout Sessions with a status in [\"open\"] can be expired", "session")
        self.sessions[sid]["status"] = "expired"
        return self.sessions[sid]

    def Session_retrieve(self, sid):
        return self.sessions[sid]

    def Session_create(self, **kw):
        if kw["mode"] == "subscription":
            assert kw["allowed_payment_method_types"] == ["card"] and kw.pop("stripe_version")
            s = {"id": self.id("cs"), "object": "checkout.session", "url": "https://checkout.test/x", **kw}
            self.sessions[s["id"]] = s
            return s
        if kw["mode"] == "payment":
            assert kw["allowed_payment_method_types"] == ["card"] and kw.pop("stripe_version") and "{CHECKOUT_SESSION_ID}" in kw["success_url"]
            s = {"id": self.id("cs"), "object": "checkout.session", "url": "https://checkout.test/x", **kw}
            self.sessions[s["id"]] = s
            return s
        assert kw["mode"] == "setup" and kw["allowed_payment_method_types"] == ["card"]
        assert kw.pop("stripe_version") == "2026-09-30.endive" and "payment_method_types" not in kw
        assert 30 * 60 <= kw["expires_at"] - self.clock.t <= 24 * 3600, "Checkout の期限は30分〜24時間"
        s = {"id": self.id("cs"), "object": "checkout.session", "url": "https://checkout.test/x", **kw}
        self.sessions[s["id"]] = s
        return s

    def SetupIntent_retrieve(self, sid):
        return self.setups[sid]

    def Subscription_create(self, **kw):
        assert kw["customer"] in self.default, "既定のカードが無い"
        if "trial_end" in kw:
            assert kw["trial_end"] > self.clock.t, "trial_end は未来だけ"
        s = {"id": self.id("sub"), "object": "subscription", "customer": kw["customer"], "metadata": kw["metadata"],
             "status": "trialing" if "trial_end" in kw else "active", "trial_end": kw.get("trial_end"),
             "items": {"data": [{"id": self.id("si"), "price": {"id": kw["items"][0]["price"]}}]}}
        self.subs[s["id"]] = s
        return s

    def Subscription_retrieve(self, sid):
        return self.subs[sid]

    def Subscription_modify(self, sid, items, proration_behavior, metadata):
        assert proration_behavior == "none"
        self.subs[sid]["items"]["data"][0]["price"] = {"id": items[0]["price"]}
        return self.subs[sid]

    def Subscription_cancel(self, sid, prorate, invoice_now=False):
        assert not prorate and not invoice_now
        if sid not in self.subs:
            raise stripe.InvalidRequestError("No such subscription", "id", code="resource_missing")
        return self.subs.pop(sid)

    def PaymentMethod_list(self, customer, type):
        return {"object": "list", "data": [{"id": p} for p in self.cards[customer]]}

    def PaymentMethod_detach(self, pm):
        for v in self.cards.values():
            if pm in v:
                v.remove(pm)
        return {"id": pm}

    # ---- テストから使う
    def finish_card(self, sid):
        """利用者が Checkout でカードを入れ終えた → Webhook の中身。"""
        s = self.sessions[sid]
        s["status"] = "complete"
        pm, si = self.id("pm"), self.id("seti")
        self.cards[s["customer"]].append(pm)
        self.setups[si] = {"id": si, "object": "setup_intent", "status": "succeeded", "payment_method": pm}
        return dict(s, setup_intent=si, status="complete", payment_status="no_payment_required")

    def finish_sub(self, sid, status="active"):
        """利用者が月額の Checkout で払い終えた → Webhook の中身。"""
        s = self.sessions[sid]
        s["status"] = "complete"
        cid = s.get("customer") or self.id("cus")
        self.cards.setdefault(cid, [])
        sub = {"id": self.id("sub"), "object": "subscription", "customer": cid, "metadata": s["metadata"], "status": status,
               "current_period_end": self.clock.t + 31 * 86400,
               "items": {"data": [{"id": self.id("si"), "price": {"id": s["line_items"][0]["price"]}}]}}
        self.subs[sub["id"]] = sub
        return dict(s, customer=cid, subscription=sub["id"], payment_status="paid" if status == "active" else "unpaid")

    def due(self, cid):
        """1/1 0:00 に Stripe が請求する金額（生きている購読の合計）。"""
        return sum(YEN[s["items"]["data"][0]["price"]["id"]] for s in self.subs.values() if s["customer"] == cid)


class Clock:
    t = jst(2026, 12, 24, 12)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    for m in (enroll, quota, db, main, billing):
        monkeypatch.setattr(m.time, "time", lambda: c.t)
    return c


@pytest.fixture
def st(monkeypatch, clock):
    db.init()
    monkeypatch.setattr(config, "SESSION_SECRET", "test-secret")
    monkeypatch.setattr(config, "AUTH_MODE", "line")
    monkeypatch.setattr(config, "LINE_MOCK", True)
    monkeypatch.setattr(config, "STRIPE_READY", True)
    monkeypatch.setattr(discord, "send", lambda *a, **k: True)
    for k, v in PRICES.items():
        db.set_setting(f"stripe_price_{k}", v)
    for k in ("signup_free_until", "free_period_end", "signup_free_rejoin"):
        db.set_setting(k, quota.SETTING_DEFAULTS[k])
    db.set_setting("signup_tester_days", "9")  # 本番の値（年内無料が優先されること）
    with db.connect() as con:  # 前の試験の人を定期処理の対象にしない
        con.execute("DELETE FROM enrollments")
        con.execute("DELETE FROM checkout_sessions")
        con.execute("UPDATE users SET forget_card=NULL, cancel_sub=NULL")
        con.execute("DELETE FROM settings WHERE key='enroll_sweep_last'")
    fake = FakeStripe(monkeypatch, clock)
    fake.pushed = []
    monkeypatch.setattr(notify, "push_user", lambda kind, u, *a, **kw: fake.pushed.append((kind, kw.get("text"))))
    yield fake
    db.set_setting("signup_tester_days", "0")
    with db.connect() as con:  # 同じ DB を使うほかの試験の件数に影響させない
        con.execute("DELETE FROM billing_events")


N = [0 if __name__.startswith("tests.") else 100000]  # ほかの試験から読まれた分と番号を重ねない（DB は共用）


def signup(name="x", line=None, onboard=True):
    N[0] += 1
    line = line or f"Uenr{N[0]}{int(time.time() * 1000)}"
    c = TestClient(main.app)
    r = c.post("/auth/line/mock", data={"user_id": line, "name": name}, follow_redirects=False)
    assert r.headers["location"] == "/home", r.headers
    u = db.user_by("line_user_id", line)
    if onboard:
        db.update_user(u["id"], ig_asked_at=1, agreed_at=1)
    c2 = TestClient(main.app)
    c2.cookies.set(config.COOKIE_NAME, main._serializer().dumps({"uid": u["id"]}), domain=HOST)
    c2.uid, c2.line = u["id"], line
    return c2


def user(c):
    return db.get_user(c.uid)


def webhook(typ, obj, at, eid=None):
    N[0] += 1
    ev = {"id": eid or f"evt_enr_{N[0]}", "object": "event", "type": typ, "created": int(at), "data": {"object": obj}}
    payload, ts = json.dumps(ev, default=lambda o: o.to_dict()), int(time.time())
    v1 = hmac.new(b"whsec_test", f"{ts}.{payload}".encode(), hashlib.sha256).hexdigest()
    return TestClient(main.app).post("/stripe/webhook", content=payload, headers={"Stripe-Signature": f"t={ts},v1={v1}"})


def register(c, st, choice, clock):
    r = c.post("/api/enroll/checkout", json={"choice": choice})
    assert r.status_code == 200, r.text
    sid = list(st.sessions)[-1]
    obj = st.finish_card(sid)
    assert webhook("checkout.session.completed", obj, clock.t).status_code == 200
    return obj


# ---------------------------------------------------------------- 登録日の境目

@pytest.mark.parametrize("when", [(2026, 12, 23), (2026, 12, 25, 23, 59, 59), (2026, 12, 26), (2026, 12, 29, 15), (2026, 12, 31, 23, 59, 59)])
def test_signup_until_1231_needs_card(st, clock, when):
    clock.t = jst(*when)
    c = signup()
    e = db.enrollment(c.uid)
    assert e["state"] == "need_card" and e["start_at"] == START
    u = user(c)
    assert u["role"] == "tester" and u["tester_until"] == START and u["trial_ends_at"] == START
    assert quota.blocked(u) == "card_required"
    clock.t = START  # カードを登録しないまま 1/1 になっても、登録から7日間の無料にはならない
    assert quota.blocked(user(c)) == "trial_expired"


@pytest.mark.parametrize("until", ["2026-12-31", "2026-12-25", ""])  # 締切の設定がどれでも同じ
@pytest.mark.parametrize("when", [(2027, 1, 1), (2027, 1, 1, 0, 0, 1), (2027, 3, 1, 12)])
def test_signup_from_0101_has_no_free_period(st, clock, when, until):
    clock.t = jst(*when)
    db.set_setting("signup_free_until", until)
    c = signup()
    assert db.enrollment(c.uid) is None
    u = user(c)
    assert u["role"] == "user" and u["tester_until"] is None  # signup_tester_days=9 が残っていてもテスターにしない
    assert u["trial_ends_at"] == clock.t == u["created_at"] and quota.blocked(u) == "trial_expired"
    for _ in range(100):  # 通知は別スレッドで送る
        if st.pushed:
            break
        time.sleep(0.01)
    assert st.pushed[-1] == ("registered", "登録ありがとうございます。プランかチケットを選ぶと使えます。")
    m = c.get("/api/me").json()
    assert m["no_trial"] and m["trial_expired"] and m["plan_label"] == "まだ選んでいません"
    assert c.post("/api/me/agree").json()["next"] == "/plans"
    assert c.get("/start", follow_redirects=False).headers["location"] == "/plans"
    r = c.post("/api/photos", files={"file": ("a.jpg", b"x")})
    assert r.status_code == 403 and r.json()["detail"] == "使うには、プランかチケットを選んでください"
    assert c.post("/api/uploads", json={"bytes": 10, "duration": 3}).status_code == 403
    assert sys.modules["app.admin"]._contract(dict(u, tickets=0), clock.t) == "プラン未選択"
    # 払うと使える
    billing.grant_tickets(u, 10, "buy", f"cs_{c.uid}", f"pi_{c.uid}", 200)
    assert quota.blocked(user(c)) is None and quota.quote(user(c), "video", 60)["tickets"] == 3


def test_signup_window_settings(st, clock):
    assert quota.enroll_window(jst(2026, 12, 31, 23, 59, 59)) == START and quota.enroll_window(START) is None
    assert quota.enroll_window(jst(2026, 12, 23)) == START and quota.enroll_window(jst(2026, 12, 22, 23, 59, 59)) is None
    db.set_setting("signup_free_until", "2026/12/31")  # 書き間違いで無料を広げない
    assert quota.enroll_window() is None
    db.set_setting("signup_free_until", "")
    assert quota.enroll_window() is None


def test_saved_later_deadline_does_not_reopen_free_period(st, clock):
    """締切と最終日を1月末にした設定が残っていても、1/1 からの登録は年内無料にならない。"""
    db.set_setting("free_period_end", "2027-01-31")
    db.set_setting("signup_free_until", "2027-01-31")
    clock.t = START
    c = signup()
    enroll.adopt_early_signups()  # 起動し直しても対象に入らない
    assert db.enrollment(c.uid) is None and quota.blocked(user(c)) == "trial_expired"
    main.withdraw_user(user(c), "unused")
    signup(line=c.line)
    assert db.enrollment(c.uid) is None and quota.blocked(user(c)) == "trial_expired"


def test_trial_never_passes_0101(st, clock):
    """年内無料を止めている間の登録でも、お試しは 1/1 を越えない。"""
    db.set_setting("signup_free_until", "")
    db.set_setting("signup_tester_days", "0")
    clock.t = jst(2026, 12, 30, 12)
    c = signup()
    assert user(c)["trial_ends_at"] == START and quota.blocked(user(c)) is None
    clock.t = START
    assert quota.blocked(user(c)) == "trial_expired"
    assert quota.trial_end(jst(2026, 12, 20, 12)) == jst(2026, 12, 27, 12)


def test_saved_old_deadline_can_be_extended(st, clock):
    """本番の DB に 12/25 が保存されていると既定値は効かない → 手順の settings.py set で広がる。登録済みの人は変わらない。"""
    from scripts import settings as cli
    c = signup()
    register(c, st, "standard", clock)
    before = db.enrollment(c.uid)
    db.set_setting("signup_free_until", "2026-12-25")
    clock.t = jst(2026, 12, 26)
    assert quota.enroll_window() is None
    late = signup()  # 切り替えが 26日にずれ込んだ間に、通常の登録になった人
    assert db.enrollment(late.uid) is None
    assert cli.main(["set", "signup_free_until", "2026-12-31"]) == 0
    assert quota.enroll_window() == START
    assert enroll.adopt_early_signups() >= 1 and quota.blocked(user(late)) == "card_required"  # 起動し直すと対象に入る
    assert db.enrollment(c.uid) == before


@pytest.mark.parametrize("how", ["cancel", "need_card", "withdraw"])
def test_1230_signup_is_not_free_after_0101(st, clock, how):
    """12/30 に登録して取りやめた・カードを登録しなかった・退会して登録し直した人が、1/6 まで無料で使えない。"""
    clock.t = jst(2026, 12, 30, 12)
    c = signup()
    if how != "need_card":
        register(c, st, "standard", clock)
        assert c.post("/api/enroll/cancel").status_code == 200
    if how == "withdraw":
        main.withdraw_user(user(c), "unused")
    clock.t = START
    if how == "withdraw":
        signup(line=c.line)
    for t in (START, START + 60, jst(2027, 1, 5)):
        clock.t = t
        u = user(c)
        assert quota.blocked(u) == "trial_expired" and not quota.is_tester(u)
        assert quota.check_image(u) and quota.check_video(u, 10)
    assert st.due(u["stripe_customer_id"]) == 0


def test_rejoin_after_0101_cannot_use_leftover_trial(st, clock):
    clock.t = jst(2027, 1, 2)
    u = db.create_user(line_user_id=f"Uleft{int(clock.t)}", display_name="x", trial_ends_at=clock.t + 3 * 86400, status="withdrawn",
                       created_at=clock.t - 4 * 86400)
    assert quota.blocked(main.reactivate_user(u, "y")) == "trial_expired"


def test_adopt_only_after_1223_signups(st, clock):
    old = db.create_user(line_user_id=f"Uold{clock.t}", display_name="前からのテスター", role="tester",
                         tester_until=jst(2027, 2, 1), created_at=jst(2026, 12, 22, 23, 59))
    new = db.create_user(line_user_id=f"Unew{clock.t}", display_name="今日の人", role="tester",
                         tester_until=START, created_at=jst(2026, 12, 23, 0, 0))
    adm = db.create_user(line_user_id=f"Uadm{clock.t}", display_name="運営", role="admin", created_at=jst(2026, 12, 23, 9))
    vb = db.create_user(line_user_id=f"Uvb{clock.t}", display_name="動画B", plan="video_b", created_at=jst(2026, 11, 1))
    enroll.adopt_early_signups()
    assert db.enrollment(new["id"])["state"] == "need_card"
    for u in (old, adm, vb):
        assert db.enrollment(u["id"]) is None and quota.blocked(db.get_user(u["id"])) is None
    assert db.get_user(old["id"])["tester_until"] == jst(2027, 2, 1)
    assert enroll.adopt_early_signups() == 0  # 2回目は何もしない


def test_rejoin_until_1231_is_same_as_new(st, clock):
    c = signup()
    register(c, st, "standard", clock)
    main.withdraw_user(user(c), "unused")
    assert not st.subs and st.due(user(c)["stripe_customer_id"]) == 0 and st.cards[user(c)["stripe_customer_id"]] == []
    clock.t = jst(2026, 12, 25, 12)
    signup(line=c.line)
    assert db.enrollment(c.uid)["state"] == "need_card" and quota.blocked(user(c)) == "card_required"
    d = signup()
    main.withdraw_user(user(d), "unused")
    clock.t = jst(2026, 12, 31, 23, 59)
    signup(line=d.line)
    assert db.enrollment(d.uid)["state"] == "need_card"
    clock.t = jst(2027, 1, 1, 0, 1)
    main.withdraw_user(user(d), "unused")
    signup(line=d.line)
    assert quota.blocked(user(d)) == "trial_expired"  # 1/1 からの登録し直しは、カードの登録にも無料にもならない
    # 切り替え: 0 なら 12/31 までの登録し直しも対象外
    clock.t = jst(2026, 12, 24, 12)
    db.set_setting("signup_free_rejoin", "0")
    old = db.create_user(line_user_id=f"Uwd{int(clock.t)}", display_name="x", trial_ends_at=1.0, status="withdrawn", created_at=0.5)
    signup(line=old["line_user_id"])
    assert db.enrollment(old["id"]) is None and quota.blocked(db.get_user(old["id"])) == "trial_expired"


# ---------------------------------------------------------------- カード登録が終わるまで使えない

def test_blocked_until_card(st, clock):
    c = signup()
    assert c.get("/home", follow_redirects=False).headers["location"] == "/start"
    assert c.get("/upload", follow_redirects=False).headers["location"] == "/start"
    for p in ("/start", "/settings", "/withdraw", "/report"):
        assert c.get(p, follow_redirects=False).status_code == 200, p
    r = c.post("/api/photos", files={"file": ("a.jpg", b"x")})
    assert r.status_code == 403 and "カードを登録" in r.json()["detail"]
    assert c.post("/api/uploads", json={"bytes": 10, "duration": 3}).status_code == 403
    # 途中でやめた（Checkout を開いただけ）→ まだ使えない・購読もない
    assert c.post("/api/enroll/checkout", json={"choice": "standard"}).status_code == 200
    assert quota.blocked(user(c)) == "card_required" and not st.subs
    assert c.get("/api/enroll").json()["state"] == "need_card"


def test_agree_goes_to_start(st, clock):
    c = signup(onboard=False)
    db.update_user(c.uid, ig_asked_at=1)
    assert c.post("/api/me/agree").json()["next"] == "/start"


@pytest.mark.parametrize("choice,yen", [("standard", 300), ("premium", 500), ("ticket", 0)])
def test_register(st, clock, choice, yen):
    c = signup()
    obj = register(c, st, choice, clock)
    u, e = user(c), db.enrollment(c.uid)
    assert e["state"] == "ready" and e["choice"] == choice
    assert quota.blocked(u) is None and c.get("/home", follow_redirects=False).status_code == 200
    lim = quota.limits(u)  # 12/31 までは上限なし
    assert lim["images"] is None and lim["video_count_month"] is None and lim.get("daily") is None and lim["video_len"] == 180
    assert st.due(u["stripe_customer_id"]) == yen and st.default[u["stripe_customer_id"]]
    if choice == "ticket":
        assert u["plan"] == "free" and u["stripe_subscription_id"] is None and not st.subs
    else:
        sub = st.subs[u["stripe_subscription_id"]]
        assert sub["trial_end"] == START and sub["status"] == "trialing"
        assert u["plan"] == choice and u["sub_status"] == "trialing" and u["current_period_end"] == START
    kind, text = st.pushed[-1]
    assert kind == "enroll" and "12月31日まで無料" in text and "1月1日に" in text
    # Checkout の画面にも同じ条件を出している
    msg = st.sessions[obj["id"]]["custom_text"]["submit"]["message"]
    assert "2027年1月1日" in msg and "2026年12月31日までに取りやめれば" in msg and "返金はありません" in msg
    # 申し込みの記録（いつ・何を・いくらで）
    with db.connect() as con:
        a = con.execute("SELECT detail FROM audit_log WHERE action='enroll.consent' AND target=?", (f"user:{c.uid}",)).fetchone()
    assert json.loads(a["detail"])["choice"] == choice


def test_webhook_twice_creates_one_subscription(st, clock):
    c = signup()
    r = c.post("/api/enroll/checkout", json={"choice": "standard"})
    assert r.status_code == 200
    obj = st.finish_card(list(st.sessions)[-1])
    assert webhook("checkout.session.completed", obj, clock.t, eid="evt_dup").status_code == 200
    assert webhook("checkout.session.completed", obj, clock.t, eid="evt_dup").status_code == 200
    assert webhook("checkout.session.completed", obj, clock.t, eid="evt_dup2").status_code == 200  # 別の event_id でも
    assert len(st.subs) == 1


def test_crash_after_create_does_not_make_second_subscription(st, clock, monkeypatch):
    """購読を作った直後に落ちた → Stripe の再送で同じ購読に戻る（2つ目を作らない）。"""
    c = signup()
    c.post("/api/enroll/checkout", json={"choice": "premium"})
    obj = st.finish_card(list(st.sessions)[-1])
    real = db.update_user

    def boom(uid, **cols):
        if cols.get("sub_status") == "trialing":
            raise RuntimeError("落ちた")
        return real(uid, **cols)
    monkeypatch.setattr(db, "update_user", boom)
    with pytest.raises(RuntimeError):
        webhook("checkout.session.completed", obj, clock.t, eid="evt_crash")
    monkeypatch.setattr(db, "update_user", real)
    clock.t += 60
    assert webhook("checkout.session.completed", obj, clock.t - 60, eid="evt_crash").status_code == 200
    assert len(st.subs) == 1 and user(c)["stripe_subscription_id"] in st.subs


# ---------------------------------------------------------------- 変更と取りやめ

def test_change_all_ways_never_double(st, clock):
    c = signup()
    register(c, st, "standard", clock)
    cus = user(c)["stripe_customer_id"]
    for choice, yen in (("premium", 500), ("ticket", 0), ("premium", 500), ("standard", 300), ("ticket", 0), ("standard", 300)):
        clock.t += 1
        before = dict(st.subs)
        r = c.post("/api/enroll/change", json={"choice": choice})
        assert r.status_code == 200 and r.json()["choice"] == choice, r.text
        assert st.due(cus) == yen and len(st.subs) == (1 if yen else 0)
        gone = set(before) - set(st.subs)
        for sid in gone:  # 消した購読の通知が後から届いても、退会にも取りやめにもならない
            assert webhook("customer.subscription.deleted", before[sid], clock.t).status_code == 200
        u = user(c)
        assert u["status"] == "active" and db.enrollment(c.uid)["state"] == "ready"
        assert u["plan"] == ("free" if choice == "ticket" else choice)


@pytest.mark.parametrize("choice", ["standard", "premium", "ticket"])
def test_cancel_charges_nothing_and_stays_free(st, clock, choice):
    c = signup()
    register(c, st, choice, clock)
    cus, sub = user(c)["stripe_customer_id"], dict(st.subs)
    clock.t = jst(2026, 12, 31, 23, 59, 59)  # 期限の最後の1秒
    r = c.post("/api/enroll/cancel")
    assert r.status_code == 200 and r.json()["state"] == "canceled", r.text
    assert st.due(cus) == 0 and not st.subs and st.cards[cus] == []
    for s in sub.values():
        webhook("customer.subscription.deleted", s, clock.t)
    u = user(c)
    assert u["status"] == "active" and quota.blocked(u) is None and quota.limits(u)["images"] is None  # 12/31 まで使える
    clock.t = START  # 1/1 0:00:00 ちょうどから使えない
    assert quota.limits(user(c))["tester"] is False
    assert quota.blocked(user(c)) == "trial_expired"


def test_cancel_then_choose_again_needs_card_again(st, clock):
    c = signup()
    first = register(c, st, "standard", clock)
    c.post("/api/enroll/cancel")
    assert c.post("/api/enroll/change", json={"choice": "premium"}).status_code == 409
    # 取りやめる前のカード登録の通知がもう一度来ても復活しない
    webhook("checkout.session.completed", first, clock.t)
    assert db.enrollment(c.uid)["state"] == "canceled" and not st.subs
    clock.t += 1
    register(c, st, "premium", clock)
    assert db.enrollment(c.uid)["state"] == "ready" and st.due(user(c)["stripe_customer_id"]) == 500


def test_stripe_down_changes_nothing(st, clock):
    c = signup()
    register(c, st, "standard", clock)
    before = (user(c), db.enrollment(c.uid))
    st.fail = {"Subscription_cancel", "Subscription_modify", "Subscription_retrieve"}
    for path, body in (("cancel", {}), ("change", {"choice": "ticket"}), ("change", {"choice": "premium"})):
        r = c.post("/api/enroll/" + path, json=body)
        assert r.status_code == 502 and "何も変わっていません" in r.json()["detail"]
    assert (user(c), db.enrollment(c.uid)) == before
    st.fail = {"PaymentMethod_list"}  # カードを外せなくても、購読は消えているので取りやめは成立する
    assert c.post("/api/enroll/cancel").status_code == 200
    assert st.due(user(c)["stripe_customer_id"]) == 0


# ---------------------------------------------------------------- 12/31 と 1/1 の境目

def test_deadline(st, clock):
    c = signup()
    register(c, st, "standard", clock)
    clock.t = START - 0.5
    assert c.get("/api/enroll").json()["editable"] is True
    clock.t = START
    assert c.get("/api/enroll").json()["editable"] is False
    for path, body in (("cancel", {}), ("change", {"choice": "ticket"}), ("checkout", {"choice": "ticket"})):
        assert c.post("/api/enroll/" + path, json=body).status_code == 409
    assert len(st.subs) == 1


@pytest.mark.parametrize("when", [(2026, 12, 30, 0, 0, 1), (2026, 12, 31, 12), (2026, 12, 31, 23, 59, 30)])
@pytest.mark.parametrize("choice,yen", [("standard", 300), ("premium", 500), ("ticket", 200)])
def test_register_within_48h_of_start(st, clock, when, choice, yen):
    """48時間を切ってからの登録（Checkout の trial_end は48時間以上先が要るので、購読は API で作っている）→ 1/1 に1回だけ請求。"""
    clock.t = jst(*when)
    c = signup()
    obj = register(c, st, choice, clock)
    msg = st.sessions[obj["id"]]["custom_text"]["submit"]["message"]
    assert "2027年1月1日" in msg and f"{yen}円（税込）" in msg and "2026年12月31日までに取りやめれば" in msg
    text = st.pushed[-1][1]
    assert "1月1日に" in text and f"{yen}円" in text and "12月31日までできます" in text
    m = c.get("/api/me").json()["enroll"]
    assert m["notice"] is True and m["price"] == yen  # ホームにも請求の日と金額が出る
    n = len(st.pushed)
    assert enroll.send_notices() == 0 and len(st.pushed) == n  # 登録のときに読んだ内容を、もう一度は送らない
    cus = user(c)["stripe_customer_id"]
    if choice != "ticket":
        assert [s["trial_end"] for s in st.subs.values()] == [START] and st.due(cus) == yen
    clock.t = START + 5
    for _ in range(2):
        enroll.charge_due()
        enroll.sweep_orphan_subs()
        enroll.send_notices()
    assert quota.blocked(user(c)) is None
    assert (st.charged(cus), st.due(cus)) == ((200, 0) if choice == "ticket" else (0, yen))
    if choice == "ticket":
        assert db.ticket_balance(c.uid, clock.t) == 10


def test_card_finished_after_start_is_not_charged(st, clock):
    c = signup()
    clock.t = jst(2026, 12, 31, 23, 50)
    c.post("/api/enroll/checkout", json={"choice": "standard"})
    clock.t = START + 60
    obj = st.finish_card(list(st.sessions)[-1])
    assert webhook("checkout.session.completed", obj, clock.t).status_code == 200
    u = user(c)
    assert not st.subs and st.cards[u["stripe_customer_id"]] == [] and db.enrollment(c.uid)["state"] == "need_card"
    assert quota.blocked(u) == "trial_expired"


@pytest.mark.parametrize("crashed", [False, True])
def test_card_done_before_midnight_but_webhook_late(st, clock, crashed):
    """12/31 のうちに登録を終え、通知だけ 1/1 に届いた → 取りやめる機会が無かったので請求しない。
    crashed: 12/31 に購読を作った直後に落ちていた → それも消す。"""
    c = signup()
    clock.t = jst(2026, 12, 31, 23, 59)
    c.post("/api/enroll/checkout", json={"choice": "standard"})
    obj, done = st.finish_card(list(st.sessions)[-1]), clock.t
    if crashed:
        st.default[obj["customer"]] = st.cards[obj["customer"]][-1]
        st.Subscription_create(customer=obj["customer"], items=[{"price": "price_std"}], metadata={"kind": "enroll"}, trial_end=int(START), off_session=True)
    clock.t = START + 30
    assert webhook("checkout.session.completed", obj, done).status_code == 200
    u = user(c)
    assert u["sub_status"] is None and not st.subs and st.cards[u["stripe_customer_id"]] == []
    assert "請求もありません" in st.pushed[-1][1] and quota.blocked(u) == "trial_expired"


def test_moves_to_plan_on_new_year(st, clock):
    c = signup()
    register(c, st, "standard", clock)
    u = user(c)
    clock.t = START + 5
    lim = quota.limits(u)  # Stripe の通知が来る前でも、選んだプランの上限になる
    assert lim["tester"] is False and lim["images"] == 50 and lim["video_count_month"] == 10 and quota.blocked(u) is None
    sub = dict(st.subs[u["stripe_subscription_id"]], status="active", current_period_end=jst(2027, 2, 1))
    assert webhook("customer.subscription.updated", sub, clock.t).status_code == 200
    u = user(c)
    assert u["sub_status"] == "active" and u["current_period_end"] == jst(2027, 2, 1)
    assert db.enrollment(c.uid)["state"] == "started"


def test_late_update_of_replaced_subscription_is_ignored(st, clock):
    c = signup()
    register(c, st, "standard", clock)
    old = dict(st.subs[user(c)["stripe_subscription_id"]])
    c.post("/api/enroll/change", json={"choice": "ticket"})
    assert webhook("customer.subscription.updated", old, clock.t).status_code == 200
    u = user(c)
    assert u["plan"] == "free" and u["sub_status"] is None  # 契約が無いのに有料プランが付かない


# ---------------------------------------------------------------- 受付を開けるまで・ほかの入口

def test_manual_purchase_closed_until_billing_start(st, clock, monkeypatch):
    clock.t = START + 3600
    c = signup()
    db.set_setting("billing_start", "")
    r = c.post("/api/billing/checkout", json={"plan": "standard"})
    assert r.status_code == 403 and c.get("/api/me").json()["billing_open"] is False
    db.set_setting("billing_start", "2027-01-02")
    clock.t = jst(2027, 1, 1, 23, 59, 59)
    assert c.post("/api/billing/checkout", json={"plan": "standard"}).status_code == 403
    clock.t = jst(2027, 1, 2)
    monkeypatch.setattr(billing, "checkout_url", lambda *a: "https://x")
    assert c.post("/api/billing/checkout", json={"plan": "standard"}).status_code == 200
    assert c.post("/api/billing/checkout", json={"plan": "video_a"}).status_code == 400  # 旧プランは売らない
    db.set_setting("billing_start", "")


def test_enrolled_user_cannot_checkout_again(st, clock):
    c = signup()
    register(c, st, "standard", clock)
    db.set_setting("billing_start", "2026-12-01")
    assert c.post("/api/billing/checkout", json={"plan": "premium"}).status_code == 400
    assert c.post("/api/billing/tickets").status_code == 400
    c.post("/api/enroll/cancel")
    assert c.post("/api/billing/checkout", json={"plan": "premium"}).status_code == 400  # 取りやめた人も 1/1 までは /start だけ
    assert c.post("/api/billing/cancel").status_code == 400  # 期末解約（自動退会）ではなく、取りやめを使う
    db.set_setting("billing_start", "")


def test_plans_api_and_other_users(st, clock):
    c = signup()
    register(c, st, "standard", clock)
    d = c.get("/api/plans").json()
    assert [(p["key"], p["price"]) for p in d["plans"]] == [("standard", 300), ("premium", 500)]
    assert d["ticket"] == {"count": 10, "price": 200, "days": 90, "image": 1, "video": 3} and "launch" not in d
    assert [x["price"] for x in d["hq_option"]["plans"]] == [800, 1000]
    vb = db.create_user(line_user_id=f"Uvb2{clock.t}", display_name="b", plan="video_b", ig_asked_at=1, agreed_at=1)
    lim = quota.limits(vb)
    assert lim["images"] is None and lim["video_sec_month"] == 5400 and quota.blocked(vb) is None  # 旧プランは今までどおり
    with pytest.raises(enroll.Closed):
        enroll.cancel(vb)


def test_ticket_days_shown_from_one_constant(st, clock, monkeypatch):
    c = TestClient(main.app)
    monkeypatch.setattr(quota, "TICKET_VALID_DAYS", 77)
    for p in ("/legal/terms", "/legal/tokushoho", "/manual/overview"):
        t = c.get(p).text
        assert "77日" in t and "{{" not in t, p


# ---------------------------------------------------------------- 既存の DB からの移行

def test_migration_from_current_schema(monkeypatch, tmp_path):
    """いまの本番の形の DB に起動時の処理をかけても、既存の人の値は変わらない。"""
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    cols = "line_user_id, display_name, role, plan, hq, tester_until, trial_ends_at, created_at"
    with db.connect() as con:
        con.executescript(db.SCHEMA)
        con.execute("DROP TABLE enrollments")
        for name, typ in db.ADD_USER_COLUMNS.items():
            if name not in {r["name"] for r in con.execute("PRAGMA table_info(users)")}:
                con.execute(f"ALTER TABLE users ADD COLUMN {name} {typ}")
        con.execute("ALTER TABLE users ADD COLUMN launch_price INTEGER NOT NULL DEFAULT 0")
        con.execute("ALTER TABLE users ADD COLUMN line_channel_no INTEGER")
        con.executemany(f"INSERT INTO users ({cols}) VALUES (?,?,?,?,?,?,?,?)", [
            ("Ua", "運営", "admin", "video_b", 1, None, None, 1.0), ("Ub", "動画B", "user", "video_b", 0, None, 9.0, 2.0),
            ("Uc", "テスター", "tester", "free", 0, jst(2027, 2, 1), 9.0, 3.0)])
        before = [dict(r) for r in con.execute("SELECT * FROM users ORDER BY id")]
    db.init()
    db.init()
    with db.connect() as con:
        assert [dict(r) for r in con.execute("SELECT * FROM users ORDER BY id")] == before
        assert con.execute("SELECT COUNT(*) FROM enrollments").fetchone()[0] == 0
