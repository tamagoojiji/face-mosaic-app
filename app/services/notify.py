"""LINE 通知4種（Messaging API の push）。DESIGN 3節「LINE通知の一覧」。

送れないとき（その人の番号の公式 LINE が未設定・line_user_id なし・通知 OFF）は送らずに notify(skip) を1行ログに出す。
送れない人にも同じ内容がホームの一覧に出る（選択待ち・放置の警告・失敗の理由・完成）。
"""

import http.client
import json
import logging
import urllib.error
import urllib.request

from .. import config, db
from . import quota

log = logging.getLogger("uvicorn.error")
PUSH_URL = "https://api.line.me/v2/bot/message/push"


# 1人あたり月の上限（line_monthly_cap）の対象。これ以外（契約・支払い・登録）は上限に達していても送る
CAPPED = ("ready", "done", "failed", "idle")
# retry_key つきで送って失敗したときの返り値
RETRY = "retry"  # 通信の失敗・LINE 側の一時的な失敗（同じキーで送り直してよい）
REJECTED = "rejected"  # LINE に断られた（送り直しても同じ）


def _link(path):
    if not config.APP_BASE_URL:
        return ""
    return f"\n{config.APP_BASE_URL}{path}?openExternalBrowser=1"


def message(kind, job, reason=None, text=None, link=None):
    if kind in ("plan_changed", "cancel_requested", "cancel_resumed", "subscribed", "sub_ended", "ticket"):
        return text + _link(link or ("/plans" if kind == "ticket" else "/settings"))
    if kind == "enroll":  # 年内無料の人のカード登録・変更・取りやめ
        return text + _link("/start")
    if kind == "registered":  # 無料の期間が無い・終わっている人だけ link="/plans"
        return text + _link(link or "/home")
    if kind == "withdrawn":  # 退会後は開ける画面がないのでリンクなし
        return text
    if kind == "payment_failed":
        return "お支払いが確認できません。7日以内にカード情報を更新してください。" + _link("/settings")
    jid = job["id"]
    if kind == "ready":
        return "選択の準備ができました。残したい顔をタップしてください。" + _link(f"/pick/{jid}")
    if kind == "done":
        return f"できました。{quota.output_days():g}日間はいつでも保存できます。" + _link(f"/done/{jid}")
    if kind == "idle":
        page = "pick" if job["status"] == "awaiting_pick" else "review"
        left = quota.idle_delete_hours() - quota.idle_warn_hours()
        return f"まだ選択が残っています。あと{left:g}時間で動画を削除します。" + _link(f"/{page}/{jid}")
    if kind == "failed":
        refunded = job.get("_refunded") or ""  # quota.refund_video が返す文（分数／チケットの枚数）
        return f"処理できませんでした（{reason or '理由不明'}）。{refunded}" + _link("/home")
    raise ValueError(kind)


def push(kind, job, reason=None):
    """kind: ready（①選択の準備）| done（②できました）| failed（③処理できなかった）| idle（④1時間選択なし）"""
    return push_user(kind, db.get_user(job.get("user_id")), job, reason)


def _failure(e):
    if isinstance(e, urllib.error.HTTPError):
        try:
            if e.code == 429 and b"monthly limit" in e.read():  # 公式 LINE の月の送信数の上限。待っても送れない
                return REJECTED
        except Exception:  # 理由を読み取れなければ、一時的な失敗として扱う
            pass
        return RETRY if e.code == 429 or e.code >= 500 else REJECTED
    return RETRY if isinstance(e, (OSError, http.client.HTTPException)) else REJECTED  # 時間切れ・切断は OSError


def push_user(kind, user, job=None, reason=None, text=None, link=None, retry_key=None):
    """利用者に直接送る（payment_failed・plan_changed・cancel_requested・cancel_resumed・withdrawn・subscribed・registered はジョブなし。payment_failed 以外は本文を text で渡す）。
    送れたら True・送らない人は False。retry_key（UUID）を渡すと X-Line-Retry-Key を付け、失敗を RETRY / REJECTED で返す。"""
    jid = job["id"] if job else "-"
    uid = user["id"] if user else (job or {}).get("user_id")
    skip = None
    if kind == "done" and quota.setting("notify_done") != "1":
        skip = "完成通知OFF"
    elif not user or not user.get("line_user_id"):
        skip = "line_user_idなし"
    elif not (ch := db.channel(user.get("line_channel_no"))) or not ch.get("access_token"):
        skip = f"公式LINE未設定(no={user.get('line_channel_no')})"
    elif not user.get("notify"):
        skip = "通知OFF"
    elif user.get("status") != "active":
        skip = "利用者が無効"
    if skip:
        log.info("notify(skip) kind=%s job=%s user=%s reason=%s", kind, jid, uid, skip)
        return False
    month = quota.day_of()[:7]
    if not db.take_line_slot(user["id"], month, quota.line_cap() if kind in CAPPED else None):
        log.info("notify(skip) kind=%s job=%s user=%s reason=今月の上限", kind, jid, uid)  # 画面で分かるようにしてある
        return False
    body = json.dumps({"to": user["line_user_id"],
                       "messages": [{"type": "text", "text": message(kind, job, reason, text, link)}]}).encode()
    req = urllib.request.Request(PUSH_URL, data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + ch["access_token"],
        **({"X-Line-Retry-Key": retry_key} if retry_key else {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            log.info("notify(sent) kind=%s job=%s user=%s status=%s", kind, jid, user["id"], r.status)
        return True
    except Exception as e:  # 通知の失敗で処理は止めない（画面にも同じ内容が出る）
        if retry_key and getattr(e, "code", None) == 409:  # 前の回に LINE が受け付けていた（応答だけ届かなかった）
            log.info("notify(sent) kind=%s job=%s user=%s status=409（受付済み）", kind, jid, user["id"])
            return True
        db.release_line_slot(user["id"], month)
        log.warning("notify 失敗 kind=%s job=%s: %s %s", kind, jid, type(e).__name__, getattr(e, "code", ""))
        return _failure(e) if retry_key else False


# ---------------------------------------------------------------- 受付用公式 LINE の返信（replyToken・無料）

REPLY_URL = "https://api.line.me/v2/bot/message/reply"
RECEPTION_ASSIGNED = ("あなたは{name}（{no}番）です。\n\n①通知を受け取る公式アカウントを友だち追加\n{add_url}\n\n"
                      "②アプリに登録（LINEでログイン）\n{app_url}")
RECEPTION_FULL = "ただいま新しい登録の受付を停止しています（満員）。空きが出たらお知らせします。"


def reception_text(ch):
    """割り当てた番号の案内（ch=その番号の line_channels 行）。"""
    return RECEPTION_ASSIGNED.format(name=ch["name"], no=ch["no"], add_url="https://line.me/R/ti/p/" + (ch["basic_id"] or ""),
                                     app_url=_link("/").strip())


def reply(token, reply_token, text):
    """Webhook の応答（受付用）。token=受付用のチャネルアクセストークン。"""
    if not token or not reply_token:
        log.info("line reply(skip) reason=%s", "replyTokenなし" if token else "受付用のトークン未設定")
        return False
    body = json.dumps({"replyToken": reply_token, "messages": [{"type": "text", "text": text}]}).encode()
    req = urllib.request.Request(REPLY_URL, data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            log.info("line reply(sent) status=%s", r.status)
        return True
    except Exception as e:
        log.warning("line reply 失敗: %s", type(e).__name__)
        return False
