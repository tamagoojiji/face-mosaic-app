"""プランと上限・チケット（DESIGN 2節 料金）。リリース記念は settings の campaign_* で切り替える。
使う順番は「お試し・サブスクの枠 → 足りなければチケット」。数えるのは受け取り完了時で、枠の判定と記録は1つの
トランザクションで行う（同時に送っても二重に使わない・マイナスにならない）。
role=tester は枚数・本数の月上限なし・お試し期限なし（1本の長さ・容量はプランのまま）。tester_until を過ぎたら通常扱い。"""

import datetime
import time
import zoneinfo

from .. import config, db

# 旧プラン（image・video_a・video_b）は新規に売らない。すでに付いている人はそのまま使える。
# price = リリース記念価格（期限までの申し込み・続けている間ずっと）、regular_price = 定価。None = 無制限。video_sec_month=0 かつ video_count_month=0 は「動画なし」
PLANS = {
    "free": {"label": "無料", "price": 0, "regular_price": 0, "video_sec_month": 0, "video_count_month": 1, "video_len": 180,
             "images": 5, "quality": "1080p・30fps"},
    "image": {"label": "画像のみ", "price": 500, "regular_price": 1000, "video_sec_month": 0, "video_count_month": 0, "video_len": 0,
              "images": 100, "quality": "画像は長辺4000pxまで"},
    "video_a": {"label": "動画A", "price": 980, "regular_price": 1480, "video_sec_month": 600, "video_count_month": None, "video_len": 180,
                "images": 100, "quality": "1080p・30fps"},
    "video_b": {"label": "動画B", "price": 1480, "regular_price": 1980, "video_sec_month": 5400, "video_count_month": None, "video_len": 180,
                "images": None, "quality": "1080p・30fps"},
    "standard": {"label": "スタンダード", "price": 300, "regular_price": 300, "video_sec_month": None, "video_count_month": 10,
                 "video_len": 180, "images": 50, "quality": "1080p・30fps"},
    # daily = 1日の上限（日本時間 0:00 で切り替え）。月の上限は無し
    "premium": {"label": "プレミアム", "price": 500, "regular_price": 500, "video_sec_month": None, "video_count_month": None,
                "video_len": 180, "images": None, "quality": "1080p・30fps",
                "daily": {"images": 100, "videos": 20, "video_sec": 1800}},
}
JST = zoneinfo.ZoneInfo("Asia/Tokyo")
PLAN_ORDER = ("free", "image", "video_a", "video_b", "standard", "premium")
LEGACY = ("image", "video_a", "video_b")
SALE = ("standard", "premium")  # 新規に申し込めるプラン（記念価格／定価の区別なし）
PAID = LEGACY + SALE
# チケット（買い切り）。有効期限の日数はここだけで変える（規約・説明書の表示は main._render がこの値を差し込む）。
# 180日を超えると資金決済法の前払式支払手段にあたるおそれがあるので、延ばすときは先に確認する
TICKET_VALID_DAYS = 90
TICKET_VIDEO_LEN = 180  # チケットで送る動画の1本の長さ（どのプランも同じ3分）
TICKET = {"count": 10, "price": 200, "days": TICKET_VALID_DAYS, "image": 1, "video": 3}
# 年内無料の人が登録のときに選ぶもの（1/1 から自動で移る先）
ENROLL_CHOICES = SALE + ("ticket",)
ENROLL_FROM = "2026-12-23"  # この日（日本時間）以降の登録者が対象。それより前からのテスターには求めない
PAID_FROM = "2027-01-01"  # この日（日本時間）以降は、登録しても無料の期間（お試し）を付けない
# 高画質オプション（月＋500円・下のプランだけ）。解析は 1080p・30fps のまま、書き出しだけ元の解像度・fps（HDR は SDR に変換）
HQ_OPTION = {"label": "高画質オプション", "price": 500, "plans": ("video_a", "video_b", "standard", "premium"),
             "quality": "元の解像度と fps で書き出し", "note": "HDR は通常の色（SDR）に変換して書き出し"}
SETTING_DEFAULTS = {"launch_price_until": "",  # リリース記念価格の申し込み期限（YYYY-MM-DD・その日を含む・空=記念価格なし）
                    "campaign_on": "0", "campaign_from": "", "campaign_to": "",
                    "campaign_images": "10", "campaign_videos": "3",
                    # 運営の上書き（管理画面の設定）。既定は環境変数（config）の値
                    "source_retention_hours": f"{config.SOURCE_RETENTION_HOURS:g}",
                    "output_retention_days": f"{config.OUTPUT_RETENTION_DAYS:g}",
                    "idle_warn_hours": f"{config.IDLE_WARN_HOURS:g}",
                    "idle_delete_hours": f"{config.IDLE_DELETE_HOURS:g}",
                    "mosaic_default": "block",  # block（ブロック粗め）| glass（すりガラス）
                    "signup_remaining": "",  # 新規登録の残り枠（空=制限なし・登録のたびに1減る・0で受付停止）
                    "signup_tester_days": "0",  # 新規登録した人をテスターにする日数（登録日を含む・0=通常の登録）
                    # 年内無料: signup_free_until までに登録した人は free_period_end まで無料（どちらもその日を含む）。
                    # signup_free_until が空なら使わない。過ぎたら通常登録（signup_tester_days より優先）
                    "signup_free_until": "2026-12-31", "free_period_end": "2026-12-31",
                    "signup_free_rejoin": "1",  # 退会した人の登録し直しも年内無料に含める 1=含める / 0=含めない
                    "billing_start": "",  # 手動の購入・新規の申し込みを受け付け始める日（日本時間 0:00・空=受け付けない）
                    "line_monthly_cap": "30",  # LINE 通知の1人あたり月の上限（契約の大事な通知は対象外）
                    "notify_done": "1"}  # 完成（できました）の LINE 通知 1=送る / 0=送らない


def setting(key):
    return db.get_setting(key, SETTING_DEFAULTS.get(key))


def setting_num(key):
    try:
        return float(setting(key))
    except (TypeError, ValueError):
        return float(SETTING_DEFAULTS[key])


def source_hours():
    """元動画・元画像・解析データを消すまでの時間。"""
    return setting_num("source_retention_hours")


def output_days():
    """完成品の保存日数。"""
    return setting_num("output_retention_days")


def idle_warn_hours():
    return setting_num("idle_warn_hours")


def idle_delete_hours():
    return setting_num("idle_delete_hours")


def signup_tester_days():
    """新規登録した人をテスターにする日数（不正な値は 0＝通常の登録）。"""
    try:
        return max(0, int(setting("signup_tester_days")))
    except (TypeError, ValueError):
        return 0


def day_start_ts(date_str, plus_days=0):
    """"YYYY-MM-DD"（＋plus_days 日）→ 日本時間 0:00 の epoch。形式不正は ValueError。"""
    d = datetime.date.fromisoformat(date_str) + datetime.timedelta(days=plus_days)
    return datetime.datetime(d.year, d.month, d.day, tzinfo=JST).timestamp()


def _date_setting(key):
    return (setting(key) or "").strip()


def enroll_window(now=None):
    """いま登録した人が年内無料の対象なら、有料が始まる時刻（無料の最終日の翌日 0:00 JST）。対象外は None。
    PAID_FROM からの登録は、設定の日付を先に延ばしてあっても対象にしない。"""
    now = time.time() if now is None else now
    if now >= day_start_ts(PAID_FROM):
        return None
    until, end = _date_setting("signup_free_until"), _date_setting("free_period_end")
    if not until or not end:
        return None
    try:
        if not day_start_ts(ENROLL_FROM) <= now < day_start_ts(until, 1):
            return None
        start = day_start_ts(end, 1)
    except ValueError:  # 書き間違いで無料を広げない
        return None
    return start if now < start else None


def trial_end(now=None):
    """いま登録した人（年内無料の対象でない人）のお試しの期限。PAID_FROM からの登録には付けず、その前の登録でも PAID_FROM は越えない。"""
    now = time.time() if now is None else now
    return max(now, min(now + db.TRIAL_DAYS * 86400, day_start_ts(PAID_FROM)))


def no_trial(user):
    """登録したときからお試しが無い人（1/1 からの登録）。画面の文を分けるため。"""
    t, c = user.get("trial_ends_at"), user.get("created_at")
    return t is not None and c is not None and t <= c


def billing_open(now=None):
    """手動の購入・新規の申し込みを受け付けるか（開始日の日本時間 0:00 から。空・不正は受け付けない）。"""
    raw = _date_setting("billing_start")
    try:
        return bool(raw) and (time.time() if now is None else now) >= day_start_ts(raw)
    except ValueError:
        return False


def day_of(ts=None):
    """1日の上限に使う日付（日本時間）。"""
    return datetime.datetime.fromtimestamp(time.time() if ts is None else ts, JST).date().isoformat()


def line_cap():
    try:
        return max(0, int(setting("line_monthly_cap")))
    except (TypeError, ValueError):
        return int(SETTING_DEFAULTS["line_monthly_cap"])


def ticket_expiry(now=None):
    """付いた日から TICKET_VALID_DAYS 日後の日の終わり（翌日 0:00 JST）。"""
    d = datetime.datetime.fromtimestamp(time.time() if now is None else now, JST).date()
    return day_start_ts(d.isoformat(), TICKET_VALID_DAYS + 1)


def default_style():
    """新しいジョブのモザイクの種類（jobs.mosaic_style の値: pixel | blur）。"""
    return "blur" if setting("mosaic_default") == "glass" else "pixel"


def month_of(ts=None):
    return day_of(ts)[:7]  # 日本時間


def campaign_active(today=None):
    if setting("campaign_on") != "1":
        return False
    today = today or datetime.date.today().isoformat()
    f, t = (setting("campaign_from") or "").strip(), (setting("campaign_to") or "").strip()
    return (not f or today >= f) and (not t or today <= t)


def launch_until():
    return (setting("launch_price_until") or "").strip()


def launch_active(today=None):
    """いま申し込むとリリース記念価格になるか（期限は日本時間のその日を含む）。"""
    until = launch_until()
    if not until:
        return False
    today = today or datetime.datetime.now(JST).date().isoformat()
    return today <= until


def uses_launch(user):
    """この人の価格がリリース記念価格か。契約中は launch_price のまま、未契約なら申し込み時点の期間で決まる。"""
    if user.get("launch_price"):
        return True
    return not user.get("stripe_subscription_id") and launch_active()


def price_yen(user, plan):
    return PLANS[plan]["price" if uses_launch(user) else "regular_price"]


def fmt_sec(sec):
    sec = int(round(max(0, sec)))
    if sec < 60:
        return f"{sec}秒"
    return f"{sec // 60}分{sec % 60}秒" if sec % 60 else f"{sec // 60}分"


def _campaign_for(user):
    """その人の登録日（日本時間）が記念期間内か。登録日が無ければ今日で判定。"""
    created = user.get("created_at")
    if created is None:
        return campaign_active()
    return campaign_active(today=datetime.datetime.fromtimestamp(created, JST).date().isoformat())


def tester_until_ts(date_str):
    """"YYYY-MM-DD" → 日本時間のその日の翌日 0:00 の epoch（その日を含む）。空・None は None、形式不正は ValueError。"""
    if not date_str:
        return None
    d = datetime.datetime.strptime(date_str, "%Y-%m-%d").date() + datetime.timedelta(days=1)
    return datetime.datetime(d.year, d.month, d.day, tzinfo=JST).timestamp()


def is_tester(user, now=None):
    """テスターとして扱うか（role=tester かつ期限なし or 期限前）。"""
    until = user.get("tester_until")
    return user.get("role") == "tester" and (until is None or (now or time.time()) < until)


def limits(user):
    """プランの上限。記念増量は登録日で判定（期間中に登録した人はお試し終了まで増量のまま）。"""
    plan = user.get("plan") if user.get("plan") in PLANS else "free"
    p = dict(PLANS[plan], plan=plan, campaign=False, hq=bool(user.get("hq")) and plan in HQ_OPTION["plans"],
             tester=is_tester(user))
    if plan == "free" and _campaign_for(user):
        p.update(campaign=True, images=int(setting("campaign_images") or 10),
                 video_count_month=int(setting("campaign_videos") or 3))
    if p["tester"]:
        p.update(campaign=False, images=None, video_sec_month=None, video_count_month=None, daily=None)
    p["video_allowed"] = bool(p["video_len"]) and (p["video_sec_month"] != 0 or p["video_count_month"] != 0)
    p["video_len"] = min(p["video_len"], config.MAX_VIDEO_SEC) if p["video_allowed"] else 0
    return p


def _remaining(lim, u, day):
    rem = {"images": None if lim["images"] is None else max(0, lim["images"] - u["image_count"]),
           "video_sec": None, "video_count": None, "day": None}
    if lim["video_allowed"]:
        if lim["video_sec_month"]:
            rem["video_sec"] = max(0.0, lim["video_sec_month"] - u["video_seconds_used"])
        if lim["video_count_month"]:
            rem["video_count"] = max(0, lim["video_count_month"] - u["video_count"])
    if lim.get("daily"):
        dl = lim["daily"]
        rem["day"] = {"images": max(0, dl["images"] - day["image_count"]),
                      "videos": max(0, dl["videos"] - day["video_count"]),
                      "video_sec": max(0.0, dl["video_sec"] - day["video_seconds_used"])}
    return rem


def status(user, now=None):
    """プラン・今月（と今日）の使用量・残り（画面と API 用）。"""
    lim = limits(user)
    u = db.get_usage(user["id"], month_of(now))
    day = db.get_daily(user["id"], day_of(now))
    return {"limits": lim, "usage": u, "usage_day": day, "remaining": _remaining(lim, u, day)}


BLOCKED_MSG = {"trial_expired": "使うには、プランかチケットを選んでください",
               "past_due": "お支払いの確認ができていません。支払い方法を更新してください",
               "card_required": "使い方を選んでカードを登録すると使えます。ホームを開くと続きから進めます"}


def needs_card(user, now=None):
    """年内無料の人で、カードの登録がまだか（一度登録して取りやめた人は年内そのまま使える）。"""
    if user.get("role") == "admin" or not user.get("id"):
        return False
    e = db.enrollment(user["id"])
    return bool(e) and e["state"] == "need_card" and (time.time() if now is None else now) < e["start_at"]


def trial_over(user, now=None):
    """無料で使える期間が終わっているか（プランの枠が無い。チケットがあれば使える）。"""
    if user.get("role") == "admin":
        return False
    now = time.time() if now is None else now
    t = user.get("trial_ends_at")
    return (user.get("plan") or "free") == "free" and bool(user.get("line_user_id")) and t is not None \
        and t <= now and not is_tester(user, now)


def blocked(user, now=None):
    """利用停止の理由: "trial_expired"（無料で使える期間が無いか終わっていて、使えるチケットも無い）| "past_due"（決済失敗の猶予中）|
    "card_required"（年内無料でカード未登録）| None。"""
    if user.get("role") == "admin":
        return None
    if user.get("sub_status") == "past_due":
        return "past_due"
    if needs_card(user, now):
        return "card_required"
    if trial_over(user, now) and db.ticket_balance(user.get("id"), now) <= 0:
        return "trial_expired"
    return None


def job_blocked(user, job):
    """選び直し・書き出しを止める理由。チケットで送った分は、使い切ったあとも最後まで進められる。"""
    b = blocked(user)
    return None if b == "trial_expired" and (job or {}).get("ticket_count") else b


def _image_reason(lim, rem):
    if rem["images"] is not None and rem["images"] <= 0:
        return f"今月の写真は {lim['images']} 枚まで送れます。今月の分はもう使いきりました"
    if rem["day"] and rem["day"]["images"] <= 0:
        return f"写真は1日 {lim['daily']['images']} 枚まで送れます。今日の分はもう使いきりました（0:00 に戻ります）"
    return None


def _video_reason(lim, rem, duration):
    if not lim["video_allowed"]:
        if lim["plan"] == "image":
            return "画像のみプランでは動画は送れません"
        return f"無料プランでは動画は送れません（写真は月{lim['images']}枚まで）"
    if rem["video_count"] is not None and rem["video_count"] <= 0:
        return f"今月の動画は {lim['video_count_month']} 本まで送れます。今月の分はもう使いきりました"
    if rem["video_sec"] is not None and duration > rem["video_sec"] + 0.5:
        return f"今月の動画の残りは {fmt_sec(rem['video_sec'])} です（この動画は {fmt_sec(duration)}）"
    if rem["day"]:
        if rem["day"]["videos"] <= 0:
            return f"動画は1日 {lim['daily']['videos']} 本まで送れます。今日の分はもう使いきりました（0:00 に戻ります）"
        if rem["day"]["video_sec"] <= 0:
            return f"動画は1日 合計{fmt_sec(lim['daily']['video_sec'])}まで送れます。今日の分はもう使いきりました（0:00 に戻ります）"
        if duration > rem["day"]["video_sec"] + 0.5:
            return (f"今日の動画の残りは {fmt_sec(rem['day']['video_sec'])} です（この動画は {fmt_sec(duration)}。"
                    "0:00 に戻ります）")
    return None


def max_video_sec(lim):
    """1本の長さの上限。プランに動画の枠が無い人は、チケットで送れる長さ。"""
    return lim["video_len"] if lim["video_allowed"] else min(TICKET_VIDEO_LEN, config.MAX_VIDEO_SEC)


def _decide(user, kind, duration, u, day, balance, now):
    """枠で送るか、チケットで送るか、送れないか。{"msg": 送れない理由 or None, "tickets": 使う枚数（0=枠）}"""
    if user.get("sub_status") == "past_due" and user.get("role") != "admin":
        return {"msg": BLOCKED_MSG["past_due"], "tickets": 0}
    if needs_card(user, now):
        return {"msg": BLOCKED_MSG["card_required"], "tickets": 0}
    lim = limits(user)
    if kind == "video":
        length = max_video_sec(lim)
        if duration > length + 0.5 and (lim["video_allowed"] or balance >= TICKET["video"]):
            who = "" if trial_over(user, now) or not lim["video_allowed"] else f"{lim['label']}プランは"
            return {"msg": f"この動画は {fmt_sec(duration)} です。{who}1本{fmt_sec(length)}までです", "tickets": 0}
    if trial_over(user, now):
        msg = BLOCKED_MSG["trial_expired"]
    else:
        rem = _remaining(lim, u, day)
        msg = _image_reason(lim, rem) if kind == "image" else _video_reason(lim, rem, duration)
    if not msg:
        return {"msg": None, "tickets": 0}
    need = TICKET[kind]
    if balance >= need:
        return {"msg": None, "tickets": need}
    if balance > 0:
        msg += f"。チケットは残り {balance} 枚です（動画1本に {need} 枚要ります）"
    return {"msg": msg, "tickets": 0}


def quote(user, kind, duration=0.0, now=None):
    """いま送ったらどうなるか（送る前の画面と、受け取る前の確認用。記録はしない）。"""
    now = time.time() if now is None else now
    balance = db.ticket_balance(user["id"], now)
    d = _decide(user, kind, duration, db.get_usage(user["id"], month_of(now)), db.get_daily(user["id"], day_of(now)),
                balance, now)
    return dict(d, balance=balance)


def plan_video_sec(user, now=None):
    """枠だけで送れる動画の長さの上限（秒）。None=長さの残りの制限なし・0=枠では送れない。"""
    now = time.time() if now is None else now
    st = status(user, now)
    if trial_over(user, now) or _video_reason(st["limits"], st["remaining"], 0):
        return 0
    lefts = [v for v in (st["remaining"]["video_sec"], (st["remaining"]["day"] or {}).get("video_sec")) if v is not None]
    return min(lefts) if lefts else None


def check_video(user, duration):
    """送ってよければ None、だめなら理由の文。"""
    return quote(user, "video", duration)["msg"]


def check_image(user):
    return quote(user, "image")["msg"]


class OverQuota(Exception):
    """受け取りの直前に枠とチケットが無くなった（同時に送った等）。"""


class NeedTickets(OverQuota):
    """枠が無くチケットなら送れるが、本人がまだチケットを使うと選んでいない（黙って使わない）。"""


def need_tickets_msg(n):
    return f"ほかに送った分で枠を使い切りました。続けるにはチケットを{n}枚使います"


def _charge(user_id, job_id, kind, seconds, now, force, allow_tickets, job_cols):
    """枠かチケットを1件ぶん使い、jobs に記録する。判定から記録まで1つのトランザクション（書き込みロックを先に取る）。"""
    now = time.time() if now is None else now
    month, day = month_of(now), day_of(now)
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        user = dict(con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone())
        if user["status"] != "active":  # 送っている間に退会・停止した
            raise OverQuota("いまは送れません。ログインし直してください")
        d = _decide(user, kind, seconds, db.usage_in(con, user_id, month), db.daily_in(con, user_id, day),
                    db.ticket_balance_in(con, user_id, now), now)
        if d["msg"] and not force:
            raise OverQuota(d["msg"])
        if d["tickets"] and not allow_tickets:
            if not force:
                raise NeedTickets(need_tickets_msg(d["tickets"]))
            d["tickets"] = 0
        cols = dict(job_cols, usage_month=month, usage_day=day, ticket_count=d["tickets"] or None)
        if d["tickets"]:
            if not db.use_tickets_in(con, user_id, job_id, d["tickets"], now):
                raise OverQuota(BLOCKED_MSG["trial_expired"])
            cols["usage_sec"] = 0
        elif kind == "video":
            db.add_usage_in(con, user_id, month, day, seconds=seconds, videos=1)
            cols["usage_sec"] = seconds
        else:
            db.add_usage_in(con, user_id, month, day, images=1)
        cols["updated_at"] = now
        con.execute(f"UPDATE jobs SET {','.join(f'{k}=?' for k in cols)} WHERE id=?", [*cols.values(), job_id])
    return d["tickets"]


def count_image(user_id, job_id, force=False, now=None, allow_tickets=True, **job_cols):
    """写真を1枚数える（枠 → チケット）。使ったチケットの枚数を返す。無ければ OverQuota。
    force=True は運営の確認を通した分（枠が無くても通す）。"""
    return _charge(user_id, job_id, "image", 0.0, now, force, allow_tickets, job_cols)


def count_video(job, seconds, now=None, allow_tickets=True, **job_cols):
    """受け取り完了時に数える（失敗・放置削除で戻せるように job に記録する）。job_cols は同時に書く列（status など）。"""
    if not job.get("user_id"):
        if job_cols:
            db.update_job(job["id"], **job_cols)
        return 0
    return _charge(job["user_id"], job["id"], "video", round(seconds, 2), now, False, allow_tickets, job_cols)


def refund_video(job):
    """処理できなかった・放置で削除した動画の分を戻す（1回だけ）。戻した内容の文（戻すものが無ければ ""）を返す。"""
    if not job.get("user_id"):
        return ""
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        r = con.execute("SELECT usage_sec, usage_month, usage_day, created_at FROM jobs WHERE id=?", (job["id"],)).fetchone()
        if not r:
            return ""
        n = db.refund_tickets_in(con, job["id"], time.time())
        if n:
            return f"使ったチケット{n}枚は戻しました。"
        sec = r["usage_sec"] or 0
        if sec <= 0:
            return ""
        db.add_usage_in(con, job["user_id"], r["usage_month"] or month_of(r["created_at"]), r["usage_day"],
                        seconds=-sec, videos=-1)
        con.execute("UPDATE jobs SET usage_sec=0 WHERE id=?", (job["id"],))
    return "消費した分数は戻しました。"
