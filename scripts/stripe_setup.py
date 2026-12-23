"""Stripe の商品・価格・Webhook・ポータル設定を作る／そろえる（冪等・何度実行してもよい）。

  python scripts/stripe_setup.py            # 実行（STRIPE_SECRET_KEY が要る）
  python scripts/stripe_setup.py --dry-run  # 作成予定を表示するだけ（鍵なしで可・DB も触らない）

VPS では: docker exec face-mosaic-app python scripts/stripe_setup.py
標準出力は ID と件数だけ（鍵は出さない）。価格ID・ポータル設定IDは settings テーブルに保存する。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import stripe  # noqa: E402

from app import config, db  # noqa: E402

# (settings のキー, lookup_key, 商品名, 円, 毎月か)。毎月=False は買い切り
# 旧プラン（画像のみ・動画A・動画B）の商品は新規に売らないので、ここでは作らない・触らない（settings の価格IDも残す）
PRICES = (("standard", "fm_standard_300", "スタンダード", 300, True),
          ("premium", "fm_premium_500", "プレミアム", 500, True),
          ("hq", "fm_hq_500", "高画質オプション", 500, True),
          ("ticket", "fm_ticket10_200", "チケット10枚", 200, False))
# 旧商品（docs/external-ids.md・2026-10-26 価格改定でアーカイブ。価格は商品の既定価格なので商品ごと止める）
OLD_PRODUCTS = ("prod_VVLoTIM3d8p0EP", "prod_VVLpJlHhbUxKGw", "prod_VVLp4pIQb9ifqS", "prod_VVLpWvGmYuNyI9")
WEBHOOK_ID = "we_1UVTEpCK9wiENSxsch2dg6I7"  # 2026-10-28 本番モードで発行（テスト環境の we_1UUjJ8… は本番では使わない。we_1UVT7W… は誤ってテスト環境に作ったもの・削除）
WEBHOOK_EVENTS = ["checkout.session.completed", "customer.subscription.created", "customer.subscription.updated",
                  "customer.subscription.deleted", "invoice.payment_failed", "invoice.paid"]
PORTAL = {"features": {"payment_method_update": {"enabled": True},
                       "subscription_cancel": {"enabled": False},  # 解約はアプリ内「解約する」だけ
                       "subscription_update": {"enabled": False},
                       "invoice_history": {"enabled": True}},
          "business_profile": {"headline": "らくらくモザイク"}}


def dry_run():
    for key, lk, name, yen, monthly in PRICES:
        print(f"price {key}: lookup_key={lk} 商品「{name}」 {yen}円{'/月' if monthly else '（買い切り）'}（無ければ作成）→ settings stripe_price_{key}")
    print(f"旧商品のアーカイブ: {len(OLD_PRODUCTS)} 件 {', '.join(OLD_PRODUCTS)}")
    print(f"webhook {WEBHOOK_ID}: enabled_events {len(WEBHOOK_EVENTS)} 件 {', '.join(WEBHOOK_EVENTS)}")
    print("portal: 設定を1つ作成（カード変更ON・解約OFF・プラン切替OFF・請求履歴ON）→ settings stripe_portal_config"
          "（既にあれば同じ内容に同期）")
    print("dry-run: Stripe と DB には何もしていません")
    return 0


def check_price(p, lk, yen, monthly):
    """既存の価格が思っている内容か（金額・通貨・毎月／買い切り）。違えば止める（別の金額で売らないため）。"""
    rec = p.get("recurring") or {}
    ok = p["currency"] == "jpy" and p["unit_amount"] == yen and (
        (rec.get("interval") == "month" and (rec.get("interval_count") or 1) == 1) if monthly else not rec)
    if not ok:
        raise SystemExit(f"lookup_key={lk} の既存の価格 {p['id']} が想定（{yen}円・{'毎月' if monthly else '買い切り'}）と違います。"
                         "Stripe のダッシュボードで確かめてください（この価格は保存していません）")


def run():
    if not config.STRIPE_SECRET_KEY:
        print("STRIPE_SECRET_KEY が未設定です（.env に入れてから実行してください）", file=sys.stderr)
        return 2
    stripe.api_key = config.STRIPE_SECRET_KEY
    db.init()
    made = 0
    for key, lk, name, yen, monthly in PRICES:
        found = stripe.Price.list(lookup_keys=[lk], active=True, limit=1).to_dict()["data"]
        if found:
            check_price(found[0], lk, yen, monthly)
            pid, how = found[0]["id"], "既存"
        else:
            kw = {"recurring": {"interval": "month"}} if monthly else {}
            # idempotency_key: 作成の応答だけ届かなかったときの再実行で、商品を二重に作らない
            pid = stripe.Price.create(currency="jpy", unit_amount=yen, lookup_key=lk, product_data={"name": name},
                                      idempotency_key=f"fm-setup-{lk}", **kw)["id"]
            how, made = "作成", made + 1
        db.set_setting(f"stripe_price_{key}", pid)
        print(f"price {key}: {pid}（{how}）")
    archived = 0
    for pid in OLD_PRODUCTS:
        try:
            if stripe.Product.retrieve(pid)["active"]:
                stripe.Product.modify(pid, active=False)
                archived += 1
        except stripe.InvalidRequestError as e:
            print(f"旧商品 {pid}: スキップ（{getattr(e, 'code', None) or type(e).__name__}）")
    print(f"旧商品のアーカイブ: {archived} 件（対象 {len(OLD_PRODUCTS)} 件）")
    we = stripe.WebhookEndpoint.modify(WEBHOOK_ID, enabled_events=WEBHOOK_EVENTS)
    print(f"webhook {we['id']}: enabled_events {len(we['enabled_events'])} 件")
    cfg = db.get_setting("stripe_portal_config")
    if cfg:
        try:
            stripe.billing_portal.Configuration.modify(cfg, **PORTAL)
            print(f"portal: {cfg}（既存・同期）")
        except stripe.InvalidRequestError as e:  # テスト環境で作った ID が settings に残っているとき（本番化）は作り直す
            print(f"portal: {cfg} は無い（{getattr(e, 'code', None) or type(e).__name__}）→ 作成し直す")
            cfg = ""
    if not cfg:
        cfg = stripe.billing_portal.Configuration.create(**PORTAL)["id"]
        db.set_setting("stripe_portal_config", cfg)
        print(f"portal: {cfg}（作成）")
    print(f"完了: 価格の作成 {made} 件")
    return 0


if __name__ == "__main__":
    sys.exit(dry_run() if "--dry-run" in sys.argv[1:] else run())
