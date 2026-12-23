"""取扱説明書3本の表示・旧説明書からの転送・アプリ内のリンク・料金の数字がコードと合うこと。"""

import os
import re
import sys
import tempfile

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
from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402
from app.services import quota  # noqa: E402

PAGES = ("overview", "photo", "video")
c = TestClient(main.app, follow_redirects=False)


@pytest.mark.parametrize("name", PAGES)
def test_page_shown_without_login(name):
    r = c.get("/manual/" + name)
    assert r.status_code == 200 and "{{" not in r.text
    assert c.get(f"/manual/{name}.html").text == r.text  # 互いのリンクは .html 付き
    for k in PAGES:
        assert f'href="{k}.html"' in r.text
    assert 'href="/home"' in r.text


@pytest.mark.parametrize("name", ("quick", "guide", "quick.html", "guide.html"))
def test_old_manual_goes_to_overview(name):
    r = c.get("/manual/" + name)
    assert r.status_code == 302 and r.headers["location"] == "/manual/overview"


def test_only_listed_files_are_public():
    for name in ("素材の出典.md", "pamphlet", "overview-390.png", "img/overview-390.png", "nothing"):
        assert c.get("/manual/" + name).status_code == 404


def test_links_in_app_point_to_new_manual():
    for f in ("web/home.html", "web/settings.html", "web/start.html", "app/main.py"):
        with open(os.path.join(ROOT, f), encoding="utf-8") as fp:
            s = fp.read()
        assert "/manual/overview" in s and "/manual/quick" not in s and "/manual/guide" not in s, f


def test_notice_page_still_served(monkeypatch, tmp_path):
    """お知らせ（git 管理外で本番に直接置く）は転送せずそのまま出す。"""
    (tmp_path / "update-2026-11-05.html").write_text("お知らせ", encoding="utf-8")
    monkeypatch.setattr(main, "MANUAL", str(tmp_path))
    assert c.get("/manual/update-2026-11-05").text == "お知らせ"


def test_release_list_has_every_image():
    """git に入らない画像なので、反映手順の一覧と3本が使う画像がずれないようにする。"""
    used = set()
    for name in PAGES + ("register",):
        used |= set(re.findall(r'src="img/([^"]+)"', c.get("/manual/" + name).text))
    with open(os.path.join(ROOT, "docs/release-2026-12.md"), encoding="utf-8") as f:
        listed = {n for line in re.findall(r"^`([gr]-[^`]+)`$", f.read(), re.M) for n in line.split()}
    assert used == listed and all(re.fullmatch(r"[0-9a-z-]+\.png", n) for n in used)


def text(name):
    return re.sub(r"<[^>]+>", "", c.get("/manual/" + name).text)


def test_contract_and_hq_notes():
    t = text("overview")
    for want in ("7日を過ぎると、次の更新日に自動で退会になり、写真と動画も消えます", "2026年12月23日から25日まで（日本時間）に LINE で登録", "取りやめると請求はなく、12月31日までは無料",
                 "元の写真・動画完成から24時間", "完成した写真・動画30日", "確認の途中3時間", "送信の途中で止めた動画24時間"):
        assert want in t, want
    trial = quota.PLANS["free"]
    assert f"写真{trial['images']}枚と動画{trial['video_count_month']}本まで無料" in t
    v = text("video")
    for want in ("スマホで見るだけなら、ほとんど分かりません", "1080p・30コマで撮った動画は、付けても同じ", "HDR の動画は、付けても普通の色",
                 "約13分", "ほかの人の動画も待つ"):
        assert want in v, want


def test_register_page():
    """登録の手順: 対象の期間・自動の請求・取りやめが書いてあり、金額とボタン名がコードと合う。"""
    r = c.get("/manual/register")
    assert r.status_code == 200 and "{{" not in r.text
    assert 'href="register.html"' in c.get("/manual/overview").text
    for href in ('href="/"', 'href="photo.html"', 'href="video.html"', 'href="https://www.instagram.com/tamago_parktips/"'):
        assert href in r.text, href
    t = text("register")
    s, p, k, d = quota.PLANS["standard"], quota.PLANS["premium"], quota.TICKET, quota.PLANS["premium"]["daily"]
    for want in ("2026年12月23日〜25日に登録し、カードの登録まで終えた人は、12月31日まで無料", "2027年1月1日に、選んだものへ自動で移り、登録したカードに自動で請求します",
                 "12月31日までに取りやめれば、請求はありません", "26日以降に登録する人は対象外", "いまの請求は0円",
                 f"スタンダード　月{s['price']}円写真 月{s['images']}枚・動画 月{s['video_count_month']}本", f"プレミアム　月{p['price']}円",
                 f"写真{d['images']}枚・動画{d['videos']}本・動画の合計{d['video_sec'] // 60}分", f"チケット{k['count']}枚　{k['price']}円",
                 f"写真1枚に{k['image']}枚、動画1本に{k['video']}枚", f"付いた日から{k['days']}日"):
        assert want in t, want
    assert (quota.ENROLL_FROM, quota.SETTING_DEFAULTS["signup_free_until"], quota.SETTING_DEFAULTS["free_period_end"]) == \
        ("2026-12-23", "2026-12-25", "2026-12-31")
    screens = ""
    for f in ("login", "welcome", "agree", "start", "settings", "home"):
        with open(os.path.join(ROOT, f"web/{f}.html"), encoding="utf-8") as fp:
            screens += fp.read()
    for label in ("LINEでログインする", "受付の公式 LINE を友だち追加する", "金額と条件を確かめる", "カードの登録が終わりました",
                  "選んだものを変える", "1月1日からの自動の請求を取りやめる", "公式アカウントを追加する"):
        assert label in t and label in screens, label


def test_prices_match_code():
    t = text("overview")
    s, p, k = quota.PLANS["standard"], quota.PLANS["premium"], quota.TICKET
    d = p["daily"]
    for want in (f"スタンダード　月{s['price']}円", f"写真 月{s['images']}枚・動画 月{s['video_count_month']}本",
                 f"プレミアム　月{p['price']}円", f"写真{d['images']}枚・動画{d['videos']}本・動画の合計{d['video_sec'] // 60}分",
                 f"チケット{k['count']}枚　{k['price']}円", f"写真1枚に{k['image']}枚、動画1本に{k['video']}枚", f"買った日から{k['days']}日",
                 f"月＋{quota.HQ_OPTION['price']}円", f"動画は1本{s['video_len'] // 60}分まで"):
        assert want in t, want
