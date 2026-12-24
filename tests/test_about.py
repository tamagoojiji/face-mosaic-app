"""紹介ページ（/about）: ログイン無しで出る・検索に出さない・料金がコードと合う・無料のそばに条件がある・画像がそろう。"""

import os
import re
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="fm-test-"))
os.environ.setdefault("STRIPE_WEBHOOK_SECRET", "whsec_test")
os.environ.setdefault("STRIPE_SECRET_KEY", "sk_test_dummy")
for k in ("LINE_MSG_CHANNEL_ACCESS_TOKEN", "DISCORD_WEBHOOK_ALERTS", "DISCORD_WEBHOOK_REPORTS", "DISCORD_WEBHOOK_USAGE",
          "APP_BASE_URL"):
    os.environ.pop(k, None)

from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402
from app.services import quota  # noqa: E402

c = TestClient(main.app, follow_redirects=False)


def text():
    return re.sub(r"<[^>]+>", "", re.sub(r"<(style|script)>.*?</\1>", "", c.get("/about").text, flags=re.S))


def test_shown_without_login_and_not_indexed():
    r = c.get("/about")
    assert r.status_code == 200 and "{{" not in r.text and c.head("/about").status_code == 200
    assert '<meta name="robots" content="noindex">' in r.text
    assert r.text.count('href="/manual/register"') == 2


def test_signup_link_changes_in_one_place(monkeypatch):
    assert c.get("/about").text.count('href="/">登録する</a>') == 2
    monkeypatch.setattr(main, "ABOUT_SIGNUP", ("https://example.com/dm", "DM で相談する"))
    assert c.get("/about").text.count('href="https://example.com/dm">DM で相談する</a>') == 2


def test_images_exist_and_are_light():
    s = c.get("/about").text
    names = set(re.findall(r"/static/about/([\w.-]+)", s)) - {"photo-ogp.jpg"}  # photo-ogp.jpg は git 管理外（反映手順に書いてある）
    assert "/static/about/photo-ogp.jpg" in s
    sizes = [len(c.get("/static/about/" + n).content) for n in names if c.get("/static/about/" + n).status_code == 200]
    assert len(sizes) == len(names) == 13 and max(sizes) <= 300_000 and sum(sizes) <= 3_000_000


def test_prices_match_code():
    t, s, p, k = text(), quota.PLANS["standard"], quota.PLANS["premium"], quota.TICKET
    d = p["daily"]
    for want in (f"チケット {k['count']}枚{k['price']}円", f"写真1枚に{k['image']}枚、動画1本に{k['video']}枚", f"買った日から{k['days']}日",
                 f"スタンダード 月{s['price']}円", f"写真{s['images']}枚と動画{s['video_count_month']}本まで", f"プレミアム 月{p['price']}円",
                 f"1日に写真{d['images']}枚、動画{d['videos']}本、動画の合計{d['video_sec'] // 60}分まで", f"動画は1本{s['video_len'] // 60}分まで"):
        assert want in t, want


def test_free_offer_has_conditions_and_no_false_deadline():
    t = text()
    assert t.count("登録とログインには、LINEのアカウントを使います") == 2
    offer = "12月31日までに登録すると、12月31日まで無料です。"
    assert t.count(offer) == 2
    for part in t.split(offer)[1:]:
        assert "カードの登録が必要です。1月1日から、選んだプランかチケットの料金が自動で請求されます" in part[:120]
    for ng in ("25日", "27日", "今だけ", "限定", "最後のチャンス", "クリスマス", "サンタ"):
        assert ng not in t, ng


def test_instagram_on_iphone_gets_copy_not_dead_link():
    """iPhone の Instagram では instagram://extbrowser が開かなかった（2026-12-24 に実機で確認）。代わりに URL のコピーを案内する。"""
    for path in ("/about", "/manual/register"):
        s = c.get(path).text
        assert "extbrowser" not in s and "URLをコピー" in s and "Safariを<wbr>開いて、" in s
