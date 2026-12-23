"""運営の設定（settings テーブル）を変える CLI。管理画面（③b）ができるまでの代わり。

  python scripts/settings.py list
  python scripts/settings.py get campaign_on
  python scripts/settings.py set campaign_on 1
  python scripts/settings.py set campaign_from 2026-11-01   # 空にするときは ""

VPS では: docker exec face-mosaic-app python scripts/settings.py list
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app.services import quota  # noqa: E402

KEYS = {
    "campaign_on": "リリース記念 1=ON / 0=OFF",
    "campaign_from": "リリース記念の開始日 YYYY-MM-DD（空=制限なし）",
    "campaign_to": "リリース記念の終了日 YYYY-MM-DD（その日を含む・空=制限なし）",
    "campaign_images": "リリース記念中の無料プランの画像枚数/月",
    "campaign_videos": "リリース記念中の無料プランの1分動画の本数/月",
    "source_retention_hours": "元動画・元画像・解析データを消すまでの時間（既定は環境変数 SOURCE_RETENTION_HOURS）",
    "output_retention_days": "完成品の保存日数（既定は環境変数 OUTPUT_RETENTION_DAYS）",
    "idle_warn_hours": "選択・確認の放置で再通知するまでの時間",
    "idle_delete_hours": "選択・確認の放置で元動画・解析結果を削除するまでの時間",
    "mosaic_default": "モザイクの標準 block（ブロック粗め）| glass（すりガラス）",
    "signup_remaining": "新規登録の残り枠（空=制限なし・登録のたびに1減る・0で受付停止。既存の人のログイン・退会者の再登録は対象外）",
    "signup_tester_days": "新規登録した人をテスターにする日数（登録日を含む・0=通常の登録・2027-01-01 からの登録には使わない）",
    "signup_free_until": "年内無料: この日までに登録した人が対象 YYYY-MM-DD（その日を含む・空=使わない。過ぎたら通常登録＝年内はお試し7日・2027-01-01 からは無料の期間なし。signup_tester_days より優先）",
    "free_period_end": "年内無料: 無料の最終日 YYYY-MM-DD（その日を含む。翌日 0:00 から選んだものへ自動で移る。登録済みの人の日付は変わらない）",
    "signup_free_rejoin": "退会した人の登録し直しも年内無料に含める 1=含める / 0=含めない",
    "billing_start": "手動の購入・新規の申し込みを受け付け始める日 YYYY-MM-DD（日本時間 0:00・空=受け付けない）",
    "line_monthly_cap": "LINE 通知の1人あたり月の上限（契約・支払いなど大事な通知は対象外。超えたら画面だけで知らせる）",
    "notify_done": "完成（できました）の LINE 通知 1=送る / 0=送らない。OFF でも『選択の準備』は送る",
}


DATE_KEYS = ("campaign_from", "campaign_to", "signup_free_until", "free_period_end", "billing_start")


def bad_value(key, v):
    if key in DATE_KEYS and v:
        try:
            quota.day_start_ts(v)
        except ValueError:
            return "日付は YYYY-MM-DD で入れてください"
    if key in ("signup_free_until", "free_period_end"):
        until = v if key == "signup_free_until" else quota.setting("signup_free_until")
        end = v if key == "free_period_end" else quota.setting("free_period_end")
        if until and not until <= end:
            return f"登録の締切（{until}）は、無料の最終日（{end or '空'}）と同じ日か前にしてください"
    if key == "line_monthly_cap" and not v.isdigit():
        return "0 以上の数字で入れてください"
    if key == "signup_free_rejoin" and v not in ("0", "1"):
        return "0 か 1 で入れてください"
    return None


def main(argv):
    db.init()
    if len(argv) >= 1 and argv[0] == "list":
        saved = db.all_settings()
        for k, desc in KEYS.items():
            print(f"{k}={quota.setting(k)}{'' if k in saved else '（既定）'}  # {desc}")
        print(f"→ いまリリース記念は {'有効' if quota.campaign_active() else '無効'}")
        return 0
    if len(argv) == 2 and argv[0] == "get":
        print(quota.setting(argv[1]) if argv[1] in KEYS else db.get_setting(argv[1], ""))
        return 0
    if len(argv) == 3 and argv[0] == "set":
        if argv[1] not in KEYS:
            print(f"知らないキーです: {argv[1]}（使えるキー: {', '.join(KEYS)}）", file=sys.stderr)
            return 2
        bad = bad_value(argv[1], argv[2].strip())
        if bad:
            print(f"{argv[1]}: {bad}", file=sys.stderr)
            return 2
        db.set_setting(argv[1], argv[2].strip())
        print(f"{argv[1]}={argv[2].strip()}")
        print(f"→ いまリリース記念は {'有効' if quota.campaign_active() else '無効'}")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
