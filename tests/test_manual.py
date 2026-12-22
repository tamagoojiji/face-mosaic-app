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


def test_prices_match_code():
    t = re.sub(r"<[^>]+>", "", c.get("/manual/overview").text)
    s, p, k = quota.PLANS["standard"], quota.PLANS["premium"], quota.TICKET
    d = p["daily"]
    for want in (f"スタンダード　月{s['price']}円", f"写真 月{s['images']}枚・動画 月{s['video_count_month']}本",
                 f"プレミアム　月{p['price']}円", f"写真{d['images']}枚・動画{d['videos']}本・動画の合計{d['video_sec'] // 60}分",
                 f"チケット{k['count']}枚　{k['price']}円", f"写真1枚に{k['image']}枚、動画1本に{k['video']}枚", f"買った日から{k['days']}日",
                 f"月＋{quota.HQ_OPTION['price']}円", f"動画は1本{s['video_len'] // 60}分まで"):
        assert want in t, want
