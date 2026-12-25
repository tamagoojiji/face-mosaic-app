"""顔モザイク Web版 試験版（写真1枚モード・動画モード・合言葉／LINE ログイン・プランと上限）。"""

import asyncio
import base64
import datetime
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import statistics
import threading
import time
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager

import stripe
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from itsdangerous import BadSignature, URLSafeTimedSerializer

from worker.engine import photo
from worker.engine import video as vengine
from worker.run import paths as vpaths

from . import config, db
from .services import billing, discord, enroll, monitor, notify, quota, retention, review

log = logging.getLogger("uvicorn.error")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(ROOT, "web")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,24}$")
WORK_LOCK = threading.Lock()  # 検出・書き出しは1件ずつ


def job_dir(job_id):
    return os.path.join(config.DATA_DIR, "jobs", job_id)


PERIODIC = (retention.cleanup_expired, retention.cleanup_report_images, retention.notify_idle, monitor.check_worker, monitor.check_disk,
            monitor.daily_summary, monitor.check_past_due)


async def retention_loop():
    while True:
        for fn in PERIODIC:
            try:
                await asyncio.to_thread(fn)
            except Exception as e:  # 定期処理は止めない
                log.warning("定期処理 %s 失敗: %s", fn.__name__, e)
        await asyncio.sleep(600)


async def review_loop():
    """アダルトの疑いで止めたものの ⭕❌ を 20 秒ごとに読む（services/review.py）。"""
    while True:
        try:
            await asyncio.to_thread(review.poll)
        except Exception as e:  # 定期処理は止めない
            log.warning("review.poll 失敗: %s", e)
        await asyncio.sleep(20)


async def enroll_loop():
    """年内無料の人: 1/1 のチケット自動購入・事前の知らせ・契約の突き合わせ（1分ごと。することが無ければ何もしない）。"""
    while True:
        for fn in (enroll.charge_due, enroll.send_notices, enroll.sweep_orphan_subs, enroll.retry_forget_cards,
                   billing.retry_cancels):
            try:
                await asyncio.to_thread(fn)
            except Exception as e:  # 定期処理は止めない
                log.warning("年内無料の定期処理 %s 失敗: %s", fn.__name__, type(e).__name__)
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(_app):
    db.init()
    enroll.adopt_early_signups()
    if config.LINE_MOCK_BLOCKED:
        log.error("LINE_MOCK=1 は公開 URL（https）では使えないため無効にしました。.env から LINE_MOCK を消してください")
    if config.AUTH_MODE_REQUESTED == "line" and config.AUTH_MODE != "line":
        log.warning("AUTH_MODE=line ですが LINE_LOGIN_CHANNEL_ID / LINE_LOGIN_CHANNEL_SECRET が未設定のため、合言葉（passcode）で動きます")
    log.info("認証モード: %s%s", config.AUTH_MODE, "（LINE_MOCK）" if config.AUTH_MODE == "line" and config.LINE_MOCK else "")
    if not config.SESSION_SECRET:
        log.warning("SESSION_SECRET が未設定のため、ログインできません")
    elif config.AUTH_MODE == "passcode" and not config.APP_PASSCODE:
        log.warning("APP_PASSCODE が未設定のため、合言葉で入れません")
    tasks = [asyncio.create_task(retention_loop()), asyncio.create_task(review_loop()), asyncio.create_task(enroll_loop())]
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
class _RevalidatedStatic(StaticFiles):
    """反映直後に古い CSS/JS が残らないよう、毎回 ETag で確認させる（変わっていなければ 304）。"""

    async def get_response(self, path, scope):
        res = await super().get_response(path, scope)
        res.headers["Cache-Control"] = "no-cache"
        return res


app.mount("/static", _RevalidatedStatic(directory=os.path.join(WEB, "static")), name="static")


# ---------------------------------------------------------------- 認証

def _serializer():
    return URLSafeTimedSerializer(config.SESSION_SECRET, salt="fm-session")


def _session(request):
    token = request.cookies.get(config.COOKIE_NAME)
    if not token or not config.SESSION_SECRET:
        return None
    try:
        return _serializer().loads(token, max_age=config.SESSION_DAYS * 86400)
    except BadSignature:
        return None


def _device_user(owner):
    """passcode モード: 端末 Cookie ごとに1人（ゲスト・試験中は動画B相当）。"""
    u = db.user_by("device_id", owner)
    if u:
        return u
    try:
        u = db.create_user(device_id=owner, display_name="ゲスト", plan=db.PASSCODE_PLAN)
    except sqlite3.IntegrityError:
        return db.user_by("device_id", owner)
    discord.usage(f"新規登録（合言葉）: {discord.who(u)}")
    return u


def current_user(request: Request):
    if hasattr(request.state, "user"):
        return request.state.user
    u, s = None, _session(request)
    if isinstance(s, dict):
        if config.AUTH_MODE == "line" and s.get("uid"):
            u = db.get_user(s["uid"])
        elif config.AUTH_MODE == "passcode" and "t" in s and getattr(request.state, "owner", None):
            u = _device_user(request.state.owner)
    if u and u["status"] != "active":
        u = None
    request.state.user = u
    return u


def authed(request: Request) -> bool:
    return current_user(request) is not None


def _owner_serializer():
    return URLSafeTimedSerializer(config.SESSION_SECRET, salt="fm-owner")


@app.middleware("http")
async def owner_cookie(request: Request, call_next):
    """初回アクセスで端末ごとの owner_id を発行（署名付き Cookie・1年）。"""
    if request.url.path in ("/stripe/webhook", "/line/webhook"):  # 外部からの通知にはセッションも Cookie も要らない
        return await call_next(request)
    owner, fresh = None, False
    if config.SESSION_SECRET:
        token = request.cookies.get(config.OWNER_COOKIE)
        if token:
            try:
                owner = _owner_serializer().loads(token, max_age=config.OWNER_DAYS * 86400)
            except BadSignature:
                owner = None
        if not owner:
            owner, fresh = secrets.token_urlsafe(16), True
    request.state.owner = owner
    res = await call_next(request)
    if fresh:
        res.set_cookie(config.OWNER_COOKIE, _owner_serializer().dumps(owner),
                       max_age=config.OWNER_DAYS * 86400, httponly=True, samesite="lax",
                       secure=request.url.scheme == "https", path="/")
    return res


def require_api(request: Request):
    u = current_user(request)
    if not u:
        raise HTTPException(401, "ログインし直してください" if config.AUTH_MODE == "line" else "合言葉を入れ直してください")
    return u


def _set_session(request, res, payload):
    res.set_cookie(config.COOKIE_NAME, _serializer().dumps(payload),
                   max_age=config.SESSION_DAYS * 86400, httponly=True, samesite="lax",
                   secure=request.url.scheme == "https", path="/")


def page(name):
    return FileResponse(os.path.join(WEB, name), headers={"Cache-Control": "no-store"})


@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    return PlainTextResponse("ok")


@app.exception_handler(Exception)
async def on_error(request: Request, exc: Exception):
    discord.alert(f"アプリのエラー {request.method} {request.url.path}\n{discord.explain(exc)}")
    return JSONResponse({"detail": "サーバーでエラーが起きました。時間をおいてもう一度お試しください"}, status_code=500)


@app.api_route("/", methods=["GET", "HEAD"])
def entrance(request: Request):
    if authed(request):
        return RedirectResponse("/home", status_code=302)
    return page("login.html" if config.AUTH_MODE == "line" else "index.html")


@app.post("/login")
async def login(request: Request, passcode: str = Form("")):
    if config.AUTH_MODE != "passcode":
        raise HTTPException(404, "見つかりません")
    ok = bool(config.APP_PASSCODE and config.SESSION_SECRET) and hmac.compare_digest(
        passcode.strip().encode(), config.APP_PASSCODE.encode())
    if not ok:
        await asyncio.sleep(1.0)  # 総当たりを遅くする
        return RedirectResponse("/?e=1", status_code=303)
    res = RedirectResponse("/home", status_code=303)
    _set_session(request, res, {"t": int(time.time())})
    return res


# ---------------------------------------------------------------- LINE ログイン（Web・OpenID Connect）

LINE_AUTH_URL = "https://access.line.me/oauth2/v2.1/authorize"
LINE_TOKEN_URL = "https://api.line.me/oauth2/v2.1/token"
LINE_VERIFY_URL = "https://api.line.me/oauth2/v2.1/verify"
STATE_COOKIE = "fm_line_state"
LINE_UID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _state_serializer():
    return URLSafeTimedSerializer(config.SESSION_SECRET, salt="fm-line-state")


def _redirect_uri(request):
    return (config.APP_BASE_URL or str(request.base_url).rstrip("/")) + "/auth/line/callback"


def _require_line(mock=None):
    if config.AUTH_MODE != "line" or (mock is not None and config.LINE_MOCK != mock):
        raise HTTPException(404, "見つかりません")


def _form_post(url, fields):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


LINE_FRIENDSHIP_URL = "https://api.line.me/friendship/v1/status"


def fetch_friend_flag(access_token):
    """公式アカウントと友だちか（True/False）。取れないとき（通信・ボット未リンクなど）は None。"""
    req = urllib.request.Request(LINE_FRIENDSHIP_URL, headers={"Authorization": "Bearer " + access_token})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return bool(json.load(r)["friendFlag"])
    except Exception as e:
        log.warning("LINE 友だち状態の取得に失敗: %s", type(e).__name__)
        return None


def _line_exchange(code, nonce, redirect_uri):
    """認可コード → ID トークン → 検証 → 友だち状態。返すのは userId・表示名・友だちか（アクセストークンは保存しない）。"""
    tok = _form_post(LINE_TOKEN_URL, {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                                      "client_id": config.LINE_LOGIN_CHANNEL_ID,
                                      "client_secret": config.LINE_LOGIN_CHANNEL_SECRET})
    v = _form_post(LINE_VERIFY_URL, {"id_token": tok["id_token"], "client_id": config.LINE_LOGIN_CHANNEL_ID,
                                     "nonce": nonce})
    return v["sub"], v.get("name") or "LINEユーザー", fetch_friend_flag(tok["access_token"])


def _card_text(u):
    """年内無料でカードがまだの人への文（登録の通知と、友だち追加への返事で同じ文）。"""
    return ("登録ありがとうございます。1月からの使い方を選んでカードを登録すると、"
            f"{billing._md(db.enrollment(u['id'])['start_at'] - 1)}まで無料で使えます。")


def _notify_registered(u, back=False):
    """登録・再登録の LINE（友だち追加していない人は LINE API がエラー → push 側で warning だけ）。"""
    if quota.campaign_active():
        what = f"写真{quota.setting('campaign_images')}枚・3分までの動画{quota.setting('campaign_videos')}本"
    else:
        what = f"写真{quota.PLANS['free']['images']}枚と3分までの動画1本まで"
    kw = {"text": f"登録ありがとうございます。{billing._md(u['trial_ends_at'] - 1)}まで無料で試せます（{what}）。"}
    if quota.is_tester(u) and u.get("tester_until"):  # 新規登録でテスターになった人
        kw = {"text": f"登録ありがとうございます。{billing._md(u['tester_until'] - 1)}までテスターとして、"
                      "写真・動画の枚数と本数の上限なく使えます（動画は1本3分まで）。"
                      "気になったことは 設定 →「問題を報告する」から教えてください。"}
    if quota.needs_card(u):  # 年内無料の対象: 選択とカード登録が終わるまで使えない
        kw = {"text": _card_text(u), "link": "/start"}
    elif u.get("trial_ends_at") and u["trial_ends_at"] <= time.time():  # 1/1 からの登録・無料の期間が終わったあとの再登録
        kw = {"text": ("おかえりなさい。" if back else "登録ありがとうございます。") + "プランかチケットを選ぶと使えます。", "link": "/plans"}
    # ログインの画面遷移を LINE API の応答で待たせない
    threading.Thread(target=notify.push_user, args=("registered", u), kwargs=kw, daemon=True).start()


def reactivate_user(u, name):
    """退会後の再登録。お試しは LINE アカウントごとに1回だけなので trial_ends_at は付け直さない
    （前回が NULL のときだけ初回登録日＋7日。過去なら期限切れ＝プランを選ぶまで使えない）。
    1/1 からの登録し直しは、前回の残りがあっても無料では使えない。"""
    now = time.time()
    trial = u["trial_ends_at"] or quota.trial_end(u["created_at"] or now)
    if now >= quota.day_start_ts(quota.PAID_FROM):
        trial = min(trial, now)
    cols = {} if u.get("line_channel_no") is not None else {"line_channel_no": db.assign(u["line_user_id"])}
    cols.update(status="active", display_name=name, plan="free", hq=0, notify=1, ig_asked_at=None, agreed_at=None,
                trial_ends_at=trial)
    start = quota.enroll_window(now)
    if start and quota.setting("signup_free_rejoin") == "1" and u["role"] != "admin":  # 年内無料は登録し直しも新規と同じ
        db.start_enrollment(u["id"], start, **cols)
    else:
        db.update_user(u["id"], **cols)
    u = db.get_user(u["id"])
    discord.usage(f"新規登録（退会後の再登録）: {discord.who(u)}")
    _notify_registered(u, back=True)
    return u


def _login_line_user(request, line_user_id, name, friend=None):
    u = db.user_by("line_user_id", line_user_id)
    if not u:
        # 公式 LINE の番号: 受付で割り当て済みならそれ・無ければ空きを見るだけ（記録は募集枠を通ってから）
        a = db.assignment(line_user_id)
        rc = db.reception_channel()
        if not a and rc:  # 受付 LINE を通っていない人は登録させず、受付へ案内する（定員は受付の時点で数える）
            discord.usage(f"受付前の新規ログインを受付 LINE へ案内: {name}")
            return RedirectResponse("/?" + urllib.parse.urlencode({"e": "reception", "r": rc["basic_id"] or ""}),
                                    status_code=303)
        if not a and db.pick_channel() is None and any(c["kind"] == "notify" for c in db.channels()):
            discord.usage(f"満員のため新規ログインを断りました: {name}")
            return RedirectResponse("/?e=closed", status_code=303)
        if not db.take_signup_slot():
            discord.usage(f"登録の受付停止中に新規ログイン: {name}")
            return RedirectResponse("/?e=closed", status_code=303)
        no = db.assign(line_user_id)
        cols = {}
        # 年内無料（signup_free_until）が入っている間はそちらが優先。過ぎたら通常登録。1/1 からは設定に関係なく無料の期間を付けない
        now = time.time()  # 判定と登録日時を同じ時刻でそろえる（途中で 1/1 をまたいでも食い違わない）
        free_start = quota.enroll_window(now)
        paid = now >= quota.day_start_ts(quota.PAID_FROM)
        days = 0 if paid or (quota.setting("signup_free_until") or "").strip() else quota.signup_tester_days()
        if days > 0:
            last = datetime.datetime.fromtimestamp(now, quota.JST).date() + datetime.timedelta(days=days - 1)
            cols = {"role": "tester", "tester_until": quota.tester_until_ts(last.isoformat())}
        tester = bool(cols)
        if a and a["channel_no"] == no:  # 登録前にその番号を follow 済み（Webhook で記録）
            cols.update(line_friend=a["friend"], notify=a["friend"])
        elif no is not None and no != 1:  # ①以外の友だち状態は、その番号の Webhook（follow）で付くまで 0
            cols["line_friend"] = 0
        try:
            u = db.create_user(line_user_id=line_user_id, display_name=name, line_channel_no=no, created_at=now,
                               trial_ends_at=quota.trial_end(now), enroll_start=free_start, **cols)
            if free_start:
                discord.usage(f"新規登録（年内無料・カード登録待ち）: {discord.who(u)}")
            elif tester:
                discord.usage(f"新規登録（テスター・{last.month}/{last.day}まで）: {discord.who(u)}")
            else:
                discord.usage(f"新規登録: {discord.who(u)}")
            _notify_registered(u)
        except sqlite3.IntegrityError:
            u = db.user_by("line_user_id", line_user_id)
    elif u["status"] == "withdrawn":  # 退会後の再登録: 初回と同じ流れ（お試しは付け直さない）
        u = reactivate_user(u, name)
    elif u["status"] != "active":
        return RedirectResponse("/?e=stopped", status_code=303)
    elif name and name != u["display_name"]:
        db.update_user(u["id"], display_name=name)
    if friend is not None and u.get("line_channel_no") == 1:  # ①の友だち状態（ログインチャネルに紐づくのは①だけ）
        db.update_user(u["id"], line_friend=1 if friend else 0)
    res = RedirectResponse("/home", status_code=303)
    _set_session(request, res, {"uid": u["id"]})
    log.info("login line user=%s", u["id"])
    return res


@app.get("/auth/line/start")
def line_start(request: Request):
    _require_line()
    if config.LINE_MOCK:
        return RedirectResponse("/auth/line/mock", status_code=302)
    state, nonce = secrets.token_urlsafe(16), secrets.token_urlsafe(16)
    q = urllib.parse.urlencode({"response_type": "code", "client_id": config.LINE_LOGIN_CHANNEL_ID,
                                "redirect_uri": _redirect_uri(request), "state": state,
                                "scope": "profile openid", "nonce": nonce})
    # 友だち追加の誘導（bot_prompt）は付けない: ログインチャネルに紐づくのは①だけのため、番号ごとの公式 LINE は受付用で案内する
    res = RedirectResponse(LINE_AUTH_URL + "?" + q, status_code=302)
    res.set_cookie(STATE_COOKIE, _state_serializer().dumps({"s": state, "n": nonce}), max_age=600, httponly=True,
                   samesite="lax", secure=request.url.scheme == "https", path="/auth/line")
    return res


@app.get("/auth/line/callback")
async def line_callback(request: Request, code: str = "", state: str = "", error: str = "",
                        friendship_status_changed: str = ""):
    _require_line(mock=False)
    try:
        st = _state_serializer().loads(request.cookies.get(STATE_COOKIE, ""), max_age=600)
    except BadSignature:
        st = None
    if error or not code or not st or not hmac.compare_digest(str(st.get("s", "")), state):
        return RedirectResponse("/?e=line", status_code=303)
    try:
        sub, name, friend = await asyncio.to_thread(_line_exchange, code, st["n"], _redirect_uri(request))
    except Exception as e:
        detail = ""
        if isinstance(e, urllib.error.HTTPError):  # LINE の応答本文（error/error_description のみ・秘密値は含まない）
            try:
                detail = " " + e.read().decode()[:300]
            except Exception:
                pass
        log.warning("LINE ログイン失敗: %s%s", type(e).__name__, detail)
        return RedirectResponse("/?e=line", status_code=303)
    if friend is None and friendship_status_changed == "true":  # ログインの画面で友だち追加した
        friend = True
    res = _login_line_user(request, sub, name, friend)
    res.delete_cookie(STATE_COOKIE, path="/auth/line")
    return res


@app.get("/auth/line/mock")
def line_mock_page(request: Request):
    _require_line(mock=True)
    return page("mock_login.html")


@app.post("/auth/line/mock")
def line_mock_login(request: Request, user_id: str = Form(""), name: str = Form("")):
    _require_line(mock=True)
    user_id = user_id.strip()
    if not LINE_UID_RE.match(user_id):
        return RedirectResponse("/auth/line/mock?e=1", status_code=303)
    return _login_line_user(request, user_id, name.strip()[:40] or "テスト利用者")


def _guarded(request, name, onboarding=True, card=True):
    """card=False は、カードの登録がまだの人（年内無料）でも開ける画面。"""
    u = current_user(request)
    if not u:
        return RedirectResponse("/", status_code=302)
    if config.AUTH_MODE == "line" and onboarding:  # 初回: Instagram 名（任意）→ 同意 → ホーム
        if not u["ig_asked_at"]:
            return RedirectResponse("/welcome", status_code=302)
        if not u["agreed_at"]:
            return RedirectResponse("/agree", status_code=302)
        if card and quota.needs_card(u):
            return RedirectResponse("/start", status_code=302)
    return page(name)


@app.get("/welcome")
def welcome_page(request: Request):
    if config.AUTH_MODE != "line":
        return RedirectResponse("/settings", status_code=302)
    return _guarded(request, "welcome.html", onboarding=False)


@app.get("/agree")
def agree_page(request: Request):
    if config.AUTH_MODE != "line":
        return RedirectResponse("/home", status_code=302)
    return _guarded(request, "agree.html", onboarding=False)


@app.get("/start")
def start_page(request: Request):
    """年内無料の人: 1/1 からの使い方の選択・最終確認・カード登録・変更・取りやめ。"""
    u = current_user(request)
    if u and not db.enrollment(u["id"]):
        return RedirectResponse("/plans", status_code=302)
    return _guarded(request, "start.html", card=False)


@app.get("/plans")
def plans_page(request: Request):
    return _guarded(request, "plans.html")


@app.get("/report")
def report_page(request: Request):
    return _guarded(request, "report.html", card=False)


@app.get("/settings")
def settings_page(request: Request):
    return _guarded(request, "settings.html", card=False)


@app.get("/withdraw")
def withdraw_page(request: Request):
    return _guarded(request, "withdraw.html", card=False)


@app.get("/withdrawn")
def withdrawn_page():
    return page("withdrawn.html")


LEGAL_PAGES = ("terms", "privacy", "tokushoho")


def _render(path):
    """規約・説明書の {{ticket_days}}（チケットの有効日数）を quota の値に置き換えて出す。"""
    if not os.path.isfile(path):
        raise HTTPException(404, "見つかりません")
    with open(path, encoding="utf-8") as f:
        html = f.read().replace("{{ticket_days}}", str(quota.TICKET_VALID_DAYS))
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.get("/legal/{name}")
def legal_page(name: str):
    """利用規約・プライバシーポリシー・特商法表記（ログイン不要・公開）。"""
    if name not in LEGAL_PAGES:
        raise HTTPException(404, "見つかりません")
    return _render(os.path.join(WEB, "legal", name + ".html"))


# 紹介ページのいちばん大きいボタンの行き先と文字。変えるときはここだけ
ABOUT_SIGNUP = ("/", "登録する")


@app.api_route("/about", methods=["GET", "HEAD"])
def about_page():
    """紹介ページ（ログイン不要・検索には出さない）。"""
    html = _render(os.path.join(WEB, "about.html")).body.decode()
    url, label = ABOUT_SIGNUP
    return HTMLResponse(html.replace("{{signup_url}}", url).replace("{{signup_label}}", label),
                        headers={"Cache-Control": "no-cache"})


MANUAL = os.path.join(ROOT, "docs", "manual")


@app.get("/manual/img/{name}")
def manual_img(name: str):
    """説明書の画像（ログイン不要）。"""
    if not re.fullmatch(r"[0-9a-z-]+\.(png|mp4)", name) or not os.path.isfile(os.path.join(MANUAL, "img", name)):
        raise HTTPException(404, "見つかりません")
    return FileResponse(os.path.join(MANUAL, "img", name), headers={"Cache-Control": "no-cache"})


@app.get("/manual/{name}")
def manual_page(name: str):
    """取扱説明書（overview 全体・photo 写真・video 動画）と登録の手順（register・年内無料の期間用）、テスター向けお知らせ。ログイン不要。"""
    name = name.removesuffix(".html")
    if name in ("quick", "guide"):  # 旧説明書。ファイルは戻すときのために残してある
        return RedirectResponse("/manual/overview", status_code=302)
    if name not in ("overview", "photo", "video", "register", "update-2026-11-05"):
        raise HTTPException(404, "見つかりません")
    return _render(os.path.join(MANUAL, name + ".html"))


@app.get("/home")
def home(request: Request):
    return _guarded(request, "home.html")


@app.get("/upload")
def upload_page(request: Request):
    return _guarded(request, "upload.html")


def _is_video(request, job_id):
    if not JOB_ID_RE.match(job_id):
        return False
    j = db.get_job(job_id)
    return bool(j and j["kind"] == "video")


@app.get("/pick/{job_id}")
def pick_page(request: Request, job_id: str):
    return _guarded(request, "vpick.html" if _is_video(request, job_id) else "pick.html")


@app.get("/done/{job_id}")
def done_page(request: Request, job_id: str):
    return _guarded(request, "vdone.html" if _is_video(request, job_id) else "done.html")


@app.get("/review/{job_id}")
def review_page(request: Request, job_id: str):
    return _guarded(request, "vreview.html")


@app.get("/status/{job_id}")
def status_page(request: Request, job_id: str):
    return _guarded(request, "vstatus.html")


# ---------------------------------------------------------------- API

def _load(request, job_id):
    if not JOB_ID_RE.match(job_id):
        raise HTTPException(404, "見つかりません")
    j = db.get_job(job_id)
    u = current_user(request)
    if not j or not u:
        raise HTTPException(404, "見つかりません")
    if j["user_id"] is None:  # 持ち主が記録される前の旧行は passcode モードだけ期限まで従来どおり
        if config.AUTH_MODE != "passcode":
            raise HTTPException(404, "見つかりません")
    elif j["user_id"] != u["id"]:  # 他の人のものは存在しない扱い
        raise HTTPException(404, "見つかりません")
    return j


def _faces(job_id):
    p = os.path.join(job_dir(job_id), "faces.json")
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def _eff_status(j, now):
    """期限を過ぎたものは、削除処理（10分おき）を待たずに削除済みとして扱う。"""
    st = j["status"]
    if st == "done":
        return "deleted" if j["out_expires_at"] is not None and j["out_expires_at"] <= now else st
    if st not in ("deleted", "queued_export", "exporting") and j["expires_at"] is not None and j["expires_at"] <= now:
        return "deleted"
    return st


def _keep_fields(j, st, now, source_exists):
    """完成後の2段の期限: 選び直し（元データがある間）と保存（完成品）。"""
    can = st == "done" and j["src_expires_at"] is not None and j["src_expires_at"] > now and source_exists
    return {"can_repick": can, "src_expires_at": j["src_expires_at"] if can else None,
            "out_expires_at": j["out_expires_at"] if st == "done" else None}


def _public(j, with_faces=False):
    if j["kind"] == "video":
        return _public_video(j, detail=with_faces)
    now = time.time()
    st = _eff_status(j, now)
    d = {"id": j["id"], "status": st, "width": j["width"], "height": j["height"],
         "style": j["mosaic_style"] or "pixel", "keep": json.loads(j["keep"] or "[]"),
         "blur": json.loads(j["blur"] or "[]"), "error": j["error"],
         "expires_at": j["expires_at"], "created_at": j["created_at"], "now": now,
         "has_out": st == "done" and bool(j["out_path"] and os.path.exists(j["out_path"]))}
    d.update(_keep_fields(j, st, now, bool(j["src_path"] and os.path.exists(j["src_path"]))))
    if with_faces:
        d["faces"] = _faces(j["id"])
        d["min_conf"] = photo.MIN_CONF
    return d


NO_STORE = {"Cache-Control": "no-store"}


@app.get("/api/jobs")
def list_jobs(request: Request):
    u = require_api(request)
    return JSONResponse([_public(j) for j in db.recent_jobs(u["id"], include_legacy=config.AUTH_MODE == "passcode")],
                        headers=NO_STORE)


@app.get("/api/jobs/{job_id}")
def get_job(request: Request, job_id: str):
    require_api(request)
    return JSONResponse(_public(_load(request, job_id), with_faces=True), headers=NO_STORE)


def _check_blocked(u, job=None):
    """お試し期限切れ・お支払い未確認の間は送れない・書き出せない（完成品の取得は期限まで可）。
    チケットで送った job は、チケットを使い切ったあとも書き出せる。"""
    b = quota.job_blocked(u, job) if job else quota.blocked(u)
    if b:
        raise HTTPException(403, quota.BLOCKED_MSG[b])


@app.post("/api/photos")
def upload_photo(request: Request, file: UploadFile = File(...), use_tickets: str = Form("")):
    u = require_api(request)
    _check_blocked(u)
    q, ok = quota.quote(u, "image"), use_tickets == "1"
    if q["msg"]:
        raise HTTPException(402, q["msg"])
    if q["tickets"] and not ok:  # 画面を開いたあとに枠が無くなった。黙ってチケットを使わない
        raise HTTPException(409, quota.need_tickets_msg(q["tickets"]))
    job_id = secrets.token_urlsafe(9)
    d = job_dir(job_id)
    os.makedirs(d, exist_ok=True)
    raw = os.path.join(d, "upload.bin")
    size = 0
    with open(raw, "wb") as out:
        while True:
            chunk = file.file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > config.MAX_UPLOAD_BYTES:
                out.close()
                shutil.rmtree(d, ignore_errors=True)
                raise HTTPException(413, "写真は30MBまでです")
            out.write(chunk)
    src = os.path.join(d, "src.jpg")
    try:
        with WORK_LOCK:
            r = photo.prepare(raw, src, os.path.join(d, "view.jpg"))
    except photo.nsfw.Blocked as e:
        # 運営の確認待ちにする（元の写真は hold.bin で残す）。Discord に置けなければ削除する
        os.replace(raw, os.path.join(d, "hold.bin"))
        db.insert_job(job_id, kind="image", status="nsfw_check", bytes=size, user_id=u["id"], ticket_ok=1 if ok else None,
                      mosaic_style=quota.default_style(), expires_at=time.time() + quota.source_hours() * 3600)
        if review.hold(db.get_job(job_id), e):
            raise HTTPException(409, review.WAIT_MSG)
        db.update_job(job_id, status="failed", error=photo.nsfw.BLOCK_MSG)
        shutil.rmtree(d, ignore_errors=True)
        log.warning("photo 不適切判定 user=%s %s", u["id"], e)
        discord.alert(f"不適切判定で停止 写真 利用者=#{u['id']}\n{e}（写真は削除済み）")
        raise HTTPException(400, photo.nsfw.BLOCK_MSG)
    except Exception as e:
        shutil.rmtree(d, ignore_errors=True)
        log.warning("prepare 失敗: %s", e)
        raise HTTPException(400, "この写真は読み込めませんでした。JPEG・HEIC・PNG の写真を選んでください")
    finally:
        if os.path.exists(raw):
            os.remove(raw)
    with open(os.path.join(d, "faces.json"), "w", encoding="utf-8") as f:
        json.dump(r["faces"], f)
    if r["warn"]:
        log.warning("detect: %s", r["warn"])
    db.insert_job(job_id, kind="image", status="uploading", src_path=src, bytes=size, user_id=u["id"],
                  width=r["width"], height=r["height"], mosaic_style=quota.default_style(),
                  expires_at=time.time() + quota.source_hours() * 3600)
    try:
        used = quota.count_image(u["id"], job_id, allow_tickets=ok, status="awaiting_pick")
    except quota.OverQuota as e:  # 同時に送って、先の1枚で枠とチケットが無くなった
        shutil.rmtree(d, ignore_errors=True)
        with db.connect() as con:
            con.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        raise HTTPException(409 if isinstance(e, quota.NeedTickets) else 402, str(e))
    if used:
        log.info("photo %s チケット %d 枚", job_id, used)
    log.info("photo %s %dx%d 候補 %d 件 %.2fs", job_id, r["width"], r["height"],
             len(r["faces"]), r["sec"])
    return JSONResponse(_public(db.get_job(job_id), with_faces=True), headers=NO_STORE)


@app.get("/api/jobs/{job_id}/view.jpg")
def view_image(request: Request, job_id: str):
    require_api(request)
    _load(request, job_id)
    p = os.path.join(job_dir(job_id), "view.jpg")
    if not os.path.exists(p):
        raise HTTPException(410, "削除済みです")
    return FileResponse(p, media_type="image/jpeg", headers=NO_STORE)


@app.post("/api/jobs/{job_id}/export")
async def export_job(request: Request, job_id: str):
    u = require_api(request)
    j = _load(request, job_id)
    _check_blocked(u, j)
    if j["kind"] != "image":
        raise HTTPException(404, "見つかりません")
    if _eff_status(j, time.time()) not in ("awaiting_pick", "done") or not j["src_path"] \
            or not os.path.exists(j["src_path"]):
        raise HTTPException(410, "元の写真が削除されています。もう一度送ってください")
    try:
        body = await request.json()
        keep_ids = {int(x) for x in body.get("keep", [])}
        show_low = bool(body.get("show_low", False))
        style = "blur" if body.get("style") == "blur" else "pixel"
    except Exception:
        raise HTTPException(400, "送信内容が正しくありません")
    out = os.path.join(job_dir(job_id), "out.jpg")

    def run():
        with WORK_LOCK:
            return photo.export(j["src_path"], out, _faces(job_id), keep_ids, show_low, style)

    db.update_job(job_id, status="exporting")
    try:
        r = await asyncio.to_thread(run)
    except Exception as e:
        log.warning("export 失敗 %s: %s", job_id, e)
        db.update_job(job_id, status="awaiting_pick", error="書き出しに失敗しました")
        raise HTTPException(500, "書き出しに失敗しました。もう一度お試しください")
    now = time.time()
    db.update_job(job_id, status="done", out_path=out, mosaic_style=style,
                  keep=json.dumps(r["keep"]), blur=json.dumps(r["blur"]),
                  t_export_sec=r["sec"], error=None, expires_at=None,
                  src_expires_at=j["src_expires_at"] or now + quota.source_hours() * 3600,
                  out_expires_at=now + quota.output_days() * 86400)
    log.info("export %s %s モザイク %d・かけない %d %.2fs", job_id, style, len(r["blur"]),
             len(r["keep"]), r["sec"])
    return JSONResponse(_public(db.get_job(job_id)), headers=NO_STORE)


@app.get("/api/jobs/{job_id}/result.jpg")
def result_image(request: Request, job_id: str, dl: int = 0):
    require_api(request)
    j = _load(request, job_id)
    if not j["out_path"] or not os.path.exists(j["out_path"]) or _eff_status(j, time.time()) == "deleted":
        raise HTTPException(410, "削除済みです")
    name = time.strftime("mosaic_%Y%m%d_%H%M.jpg", time.localtime(j["updated_at"]))
    headers = dict(NO_STORE)
    if dl:
        headers["Content-Disposition"] = f'attachment; filename="{name}"'
    return FileResponse(j["out_path"], media_type="image/jpeg", headers=headers)


# ---------------------------------------------------------------- 動画モード

# 1分あたりの目安秒（4K60 HDR・並列化後の実測・1080p 書き出し）。実測が貯まったら中央値に置き換わる
# 出典: 2026-10-29 本番実測 825.3秒・計測 892.0秒。export_blur は pixel×1.83（従来比）
FALLBACK_PER_MIN = {"prepare": 184, "track": 44, "feature": 50, "export_pixel": 62, "export_blur": 113}
# 高画質（元の解像度・fps）の書き出し: ブロック粗め・4K60 換算の 1分あたり秒（すりガラスは ×1.83）。出典は同上
FALLBACK_HQ_PER_MIN_4K60 = 850
BLUR_FACTOR = 1.83
LOAD_REF = 3840 * 2160 * 60  # 負荷係数 1.0 の基準（4K60）
# 顔と服の特徴は選択画面を出した後に計算する（見込みに入れない）
PREP_STAGES = (("t_prepare_sec", "prepare", "convert"), ("t_track_sec", "track", "track"))
VIDEO_BUSY = ("queued", "preparing", "queued_export", "exporting")
COMPLETING = set()  # complete の二重実行よけ


def load_factor(j):
    """元動画の重さ（幅×高さ×fps）を 4K60=1.0 とした比。0.05〜1.5 に丸める。不明なら 1.0。"""
    w, h, f = j.get("width"), j.get("height"), j.get("fps")
    if not (w and h and f):
        return 1.0
    return min(1.5, max(0.05, w * h * f / LOAD_REF))


def _rates():
    # 処理の版（vengine.ENGINE_VER）が今と同じジョブの実測だけ使う（高速化前の統計を混ぜない）
    rows = [r for r in db.done_video_stats() if r.get("engine_ver") == vengine.ENGINE_VER]

    def med(col, ok=lambda r: True, norm=lambda r: 1.0):
        v = [r[col] / r["duration_sec"] * 60 / norm(r) for r in rows if r[col] and ok(r)]
        return statistics.median(v) if v else None
    def exp(style, hq):
        return med("t_export_sec", lambda r: bool(r["hq_export"]) == hq and (r["mosaic_style"] == "blur") == (style == "blur"),
                   load_factor if hq else (lambda r: 1.0))
    r = {"prepare": med("t_prepare_sec") or FALLBACK_PER_MIN["prepare"],
         "track": med("t_track_sec") or FALLBACK_PER_MIN["track"],
         "feature": med("t_feature_sec") or FALLBACK_PER_MIN["feature"],
         "export_pixel": exp("pixel", False) or FALLBACK_PER_MIN["export_pixel"],
         "export_blur": exp("blur", False) or FALLBACK_PER_MIN["export_blur"]}
    # 高画質は 4K60 換算の 1分あたり（見積もるときにこのジョブの負荷係数を掛ける）
    r["export_hq_pixel"] = exp("pixel", True) or FALLBACK_HQ_PER_MIN_4K60
    r["export_hq_blur"] = exp("blur", True) or FALLBACK_HQ_PER_MIN_4K60 * BLUR_FACTOR
    return r


def _export_est(j, rates, style=None, hq=None):
    """書き出しの目安秒（1分あたりの実測中央値 × 長さ。高画質はさらに × 負荷係数）。"""
    style = style or ("blur" if j["mosaic_style"] == "blur" else "pixel")
    hq = bool(j.get("hq_export")) if hq is None else hq
    est = rates[("export_hq_" if hq else "export_") + style] * (j["duration_sec"] or 60) / 60.0
    return est * load_factor(j) if hq else est


def _hq_ready(j):
    """高画質で書き出せるか: 持ち主が高画質オプション付きで、元動画が残っている（チケットで送った分は通常画質だけ）。"""
    if j.get("ticket_count"):
        return False
    u = db.get_user(j["user_id"]) if j.get("user_id") else None
    return bool(u and quota.limits(u)["hq"] and os.path.exists(vpaths(j["id"])["src"]))


def _remaining(j, rates, now):
    """このジョブの残り秒の目安と、いまの工程。"""
    m = (j["duration_sec"] or 60) / 60.0
    exp = _export_est(j, rates)
    st = j["status"]
    if st == "queued":
        return (rates["prepare"] + rates["track"]) * m, "waiting"
    if st == "preparing":
        rem, stage = 0.0, None
        for col, key, name in PREP_STAGES:
            if j[col] is not None:
                continue
            est = rates[key] * m
            if stage is None:
                est, stage = max(5.0, est - (now - j["updated_at"])), name
            rem += est
        return (rem, stage) if stage else (10.0, "shots")
    if st == "queued_export":
        return exp, "waiting_export"
    if st == "exporting":
        return max(5.0, exp - (now - j["updated_at"])), "export"
    return 0.0, st


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _public_video(j, detail=False):
    now = time.time()
    st = _eff_status(j, now)
    p = vpaths(j["id"])
    d = {"id": j["id"], "kind": "video", "status": st, "duration_sec": j["duration_sec"],
         "width": j["width"], "height": j["height"], "style": j["mosaic_style"] or "pixel",
         "keep": json.loads(j["keep"] or "[]"), "blur": json.loads(j["blur"] or "[]"), "error": j["error"],
         "expires_at": j["expires_at"], "created_at": j["created_at"], "now": now,
         "has_out": st != "deleted" and bool(j["out_path"] and os.path.exists(j["out_path"])),
         "has_thumb": st != "deleted" and os.path.exists(os.path.join(p["shots"], "shot0.jpg")),
         "idle_warn": st in ("awaiting_pick", "awaiting_review") and j["expires_at"] is not None
         and j["expires_at"] - now <= (quota.idle_delete_hours() - quota.idle_warn_hours()) * 3600,
         "hq_export": bool(j.get("hq_export")), "out_width": j.get("out_width"), "out_height": j.get("out_height"),
         "out_fps": j.get("out_fps"), "fps": j.get("fps")}
    d.update(_keep_fields(j, st, now, os.path.exists(p["v1080"])))
    if st in VIDEO_BUSY:
        rates = _rates()
        ahead = db.queue_before(j) if st in db.QUEUED else []
        eta, stage = _remaining(j, rates, now)
        eta += sum(_remaining(a, rates, now)[0] for a in ahead)
        d.update(ahead=len(ahead), eta_sec=round(eta), stage=stage if not ahead else
                 ("waiting" if st == "queued" else "waiting_export"))
    if detail and st != "deleted":
        if st in ("awaiting_pick", "awaiting_review"):
            d["shots"] = _read_json(p["shots_json"], [])
            d["picks"] = json.loads(j["picks"] or "[]")
        if st in ("awaiting_review", "queued_export", "exporting", "done"):
            rv = _read_json(os.path.join(p["dir"], "review.json"))
            if rv:
                d["review"] = rv["lists"]
        if st in ("awaiting_review", "done"):  # 確認画面の「画質」（1080p／元の画質）と書き出しの見込み
            rates = _rates()
            d["export_est_sec"] = {s: round(_export_est(j, rates, s, False)) for s in ("pixel", "blur")}
            ready = _hq_ready(j)
            if ready:
                d["hq_est_sec"] = {s: round(_export_est(j, rates, s, True)) for s in ("pixel", "blur")}
            d["hq_choice"] = ready and (max(j["width"] or 0, j["height"] or 0) > 1920 or (j.get("fps") or 0) >= 31)
    return d


def _video(request, job_id, statuses=None):
    j = _load(request, job_id)
    if j["kind"] != "video":
        raise HTTPException(404, "見つかりません")
    if j["status"] != "deleted" and _eff_status(j, time.time()) == "deleted":
        raise HTTPException(410, "時間がたったので動画を削除しました。もう一度送ってください")
    if statuses and j["status"] not in statuses:
        raise HTTPException(409, "この動画はいまこの操作ができません。画面を読み込み直してください")
    return j


async def _json_body(request):
    try:
        b = await request.json()
        if not isinstance(b, dict):
            raise ValueError
        return b
    except Exception:
        raise HTTPException(400, "送信内容が正しくありません")


@app.get("/api/config")
def api_config(request: Request):
    u = require_api(request)
    lim = quota.limits(u)
    try:  # 送る画面の処理時間の目安（いま送ったら前に並ぶ動画の残りも足す）
        rates, now = _rates(), time.time()
        ahead = db.queue_before({"id": "", "updated_at": now, "created_at": now})
        est = {"prep_per_min": rates["prepare"] + rates["track"], "export_per_min": rates["export_pixel"],
               "queue_sec": sum(_remaining(a, rates, now)[0] for a in ahead), "queue_count": len(ahead)}
    except Exception as e:
        log.warning("config est failed: %s", e)
        est = None
    return JSONResponse({"max_video_sec": quota.max_video_sec(lim), "max_video_bytes": config.MAX_VIDEO_BYTES,
                         "part_size": config.PART_SIZE, "plan_label": lim["label"],
                         "video_block": quota.check_video(u, 0), "image_block": quota.check_image(u),
                         # 送る前に「枠で送る／チケットを何枚使う」を出す。plan_video_sec=枠で送れる長さ（null=制限なし・0=枠なし）
                         "plan_video_sec": quota.plan_video_sec(u), "tickets": db.ticket_balance(u["id"]),
                         "ticket_image": quota.quote(u, "image")["tickets"], "ticket_cost": quota.TICKET["video"],
                         "est": est},
                        headers=NO_STORE)


def _upload_info(j):
    size = j["bytes"] or 0
    n = max(1, -(-size // config.PART_SIZE))
    return {"id": j["id"], "status": j["status"], "bytes": size, "part_size": config.PART_SIZE, "parts": n,
            "received": sorted(db.parts(j["id"])) if j["status"] == "uploading" else []}


@app.post("/api/uploads")
async def create_upload(request: Request):
    u = require_api(request)
    _check_blocked(u)
    b = await _json_body(request)
    try:
        size, dur = int(b.get("bytes") or 0), float(b.get("duration") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "送信内容が正しくありません")
    if size <= 0:
        raise HTTPException(400, "動画を選び直してください")
    if size > config.MAX_VIDEO_BYTES:
        raise HTTPException(413, f"この動画は {size / 1048576:.0f}MB です。1本3GBまでです")
    msg = quota.check_video(u, dur)
    if msg:
        raise HTTPException(402, msg)
    job_id = secrets.token_urlsafe(9)
    os.makedirs(os.path.join(job_dir(job_id), "parts"), exist_ok=True)
    db.insert_job(job_id, kind="video", status="uploading", bytes=size, duration_sec=dur or None,
                  user_id=u["id"], mosaic_style=quota.default_style(),
                  expires_at=time.time() + config.UPLOAD_KEEP_HOURS * 3600)
    log.info("upload 開始 %s %.1fMB %.1fs", job_id, size / 1048576, dur)
    return JSONResponse(_upload_info(db.get_job(job_id)), headers=NO_STORE)


@app.get("/api/uploads/{job_id}")
def get_upload(request: Request, job_id: str):
    require_api(request)
    return JSONResponse(_upload_info(_video(request, job_id)), headers=NO_STORE)


@app.put("/api/uploads/{job_id}/parts/{n}")
async def put_part(request: Request, job_id: str, n: int):
    require_api(request)
    j = _video(request, job_id, ("uploading",))
    info = _upload_info(j)
    if not 0 <= n < info["parts"]:
        raise HTTPException(400, "送信内容が正しくありません")
    expect = config.PART_SIZE if n < info["parts"] - 1 else info["bytes"] - config.PART_SIZE * (info["parts"] - 1)
    d = os.path.join(job_dir(job_id), "parts")
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, f"{n:05d}.tmp{secrets.token_hex(4)}")
    got = 0
    try:
        with open(tmp, "wb") as out:
            async for chunk in request.stream():
                got += len(chunk)
                if got > expect:
                    break
                out.write(chunk)
        if got != expect:
            raise HTTPException(400, "途中で切れました。続きから送り直します")
        os.replace(tmp, os.path.join(d, f"{n:05d}.part"))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    db.add_part(job_id, n, got)
    return JSONResponse({"ok": True, "n": n}, headers=NO_STORE)


@app.post("/api/uploads/{job_id}/cancel")
async def cancel_upload(request: Request, job_id: str):
    # 送信をやめる。届いた分も履歴も残さない（使用量は受け取り完了で数えるので減らない）
    require_api(request)
    _video(request, job_id, ("uploading",))
    if job_id in COMPLETING:
        raise HTTPException(409, "受け取り中です。少しお待ちください")
    shutil.rmtree(job_dir(job_id), ignore_errors=True)
    db.drop_parts(job_id)
    with db.connect() as con:
        con.execute("DELETE FROM jobs WHERE id=?", (job_id,))
    log.info("upload キャンセル %s", job_id)
    return JSONResponse({"ok": True}, headers=NO_STORE)


@app.post("/api/uploads/{job_id}/diag")
async def upload_diag(request: Request, job_id: str):
    # 送信の計測（どこで遅い・止まったかの切り分け用）。分割ごとの時間と画面の状態だけをログへ残す
    require_api(request)
    _video(request, job_id)
    b = await _json_body(request)
    keep = {k: b.get(k) for k in ("parts", "retries", "events", "wake", "net")}
    log.info("upload 計測 %s %s", job_id, json.dumps(keep, ensure_ascii=False)[:8000])
    return JSONResponse({"ok": True}, headers=NO_STORE)


@app.post("/api/uploads/{job_id}/complete")
async def complete_upload(request: Request, job_id: str):
    u = require_api(request)
    # 本文は最初に読む（下の「受け取り中か」の確認から COMPLETING に入れるまでに await を挟むと、2回受け取れてしまう）
    ok = (await _json_body(request)).get("use_tickets") is True if await request.body() else False
    j = _video(request, job_id, ("uploading",))
    info = _upload_info(j)
    missing = [n for n in range(info["parts"]) if n not in set(info["received"])]
    if missing:
        raise HTTPException(409, f"まだ届いていない部分があります（{len(missing)} か所）。続きから送ります")
    if job_id in COMPLETING:
        raise HTTPException(409, "受け取り中です。少しお待ちください")
    # 本人がチケットを使うと選んでいないのに枠が無くなっていたら、つなぐ前に聞き返す（届いた分はそのまま残る）
    q = quota.quote(u, "video", j["duration_sec"] or 0)
    if q["tickets"] and not ok:
        return JSONResponse({"need_tickets": q["tickets"], "balance": q["balance"], "detail": quota.need_tickets_msg(q["tickets"])},
                            status_code=409, headers=NO_STORE)
    COMPLETING.add(job_id)
    d = job_dir(job_id)
    src = os.path.join(d, "src.mp4")

    def join():
        with open(src + ".part", "wb") as out:
            for n in range(info["parts"]):
                with open(os.path.join(d, "parts", f"{n:05d}.part"), "rb") as f:
                    shutil.copyfileobj(f, out, 4 * 1024 * 1024)
        os.replace(src + ".part", src)
        shutil.rmtree(os.path.join(d, "parts"), ignore_errors=True)
        return vengine.probe(src)

    def reject(msg, e=None, code=400):
        log.warning("upload 不可 %s: %s %s", job_id, msg, e or "")
        shutil.rmtree(d, ignore_errors=True)
        db.drop_parts(job_id)
        db.update_job(job_id, status="failed", error=msg, src_path=None, expires_at=None)
        raise HTTPException(code, msg)

    try:
        try:
            v = await asyncio.to_thread(join)
        except Exception as e:
            reject("動画として読み込めませんでした。iPhone のカメラで撮った動画を選んでください", e)
        if os.path.getsize(src) != info["bytes"]:
            reject("受け取った大きさが合いませんでした。もう一度送ってください")
        msg = quota.check_video(u, v["duration"])
        if msg:
            reject(msg, code=402)
        try:  # 数えるのと「解析待ちに並べる」を同時に書く（数えずに処理が始まる・数えたまま止まる、を防ぐ）
            used = await asyncio.to_thread(lambda: quota.count_video(
                db.get_job(job_id), v["duration"], allow_tickets=ok, status="queued", src_path=src, duration_sec=round(v["duration"], 2),
                width=v["out_width"], height=v["out_height"], fps=v["fps"], expires_at=None, queued_at=time.time()))
        except quota.OverQuota as e:
            reject(str(e), code=402)
        db.drop_parts(job_id)
        if used:
            log.info("upload %s チケット %d 枚", job_id, used)
    finally:
        COMPLETING.discard(job_id)
    log.info("upload 完了 %s %dx%d %.1fs %.2ffps", job_id, v["out_width"], v["out_height"], v["duration"], v["fps"])
    return JSONResponse(_public(db.get_job(job_id)), headers=NO_STORE)


FEATURES_WAIT_SEC = 20  # picks: 特徴の計算を待つ最大秒（1秒おきに見る）


@app.post("/api/jobs/{job_id}/picks")
async def video_picks(request: Request, job_id: str):
    require_api(request)
    j = _video(request, job_id, ("awaiting_pick", "awaiting_review"))
    b = await _json_body(request)
    try:
        picks = sorted({int(x) for x in b.get("picks", [])})
    except (TypeError, ValueError):
        raise HTTPException(400, "送信内容が正しくありません")
    p = vpaths(job_id)
    # 顔と服の特徴は worker が選択画面を出した後に計算している。まだなら少し待ち、終わらなければ 202 で再送してもらう
    fs = j.get("features_state")
    for _ in range(FEATURES_WAIT_SEC):
        if fs != "pending":
            break
        await asyncio.sleep(1)
        fs = (db.get_job(job_id) or {}).get("features_state")
    if fs == "pending":
        return JSONResponse({"status": "features_pending", "retry_after": 3}, status_code=202, headers=NO_STORE)
    use_feats = fs != "failed"  # 計算に失敗したときは特徴なしで判定する

    def run():
        tracks, dw, dh, _seen = vengine.load_tracks(p["tracks"])
        face_m, cloth_m = vengine.load_feats(p["feats"]) if use_feats else ({}, {})
        keep, blur = vengine.decide(tracks, picks, face_m, cloth_m, min(dw, dh))
        keep, blur = vengine.keep_fragments(tracks, keep, blur, face_m, min(dw, dh))
        lists = vengine.review_lists(vengine.probe(p["v1080"]), tracks, keep, dw, face_m, cloth_m, picks)
        return keep, blur, lists

    try:
        keep, blur, lists = await asyncio.to_thread(run)
    except Exception as e:
        log.warning("picks 失敗 %s: %s", job_id, e)
        raise HTTPException(500, "判定に失敗しました。もう一度お試しください")
    rv = {"picked": picks, "auto_keep": sorted(keep), "auto_blur": sorted(blur), "lists": lists}
    with open(os.path.join(p["dir"], "review.json"), "w", encoding="utf-8") as f:
        json.dump(rv, f)
    db.update_job(job_id, status="awaiting_review", picks=json.dumps(picks), keep=json.dumps(sorted(keep)),
                  blur=json.dumps(sorted(blur)), expires_at=time.time() + quota.idle_delete_hours() * 3600,
                  idle_notified=0)
    log.info("picks %s 選択 %d → keep %d blur %d（確認に出す モザイク %d・かけない %d）", job_id, len(picks),
             len(keep), len(blur), len(lists["blur"]), len(lists["keep"]))
    return JSONResponse(_public(db.get_job(job_id), with_faces=True), headers=NO_STORE)


@app.post("/api/jobs/{job_id}/review")
async def video_review(request: Request, job_id: str):
    u = require_api(request)
    j = _video(request, job_id, ("awaiting_review", "done"))
    _check_blocked(u, j)
    b = await _json_body(request)
    try:
        keep_ids = {int(x) for x in b.get("keep", [])}
        blur_ids = {int(x) for x in b.get("blur", [])}
        style = "blur" if b.get("style") == "blur" else "pixel"
        rank = b.get("rank") if b.get("rank") in ("A", "B", "C") else "A"
    except (TypeError, ValueError):
        raise HTTPException(400, "送信内容が正しくありません")
    p = vpaths(job_id)
    rv = _read_json(os.path.join(p["dir"], "review.json"))
    if not rv or not os.path.exists(p["v1080"]):
        raise HTTPException(410, "解析結果が削除されています。もう一度送ってください")
    shown = {i for it in rv["lists"]["blur"] + rv["lists"]["keep"] for i in it.get("ids", [it["id"]])}
    keep_ids &= shown
    blur_ids = (blur_ids & shown) - keep_ids
    keep = (set(rv["auto_keep"]) - blur_ids) | keep_ids
    blur = (set(rv["auto_blur"]) - keep_ids) | blur_ids
    hq = _hq_ready(j)
    if "hq" in b:  # 確認画面で選んだ画質。高画質で書き出せる人だけ尊重（無ければ従来どおり）
        hq = hq and b["hq"] is True
    db.update_job(job_id, status="queued_export", keep=json.dumps(sorted(keep)), blur=json.dumps(sorted(blur)),
                  mosaic_style=style, error=None, expires_at=None, hq_export=1 if hq else 0, review_rank=rank)
    log.info("review %s %s keep %d blur %d（%s）%s %s", job_id, style, len(keep), len(blur),
             "選び直し" if j["status"] == "done" else "初回", "高画質" if hq else "1080p", rank)
    return JSONResponse(_public(db.get_job(job_id)), headers=NO_STORE)


def _video_file(request, job_id, path, media):
    _video(request, job_id)
    if not os.path.exists(path):
        raise HTTPException(410, "削除済みです")
    return FileResponse(path, media_type=media, headers=NO_STORE)


@app.get("/api/jobs/{job_id}/shots/{n}.jpg")
def video_shot(request: Request, job_id: str, n: int):
    require_api(request)
    return _video_file(request, job_id, os.path.join(vpaths(job_id)["shots"], f"shot{n}.jpg"), "image/jpeg")


@app.get("/api/jobs/{job_id}/thumbs/{tid}.jpg")
def video_thumb(request: Request, job_id: str, tid: int):
    require_api(request)
    return _video_file(request, job_id, os.path.join(vpaths(job_id)["thumbs"], f"t{tid}.jpg"), "image/jpeg")


@app.get("/api/jobs/{job_id}/result.mp4")
def video_result(request: Request, job_id: str, dl: int = 0):
    require_api(request)
    j = _video(request, job_id)
    if not j["out_path"] or not os.path.exists(j["out_path"]):
        raise HTTPException(410, "削除済みです")
    headers = dict(NO_STORE)
    if dl:
        name = time.strftime("mosaic_%Y%m%d_%H%M.mp4", time.localtime(j["updated_at"]))
        headers["Content-Disposition"] = f'attachment; filename="{name}"'
    return FileResponse(j["out_path"], media_type="video/mp4", headers=headers)


# ---------------------------------------------------------------- 利用者（設定・プラン・退会）

IG_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
WITHDRAW_REASONS = {"unused": "使う場面がなくなりました", "price": "料金が使い方に合いませんでした",
                    "quality": "仕上がりの画質に満足できませんでした", "slow": "処理に時間がかかりすぎました",
                    "other_service": "ほかのサービスを使うことにしました", "other": "その他",
                    "sub_ended": "更新日に自動退会", "past_due_expired": "お支払い未確認のまま猶予終了"}
USER_WITHDRAW_REASONS = ("unused", "price", "quality", "slow", "other_service", "other")  # 退会アンケートの選択肢


def _tickets(u, now):
    """使えるチケット（期限の近い順）。had = 買った・もらったことがある。"""
    lots = db.ticket_lots(u["id"])
    by_day = {}  # 同じ期限の分はまとめて出す
    for r in lots:
        if r["remaining"] > 0 and r["expires_at"] > now:
            by_day[r["expires_at"]] = by_day.get(r["expires_at"], 0) + r["remaining"]
    return {"balance": sum(by_day.values()), "had": bool(lots),
            "lots": [{"remaining": n, "last_day": exp - 1} for exp, n in by_day.items()]}


def _me(u):
    st = quota.status(u)
    lim = st["limits"]
    now = time.time()
    trial = u.get("trial_ends_at") if lim["plan"] == "free" and u.get("line_user_id") and not lim["tester"] else None
    blocked = quota.blocked(u, now)
    ch = db.channel(u.get("line_channel_no"))
    return {"id": u["id"], "display_name": u["display_name"], "instagram_username": u["instagram_username"],
            "notify": bool(u["notify"]), "auth_mode": config.AUTH_MODE, "plan": lim["plan"],
            "plan_label": "チケットだけ" if quota.trial_over(u, now) and blocked is None
            else "まだ選んでいません" if blocked == "trial_expired" and quota.no_trial(u) else lim["label"],
            "hq": lim["hq"], "hq_available": lim["plan"] in quota.HQ_OPTION["plans"],
            "campaign": lim["campaign"], "tester": lim["tester"], "tester_until": u.get("tester_until"), "video_allowed": lim["video_allowed"], "video_len": lim["video_len"],
            "limits": {"images": lim["images"], "video_sec_month": lim["video_sec_month"],
                       "video_count_month": lim["video_count_month"]},
            "usage": {"images": st["usage"]["image_count"], "videos": st["usage"]["video_count"],
                      "video_sec": st["usage"]["video_seconds_used"]},
            "remaining": st["remaining"], "source_hours": quota.source_hours(),
            "output_days": quota.output_days(),
            # 1/1 に始まった直後、Stripe の通知が届くまでの間も「契約中」と出す
            "sub_status": "active" if u.get("sub_status") == "trialing" and (u.get("current_period_end") or 0) <= now
            else u.get("sub_status"), "trial_ends_at": trial,
            "trial_days_left": max(0, -(-int(trial - now) // 86400)) if trial else None,
            "trial_expired": blocked == "trial_expired", "no_trial": quota.no_trial(u), "current_period_end": u.get("current_period_end"),
            "cancel_at_period_end": bool(u.get("cancel_at_period_end")), "pending_plan": u.get("pending_plan"),
            "pending_hq": u.get("pending_hq"), "stripe_ready": billing.ready(), "blocked": blocked,
            "enroll": enroll.view(u, now), "billing_open": billing.ready() and quota.billing_open(now),
            "billing_start": quota.setting("billing_start") or "", "tickets": _tickets(u, now),
            "ticket_only": quota.trial_over(u, now) and blocked is None, "daily": lim.get("daily"),
            "period_last": billing.last_day_ts(u["current_period_end"]) if u.get("current_period_end") else None,
            "line_capped": bool(u.get("line_user_id") and u["notify"]) and db.line_count(u["id"], quota.day_of()[:7]) >= quota.line_cap(),
            "line_cap": quota.line_cap(),
            "line_friend": u.get("line_friend"), "line_channel_no": ch["no"] if ch else u.get("line_channel_no"),
            "line_channel_name": ch["name"] if ch else None,
            "line_add_url": "https://line.me/R/ti/p/" + ((ch or {}).get("basic_id") or config.LINE_OA_BASIC_ID)}


@app.get("/api/me")
def api_me(request: Request):
    return JSONResponse(_me(require_api(request)), headers=NO_STORE)


@app.get("/api/plans")
def api_plans(request: Request):
    u = require_api(request)
    # いま申し込めるプランだけ（旧プランの人のいまのプラン名は me.plan_label）
    plans = [dict(quota.PLANS[k], key=k) for k in quota.SALE]
    hq = dict(quota.HQ_OPTION, plans=[{"key": k, "label": quota.PLANS[k]["label"],
                                       "price": quota.price_yen(u, k) + quota.HQ_OPTION["price"]} for k in quota.SALE])
    return JSONResponse({"me": _me(u), "plans": plans, "hq_option": hq, "ticket": quota.TICKET}, headers=NO_STORE)


# ---------------------------------------------------------------- 年内無料の人の登録（1/1 からの使い方）

def _enroll_view(u):
    e = enroll.view(u)
    if not e:
        raise HTTPException(404, "年内無料の対象ではありません")
    return dict(e, options=enroll.options(e["start_at"]), stripe_ready=billing.ready())


async def _enroll_choice(request):
    choice = (await _json_body(request)).get("choice")
    if choice not in quota.ENROLL_CHOICES:
        raise HTTPException(400, "使い方を1つ選んでください")
    return choice


async def _enroll_run(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except enroll.Closed as e:
        raise HTTPException(409, str(e))
    except (enroll.StripeFailed, stripe.StripeError) as e:
        log.warning("enroll 失敗: %s", type(e.__cause__ or e).__name__)
        raise HTTPException(502, "決済サービスにつながりませんでした。何も変わっていません。少し待ってもう一度お試しください")


@app.get("/api/enroll")
def api_enroll(request: Request):
    return JSONResponse(_enroll_view(require_api(request)), headers=NO_STORE)


@app.post("/api/enroll/checkout")
async def api_enroll_checkout(request: Request):
    u = require_api(request)
    choice = await _enroll_choice(request)
    _require_billing()
    url = await _enroll_run(enroll.checkout_url, u, choice, _base_url(request))
    return JSONResponse({"url": url}, headers=NO_STORE)


@app.post("/api/enroll/change")
async def api_enroll_change(request: Request):
    u = require_api(request)
    choice = await _enroll_choice(request)
    _require_billing()
    await _enroll_run(enroll.change, u, choice)
    return JSONResponse(_enroll_view(db.get_user(u["id"])), headers=NO_STORE)


@app.post("/api/enroll/cancel")
async def api_enroll_cancel(request: Request):
    u = require_api(request)
    _require_billing()
    await _enroll_run(enroll.cancel, u)
    return JSONResponse(_enroll_view(db.get_user(u["id"])), headers=NO_STORE)


@app.post("/api/me/instagram")
async def api_instagram(request: Request):
    """Instagram のユーザー名（任意）。skip=true は初回の「あとで」。空文字は登録を消す。"""
    u = require_api(request)
    b = await _json_body(request)
    fields = {"ig_asked_at": u["ig_asked_at"] or time.time()}
    if not b.get("skip"):
        name = str(b.get("username") or "").strip().lstrip("@")
        if name and not IG_RE.match(name):
            raise HTTPException(400, "ユーザー名は半角の英数字・ピリオド・アンダーバー（30文字まで）で入れてください")
        fields["instagram_username"] = name or None
    db.update_user(u["id"], **fields)
    new = fields.get("instagram_username")
    if new and new != u["instagram_username"]:
        discord.usage(f"Instagram名の登録: {discord.who(db.get_user(u['id']))}")
    return JSONResponse(_me(db.get_user(u["id"])), headers=NO_STORE)


@app.post("/api/me/agree")
def api_agree(request: Request):
    u = require_api(request)
    if not u["agreed_at"]:
        db.update_user(u["id"], agreed_at=time.time())
    nxt = {"card_required": "/start", "trial_expired": "/plans"}.get(quota.blocked(u), "/manual/overview")
    return JSONResponse({"ok": True, "next": nxt}, headers=NO_STORE)


@app.post("/api/me/notify")
async def api_notify(request: Request):
    u = require_api(request)
    b = await _json_body(request)
    db.update_user(u["id"], notify=1 if b.get("on") else 0)
    return JSONResponse(_me(db.get_user(u["id"])), headers=NO_STORE)


def withdraw_user(u, reason, note=None, cancel=True, must_cancel=False):
    """退会処理（本人の退会・購読終了の自動退会で共用）。cancel=False は Stripe 側で終わっているとき。
    must_cancel=True は、購読を解約できなければ何も変えずに例外（退会したのに請求される、を防ぐ）。"""
    with billing.LOCK:
        _withdraw_user(db.get_user(u["id"]), reason, note, cancel, must_cancel)  # 待っている間に契約が変わっていることがある


def _withdraw_user(u, reason, note, cancel, must_cancel):
    if cancel:
        billing.cancel_subscription(u, must=must_cancel)
    # status を変える前に送る（退会後は push_user が skip するため）
    notify.push_user("withdrawn", u, text=(
        "更新日になったため退会となりました。" if reason in ("sub_ended", "past_due_expired") else "退会が完了しました。")
        + "保存していた動画・写真は削除しました。ご利用ありがとうございました。")
    enroll.close(u)  # 年内無料の人: 1/1 の自動移行をやめてカードを外す
    for j in db.user_jobs(u["id"]):
        shutil.rmtree(job_dir(j["id"]), ignore_errors=True)
    n = db.delete_jobs_of(u["id"])
    gone = db.void_tickets(u["id"])  # 送信の記録を消したあとに（先だと、処理の失敗で戻った分が残る）
    if gone:
        db.audit(None, "ticket.void_withdraw", f"user:{u['id']}", json.dumps({"count": gone}))
    for r in db.reports_of(u["id"]):  # 通報の画像は消す（文字は残す）
        if r["image_count"] or os.path.isdir(retention.report_dir(r["id"])):
            retention.delete_report_images(r)
    # 契約の値はクリア（stripe_customer_id は Stripe の請求履歴との突合用に残す）
    db.update_user(u["id"], status="withdrawn", instagram_username=None, notify=0, withdraw_reason=reason,
                   withdraw_note=note or None, withdrawn_at=time.time(),
                   sub_status=None, cancel_at_period_end=0, current_period_end=None, past_due_since=None,
                   pending_plan=None, pending_hq=None, stripe_subscription_id=None, stripe_price_plan=None,
                   launch_price=0)  # 再登録・再契約はそのときの価格（期限後なら定価）
    discord.usage(f"退会: #{u['id']} {u['display_name'] or 'ゲスト'}（{config.AUTH_MODE}）\n理由: {WITHDRAW_REASONS[reason]}"
                  + (f"\nひとこと: {note}" if note else ""))
    log.info("withdraw user=%s reason=%s 削除 %d 件", u["id"], reason, n)


@app.post("/api/logout")
def api_logout():
    """ログアウト: セッション Cookie だけ消す（合言葉モードの端末 Cookie は持ち主の判定に使うので残す）。"""
    res = JSONResponse({"ok": True}, headers=NO_STORE)
    res.delete_cookie(config.COOKIE_NAME, path="/")
    return res


@app.post("/api/me/withdraw")
async def api_withdraw(request: Request):
    """退会: 購読の解約 → 完成品・履歴・Instagram 名を即削除 → users は withdrawn（理由だけ残す）。"""
    u = require_api(request)
    b = await _json_body(request)
    reason = b.get("reason")
    if reason not in USER_WITHDRAW_REASONS:
        raise HTTPException(400, "退会の理由を1つ選んでください")
    try:
        withdraw_user(u, reason, str(b.get("note") or "").strip()[:500], must_cancel=True)
    except stripe.StripeError:
        raise HTTPException(502, "決済サービスにつながらず、契約を止められなかったため、退会はまだ終わっていません。少し待ってもう一度お試しください")
    res = JSONResponse({"ok": True}, headers=NO_STORE)
    res.delete_cookie(config.COOKIE_NAME, path="/")
    res.delete_cookie(config.OWNER_COOKIE, path="/")
    return res


# ---------------------------------------------------------------- 問題の報告（通報）

# 問題の報告（アンケート形式）: コード → (段階, 表示)。並び順は画面の並び
REPORT_CATEGORIES = {
    "up_fail": ("送る", "動画・写真を送れない（途中で止まる・エラーが出る）"),
    "up_missing": ("送る", "送ったのに一覧に出ない"),
    "pick_slow": ("顔を選ぶ", "選択画面がなかなか出ない"),
    "pick_nomatch": ("顔を選ぶ", "残したい人の顔が出てこない（タップできない）"),
    "pick_false": ("顔を選ぶ", "顔ではないものが顔として出る"),
    "out_uncovered": ("仕上がり", "顔が隠れていない場面がある"),
    "out_wrong": ("仕上がり", "残したい人にモザイクがかかった"),
    "out_rotate": ("仕上がり", "向きがおかしい（横になる など）"),
    "out_quality": ("仕上がり", "画質が悪い・音が出ない"),
    "out_style": ("仕上がり", "モザイクの見た目（粗さ・種類）を変えたい"),
    "save_fail": ("保存・通知", "完成した動画・写真を保存できない"),
    "notify": ("保存・通知", "LINE の通知が来ない・多い"),
    "login": ("ログイン・契約", "ログインできない"),
    "plan_display": ("ログイン・契約", "プラン・残り回数の表示がおかしい"),
    "billing": ("ログイン・契約", "支払い・請求について"),
    "other": ("その他", "その他（内容を書いてください）"),
}
REPORT_STAGES = tuple(dict.fromkeys(s for s, _ in REPORT_CATEGORIES.values()))
REPORT_MAX = 500


def job_label(j):
    """通報・管理画面での対象ジョブの表し方（種類と長さ）。"""
    if not j:
        return "（削除済み）"
    if j["kind"] == "video":
        return "動画 " + (quota.fmt_sec(j["duration_sec"]) if j.get("duration_sec") else "長さ不明")
    return "写真"


REPORT_IMAGES_MAX = 3
REPORT_IMAGE_BYTES = 10 * 1024 * 1024
REPORT_IMAGE_SIDE = 2000
REPORT_VIDEO_BYTES = 100 * 1024 * 1024
REPORT_VIDEO_EXT = ("mp4", "mov", "m4v", "webm")
REPORT_CONSENT_MSG = "対象を選んだときは、運営が確認することへの同意にチェックしてください"


def _report_image(raw):
    """スクリーンショット1枚 → 長辺2000px・JPEG 品質85・EXIF なし（HEIC も pillow-heif で読める）。"""
    from io import BytesIO

    from PIL import Image, ImageOps
    try:
        im = Image.open(BytesIO(raw))
        im = ImageOps.exif_transpose(im)  # 向きだけ反映して、EXIF は保存しない
        im = im.convert("RGB")
    except Exception:
        raise HTTPException(400, "画像ファイルを選んでください")
    im.thumbnail((REPORT_IMAGE_SIDE, REPORT_IMAGE_SIDE))
    out = BytesIO()
    im.save(out, "JPEG", quality=85)
    return out.getvalue()


async def _report_video(f):
    """画面録画1本 → DATA_DIR/reports/tmp-<uuid>.<ext> に書く。返すのは (一時ファイル, 拡張子, バイト数)。"""
    import uuid
    name = (f.filename or "").lower()
    ext = name.rsplit(".", 1)[1] if "." in name else "mp4"
    if ext not in REPORT_VIDEO_EXT:
        raise HTTPException(400, "動画は mp4・mov・webm で送ってください")
    d = os.path.join(config.DATA_DIR, "reports")
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, f"tmp-{uuid.uuid4().hex}.{ext}")
    size, ok = 0, False
    try:
        with open(tmp, "wb") as out:
            while chunk := await f.read(1024 * 1024):
                size += len(chunk)
                if size > REPORT_VIDEO_BYTES:
                    raise HTTPException(400, "動画は1本100MBまでです")
                out.write(chunk)
        ok = True
    finally:
        if not ok and os.path.exists(tmp):
            os.remove(tmp)
    return tmp, ext, size


async def _report_form(request):
    """JSON か multipart/form-data（画像・動画つき）。返すのは (項目の dict, 画像の生バイト列のリスト, 動画)。
    動画は (一時ファイル, 拡張子, バイト数) か None。"""
    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        b = await _json_body(request)
        return {k: b.get(k) for k in ("category", "body", "job_id", "consent")}, [], None
    form = await request.form()
    files = [f for f in form.getlist("images") if hasattr(f, "read") and (f.filename or f.size)]
    if len(files) > REPORT_IMAGES_MAX:
        raise HTTPException(400, f"画像は{REPORT_IMAGES_MAX}枚までです")
    raws = []
    for f in files:
        raw = await f.read(REPORT_IMAGE_BYTES + 1)
        if len(raw) > REPORT_IMAGE_BYTES:
            raise HTTPException(400, "画像は1枚10MBまでです")
        raws.append(raw)
    v = form.get("video")
    video = await _report_video(v) if hasattr(v, "read") and (v.filename or v.size) else None
    return {k: form.get(k) for k in ("category", "body", "job_id", "consent")}, raws, video


@app.post("/api/reports")
async def api_report(request: Request):
    u = require_api(request)
    b, raws, video = await _report_form(request)
    try:
        return await _add_report(u, b, raws, video)
    finally:
        if video and os.path.exists(video[0]):  # 400 で落ちたとき（受け付けたら移動済み）
            os.remove(video[0])


async def _add_report(u, b, raws, video):
    cat = b.get("category")
    if cat not in REPORT_CATEGORIES:
        raise HTTPException(400, "あてはまるものを1つ選んでください")
    body = str(b.get("body") or "").strip() or None
    if cat == "other" and not body:
        raise HTTPException(400, "その他を選んだときは内容を書いてください")
    if body and len(body) > REPORT_MAX:
        raise HTTPException(400, f"報告の内容は{REPORT_MAX}文字までです")
    jid = b.get("job_id") or None
    j = None
    if jid is not None:
        j = db.get_job(str(jid)) if JOB_ID_RE.match(str(jid)) else None
        if not j or j["user_id"] != u["id"]:
            raise HTTPException(400, "対象の動画・写真が見つかりません。選び直してください")
        if str(b.get("consent") or "") not in ("1", "true", "on"):
            raise HTTPException(400, REPORT_CONSENT_MSG)
    images = [await asyncio.to_thread(_report_image, raw) for raw in raws]  # 全部読めてから記録する
    rid = db.add_report(u["id"], cat, body, j["id"] if j else None)
    if images:
        d = retention.report_dir(rid)
        os.makedirs(d, exist_ok=True)
        for n, data in enumerate(images, 1):
            with open(os.path.join(d, f"{n}.jpg"), "wb") as f:
                f.write(data)
        db.update_report(rid, image_count=len(images))
    if video:
        d = retention.report_dir(rid)
        os.makedirs(d, exist_ok=True)
        os.replace(video[0], os.path.join(d, f"video.{video[1]}"))
        db.update_report(rid, video_name=f"video.{video[1]}")
    if j and j["kind"] == "video":  # 調査用に解析データを控える（失敗しても受け付けは止めない）
        try:
            if await asyncio.to_thread(retention.save_report_analysis, rid, j):
                db.update_report(rid, analysis=1)
        except Exception as e:
            log.warning("report #%s 解析データの控えに失敗: %s", rid, e)
            shutil.rmtree(os.path.join(retention.report_dir(rid), "analysis"), ignore_errors=True)
    target = f"{job_label(j)}（job={j['id']}）" if j else "なし"
    stage, label = REPORT_CATEGORIES[cat]
    discord.report(f"#{rid} {stage} › {label}\n通報者: {discord.who(u)}\n対象: {target}\n"
                   f"内容: {body[:200] if body else '（なし）'}" + (f"\n画像 {len(images)} 枚" if images else "")
                   + (f"\n動画 1本（{video[2] / 1048576:.0f}MB）" if video else "")
                   + ("\n対象の確認: 同意あり" if j else "")
                   + (f"\n{config.APP_BASE_URL}/admin/reports" if config.APP_BASE_URL else ""),
                   files=[(f"report{rid}_{n}.jpg", data) for n, data in enumerate(images, 1)])
    log.info("report #%s user=%s category=%s 画像 %d 枚 動画 %s", rid, u["id"], cat, len(images), "あり" if video else "なし")
    return JSONResponse({"id": rid}, status_code=201, headers=NO_STORE)


# ---------------------------------------------------------------- お支払い（Stripe）

def _base_url(request):
    return config.APP_BASE_URL or str(request.base_url).rstrip("/")


def _require_billing():
    if not billing.ready():
        raise HTTPException(503, "お支払いの受付は準備中です")


def _plan_body(b):
    plan, hq = b.get("plan"), bool(b.get("hq"))
    if plan not in quota.PAID:
        raise HTTPException(400, "有料プランを選んでください")
    if hq and plan not in quota.HQ_OPTION["plans"]:
        raise HTTPException(400, "高画質オプションはこのプランには付けられません")
    return plan, hq


def _require_sale(u, plan):
    """新しく売るプランか（旧プランは、いまその契約の人が高画質だけ変えるときに限る）。"""
    if plan not in quota.SALE and plan != u["plan"]:
        raise HTTPException(400, "このプランは新しい申し込みを受け付けていません")


def _require_open(u):
    """手動の購入・申し込みを受け付けるか。年内無料の人は、1/1 までは /start で選ぶ（二重の契約を防ぐ）。"""
    e = enroll.view(u)
    if e and e["editable"]:
        raise HTTPException(400, "年内は無料で使えます。1月1日からの使い方は、設定の「1月1日からの使い方」で変えられます")
    if not quota.billing_open():
        raise HTTPException(403, "いまは新しい申し込みと購入を受け付けていません。始まる日はプランの画面でお知らせします")


async def _open_checkout(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except billing.CheckoutPending as e:
        raise HTTPException(409, str(e))
    except stripe.StripeError as e:
        log.warning("checkout 失敗: %s", type(e).__name__)
        raise HTTPException(502, "決済サービスにつながりませんでした。請求はしていません。少し待ってもう一度お試しください")


@app.post("/api/billing/checkout")
async def api_checkout(request: Request):
    u = require_api(request)
    plan, hq = _plan_body(await _json_body(request))
    if plan not in quota.SALE:
        raise HTTPException(400, "このプランは新しい申し込みを受け付けていません")
    _require_billing()
    _require_open(u)
    if u.get("sub_status") in ("active", "trialing", "canceling", "past_due"):
        raise HTTPException(400, "すでに契約中です。プランの変更はこの画面の各プランから選んでください")
    url = await _open_checkout(billing.checkout_url, u, plan, hq, _base_url(request))
    return JSONResponse({"url": url}, headers=NO_STORE)


@app.post("/api/billing/tickets")
async def api_buy_tickets(request: Request):
    """チケット10枚の購入（Stripe Checkout へ）。"""
    u = require_api(request)
    _require_billing()
    _require_open(u)
    if quota.needs_card(u):
        raise HTTPException(403, quota.BLOCKED_MSG["card_required"])
    if u.get("sub_status") == "past_due":
        raise HTTPException(400, quota.BLOCKED_MSG["past_due"])
    url = await _open_checkout(billing.ticket_checkout_url, u, _base_url(request))
    return JSONResponse({"url": url}, headers=NO_STORE)


@app.get("/api/billing/tickets/{session_id}")
def api_ticket_status(request: Request, session_id: str):
    """購入した画面に戻ったときの確認（付与は Webhook。ここでは付いたかを見るだけ・本人の分だけ）。"""
    u = require_api(request)
    return JSONResponse({"granted": db.ticket_granted(u["id"], session_id), "tickets": _tickets(u, time.time())}, headers=NO_STORE)


def _require_sub(u, msgs=None, want="active"):
    if u.get("sub_status") != want or not u.get("stripe_subscription_id"):
        msg = (msgs or {"canceling": "解約処理中はプランを変えられません",
                        "past_due": "お支払いの確認ができていません。支払い方法を更新してください"}).get(u.get("sub_status"))
        raise HTTPException(400, msg or "契約がありません。プランを選んで申し込んでください")


@app.post("/api/billing/cancel")
async def api_cancel(request: Request):
    u = require_api(request)
    _require_billing()
    _require_sub(u, {"canceling": "すでに解約処理中です", "past_due": "お支払いの確認ができていません"})
    r = await asyncio.to_thread(billing.cancel_at_period_end, u)
    return JSONResponse({"ok": True, "until": (r or {}).get("until")}, headers=NO_STORE)


@app.post("/api/billing/resume")
async def api_resume(request: Request):
    u = require_api(request)
    _require_billing()
    _require_sub(u, {"active": "解約処理中ではありません", "past_due": "お支払いの確認ができていません"},
                 want="canceling")
    r = await asyncio.to_thread(billing.resume, u)
    return JSONResponse({"ok": True, "next": (r or {}).get("next")}, headers=NO_STORE)


@app.post("/api/billing/preview")
async def api_preview(request: Request):
    u = require_api(request)
    plan, hq = _plan_body(await _json_body(request))
    _require_sale(u, plan)
    _require_billing()
    _require_sub(u)
    pv = await asyncio.to_thread(billing.preview, u, plan, hq)
    return JSONResponse(pv, headers=NO_STORE)


@app.post("/api/billing/change")
async def api_change(request: Request):
    u = require_api(request)
    plan, hq = _plan_body(await _json_body(request))
    _require_sale(u, plan)
    _require_billing()
    _require_sub(u)
    try:
        done = await asyncio.to_thread(billing.change, u, plan, hq)
    except billing.PaymentFailed as e:
        raise HTTPException(402, str(e))
    return JSONResponse({"me": _me(db.get_user(u["id"])), "done": done,
                         "charged": (done or {}).get("charged", 0), "monthly": (done or {}).get("monthly")},
                        headers=NO_STORE)


@app.post("/api/billing/portal")
async def api_portal(request: Request):
    u = require_api(request)
    _require_billing()
    if not u.get("stripe_customer_id"):
        raise HTTPException(400, "お支払いの記録がありません")
    url = await asyncio.to_thread(billing.portal_url, u, _base_url(request))
    return JSONResponse({"url": url}, headers=NO_STORE)


@app.get("/billing/return")
def billing_return():
    return RedirectResponse("/home?paid=1", status_code=302)


@app.post("/stripe/webhook")
async def stripe_webhook(request: Request):
    """Stripe の通知（署名検証 → users に反映）。セッション不要。"""
    if not config.STRIPE_WEBHOOK_SECRET:
        log.info("billing(skip) webhook reason=鍵が未設定")
        return JSONResponse({"detail": "not configured"}, status_code=503)
    payload = await request.body()
    try:
        stripe.Webhook.construct_event(payload, request.headers.get("stripe-signature"), config.STRIPE_WEBHOOK_SECRET)
        event = json.loads(payload)
    except (ValueError, stripe.SignatureVerificationError):
        log.warning("stripe webhook 署名NG")
        return JSONResponse({"detail": "invalid signature"}, status_code=400)
    typ = await asyncio.to_thread(billing.apply_event, event, withdraw_user)
    log.info("stripe webhook %s %s%s", event.get("id"), event.get("type"), "" if typ else "（重複・処理済み）")
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------- LINE 公式アカウントの Webhook

def _line_events(events, ch):
    """受付用: follow・message(text) → 番号を割り当てて案内を返信（満員なら受付停止）。unfollow は何もしない。
    通知用: follow → 友だち・通知 ON（番号が無ければこの番号に）にして1通だけ返信／unfollow → 通知 OFF。message には何もしない。"""
    for ev in events:
        typ = ev.get("type")
        if ch["kind"] == "reception":
            if typ == "follow" or (typ == "message" and (ev.get("message") or {}).get("type") == "text"):
                _reception(ev, ch)
        elif typ == "follow":
            _line_friend(ev, 1, ch["no"])
            try:
                _friend_reply(ev, ch)
            except Exception as e:  # 返事に失敗しても記録は残し、同じ Webhook の残りも処理する
                log.warning("line friend reply 失敗 no=%s: %s", ch["no"], type(e).__name__)
        elif typ == "unfollow":
            _line_friend(ev, 0, ch["no"])


def _reception(ev, ch):
    uid = (ev.get("source") or {}).get("userId")
    if not uid:
        return
    no = db.assign(uid)
    target = db.channel(no) if no is not None else None
    text = notify.reception_text(target) if target else notify.RECEPTION_FULL
    log.info("line reception %s no=%s", ev.get("type"), no if target else "満員")
    notify.reply(ch["access_token"], ev.get("replyToken"), text)


def _line_friend(ev, on, no=1):
    """follow → 友だち・通知 ON／unfollow（ブロック）→ 友だちでない・通知 OFF。"""
    uid = (ev.get("source") or {}).get("userId")
    u = db.user_by("line_user_id", uid) if uid else None
    if u and u.get("line_channel_no") not in (None, no):  # 別の番号の公式 LINE は通知先でないので触らない
        log.info("line webhook %s 別番号 user=%s no=%s", ev.get("type"), u["id"], no)
        return
    if u:
        cols = {"line_friend": on, "notify": on}
        if on and u.get("line_channel_no") is None:
            cols["line_channel_no"] = no
        db.update_user(u["id"], **cols)
    elif uid:  # 登録前: 割り当て行に友だち状態を記録（ログインで users に引き継ぐ）
        db.set_assignment_friend(uid, no, on)
    log.info("line webhook no=%s %s user=%s", no, ev.get("type"), u["id"] if u else "-")


def _friend_reply(ev, ch):
    """通知用の公式 LINE を友だち追加した人への返事（replyToken・無料）。別の番号を追加した人・退会した人・停止中の人には返さない。"""
    uid = (ev.get("source") or {}).get("userId")
    if not uid:
        return
    u = db.user_by("line_user_id", uid)
    if (u["line_channel_no"] if u else db.assignment(uid)["channel_no"]) != ch["no"] or (u and u["status"] != "active"):
        return
    if not u:
        text, link = "友だち追加ありがとうございます。次に、アプリを開いて登録してください。", "/"
    elif quota.needs_card(u):
        text, link = _card_text(u), "/start"
    else:
        text, link = "通知を受け取れるようになりました。できあがりのお知らせがここに届きます。", "/home"
    notify.reply(ch["access_token"], ev.get("replyToken"), text + notify._link(link))


async def _line_webhook(request, ch):
    """署名検証 → 処理。LINE の再送を防ぐため、署名 NG 以外は常に 200 を返す。"""
    body = await request.body()
    want = base64.b64encode(hmac.new(ch["channel_secret"].encode(), body, hashlib.sha256).digest()).decode()
    if not hmac.compare_digest(want, request.headers.get("x-line-signature", "")):
        log.warning("line webhook 署名NG no=%s", ch["no"])
        return JSONResponse({"detail": "invalid signature"}, status_code=400)
    try:
        events = json.loads(body).get("events") or []
        await asyncio.to_thread(_line_events, events, ch)
    except Exception as e:  # 応答に失敗しても 200（再送させない）
        log.warning("line webhook 処理失敗 no=%s: %s", ch["no"], type(e).__name__)
    return JSONResponse({"ok": True})


@app.post("/line/webhook")
async def line_webhook(request: Request):
    """①の別名（DB の no=1 のシークレットで検証）。"""
    ch = db.channel(1)
    if not ch or not ch.get("channel_secret"):
        log.info("line webhook(skip) reason=①のチャネルシークレット未設定")
        return JSONResponse({"ok": True})
    return await _line_webhook(request, ch)


@app.post("/line/webhook/{no}")
async def line_webhook_no(request: Request, no: int):
    """番号ごとの公式 LINE（その番号のシークレットで署名検証）。無い・止めている番号は 404。"""
    ch = db.channel(no)
    if not ch or not ch["active"] or not ch.get("channel_secret"):
        raise HTTPException(404, "Not Found")
    return await _line_webhook(request, ch)


# ---------------------------------------------------------------- 運営の管理画面（/admin）

from .admin import router as admin_router  # noqa: E402  （admin は main の関数を使うので最後に読む）

app.include_router(admin_router)
