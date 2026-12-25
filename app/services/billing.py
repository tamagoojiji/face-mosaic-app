"""Stripe（月額サブスク・お試し後の契約・決済失敗）。DESIGN 2節「契約・解約・決済失敗の条件」。

価格ID・ポータル設定IDは settings（stripe_price_standard|premium|hq|ticket・stripe_portal_config）。
旧プラン（image・video_a・video_b）は stripe_price_<plan> がリリース記念価格、stripe_price_<plan>_regular が定価。
鍵が空なら Stripe を呼ばずに billing(skip) を1行ログに出して None を返す（notify/discord と同じ流儀）。
プラン変更・高画質の ON/OFF・解約はアプリ内で実行（ポータルはカード変更・請求履歴だけ）。
"""

import datetime
import json
import logging
import threading
import time
import zoneinfo

import stripe

from .. import config, db
from . import discord, notify, quota

log = logging.getLogger("uvicorn.error")
PRICE_KEYS = ("image", "video_a", "video_b", "hq", "standard", "premium", "ticket")
REGULAR_KEYS = ("image", "video_a", "video_b")
GRACE_SEC = 7 * 86400  # 決済失敗の猶予
# カードだけに絞る Checkout で明示する API の版。この版で payment_method_types が廃止され allowed_payment_method_types に
# 変わった。requirements.txt は版を固定していないので、入っている SDK の既定の版に左右されないように指定する
CHECKOUT_API_VERSION = "2026-09-30.endive"
# 契約の書き換え（Webhook・年内無料の変更と取りやめ・退会）は1件ずつ。app は1プロセス。同じスレッドの入れ子は可
LOCK = threading.RLock()
JST = zoneinfo.ZoneInfo("Asia/Tokyo")


def _d(obj):
    """StripeObject → dict（SDK v8 以降は dict ではない）。"""
    return obj.to_dict() if hasattr(obj, "to_dict") else obj


def _id(v):
    return v if isinstance(v, str) or v is None else v.get("id")


def _skip(what, user=None):
    log.info("billing(skip) %s user=%s reason=鍵が未設定", what, user["id"] if user else "-")
    return None


def _api():
    if not config.STRIPE_SECRET_KEY:
        return False
    stripe.api_key = config.STRIPE_SECRET_KEY
    return True


def price_ids():
    return {k: db.get_setting(f"stripe_price_{k}") or "" for k in PRICE_KEYS}


def regular_price_ids():
    return {k: db.get_setting(f"stripe_price_{k}_regular") or "" for k in REGULAR_KEYS}


def ready():
    """申し込み・カード登録を受け付けられるか（鍵2つ＋いま売っているものの価格ID）。旧プランの価格は要らない。"""
    ids = price_ids()
    return config.STRIPE_READY and all(ids[k] for k in (*quota.SALE, "hq", "ticket"))


def price_for(user, plan):
    """この人がこのプランで払う価格ID（launch_price=1 か未契約で記念期間内なら記念価格、それ以外は定価）。"""
    if plan in quota.SALE:  # 新しいプランは価格が1つだけ
        return price_ids()[plan]
    return (price_ids() if quota.uses_launch(user) else regular_price_ids()).get(plan) or ""


def _plan_of(items):
    """購読のライン → (plan, hq, plan の価格ID)。定価・記念価格のどちらの価格IDでも引く。知らない価格だけなら plan=None。"""
    by_price = {v: k for k, v in regular_price_ids().items() if v}
    by_price.update({v: k for k, v in price_ids().items() if v})
    plan, hq, plan_price = None, False, None
    for it in items:
        pid = (it.get("price") or {}).get("id")
        k = by_price.get(pid)
        if k == "hq":
            hq = True
        elif k:
            plan, plan_price = k, pid
    return plan, hq, plan_price


def _items(sub):
    return ((sub.get("items") or {}).get("data")) or []


def _period_end(sub):
    """次の更新日（API 2025-03 以降はライン側にある）。"""
    if sub.get("current_period_end"):
        return float(sub["current_period_end"])
    ends = [it["current_period_end"] for it in _items(sub) if it.get("current_period_end")]
    return float(min(ends)) if ends else None


def _invoice_sub(inv):
    if inv.get("subscription"):
        return _id(inv["subscription"])
    det = ((inv.get("parent") or {}).get("subscription_details")) or {}
    return _id(det.get("subscription"))


# ---------------------------------------------------------------- 利用者の操作

def checkout_url(user, plan, hq, base):
    """無料 → 有料の申し込み（Checkout Session・月額）。顧客は既存を再利用、なければ Checkout が作る。"""
    if not _api():
        return _skip("checkout", user)
    ids = price_ids()
    launch = quota.uses_launch(user) and plan not in quota.SALE
    items = [{"price": price_for(user, plan), "quantity": 1}]
    if hq:
        items.append({"price": ids["hq"], "quantity": 1})
    meta = {"user_id": str(user["id"]), "plan": plan, "hq": "1" if hq else "0", "launch": "1" if launch else "0"}
    params = {"mode": "subscription", "line_items": items, "client_reference_id": str(user["id"]),
              "metadata": meta, "subscription_data": {"metadata": meta},
              "allowed_payment_method_types": ["card"], "stripe_version": CHECKOUT_API_VERSION,
              "success_url": base + "/billing/return?ok=1", "cancel_url": base + "/plans"}
    if user.get("stripe_customer_id"):
        params["customer"] = user["stripe_customer_id"]
    with LOCK:
        user = _still_active(user)
        if user.get("stripe_subscription_id"):
            raise CheckoutPending("すでに契約中です。画面を読み込み直してください")
        close_checkouts(user, "sub", strict=True)
        s = _d(stripe.checkout.Session.create(**params))
        db.add_checkout(s["id"], user["id"], "sub")
    db.audit(user["id"], "billing.checkout_start", f"user:{user['id']}", json.dumps({"plan": plan, "hq": int(hq), "launch": int(launch)}))
    return s["url"]


def ticket_checkout_url(user, base):
    """チケットの購入（Checkout・1回払い・カードだけ）。付与は Webhook で支払い済みを確かめてから。"""
    if not _api():
        return _skip("ticket_checkout", user)
    t = quota.TICKET
    meta = {"kind": "ticket", "user_id": str(user["id"]), "tickets": str(t["count"])}
    params = {"mode": "payment", "allowed_payment_method_types": ["card"], "stripe_version": CHECKOUT_API_VERSION,
              "line_items": [{"price": price_ids()["ticket"], "quantity": 1}], "client_reference_id": str(user["id"]),
              "metadata": meta, "payment_intent_data": {"metadata": meta}, "locale": "ja",
              "custom_text": {"submit": {"message": f"チケット{t['count']}枚（{t['price']}円・税込・1回だけのお支払い）。有効期限は買った日から"
                                                    f"{t['days']}日です。買ったあとの返金はありません。"}},
              "success_url": base + "/plans?ticket={CHECKOUT_SESSION_ID}", "cancel_url": base + "/plans"}
    if user.get("stripe_customer_id"):
        params["customer"] = user["stripe_customer_id"]
    with LOCK:
        _still_active(user)
        s = _d(stripe.checkout.Session.create(**params))
        db.add_checkout(s["id"], user["id"], "ticket")
    db.audit(user["id"], "ticket.checkout_start", f"user:{user['id']}", None)
    return s["url"]


def grant_tickets(user, count, source, pay_ref, payment_intent=None, amount=None):
    """支払い済みのチケットを台帳に足して知らせる。同じ決済の2回目は何もしない（False）。"""
    exp = quota.ticket_expiry()
    if not db.add_ticket_lot(user["id"], count, exp, source, pay_ref, payment_intent, amount):
        log.info("ticket 重複 %s", pay_ref)
        return False
    db.audit(None, "ticket.granted", f"user:{user['id']}",
             json.dumps({"count": count, "source": source, "amount": amount}))
    how = "1/1 の自動購入" if source == "auto" else "購入"
    discord.usage(f"チケット{how}: {discord.who(user)} {count}枚（{amount}円）")
    if user["status"] != "active":
        discord.alert(f"停止中・退会した人のチケット購入です（返金するか確かめてください）: {discord.who(user)}")
    notify.push_user("ticket", db.get_user(user["id"]), text=(
        f"{f'{amount:,}円のお支払いで、' if amount else ''}チケットを{count}枚追加しました（残り{db.ticket_balance(user['id'])}枚）。"
        f"今回の分の期限は{_md(exp - 1)}です。"))
    return True


def _on_ticket_paid(s):
    """チケットの Checkout が終わった。支払い済み（payment_status=paid）のときだけ付与する。"""
    meta = s.get("metadata") or {}
    uid, count = str(meta.get("user_id") or ""), str(meta.get("tickets") or "")
    u = db.get_user(int(uid)) if uid.isdigit() else None
    if not u or not count.isdigit() or not int(count):
        log.warning("ticket checkout: 内容が読めません %s", s.get("id"))
        discord.alert(f"チケットの支払いを利用者に結びつけられませんでした（Stripe で確認が必要）session={s.get('id')}")
        return
    if s.get("payment_status") != "paid":
        log.info("ticket checkout: 未払いのため付与しません %s %s", s.get("id"), s.get("payment_status"))
        return
    if db.ticket_granted(u["id"], s["id"]):  # 付け終えた決済の再送
        return
    if u["status"] == "withdrawn" or _stale(u, s):  # 退会のあとに払い終えた。付けずに返金してもらう
        db.audit(None, "ticket.paid_after_withdraw", f"user:{u['id']}", json.dumps({"amount": s.get("amount_total")}))
        discord.alert(f"退会した人がチケットを支払いました。付けていないので Stripe で返金してください: {discord.who(u)} session={s['id']}")
        return
    grant_tickets(u, int(count), "stripe", s["id"], _id(s.get("payment_intent")), s.get("amount_total"))
    db.close_checkout(s["id"])


def portal_url(user, base):
    """カード変更・解約（Customer Portal）。"""
    if not _api():
        return _skip("portal", user)
    params = {"customer": user["stripe_customer_id"], "return_url": base + "/settings"}
    cfg = db.get_setting("stripe_portal_config")
    if cfg:
        params["configuration"] = cfg
    return _d(stripe.billing_portal.Session.create(**params))["url"]


class PaymentFailed(Exception):
    """差額の即時請求でカードが通らなかった（購読もDBも変えていない）。"""


class CheckoutPending(Exception):
    """前に開いた申し込みの支払いが終わっていて、反映を待っている。"""


def _still_active(user):
    """手動の決済画面（月額・チケット）を作る直前の確認（LOCK の中で呼ぶ）。押したあとに退会・停止していたら作らない。
    1/1 のチケットの自動購入がこれから（ready）・結果待ち（charging）の人にも作らない（二重に買わせない）。"""
    u = db.get_user(user["id"])
    if u["status"] != "active":
        raise CheckoutPending("いまは手続きできません。画面を読み込み直してください")
    e = db.enrollment(u["id"])
    if e and e["choice"] == "ticket" and e["state"] in ("ready", "charging"):
        raise CheckoutPending("登録のときに選んだチケットを自動で購入しています。数分待ってから、画面を読み込み直してください。続けて買う必要はありません")
    return u


def _stale(u, s):
    """無効にした画面か、受け付けられない時に開いた画面か: 退会の前（登録し直しても、前の申し込みは生き返らせない）と、
    年内無料の人の 1/1 より前（この間は手動の申し込みを受けない。選んだものと二重の請求になる）。"""
    since = max(u["withdrawn_at"] or 0, (db.enrollment(u["id"]) or {}).get("start_at") or 0)
    return db.checkout_closed(s.get("id")) or bool(s.get("created") and s["created"] < since)


def close_checkouts(user, *kinds, strict=False):
    """前に開いた決済画面を無効にする。strict=True（月額）は、支払いが済んでいる画面があれば CheckoutPending
    （二重の契約を作らない）、Stripe に届かなければ例外のまま。False は DB だけでも閉じる（反映の側で弾く）。"""
    for sid in db.open_checkouts(user["id"], *kinds):
        try:
            stripe.checkout.Session.expire(sid)
        except stripe.InvalidRequestError:  # もう終わっている（期限切れか、支払い済み）
            if strict and _d(stripe.checkout.Session.retrieve(sid)).get("status") == "complete":
                raise CheckoutPending("前のお申し込みを確かめています。少し待ってから、画面を読み込み直してください")
        except stripe.StripeError:
            if strict:
                raise
        db.close_checkout(sid)


def _monthly(user, plan, hq):
    return quota.price_yen(user, plan) + (quota.HQ_OPTION["price"] if hq else 0)


def _plan_text(plan, hq):
    return quota.PLANS[plan]["label"] + ("＋高画質" if hq else "")


def _plan_diff(user, plan, hq):
    """いまの購読と選んだ内容の差。即時に差し替えるライン items（上位へ・高画質追加）を返す。"""
    order = quota.PLAN_ORDER
    cur_plan, cur_hq = user["plan"], bool(user["hq"])
    plan_up = order.index(plan) > order.index(cur_plan)
    plan_down = order.index(plan) < order.index(cur_plan)
    hq_on, hq_off = hq and not cur_hq, cur_hq and not hq
    ids = price_ids()
    sub = _d(stripe.Subscription.retrieve(user["stripe_subscription_id"]))
    plan_item = hq_item = None
    for it in _items(sub):
        if (it.get("price") or {}).get("id") == ids["hq"]:
            hq_item = it
        else:
            plan_item = it
    items = []
    if plan_up and plan_item:
        items.append({"id": plan_item["id"], "price": price_for(user, plan)})
    if hq_on and not hq_item:
        items.append({"price": ids["hq"], "quantity": 1})
    return {"sub": sub, "items": items, "plan_up": plan_up, "plan_down": plan_down, "hq_on": hq_on,
            "hq_off": hq_off, "immediate": (["plan"] if plan_up else []) + (["hq"] if hq_on else []),
            "deferred": (["plan"] if plan_down else []) + (["hq"] if hq_off else [])}


def _is_proration(line):
    """日割り行か（SDK の create_preview 説明: parent.subscription_item_details.proration が真の行）。"""
    parent = line.get("parent") or {}
    det = parent.get("subscription_item_details") or parent.get("invoice_item_details") or {}
    return bool(det.get("proration") or line.get("proration"))


def preview(user, plan, hq):
    """押す前に見せる金額。now=いま請求する差額（円）・monthly=変更後の月額。"""
    if not _api():
        return _skip("preview", user)
    diff = _plan_diff(user, plan, hq)
    now = 0
    if diff["items"]:
        inv = _d(stripe.Invoice.create_preview(
            customer=user["stripe_customer_id"], subscription=user["stripe_subscription_id"],
            subscription_details={"items": diff["items"], "proration_behavior": "always_invoice"}))
        lines = ((inv.get("lines") or {}).get("data")) or []
        now = sum(int(ln.get("amount") or 0) for ln in lines if _is_proration(ln))
    return {"now": now, "monthly": _monthly(user, plan, hq), "next_date": _period_end(diff["sub"]),
            "immediate": diff["immediate"], "deferred": diff["deferred"]}


def _last_update_invoice(sub_id):
    invs = _d(stripe.Invoice.list(subscription=sub_id, limit=1))
    data = (invs.get("data") if isinstance(invs, dict) else None) or []
    if data and data[0].get("billing_reason") == "subscription_update":
        return data[0]
    return None


def change(user, plan, hq):
    """プラン変更は1件ずつ（同時に2回押されても、高画質を2つ付けない・差額を2回請求しない）。"""
    with LOCK:
        return _change(db.get_user(user["id"]), plan, hq)


def _change(user, plan, hq):
    """有料プラン間の変更。上位へ・高画質追加は即時（差額をその場で登録カードに請求）、
    下位へ・高画質外しは次の更新日（pending・請求なし）。カードが通らなければ PaymentFailed（何も変えない）。

    返り値: {"now": [...], "next": [...], "charged": 円, "invoice_id": str|None, "monthly": 円}
    """
    if not _api():
        return _skip("change", user)
    cur_plan, cur_hq = user["plan"], bool(user["hq"])
    diff = _plan_diff(user, plan, hq)
    plan_up, plan_down, hq_on, hq_off = diff["plan_up"], diff["plan_down"], diff["hq_on"], diff["hq_off"]
    fields, done = {}, {"now": [], "next": []}
    charged, invoice_id = 0, None
    if diff["items"]:
        try:
            stripe.Subscription.modify(user["stripe_subscription_id"], items=diff["items"],
                                       proration_behavior="always_invoice", payment_behavior="error_if_incomplete")
        except (stripe.CardError, stripe.InvalidRequestError) as e:
            log.warning("billing 差額請求失敗 user=%s: %s %s", user["id"], type(e).__name__, getattr(e, "code", ""))
            raise PaymentFailed("お支払いができませんでした。カードを確認して、もう一度お試しください") from e
        inv = _last_update_invoice(user["stripe_subscription_id"])
        if inv:
            charged, invoice_id = int(inv.get("amount_paid") or 0), inv.get("id")
    if plan_up:
        fields.update(plan=plan, stripe_price_plan=price_for(user, plan))
        done["now"].append("plan")
    if hq_on:
        fields["hq"] = 1
        done["now"].append("hq")
    # 下位・外しは次の更新日（invoice.paid）で適用。いまと同じを選び直したら予約を取り消す
    fields["pending_plan"] = plan if plan_down else None
    fields["pending_hq"] = 0 if hq_off else None
    if plan_down:
        done["next"].append("plan")
    if hq_off:
        done["next"].append("hq")
    db.update_user(user["id"], **fields)
    monthly = _monthly(user, plan, hq)
    db.audit(user["id"], "billing.change", f"user:{user['id']}",
             json.dumps({"from": [cur_plan, int(cur_hq)], "to": [plan, int(hq)], **done,
                         "charged": charged, "invoice": invoice_id}))
    if done["now"] or done["next"]:
        discord.usage(f"プラン変更: {discord.who(user)} {cur_plan}{'+高画質' if cur_hq else ''} → "
                      f"{plan}{'+高画質' if hq else ''}（即時: {','.join(done['now']) or 'なし'}・"
                      f"次の更新日: {','.join(done['next']) or 'なし'}・請求 {charged}円）")
    if done["now"]:
        notify.push_user("plan_changed", db.get_user(user["id"]),
                         text=f"プランを {_plan_text(plan, hq)} に変えました。今回の請求 {charged:,}円。"
                              f"次回から 月{monthly:,}円です。")
    return dict(done, charged=charged, invoice_id=invoice_id, monthly=monthly)


def _cancel_now(sub_id):
    """購読をすぐ消す。もう無いものは済みとして扱う。"""
    try:
        stripe.Subscription.cancel(sub_id, prorate=False)
    except stripe.InvalidRequestError as e:
        if getattr(e, "code", "") != "resource_missing":
            raise


def retry_cancels():
    """退会のときに解約できなかった購読をやり直す（1分ごと）。"""
    for u in db.users_to_cancel_sub():
        if not _api():
            return
        try:
            _cancel_now(u["cancel_sub"])
        except stripe.StripeError as e:
            log.warning("billing 解約のやり直しに失敗 user=%s: %s", u["id"], type(e).__name__)
            continue
        db.update_user(u["id"], cancel_sub=None)
        db.audit(None, "billing.cancel", f"user:{u['id']}", None)
        discord.alert(f"退会した人の購読を解約できました（やり直し）: #{u['id']}")


def cancel_subscription(user, must=False):
    """退会時に呼ぶ。購読を即時解約（返金なし）。must=True は、解約できなければ例外のまま（退会を進めない）。"""
    sub_id = user.get("stripe_subscription_id")
    if not sub_id:
        return None
    if not _api():
        if must:
            raise stripe.AuthenticationError("鍵が未設定")
        return _skip("cancel", user)
    try:
        _cancel_now(sub_id)
    except Exception as e:  # 自動の退会は、解約できなくても進める（番号を控えて、できるまで定期処理でやり直す）
        log.warning("billing 解約失敗 user=%s: %s", user["id"], type(e).__name__)
        if must:
            raise
        db.update_user(user["id"], cancel_sub=sub_id)
        discord.alert(f"退会時の購読解約に失敗しました。自動でやり直します: {discord.who(user)} {sub_id}")
        return False
    db.audit(None, "billing.cancel", f"user:{user['id']}", None)
    return True


def _md(ts):
    t = datetime.datetime.fromtimestamp(ts, JST)
    return f"{t.month}月{t.day}日"


def last_day_ts(period_end):
    """解約したときに使える最後の日（更新日の前日）。表示はこの日付で出す。"""
    return period_end - 86400


def cancel_at_period_end(user):
    """設定の「解約する」: 次の更新日で終わらせる（それまでは通常どおり・返金なし）。
    更新日に deleted が来たら、有効なチケットが残っている人はチケットだけの人に戻し、残っていない人は自動退会。"""
    if not _api():
        return _skip("cancel_at_period_end", user)
    stripe.Subscription.modify(user["stripe_subscription_id"], cancel_at_period_end=True)
    db.update_user(user["id"], sub_status="canceling", cancel_at_period_end=1)
    until = user.get("current_period_end")
    db.audit(user["id"], "billing.cancel_requested", f"user:{user['id']}", json.dumps({"until": until}))
    discord.usage(f"解約処理中: {discord.who(user)}")
    last = _md(last_day_ts(until)) if until else "次の更新日の前日"
    notify.push_user("cancel_requested", db.get_user(user["id"]),
                     text=f"解約を受け付けました。{last}までは、いまのプランのまま使えます。そのあとの請求はありません。"
                          "翌日に自動で退会となり、保存している動画・写真も消えます（その時点で有効なチケットが残っていれば、"
                          "退会にはならず、チケットだけで使えます）。返金はありません。取り消すときは、設定の「解約を取り消す」から。")
    return {"until": until}


def resume(user):
    """設定の「解約を取り消す」: 期末解約をやめて、これまでどおり更新する。"""
    if not _api():
        return _skip("resume", user)
    stripe.Subscription.modify(user["stripe_subscription_id"], cancel_at_period_end=False)
    db.update_user(user["id"], sub_status="active", cancel_at_period_end=0)
    nxt = user.get("current_period_end")
    db.audit(user["id"], "billing.cancel_resumed", f"user:{user['id']}", json.dumps({"next": nxt}))
    discord.usage(f"解約を取り消し: {discord.who(user)}")
    day = _md(nxt) if nxt else "次の更新日"
    notify.push_user("cancel_resumed", db.get_user(user["id"]),
                     text=f"解約を取り消しました。これまでどおり {day} に更新されます。")
    return {"next": nxt}


def schedule_cancel(user):
    """決済失敗の猶予（7日）切れ: 次の更新日で終わらせる（deleted で自動退会）。
    払っていないので sub_status は past_due のまま（使えない）。支払いが済んだら _on_paid で解約処理中（使える）になる。"""
    if not _api():
        return _skip("schedule_cancel", user)
    stripe.Subscription.modify(user["stripe_subscription_id"], cancel_at_period_end=True)
    db.update_user(user["id"], cancel_at_period_end=1)
    db.audit(None, "billing.past_due_expired", f"user:{user['id']}", None)
    discord.usage(f"お支払い未確認のまま猶予終了→解約処理中: {discord.who(user)}")
    return True


# ---------------------------------------------------------------- Webhook

def _find_user(sub_id):
    """いまの購読の持ち主。顧客番号では探さない（終わった・差し替えた購読の遅れて届いた通知を、いまの契約に当てないため）。"""
    return db.user_by("stripe_subscription_id", sub_id) if sub_id else None


def apply_event(event, withdraw):
    """Webhook の中身を users に反映。event は署名検証済みの dict。withdraw(u, reason, cancel=False) は退会処理。

    返り値: 処理した type。同じ event_id の2回目は None（何もしない）。
    """
    eid, typ = event["id"], event["type"]
    with LOCK:
        if db.billing_event_seen(eid):
            log.info("billing 重複イベント %s %s", eid, typ)
            return None
        handler = HANDLERS.get(typ)
        if handler:
            handler(event["data"]["object"], withdraw)
        db.add_billing_event(eid, typ)
    return typ


def _reject_sub(u, sub_id):
    """退会後・すでに別の契約がある人・無効にした画面からの申し込み: 続けて請求されないように、新しいほうの契約をすぐ消す（返金は運営）。"""
    if _api():
        _cancel_now(sub_id)
    db.audit(None, "billing.duplicate_sub_canceled", f"user:{u['id']}", None)
    discord.alert(f"二重の契約・退会後・無効な画面からの申し込みを消しました。支払い済みの分を Stripe で返金してください: {discord.who(u)} {sub_id}")


def _on_checkout(s, _withdraw):
    meta = s.get("metadata") or {}
    if s.get("mode") == "setup":  # カードの保存だけ（年内無料の人）
        if meta.get("kind") == "enroll":
            from . import enroll
            enroll.on_session_completed(s)
        return
    if s.get("mode") == "payment":  # 1回払い（同じ Stripe アカウントのほかの商品は kind が無いので触らない）
        if meta.get("kind") == "ticket":
            _on_ticket_paid(s)
        return
    uid = str(meta.get("user_id") or s.get("client_reference_id") or "")
    u = db.get_user(int(uid)) if uid.isdigit() else None
    if not u:
        log.warning("billing checkout: 利用者が見つかりません")
        return
    plan = meta.get("plan") if meta.get("plan") in quota.PAID else u["plan"]
    hq = 1 if meta.get("hq") == "1" and plan in quota.HQ_OPTION["plans"] else 0
    # 申し込み時点（Checkout を始めたとき）に記念期間内だったか。古いセッションは完了時点の期間で決める
    launch = (meta["launch"] == "1") if meta.get("launch") in ("0", "1") else quota.launch_active()
    launch = launch and plan not in quota.SALE
    priced = dict(u, launch_price=1 if launch else 0, stripe_subscription_id=None)
    sub_id = _id(s.get("subscription"))
    period_end = None
    if s.get("payment_status") == "unpaid":  # 払い終わるまで契約中にしない
        discord.alert(f"月額の申し込みが未払いのまま終わりました（契約中にしていません）: {discord.who(u)}")
        return
    cur = u["stripe_subscription_id"]
    if sub_id and cur != sub_id and (u["status"] != "active" or cur or _stale(u, s)):
        _reject_sub(u, sub_id)
        return
    if sub_id and _api():
        sub = _d(stripe.Subscription.retrieve(sub_id))
        if sub.get("status") not in ("active", "trialing"):
            discord.alert(f"月額の申し込みの契約が有効になっていません（{sub.get('status')}・Stripe で確認が必要）: {discord.who(u)}")
            return
        period_end = _period_end(sub)
    db.update_user(u["id"], stripe_customer_id=_id(s.get("customer")), stripe_subscription_id=sub_id, plan=plan, hq=hq,
                   stripe_price_plan=price_for(priced, plan) or None, launch_price=priced["launch_price"],
                   sub_status="active", cancel_at_period_end=0,
                   past_due_since=None, pending_plan=None, pending_hq=None, current_period_end=period_end)
    if s.get("id"):
        db.close_checkout(s["id"])
    db.audit(None, "billing.checkout_completed", f"user:{u['id']}",
             json.dumps({"plan": plan, "hq": hq, "launch": priced["launch_price"]}))
    discord.usage(f"有料プラン契約: {discord.who(u)} {plan}{'+高画質' if hq else ''}")
    nxt = (f"次回の更新日は {_md(period_end)}、月{_monthly(priced, plan, hq):,}円です。" if period_end
           else "次回の更新日は設定画面で確認できます。")
    notify.push_user("subscribed", db.get_user(u["id"]),
                     text=f"お申し込みありがとうございます。{_plan_text(plan, hq)}が使えるようになりました。{nxt}")


def _on_sub_updated(sub, _withdraw):
    u = _find_user(sub.get("id"))
    if not u:
        return
    if sub.get("status") in ("past_due", "unpaid") and _api():  # 通知は届く順番が決まっていない。払い終えたあとに届くことがある
        sub = _d(stripe.Subscription.retrieve(sub["id"]))
    cape = bool(sub.get("cancel_at_period_end"))
    fields = {"current_period_end": _period_end(sub), "cancel_at_period_end": 1 if cape else 0}
    st = sub.get("status")
    if st in ("past_due", "unpaid"):  # 終わる予定でも、払うまでは使えない
        fields.update(sub_status="past_due", past_due_since=u["past_due_since"] or time.time())
    elif cape:
        fields["sub_status"] = "canceling"
    elif st in ("active", "trialing"):
        fields["sub_status"] = st
        if st == "active" and (db.enrollment(u["id"]) or {}).get("state") == "ready":  # 1/1 に無料期間が終わって始まった
            db.update_enrollment(u["id"], state="started")
    plan, hq, plan_price = _plan_of(_items(sub))
    if plan:
        fields.update(plan=plan, hq=1 if hq and plan in quota.HQ_OPTION["plans"] else 0, stripe_price_plan=plan_price)
    db.update_user(u["id"], **fields)
    db.audit(None, "billing.subscription_updated", f"user:{u['id']}",
             json.dumps({"status": fields.get("sub_status"), "plan": fields.get("plan"), "hq": fields.get("hq")}))
    if fields.get("sub_status") == "canceling" and u["sub_status"] != "canceling":
        discord.usage(f"解約処理中: {discord.who(u)}")


def _on_sub_deleted(sub, withdraw):
    from . import enroll
    u = _find_user(sub.get("id"))
    if not u or u["status"] != "active":  # 本人の退会で解約したときは済んでいる
        return
    if enroll.on_sub_deleted(u):
        return
    reason = "past_due_expired" if u["past_due_since"] else "sub_ended"
    left = db.ticket_balance(u["id"])
    if left > 0:  # チケットだけの人に戻す（無料の枠は付け直さない）
        now = time.time()
        db.update_user(u["id"], plan="free", hq=0, launch_price=0, sub_status=None, stripe_subscription_id=None,
                       stripe_price_plan=None, cancel_at_period_end=0, current_period_end=None, past_due_since=None,
                       pending_plan=None, pending_hq=None, trial_ends_at=min(u["trial_ends_at"] or now - 1, now - 1))
        db.audit(None, "billing.subscription_ended_to_ticket", f"user:{u['id']}", json.dumps({"reason": reason, "tickets": left}))
        discord.usage(f"契約が終わりチケットだけに: {discord.who(u)}（残り{left}枚）")
        notify.push_user("sub_ended", db.get_user(u["id"]), text=(
            f"月額プランが終わりました。有効なチケットが{left}枚残っているので、このままチケットで使えます。"))
        return
    db.audit(None, "billing.subscription_deleted", f"user:{u['id']}", json.dumps({"reason": reason}))
    withdraw(u, reason, cancel=False)


def _on_payment_failed(inv, _withdraw):
    u = _find_user(_invoice_sub(inv))
    if not u:
        return
    # 通知の中身は失敗した時点のもので、届く順番も決まっていない。いまの請求書が支払い済み・取り消し済みなら未払いにしない
    if inv.get("id") and _api() and _d(stripe.Invoice.retrieve(inv["id"])).get("status") in ("paid", "void"):
        log.info("billing 支払い失敗の古い通知（いまは支払い済み） user=%s", u["id"])
        return
    db.update_user(u["id"], sub_status="past_due", past_due_since=u["past_due_since"] or time.time())
    db.audit(None, "billing.payment_failed", f"user:{u['id']}", None)
    notify.push_user("payment_failed", db.get_user(u["id"]))
    discord.usage(f"お支払い失敗（猶予7日・利用停止）: {discord.who(u)}")


def _on_paid(inv, _withdraw):
    u = _find_user(_invoice_sub(inv))
    if not u:
        return
    fields = {"past_due_since": None}
    if u["sub_status"] == "past_due":  # 猶予が切れたあとに払った人は、解約処理中（次の更新日の前日まで使える）
        fields["sub_status"] = "canceling" if u["cancel_at_period_end"] else "active"
    # 下位変更・高画質外しの予約は更新時（subscription_cycle）に適用
    if inv.get("billing_reason") == "subscription_cycle" and (u["pending_plan"] or u["pending_hq"] is not None):
        fields.update(_apply_pending(u))
    db.update_user(u["id"], **fields)
    db.audit(None, "billing.invoice_paid", f"user:{u['id']}",
             json.dumps({"reason": inv.get("billing_reason"), "plan": fields.get("plan"), "hq": fields.get("hq")}))
    if u["sub_status"] == "past_due":
        discord.usage(f"お支払い確認（利用再開）: {discord.who(u)}")


def _apply_pending(u):
    plan = u["pending_plan"] or u["plan"]
    hq = (bool(u["hq"]) if u["pending_hq"] is None else bool(u["pending_hq"])) and plan in quota.HQ_OPTION["plans"]
    ids = price_ids()
    target = price_for(u, plan)
    if _api() and u["stripe_subscription_id"]:
        sub = _d(stripe.Subscription.retrieve(u["stripe_subscription_id"]))
        items = []
        for it in _items(sub):
            pid = (it.get("price") or {}).get("id")
            if pid == ids["hq"]:
                if not hq:
                    items.append({"id": it["id"], "deleted": True})
            elif pid != target:
                items.append({"id": it["id"], "price": target})
        if items:
            stripe.Subscription.modify(u["stripe_subscription_id"], items=items, proration_behavior="none")
    else:
        _skip("apply_pending", u)
    discord.usage(f"プラン変更（更新日に適用）: {discord.who(u)} → {plan}{'+高画質' if hq else ''}")
    return {"plan": plan, "hq": 1 if hq else 0, "stripe_price_plan": target or None,
            "pending_plan": None, "pending_hq": None}


HANDLERS = {
    "checkout.session.completed": _on_checkout,
    "customer.subscription.updated": _on_sub_updated,
    "customer.subscription.deleted": _on_sub_deleted,
    "invoice.payment_failed": _on_payment_failed,
    "invoice.paid": _on_paid,
}
