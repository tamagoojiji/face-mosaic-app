"""年内無料の人の「1/1 からの使い方」の選択とカード登録・変更・取りやめ（DESIGN 2節「年内無料と自動移行」）。

流れ: 選ぶ → 最終確認画面 → Stripe Checkout（mode=setup・カードの保存だけ・0円）→ Webhook で反映。
  スタンダード／プレミアム: start_at（1/1 0:00 JST）までの無料期間つきで購読を作る → Stripe が 1/1 に初回を請求し、以後は毎月1日
  チケット: カードだけ保存し、start_at を過ぎたら charge_due が200円を1回だけ決済して10枚付ける
Checkout の subscription モードは使わない: trial_end が「48時間以上先」に限られ（Stripe の API 仕様）、12/30〜31 の登録・変更ができないため。
購読には支払い方法を直接付けず、顧客の既定のカードを使う（お支払い管理画面で変えたカードがそのまま効く）。
変更・取りやめは start_at の前だけ。取りやめると購読を消し、保存したカードも外すので、1/1 には何も請求されない。
"""

import datetime
import json
import logging
import time
import uuid

import stripe

from .. import db
from . import billing, discord, notify, quota

log = logging.getLogger("uvicorn.error")
MIN_SESSION_SEC = 31 * 60  # Checkout の期限は作成から30分以上先（Stripe の制約）


class Closed(Exception):
    """操作できる時期・状態ではない（文はそのまま画面に出す）。"""


class StripeFailed(Exception):
    """Stripe に届かなかった・断られた（DB は変えていない）。"""


def adopt_early_signups():
    """この機能が入る前（ENROLL_FROM 以降）に登録した人にも、次に開いたときに選択の画面を出す（起動時に1回）。"""
    now = time.time()
    raw = (quota.setting("signup_free_until") or "").strip()
    try:
        t1, start = quota.day_start_ts(raw, 1), quota.day_start_ts((quota.setting("free_period_end") or "").strip(), 1)
    except ValueError:
        return 0
    if now >= start:
        return 0
    ids = db.users_without_enrollment(quota.day_start_ts(quota.ENROLL_FROM), min(t1, quota.day_start_ts(quota.PAID_FROM)))
    for uid in ids:
        db.start_enrollment(uid, start)
        db.audit(None, "enroll.adopt", f"user:{uid}", None)
    if ids:
        log.info("enroll: 先に登録していた %d 人を年内無料の対象にしました", len(ids))
    return len(ids)


def label(choice):
    return f"チケット{quota.TICKET['count']}枚" if choice == "ticket" else quota.PLANS[choice]["label"]


def price(choice):
    return quota.TICKET["price"] if choice == "ticket" else quota.PLANS[choice]["price"]


def _day(ts):
    d = datetime.datetime.fromtimestamp(ts, quota.JST)
    return f"{d.year}年{d.month}月{d.day}日"


def view(user, now=None):
    """画面用（対象でない人は None）。"""
    now = time.time() if now is None else now
    e = db.enrollment(user["id"])
    if not e:
        return None
    return {"state": e["state"], "choice": e["choice"], "choice_label": label(e["choice"]) if e["choice"] else None,
            "price": price(e["choice"]) if e["choice"] else None, "start_at": e["start_at"],
            "free_last": e["start_at"] - 1, "registered_at": e["registered_at"], "now": now,
            # 1/1 の請求の事前の知らせをホームに出す期間
            "notice": e["state"] == "ready" and notice_from(e["start_at"]) <= now < e["start_at"],
            "editable": now < e["start_at"] and e["state"] in ("need_card", "ready", "canceled"),
            "needs_card": quota.needs_card(user, now)}


def options(start_at):
    return [{"key": k, "label": label(k), "price": price(k), "images": quota.PLANS[k]["images"],
             "videos": quota.PLANS[k]["video_count_month"], "daily": quota.PLANS[k].get("daily"),
             "video_len": quota.PLANS[k]["video_len"]} for k in quota.SALE] + [
        dict(quota.TICKET, key="ticket", label=label("ticket"), expires_last=quota.ticket_expiry(start_at) - 1)]


def _open_enrollment(user, now):
    e = db.enrollment(user["id"])
    if not e or user["status"] != "active":
        raise Closed("年内無料の対象ではありません")
    if now >= e["start_at"] or e["state"] not in ("need_card", "ready", "canceled"):
        raise Closed("変更できる期限が過ぎました。プランとチケットの画面から手続きしてください")
    return e


def _submit_text(choice, start_at):
    day, yen = _day(start_at), f"{price(choice):,}円（税込）"
    if choice == "ticket":
        return (f"いまの請求は0円です。{day}に、このカードで{label(choice)} {yen}を1回だけ自動で購入します。"
                f"{_day(start_at - 1)}までに取りやめれば請求しません。購入後の返金はありません。")
    return (f"いまの請求は0円です。{day}に、このカードへ{label(choice)} {yen}を請求し、以後は毎月1日に自動で更新します。"
            f"{_day(start_at - 1)}までに取りやめれば請求しません。請求後の返金はありません。")


def checkout_url(user, choice, base):
    """カード登録（Checkout・setup）。最終確認画面で同意したあとに呼ぶ。有効なのは最後に開いた画面だけ。"""
    with billing.LOCK:
        return _checkout_url(db.get_user(user["id"]), choice, base)


def _checkout_url(user, choice, base):
    now = time.time()
    e = _open_enrollment(user, now)
    if e["state"] == "ready":
        raise Closed("カードは登録済みです。変えるときは「選んだものを変える」から進んでください")
    if not billing._api():
        return billing._skip("enroll", user)
    cus = user.get("stripe_customer_id")
    if not cus:
        cus = billing._d(stripe.Customer.create(metadata={"user_id": str(user["id"]), "app": "face-mosaic"},
                                                idempotency_key=f"fm-customer-{user['id']}"))["id"]
        db.update_user(user["id"], stripe_customer_id=cus)
    billing.close_checkouts(user, "enroll")
    meta = {"kind": "enroll", "user_id": str(user["id"]), "choice": choice}
    s = billing._d(stripe.checkout.Session.create(
        mode="setup", allowed_payment_method_types=["card"], stripe_version=billing.CHECKOUT_API_VERSION, customer=cus, client_reference_id=str(user["id"]), metadata=meta,
        setup_intent_data={"metadata": meta}, locale="ja",
        custom_text={"submit": {"message": _submit_text(choice, e["start_at"])}},
        expires_at=int(max(now + MIN_SESSION_SEC, min(now + 86000, e["start_at"]))),
        success_url=base + "/start?done=1", cancel_url=base + "/start?back=" + choice))
    db.add_checkout(s["id"], user["id"], "enroll")
    db.audit(user["id"], "enroll.consent", f"user:{user['id']}",
             json.dumps({"choice": choice, "price": price(choice), "start_at": e["start_at"]}))
    return s["url"]


# ---------------------------------------------------------------- 購読（無料期間つき）を作る・変える・消す

SUB_CLEARED = {"stripe_subscription_id": None, "sub_status": None, "stripe_price_plan": None, "current_period_end": None,
               "cancel_at_period_end": 0, "past_due_since": None, "pending_plan": None, "pending_hq": None}


def _stop_sub(sub_id):
    """無料期間中の購読を消す（請求は起きない）。すでに無い・消えているものは済みとして扱う。"""
    try:
        stripe.Subscription.cancel(sub_id, prorate=False, invoice_now=False)
    except stripe.InvalidRequestError as err:
        if getattr(err, "code", "") != "resource_missing":
            raise


def _enroll_subs(user):
    """この人の、年内無料で作った購読のうち Stripe で生きているもの（消したものは含まれない）。"""
    subs = billing._d(stripe.Subscription.list(customer=user["stripe_customer_id"], limit=100))
    return [s for s in subs.get("data") or [] if (s.get("metadata") or {}).get("kind") == "enroll"]


def _stop_unchosen(user, e):
    """選び終えた購読のほかに Stripe で生きている年内無料の購読を消す。消した数と、選び終えた購読が生きているかを返す。
    カード登録が済んでいない人・取りやめた人・チケットを選んだ人は、購読を DB に書いた直後に落ちたものも含めて全部消す。"""
    keep = None if e["state"] in ("need_card", "canceled") or e["choice"] == "ticket" else user["stripe_subscription_id"]
    live = [s["id"] for s in _enroll_subs(user)]
    for sid in live:
        if sid == keep:
            continue
        _stop_sub(sid)
    cur = user["stripe_subscription_id"]
    if keep is None and cur and (cur in live or user["sub_status"] == "trialing"):  # 前の回に消した直後に落ちた分も
        db.update_user(user["id"], plan="free", hq=0, **SUB_CLEARED)
    return len(live) - (keep in live), keep in live


def _apply_choice(user, e, choice):
    """選んだものを Stripe と DB に反映（請求は起きない）。start_at の前に、billing.LOCK の中で呼ぶ。"""
    sub_id = user.get("stripe_subscription_id")
    if choice == "ticket":
        if sub_id:
            _stop_sub(sub_id)
        db.update_user(user["id"], plan="free", hq=0, **SUB_CLEARED)
        return
    pid = billing.price_ids()[choice]
    meta = {"kind": "enroll", "user_id": str(user["id"]), "plan": choice}
    # Stripe で生きているものから1つだけ残す（作った直後・消した直後に落ちてもう一度来ても、2つ目を作らない・無いものを使わない）
    subs = _enroll_subs(user)
    use = next((s for s in subs if s["id"] == sub_id), None) or (subs[0] if subs else None)
    for s in subs:
        if s is not use:
            _stop_sub(s["id"])
    if use:
        sub_id, item = use["id"], billing._items(use)[0]
        if (item.get("price") or {}).get("id") != pid:
            stripe.Subscription.modify(sub_id, items=[{"id": item["id"], "price": pid}], proration_behavior="none",
                                       metadata=meta)
    else:
        sub_id = billing._d(stripe.Subscription.create(
            customer=user["stripe_customer_id"], items=[{"price": pid, "quantity": 1}], metadata=meta, off_session=True,
            trial_end=int(e["start_at"])))["id"]
    db.update_user(user["id"], **dict(SUB_CLEARED, plan=choice, hq=0, launch_price=0, stripe_subscription_id=sub_id,
                                      sub_status="trialing", stripe_price_plan=pid,
                                      current_period_end=e["start_at"]))


def on_session_completed(s):
    """Webhook（checkout.session.completed・mode=setup・kind=enroll）: 保存したカードを既定にして、選んだものを反映する。"""
    meta = s.get("metadata") or {}
    uid, choice = str(meta.get("user_id") or ""), meta.get("choice")
    if not uid.isdigit() or choice not in quota.ENROLL_CHOICES:
        log.warning("enroll: 内容が読めないカード登録 %s", s.get("id"))
        return
    with billing.LOCK:
        now = time.time()
        user, e = db.get_user(int(uid)), db.enrollment(int(uid))
        if not user or not e or e["stripe_session_id"] == s["id"]:
            return
        si = billing._d(stripe.SetupIntent.retrieve(billing._id(s.get("setup_intent"))))
        pm = billing._id(si.get("payment_method"))
        if si.get("status") != "succeeded" or not pm:
            log.warning("enroll: カード登録が完了していません user=%s", uid)
            return
        if not db.checkout_open(s["id"]):  # 選び直す前・退会前の古い画面で登録した → 後の選択やいまのカードには触らない
            log.info("enroll: 古い画面のカード登録を反映しませんでした user=%s", uid)
            stripe.PaymentMethod.detach(pm)
            return
        if user["status"] != "active" or now >= e["start_at"] or e["state"] not in ("need_card", "ready", "canceled"):
            # 退会後と、無料期間が終わってから届いた登録には自動の請求を付けない。期限の前に登録を終えていても、通知が
            # 遅れて 1/1 に届いた人は取りやめる機会が無かったので同じ扱いにし、本人に知らせる
            _stop_unchosen(user, e)
            stripe.PaymentMethod.detach(pm)
            db.close_checkout(s["id"])
            discord.alert(f"カード登録を反映しませんでした（退会済み か 期限後）: {discord.who(user)}")
            if user["status"] == "active":
                notify.push_user("enroll", user, text=(
                    f"カード登録の確認が{billing._md(e['start_at'] - 1)}までに終わらなかったため、自動の移行はしていません。請求もありません。"
                    "続けて使うときは、アプリの「プランとチケット」から選んでください。"), link="/plans")
            return
        stripe.Customer.modify(user["stripe_customer_id"], invoice_settings={"default_payment_method": pm})
        db.update_user(user["id"], forget_card=None)
        _apply_choice(user, e, choice)
        db.update_enrollment(user["id"], state="ready", choice=choice, stripe_session_id=s["id"], registered_at=now,
                             canceled_at=None)
        db.close_checkout(s["id"])
    db.audit(None, "enroll.ready", f"user:{uid}", json.dumps({"choice": choice}))
    discord.usage(f"カード登録: {discord.who(user)} 1/1 から {label(choice)}")
    notify.push_user("enroll", db.get_user(user["id"]), text=(
        f"カードの登録が終わりました。{billing._md(e['start_at'] - 1)}まで無料で使えます。{_start_text(choice, e['start_at'])}"
        f"取りやめ・変更は{billing._md(e['start_at'] - 1)}までできます。"))


def _start_text(choice, start_at):
    if choice == "ticket":
        return f"{billing._md(start_at)}に{label(choice)}（{price(choice)}円）を1回だけ自動で購入します。"
    return f"{billing._md(start_at)}に{label(choice)}（月{price(choice)}円）が始まり、以後は毎月1日に自動で更新します。"


def change(user, choice):
    """選んだものを変える（カードはそのまま・請求なし）。"""
    with billing.LOCK:
        user = db.get_user(user["id"])
        e = _open_enrollment(user, time.time())
        if e["state"] != "ready":
            raise Closed("カードの登録が終わってから変えられます")
        if e["choice"] == choice:
            return
        if not billing._api():
            raise StripeFailed()
        # どこで落ちても請求が2つにならない順番: 月額へ変えるときは、先に選択を書いてチケットの自動購入の対象から外す。
        # チケットへ変えるときは、先に月額の契約を消す（選択を書くのは下）
        if choice != "ticket":
            db.update_enrollment(user["id"], choice=choice)
        try:
            _apply_choice(user, e, choice)
        except stripe.StripeError as err:
            db.update_enrollment(user["id"], choice=e["choice"])
            log.warning("enroll 変更失敗 user=%s: %s", user["id"], type(err).__name__)
            raise StripeFailed() from err
        db.update_enrollment(user["id"], choice=choice, state="ready")
    db.audit(user["id"], "enroll.change", f"user:{user['id']}", json.dumps({"from": e["choice"], "to": choice}))
    discord.usage(f"1/1 からの使い方を変更: {discord.who(user)} {label(e['choice'])} → {label(choice)}")
    notify.push_user("enroll", db.get_user(user["id"]), text=f"1月1日からの使い方を変えました。{_start_text(choice, e['start_at'])}")


def _forget_cards(user):
    """保存したカードを Stripe から外す。失敗しても、もう請求する契約は無いので、知らせるだけ。"""
    if not user.get("stripe_customer_id"):
        return
    try:
        pms = billing._d(stripe.PaymentMethod.list(customer=user["stripe_customer_id"], type="card"))
        for pm in pms.get("data") or []:
            stripe.PaymentMethod.detach(pm["id"])
        db.update_user(user["id"], forget_card=None)
    except stripe.StripeError as err:
        log.warning("enroll カードを外せませんでした user=%s: %s", user["id"], type(err).__name__)
        if not user.get("forget_card"):  # やり直しのたびには知らせない
            discord.alert(f"保存したカードを外せませんでした。自動でやり直します（請求は起きません）: {discord.who(user)}")
        db.update_user(user["id"], forget_card=1)


def retry_forget_cards():
    """外せなかったカードをやり直す。その間に新しく契約した人のカードは残す（申し込みの途中の人は、画面の期限の1日が過ぎてから）。"""
    for u in db.users_to_forget_card():
        with billing.LOCK:
            u = db.get_user(u["id"])
            if u.get("stripe_subscription_id"):
                db.update_user(u["id"], forget_card=None)
            elif billing._api() and not db.open_checkouts(u["id"], "enroll", "sub", since=time.time() - 90000):
                try:  # 契約の通知が届いていないだけのことがあるので、外す前に Stripe も見る
                    if billing._d(stripe.Subscription.list(customer=u["stripe_customer_id"], limit=100)).get("data"):
                        continue
                except stripe.StripeError:
                    continue
                _forget_cards(u)


def cancel(user):
    """取りやめる: 1/1 に何も請求しない。無料期間の終わりまではそのまま使える。"""
    with billing.LOCK:
        user = db.get_user(user["id"])
        e = _open_enrollment(user, time.time())
        if e["state"] != "ready":
            raise Closed("取りやめるものがありません")
        if not billing._api():
            raise StripeFailed()
        _cancel_ready(user)
    _forget_cards(user)
    db.audit(user["id"], "enroll.cancel", f"user:{user['id']}", json.dumps({"choice": e["choice"]}))
    discord.usage(f"1/1 からの自動移行を取りやめ: {discord.who(user)}（{label(e['choice'])}）")
    notify.push_user("enroll", db.get_user(user["id"]), text=(
        f"1月1日からの{label(e['choice'])}を取りやめました。1月1日に請求はありません。"
        f"{billing._md(e['start_at'] - 1)}までは、このまま無料で使えます。"))


def _cancel_ready(user):
    """登録済み（ready）を取りやめにする。billing.LOCK の中で呼ぶ。契約を消せなければ元に戻して StripeFailed。"""
    # 先に「取りやめ」と書く。途中で落ちても、sweep_orphan_subs が契約を消して続きを終わらせる
    db.update_enrollment(user["id"], state="canceled", canceled_at=time.time())
    if user.get("stripe_subscription_id"):
        try:
            _stop_sub(user["stripe_subscription_id"])
        except stripe.StripeError as err:
            db.update_enrollment(user["id"], state="ready", canceled_at=None)
            log.warning("enroll 取りやめ失敗 user=%s: %s", user["id"], type(err).__name__)
            raise StripeFailed() from err
    _mark_canceled(user)


def cancel_for_stop(user):
    """運営がアカウントを停止するとき（billing.LOCK の中で呼ぶ）: 登録済みでまだ始まっていなければ取りやめにして、1/1 に請求しない。
    取りやめたら True。契約を消せなければ StripeFailed（停止も進めない）。停止を解くと、年内なら /start から選び直せる。"""
    e = db.enrollment(user["id"])
    if not e or e["state"] != "ready" or time.time() >= e["start_at"]:
        return False
    if not billing._api():
        raise StripeFailed()
    _cancel_ready(user)
    _forget_cards(user)
    db.audit(None, "enroll.cancel_by_stop", f"user:{user['id']}", json.dumps({"choice": e["choice"]}))
    return True


def _mark_canceled(user):
    db.update_user(user["id"], plan="free", hq=0, **SUB_CLEARED)
    db.update_enrollment(user["id"], state="canceled", canceled_at=time.time())


def on_sub_deleted(user):
    """無料期間中に購読が消えた（取りやめ・変更の途中・運営が Stripe で消した）→ 退会ではなく取りやめ扱い。扱ったら True。"""
    e = db.enrollment(user["id"])
    if not e or not (e["state"] == "ready" and time.time() < e["start_at"]
                     or e["state"] == "canceled" and user["sub_status"] == "trialing"):  # 後ろは取りやめの途中で落ちた分
        return False
    _mark_canceled(user)
    db.audit(None, "enroll.sub_deleted", f"user:{user['id']}", None)
    return True


def close(user):
    """退会するとき: 登録を終わらせてカードを外す（購読の解約は withdraw_user がする）。"""
    e = db.enrollment(user["id"])
    if billing._api():
        billing.close_checkouts(user, "enroll", "sub", "ticket")  # 開いたままの決済画面から、退会後に払えないように
    if not e or e["state"] != "ready":
        return
    db.update_enrollment(user["id"], state="canceled", canceled_at=time.time())
    if billing._api():
        _forget_cards(user)


# ---------------------------------------------------------------- 1/1 のチケット自動購入（1回だけ）

RETRY_SEC = 300  # 結果が分からなかった決済（通信断など）をもう一度見るまで
AUTO_KIND = "auto_ticket"


def charge_due(now=None):
    """チケットを選んだ人に、start_at を過ぎたら1回だけ決済して10枚付ける。

    二重にしない仕組み: ①state を ready→charging に取れた1回だけ始める ②決済の前に、この人の自動購入の決済が Stripe に
    もう無いか探す ③idempotency_key は人ごとに固定 ④台帳は決済の番号（pi_…）が UNIQUE
    結果が分からないとき（通信断・途中で落ちた）は charging のまま残し、次の回に②で見つけた決済の結果で決める。
    """
    now = time.time() if now is None else now
    n = 0
    for e in db.enrollments_in("ready", "charging"):
        if e["choice"] != "ticket" or now < e["start_at"]:
            continue
        with billing.LOCK:
            if not db.claim_enrollment(e["user_id"], "state='charging', updated_at=? WHERE choice='ticket' AND start_at<=? AND "
                                       "(state='ready' OR (state='charging' AND updated_at<=?))", now, now, now - RETRY_SEC):
                continue
            try:
                n += _charge_ticket(db.get_user(e["user_id"]), e)
            except Exception as err:  # 1人の失敗でほかの人を止めない。charging のまま次の回に確かめる
                log.warning("enroll 自動購入の結果が不明 user=%s: %s", e["user_id"], type(err).__name__)
                if now - e["start_at"] > 86400:
                    discord.alert(f"1/1 のチケット自動購入の結果が1日たっても分かりません（Stripe で確認が必要）: #{e['user_id']}")
    return n


def _find_auto_charge(user):
    pis = billing._d(stripe.PaymentIntent.list(customer=user["stripe_customer_id"], limit=100))
    for pi in pis.get("data") or []:
        if (pi.get("metadata") or {}).get("kind") == AUTO_KIND:
            return pi
    return None


def _charge_ticket(user, e):
    if not billing._api():
        return 0
    pi = _find_auto_charge(user)  # 前の回に成立していれば、いまの状態に関係なくそれで決める
    if not pi:
        if user["status"] != "active":  # 停止・退会した人には請求しない
            return _charge_failed(user, "user_" + user["status"])
        _stop_unchosen(user, e)  # 選び直しの途中で落ちて月額の契約が残っていたら、先に消す（消せなければ例外＝決済しない）
        cus = billing._d(stripe.Customer.retrieve(user["stripe_customer_id"]))
        pm = billing._id((cus.get("invoice_settings") or {}).get("default_payment_method"))
        if not pm:
            return _charge_failed(user, "no_card")
        meta = {"kind": AUTO_KIND, "user_id": str(user["id"]), "tickets": str(quota.TICKET["count"])}
        try:
            pi = billing._d(stripe.PaymentIntent.create(
                amount=quota.TICKET["price"], currency="jpy", customer=user["stripe_customer_id"], payment_method=pm,
                off_session=True, confirm=True,
                automatic_payment_methods={"enabled": True, "allow_redirects": "never"}, description=f"らくらくモザイク {label('ticket')}", metadata=meta,
                idempotency_key=f"fm-auto-ticket-{user['id']}-{int(e['start_at'])}"))
        except stripe.CardError as err:  # 断られた・本人認証が要る → 付与しない
            log.info("enroll 自動購入 断られました user=%s code=%s", user["id"], err.code)
            pi = _find_auto_charge(user)
            if not pi:
                return _charge_failed(user, err.code or "card_error")
    if pi["status"] == "succeeded":
        # 付けてから移行済みにする（逆だと、間で落ちたときに支払い済みなのに付かない。2回目の付与は台帳が防ぐ）
        billing.grant_tickets(user, int((pi.get("metadata") or {}).get("tickets") or quota.TICKET["count"]), "auto", pi["id"],
                              pi["id"], pi.get("amount_received") or pi["amount"])
        db.update_enrollment(user["id"], state="started", charge_ref=pi["id"])
        _forget_after_charge(user)
        return 1
    if pi["status"] == "processing":
        return 0  # charging のまま、次の回に結果を見る
    code = (pi.get("last_payment_error") or {}).get("code") or pi["status"]
    if pi["status"] != "canceled":
        stripe.PaymentIntent.cancel(pi["id"])  # あとから成立しないように閉じる
    return _charge_failed(user, code, pi["id"])


def _forget_after_charge(user):
    """自動で使うのは1回だけなので、もうカードを持たない。結果待ちの間に本人が月額を契約していたら、そのカードは残す
    （申し込みの途中なら、retry_forget_cards が契約になったかを見て決める）。"""
    if db.get_user(user["id"]).get("stripe_subscription_id"):
        return
    if db.open_checkouts(user["id"], "sub", since=time.time() - 90000):
        db.update_user(user["id"], forget_card=1)
    else:
        _forget_cards(user)


def _charge_failed(user, code, ref=None):
    db.update_enrollment(user["id"], state="charge_failed", charge_error=code, charge_ref=ref)
    _forget_after_charge(user)
    db.audit(None, "enroll.charge_failed", f"user:{user['id']}", json.dumps({"code": code}))
    discord.usage(f"1/1 のチケット自動購入ができませんでした: {discord.who(user)}（{code}）")
    notify.push_user("ticket", user, text=(
        f"チケット{quota.TICKET['count']}枚（{quota.TICKET['price']}円）のお支払いができなかったため、チケットは付いていません。請求もしていません。"
        "続けて使うときは、アプリの「プランとチケット」から買ってください。自動でもう一度請求することはありません。"), link="/plans")
    return 0


# ---------------------------------------------------------------- 事前の知らせ（12/28）と、契約の突き合わせ

NOTICE_DAYS = 4  # start_at の何日前から知らせるか（1/1 → 12/28）
NOTICE_HOUR = 10  # LINE は日本時間のこの時刻から送る
NOTICE_RETRY_SEC = 12 * 3600  # 送り直すのは最初に送ろうとしてからこの時間まで（再送キーが有効な24時間より短くする）


def notice_from(start_at):
    return start_at - NOTICE_DAYS * 86400


def _notice_wait(e):
    """次に送り直すまでの秒数: 1・1・2・4・8…分と延ばし、最長30分。"""
    return min(max(60, e["notice_last_at"] - e["notice_first_at"]), 1800)


def send_notices(now=None):
    """1/1 の請求の内容と取りやめ方を LINE で1回だけ知らせる（通知の月上限の対象外。アプリのホームにも同じ内容を出す）。

    送る前に再送キーを書き、結果が分かってから noticed_at を書く。途中で落ちても、次の回に同じキーで送り直すので、
    抜けも2通目も起きない（LINE は同じキーの2回目を届けない）。送り直すのは一時的な失敗だけで、期限が来たら運営に1回だけ知らせる。"""
    n, lost = 0, []
    for e in db.enrollments_in("ready", "charging", "started", "charge_failed"):
        t = time.time() if now is None else now  # 1人ずつ時間切れを待つことがあるので、毎回見る
        if e["noticed_at"] or e["notice_error"]:
            continue
        uid = e["user_id"]
        if e["notice_first_at"] and t >= min(e["notice_first_at"] + NOTICE_RETRY_SEC, e["start_at"]):
            if db.claim_enrollment(uid, "notice_error='gave_up' WHERE noticed_at IS NULL AND notice_error IS NULL"):
                lost.append(f"#{uid}（時間切れ）")
            continue
        if e["state"] != "ready" or not notice_from(e["start_at"]) + NOTICE_HOUR * 3600 <= t < e["start_at"]:
            continue
        if (e["registered_at"] or 0) >= notice_from(e["start_at"]):  # この期間に登録した人は、登録のときに同じ内容を読んでいる
            continue
        if e["notice_last_at"] and t < e["notice_last_at"] + _notice_wait(e):
            continue
        key = e["notice_key"] or str(uuid.uuid4())
        # 同じキーで中身を変えて送ってはいけない（LINE の決まり）。送り直しの間に選び直した人は、文が変わるので別のキーになる
        send_key = str(uuid.uuid5(uuid.UUID(key), e["choice"]))
        if not db.claim_enrollment(uid, "notice_key=?, notice_first_at=COALESCE(notice_first_at, ?), notice_last_at=? "
                                   "WHERE noticed_at IS NULL AND notice_last_at IS ? AND state='ready'",
                                   key, t, t, e["notice_last_at"]):
            continue
        u, last = db.get_user(uid), billing._md(e["start_at"] - 1)
        res = notify.push_user("enroll", u, retry_key=send_key, text=(
            f"お知らせ: {_start_text(e['choice'], e['start_at'])}登録したカードに請求します。\n"
            f"やめるときは{last}までに、アプリの設定「1月1日からの使い方」から取りやめてください。1円も請求しません。"
            f"取りやめても{last}までは無料で使えます。"))
        if res == notify.RETRY:
            continue
        if res == notify.REJECTED:
            db.claim_enrollment(uid, "notice_error='rejected' WHERE noticed_at IS NULL")
            lost.append(f"#{uid}（LINE に断られました。公式 LINE の月の送信数の上限のこともあります）")
            continue
        db.claim_enrollment(uid, "noticed_at=? WHERE noticed_at IS NULL", t)
        n += 1
    if lost:
        discord.alert("1/1 の請求の事前のお知らせを LINE で送れませんでした。もう送り直さないので、別の方法で知らせてください"
                      f"（アプリのホームには出ています）: {'・'.join(lost)}")
    return n


SWEEP_AFTER = 31 * 86400


def sweep_orphan_subs(now=None):
    """DB に無い年内無料の購読が Stripe に残っていたら消す（作った直後に落ちた等で、選んでいないものが請求されるのを防ぐ）。
    1日1回と、無料期間が終わる前後2時間は10分ごと（Stripe が初回の請求を確定するのは、始まってから約1時間後）。
    止まっていたアプリが遅れて起動しても取りやめを終わらせるため、終わってからも1か月は続ける。"""
    now = time.time() if now is None else now
    todo = [e for e in db.enrollments_in("need_card", "ready", "canceled", "charging", "started", "charge_failed")
            if now < e["start_at"] + SWEEP_AFTER]
    if not todo:
        return 0
    left = min(e["start_at"] for e in todo) - now
    mark = quota.day_of(now) + (f"-{int(left // 600)}" if abs(left) < 7200 else "")
    if db.get_setting("enroll_sweep_last") == mark or not billing._api():
        return 0
    n, failed = 0, False
    for e in todo:
        with billing.LOCK:
            u = db.get_user(e["user_id"])
            if not u or not u.get("stripe_customer_id"):
                continue
            e = db.enrollment(e["user_id"])
            try:
                gone, kept = _stop_unchosen(u, e)
                if kept and e["state"] == "ready" and now < e["start_at"]:
                    _apply_choice(u, e, e["choice"])  # 変更の途中で落ちて価格だけ変わっていたら、画面に出ている選択に戻す
            except stripe.StripeError as err:  # 1人の失敗でほかの人を止めない
                log.warning("enroll 契約の突き合わせに失敗 user=%s: %s", u["id"], type(err).__name__)
                failed = True
                continue
            if gone:
                n += gone
                discord.alert(f"選んでいない契約が Stripe に残っていたので消しました（{'請求なし' if left > 0 else '請求が出ていたら返金してください'}）: {discord.who(u)}")
            if e["state"] == "ready" and u["stripe_subscription_id"] and not kept and u["sub_status"] != "trialing":
                db.update_enrollment(u["id"], state="canceled", canceled_at=now)  # 1/1 のあと本人が手動で契約した → その契約には触らない
            elif e["state"] == "ready" and e["choice"] != "ticket" and not kept:  # 変更の途中で落ちた・Stripe で消された
                _mark_canceled(u)
                discord.alert(f"1/1 から始まるはずの契約が Stripe に無いので、取りやめ扱いにしました（請求なし）: {discord.who(u)}")
                notify.push_user("enroll", u, text=(
                    f"1月1日からの{label(e['choice'])}の手続きが途中で止まったため、取りやめの扱いにしました。請求はありません。"
                    "使う場合は、アプリの設定「1月1日からの使い方」からもう一度選んでください。"))
    if not failed:  # 失敗した人がいたら次の回（1分後）にやり直す
        db.set_setting("enroll_sweep_last", mark)
    return n
