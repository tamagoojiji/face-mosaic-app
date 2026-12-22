# 年内無料・新料金の反映手順（2026-12）

実行はオーナーの指示が出てから。サーバーと場所は CLAUDE.md の「本番反映」と同じ（以下「本番」）。`<COMMIT>` は反映するコミット。

## 第1段階（登録時の選択とカード登録）

worker は止めなくてよい（worker の動きは変わらない）。手動の購入と新規の申し込みは `billing_start` が空なので閉じたまま。

1. **本番のファイルが変更前（a4110fc）と同じか確かめる**（md5 か `cmp`。違ったら止めて相談）
2. **DB のバックアップ**（本番で）
   `sqlite3 data/app.db ".backup backup/app-before-2026-12.db"` → `sqlite3 backup/app-before-2026-12.db "PRAGMA integrity_check; SELECT COUNT(*) FROM users;"` → `bash scripts/backup-to-gas.sh`
3. **いまのコードとイメージを控える**（本番で）
   `tar -czf backup/code-before-2026-12.tgz app scripts web worker docs/manual requirements.txt`
   `docker tag "$(docker inspect -f '{{.Image}}' face-mosaic-app)" face-mosaic-app:before-2026-12`
4. **コミットから送る**（作業ツリーからは送らない）: `git archive <COMMIT> app scripts web worker docs/manual` を本番の場所に展開する
   説明書の画像（git 管理外）は `docs/manual/img/` の `23-plans.png`・`24-plans-more.png`・`33-trial-ended.png` を別に送る
5. **イメージを作り、アプリを入れ替える前に Stripe の商品を作る**（本番で）
   `docker compose build face-mosaic-app`
   `docker compose run --rm --no-deps face-mosaic-app python scripts/stripe_setup.py --dry-run` → 内容を見てから `--dry-run` なしで実行
   price ID が4つ出ること。もう一度実行して「価格の作成 0 件」になること。ID を `docs/external-ids.md` に書く
6. **設定を見る**: `docker compose run --rm --no-deps face-mosaic-app python scripts/settings.py list`
   `signup_free_until=2026-12-25`・`free_period_end=2026-12-31`・`signup_free_rejoin=1`・`billing_start=`（空）が（既定）で出ればよい。`signup_tester_days=9` は残っていてもよい（年内無料が優先で、12/26 以降も使われない）
7. **アプリだけ入れ替える**: `docker compose up -d --no-deps face-mosaic-app`
8. **確かめる**
   - `docker ps`（名前が `face-mosaic-app`）と `/health`
   - `/legal/tokushoho` に「スタンダード」が出る・`/manual/guide` に `{{` が残っていない
   - `docker logs face-mosaic-app` の「enroll: 先に登録していた n 人」が最大1人
   - `sqlite3 -readonly data/app.db "SELECT state, COUNT(*) FROM enrollments GROUP BY state"` の合計が、12/23 以降に登録した人数と同じ（テスター11人は入らない）
   - **本物の Stripe での確認（必須。手元では確かめられていない）**: 1人が登録 → スタンダード → カード登録 → 画面が「12月31日まで無料で使えます」になる。Stripe の画面で購読が「トライアル中」・終了が 2027-01-01 0:00（日本時間）・請求 0円。続けて「チケットに変える」で購読が消える、「取りやめる」でカードが外れる

### 元に戻す

- カードを登録した人がまだいないとき: 控えた `code-before-2026-12.tgz` を展開し、`before-2026-12` のイメージで `face-mosaic-app` だけ起動し直す。DB は戻さなくてよい（増えた表は前のコードが無視する）
- カードを登録した人がいるとき: **前のコードには戻さない**。前のコードは新しいプランを知らず、1/1 に請求された人が使えなくなる。直して出し直す。どうしても戻すなら、先に Stripe でトライアル中の購読を全部キャンセルして請求を止める
- 新規登録だけ止める: `settings.py set signup_remaining 0`
