# 年内無料・新料金の反映手順（2026-12）

実行はオーナーの指示が出てから。サーバーと場所は CLAUDE.md の「本番反映」と同じ（以下「本番」）。`<COMMIT>` は反映するコミット。

## 差分の反映: 年内無料を 12/31 の登録まで広げる（2ad4e5a が動いている本番に出す）

**12/25 のうちに終える。** 登録は開いたまま、カードを登録した人がいる前提の手順。表と列、Stripe の価格、worker は変わらないので、**入れ替えるのはアプリだけ**（数秒止まる。その間の Stripe の通知は Stripe が送り直す）。`<COMMIT>` は反映するコミット、「設定」は下と同じ略。

変わること: 12/26〜12/31 の登録も年内無料・1/1 からの登録は無料の期間なし・`/manual/register`（登録の手順）・規約3本の対象日。すでに登録した人の状態と契約には触らない。

**間に合わないときは、手順4の設定だけ先に入れる**（いまの本番のコードでも、これだけで 12/31 の登録まで年内無料になる。アプリの再起動は要らない）。残りは 12/31 のうちに出す（出さないと、1/1 からの登録に無料7日が付く）。

1. 本番のファイルが 2ad4e5a と同じか確かめる（違ったら止めて相談）
2. 控え
   - DB: `sqlite3 data/app.db ".backup backup/app-before-1231.db"` → `sqlite3 backup/app-before-1231.db "PRAGMA integrity_check;"` が `ok`
   - いまの人数: `sqlite3 -readonly data/app.db "SELECT state, choice, COUNT(*) FROM enrollments GROUP BY 1,2"` を控える
   - コード: `tar -czf backup/code-before-1231.tgz app scripts web worker docs/manual requirements.txt`
   - イメージ: `docker tag "$(docker inspect -f '{{.Image}}' face-mosaic-app)" face-mosaic-app:before-1231`。元のイメージ名も控える: `docker inspect -f '{{.Config.Image}}' face-mosaic-app`
   - 設定: `設定 list` の結果を控える（値の後ろに「（既定）」が無いものは DB に保存されている）
3. 送って入れ替える
   - `git archive <COMMIT> app scripts web worker docs/manual` を本番の場所に展開する
   - git に無い画像 `r-*.png` 11枚を `docs/manual/img/` に送る（下の「説明書の画像」）。`ls docs/manual/img/r-*.png | wc -l` が 11、`g-*.png` が 32
   - 紹介ページ（/about）を含むコミットを出すときは、`web/static/about/photo-ogp.jpg` も送る（下の「紹介ページ（/about）」）
   - `docker compose build face-mosaic-app` → `docker compose up -d --no-deps face-mosaic-app` → `/health` と `docker ps`
4. 設定（**保存されているかどうかに関係なく、必ず入れる**。DB に 2026-12-25 が保存されていると、コードの既定値は効かないため）
   - `設定 set signup_free_until 2026-12-31`
   - `設定 set signup_tester_days 0`（本番は 9 が入っている。いまは使われないが、年内に `signup_free_until` を空にすると、新しい人が9日間のテスターになる。1/1 からの登録には、設定に関係なく付かない）
   - `設定 list` で `signup_free_until=2026-12-31`・`free_period_end=2026-12-31`（**先の日付だと、年内に登録した人の無料と請求の日もそこまで延びる**）・`signup_free_rejoin=1`・`billing_start=2026-12-26`（空だと、1/1 からの人が買えない）
   - 反映が 12/26 0:00 を過ぎ、その間に登録した人がいたら、設定のあとに `docker compose restart face-mosaic-app`（起動のときに年内無料の対象へ入れる。その人が先にチケットを買っていても、カードの登録までは使えなくなるので、登録した人に知らせる）
5. 確かめる
   - 手順2の人数の `ready` が減っていない。`SELECT COUNT(*) FROM enrollments WHERE start_at != 1798729200` が 0（全員 2027-01-01 0:00 日本時間のまま）
   - `/legal/terms`・`/legal/tokushoho` に「12月23日から31日まで」が出て「25日まで」が無い。`/manual/register` が 200 で画像が全部出る
   - 紹介ページを含むとき: `/about` が 200 で画像が出る・`/static/about/photo-ogp.jpg` が 200
   - カードを登録済みの1人の `/start` の表示が、反映の前と同じ
   - `docker logs face-mosaic-app` に「年内無料の定期処理 … 失敗」が無い
   - 登録の枠: `設定 get signup_remaining` と、通知用 LINE の空き（`LINE list`）。どちらかが 0 だと登録できない。増やすのはオーナーが決める
6. あとで見る: **12/26 の最初の登録**で `/start`（カード登録）が出る。**1/1 の最初の登録**で「はじめに、プランかチケットを選んでください」が出て、使えないまま購入に進める。12/28 と 1/1 の確認は、下の E と同じ

**戻し方**: 2ad4e5a へは、カードを登録した人がいても戻せる（同じプランと契約の作りなので、1/1 の請求も動く）。`code-before-1231.tgz` を展開 → `docker tag face-mosaic-app:before-1231 <元のイメージ名>` → `docker compose up -d --no-build --no-deps face-mosaic-app`。DB と設定は戻さない（`signup_free_until` を 12/25 に戻すと、12/26 からの人が年内無料にならない）。戻したままにするのは 12/31 まで（1/1 からの登録に無料7日が付くため）。2ad4e5a より前のコードには戻さない。

## 紹介ページ（/about）

- ページは `web/about.html`、画像は `web/static/about/`。ページで使う webp は13枚（`photo-*.webp`）で、git に入っているので `git archive` で届く。**`web/static/about/photo-ogp.jpg`（リンクを送ったときの表示用）だけは git に無いので、`docker compose build` の前に別に送る**
  `scp web/static/about/photo-ogp.jpg root@5.104.86.10:/opt/docker/face-mosaic-app/web/static/about/`
- 「登録する」の行き先と文字は `app/main.py` の `ABOUT_SIGNUP` の1か所で変える
- 公開の前にそろえるもの: `/manual/register`（登録の手順）が出ること・`signup_free_until` が 2026-12-31 で、規約と説明書の対象の日付も 12/31 までになっていること（ページに「12月31日までに登録すると」と書いてあるため）
- **1/1 に直す所**（`web/about.html`）: 最初の画面と最後の「12月31日までに登録すると、12月31日まで無料です。」の枠2つ・「12月31日までは無料」の段落をまるごと外す／「1月1日からの料金」を「料金」にし、すぐ下に自動更新・返金なし・規約へのリンクを残す／`/manual/register` へのボタンは手順が新しくなるまで外す。`tests/test_about.py` の無料の条件の試験も一緒に直す

---

## まとめて1回で反映する（初回。2ad4e5a の反映に使った手順）

第1・第2段階を同時に入れる。登録は、確認が全部終わってから開ける（それまで `signup_remaining=0`・LINE④は「使う」OFF）。
年内無料の対象は 12/23〜12/31（日本時間）に LINE で登録した人。登録した人が 12/28 の事前の知らせを受け取れるように、遅くとも 12/27 のうちに D まで終える。
`billing_start` は 2026-12-26 で決定済み。以下の「設定」は `docker exec face-mosaic-app python scripts/settings.py`、「LINE」は `docker exec face-mosaic-app python scripts/line_channels.py` の略。

### A. 控えを取る（本番はまだ変わらない）

1. 本番のファイルが変更前（a4110fc）と同じか確かめる（違ったら止めて相談）
2. 登録を止める: いまの値を `設定 get signup_remaining` で控えてから `設定 set signup_remaining 0`。`LINE list` で④（no=4・`@618jvbkn`・定員5）が `active=0` なのも見る
3. DB: `sqlite3 data/app.db ".backup backup/app-before-2026-12.db"` → `sqlite3 backup/app-before-2026-12.db "PRAGMA integrity_check; SELECT COUNT(*) FROM users;"` が `ok` と人数 → `bash scripts/backup-to-gas.sh`
4. コードとイメージ（アプリと worker は別のイメージなので両方）
   `tar -czf backup/code-before-2026-12.tgz app scripts web worker docs/manual requirements.txt`
   `for c in face-mosaic-app face-mosaic-worker; do docker tag "$(docker inspect -f '{{.Image}}' $c)" $c:before-2026-12; docker inspect -f '{{.Config.Image}}' $c; done`
   最後に出る2つの名前（元のイメージ名）も控える

### B. 入れ替える

5. `git archive <COMMIT> app scripts web worker docs/manual` を本番の場所に展開する。git に無い画像は、下の「説明書の画像」の43枚（取説32枚＋登録の手順11枚）を `docs/manual/img/` に別に送る
6. `docker compose build`
7. Stripe の価格を作る: `docker compose run --rm --no-deps face-mosaic-app python scripts/stripe_setup.py --dry-run` → 内容を見て `--dry-run` なしで実行 → もう一度実行して「価格の作成 0 件」。ID を `docs/external-ids.md` に書く
8. アプリ: `docker compose up -d --no-deps face-mosaic-app` → `/health`
9. worker: `docker compose up -d --no-deps face-mosaic-worker`（必ずアプリのあと。処理中の動画を終えるまで最大60分待つ）→ `docker ps` で2つとも動いている
10. 設定: `設定 set billing_start 2026-12-26`・`設定 set signup_free_until 2026-12-31`・`設定 set signup_tester_days 0` → `設定 list` で `signup_free_until=2026-12-31`・`free_period_end=2026-12-31`・`signup_free_rejoin=1`・`line_monthly_cap=30`

### C. 確かめる（登録を開ける前）

11. 表が増えた: `sqlite3 -readonly data/app.db ".tables"` に `enrollments`・`checkout_sessions`・`ticket_lots`・`ticket_uses`・`usage_daily`・`line_sent`
12. 対象の人: `SELECT state, COUNT(*) FROM enrollments GROUP BY state` の合計が、12/23 以降に登録した人数と同じ（前からのテスター11人・運営・契約なしの video_b は入らない）
13. 画面: `/legal/tokushoho` に「スタンダード」・`/manual/overview`・`/manual/photo`・`/manual/video` が 200 で `{{` が残っておらず、画像が全部出る・`/manual/quick` と `/manual/guide` が `/manual/overview` へ移る・`/manual/update-2026-11-05` がこれまでどおり出る。前からのテスター1人が `/start` に回されず、写真を1枚送れる
14. **本物の Stripe（必須。手元では確かめられていない）**: `LINE set 4 active 1` → `設定 set signup_remaining 1` で1人だけ登録し、次を順に見る（終わると枠は 0 に戻る）
    - スタンダードを選んでカード登録 → 購読が「トライアル中」・終了 2027-01-01 0:00（日本時間）・請求0円
    - 「チケットに変える」→ 購読が消える。「取りやめる」→ カードが外れる
    - もう一度カード登録の画面を開き、戻って別のものを選んで開き直す → 前の画面が期限切れになる
15. **チケットの購入（必須）**: `billing_start` を今日の日付にし、運営が1回買う → 10枚付く・Webhook が 200。**終わったら必ず `設定 set billing_start 2026-12-26` に戻す**。Stripe で返金し、管理画面で10枚取り消す
16. `docker logs face-mosaic-app` に「年内無料の定期処理 … 失敗」が無い

### D. 登録を開ける

17. `LINE list` で④が `active=1`・人数に空きがある
18. 手順14の確認の人が登録したあとに `設定 set signup_remaining 5`。オーナーが許可したのは、確認の1人と DM の5人の計6人分。**それより増やすときは、もう一度オーナーに聞く**（空＝制限なしにはしない）
    LINE の空きが足りないと、枠が残っていても登録できない。17 で「使う」の通知用 LINE の空きの合計が5人以上あるかを見る（④の定員は5。確認の人が④に入っていれば、④の空きは4）
19. DM の最初の1人の登録で、LINE の通知が届き `/start` が出ることを見る

### E. あとで見る日

- **12/26 0:00 すぎ**: 新しい登録に、これまでどおり `/start` のカード登録が出る・前からのテスターがプランの画面から購入できる
- **1/1 0:00 すぎ**: 新しい登録に `/start` のカード登録が出ず、「はじめに、プランかチケットを選んでください」が出て、購入できる
- **12/28 の昼・1/1 の 0:10 と 2:00**: 下の第2段階の手順 6・7

### 戻し方

| 状態 | すること |
|---|---|
| まだ誰もカードを登録していない（C の途中まで） | 確認に使った人を取りやめ・退会にする → `code-before-2026-12.tgz` を展開 → `docker tag face-mosaic-app:before-2026-12 <アプリの元のイメージ名>`・`docker tag face-mosaic-worker:before-2026-12 <worker の元のイメージ名>` → `docker compose up -d --no-build`。DB は戻さない（増えた表と列は前のコードが無視する） |
| カードを登録した人がいる | **前のコードに戻さない**（新しいプランを知らないので、1/1 に請求された人が使えなくなる）。直して出し直す |
| 登録だけ止める | `設定 set signup_remaining 0` と `LINE set 4 active 0` |
| 購入だけ止める | `設定 set billing_start ""` |
| 1/1 の請求を止める | **12/31 のうちに**行う。チケット: アプリを止め（`docker compose stop face-mosaic-app`）、`UPDATE enrollments SET state='canceled' WHERE choice='ticket' AND state='ready'` → アプリを起動。サブスク: Stripe でトライアル中の契約をキャンセル（両方しないと止まらない）。1/1 を過ぎていたら、`state='charging'` の人は決済が始まっているので SQL で変えず、Stripe の支払いを見て、成立していれば返金する |

DB の控えから戻すのは、DB が壊れたときだけ（控えのあとの登録・購入・送信が消える）。

## 説明書の画像（git に無いので別に送る）

置き場所は本番の `docs/manual/img/`。**次の32枚と、その下の登録の手順の11枚を全部、`docker compose build` の前に送る**（コンテナに写すので、あとから送っても出ない）。元は、この変更を作った作業ツリー `guides-2026-12` の `docs/manual/img/`（ここにしか無い。**作業ツリーを消す前に、master の作業フォルダの `docs/manual/img/` へ写しておく**）。
送り方（画像のあるリポジトリのルートで）: `scp docs/manual/img/g-*.png root@5.104.86.10:/opt/docker/face-mosaic-app/docs/manual/img/` → 本番で `ls docs/manual/img/g-*.png | wc -l` が 32

`g-agree.png g-child-done.png g-child-tap.png g-home.png g-instagram.png g-login.png g-photo-check.png g-photo-done.png g-photo-export.png g-photo-save.png g-photo-select.png g-photo-send.png g-photo-tap.png g-solo-done.png g-solo-pick.png g-top-dance-tap.png g-top-dance.png g-top-family-tap.png g-top-family.png g-type-block.png g-type-glass.png g-vchild-done.png g-vchild-review.png g-vchild-tap.png g-video-done.png g-video-export.png g-video-go.png g-video-options.png g-video-review.png g-video-select.png g-video-tap.png g-video-wait.png`

**登録の手順（`/manual/register`）の画像 11枚**も同じ場所へ送る（`scp docs/manual/img/r-*.png …`・`ls docs/manual/img/r-*.png | wc -l` が 11）。`g-login.png`・`g-instagram.png` も使うので、上の32枚が先に要る。

`r-after.png r-agree.png r-card.png r-change.png r-choose.png r-confirm.png r-done.png r-next.png r-reception.png r-setting.png r-stop.png`

- 反映後は `/manual/register` が 200 で、画像が全部出ることも見る
- `r-choose`・`r-after`・`r-done` は本番のスクショから切り出したもの。ほかは手元のアプリの画面
- 本番にある前からの画像（`01-login.png`〜`35-settings-canceling-row.png`・`howto.mp4`・`quality-compare*`）は、旧説明書に戻すときのために消さない。撮り直した `23-plans.png` などは送らなくてよい（旧説明書は出さないため）
- `docs/guides/` は送らない（パンフレットと素材の出典。アプリからは出さない）
- 旧説明書に戻すとき: `app/main.py` の `manual_page` の転送をやめ、許可する名前に `quick`・`guide` を戻す

### 登録の手順（`/manual/register`）を外すとき

年内無料の登録は 2026-12-31 まで（日本時間）。ページの最初に対象の期間を書いてあるので、1/1 を過ぎてもすぐに誤解にはならないが、自動では切り替わらない。1/1 のあとに次の3つを直し、アプリだけ入れ替える。

1. `app/main.py` の `manual_page`: 許可する名前から `register` を消し、`quick`・`guide` と同じ転送の行に足す（配った URL を開いた人が `/manual/overview` へ移る）
2. `docs/manual/overview.html`: 手順1「登録する」の「画像つきの登録の手順もあります」の1文を消す
3. `tests/test_manual.py`: `test_register_page` を消し、`register` を転送の試験に足す。`test_release_list_has_every_image` の `("register",)` と、この文書の `r-*` の一覧の行も消す（一覧と使う画像がそろわないと落ちる）

---

以下は2回に分けて反映する場合の手順（参考）。

## 第1段階（登録時の選択とカード登録）

worker は止めなくてよい（worker の動きは変わらない）。手動の購入と新規の申し込みは `billing_start` が空なので閉じたまま。

1. **本番のファイルが変更前（a4110fc）と同じか確かめる**（md5 か `cmp`。違ったら止めて相談）
2. **DB のバックアップ**（本番で）
   `sqlite3 data/app.db ".backup backup/app-before-2026-12.db"` → `sqlite3 backup/app-before-2026-12.db "PRAGMA integrity_check; SELECT COUNT(*) FROM users;"` → `bash scripts/backup-to-gas.sh`
3. **いまのコードとイメージを控える**（本番で）
   `tar -czf backup/code-before-2026-12.tgz app scripts web worker docs/manual requirements.txt`
   `docker tag "$(docker inspect -f '{{.Image}}' face-mosaic-app)" face-mosaic-app:before-2026-12`
4. **コミットから送る**（作業ツリーからは送らない）: `git archive <COMMIT> app scripts web worker docs/manual` を本番の場所に展開する
   説明書の画像（git 管理外）は、上の「説明書の画像」の43枚を `docs/manual/img/` に別に送る
5. **イメージを作り、アプリを入れ替える前に Stripe の商品を作る**（本番で）
   `docker compose build face-mosaic-app`
   `docker compose run --rm --no-deps face-mosaic-app python scripts/stripe_setup.py --dry-run` → 内容を見てから `--dry-run` なしで実行
   price ID が4つ出ること。もう一度実行して「価格の作成 0 件」になること。ID を `docs/external-ids.md` に書く
6. **設定を見る**: `docker compose run --rm --no-deps face-mosaic-app python scripts/settings.py list`
   `signup_free_until=2026-12-31`・`free_period_end=2026-12-31`・`signup_free_rejoin=1`・`billing_start=`（空）が（既定）で出ればよい。`signup_tester_days=9` は残っていても使われない（年内無料が優先）が、`signup_free_until` を空にすると効くので 0 にしておく
7. **アプリだけ入れ替える**: `docker compose up -d --no-deps face-mosaic-app`
8. **確かめる**
   - `docker ps`（名前が `face-mosaic-app`）と `/health`
   - `/legal/tokushoho` に「スタンダード」が出る・`/manual/overview`・`/manual/photo`・`/manual/video` が 200 で `{{` が残っておらず、画像が全部出る・`/manual/quick` と `/manual/guide` が `/manual/overview` へ移る・`/manual/update-2026-11-05` がこれまでどおり出る
   - `docker logs face-mosaic-app` の「enroll: 先に登録していた n 人」が最大1人
   - `sqlite3 -readonly data/app.db "SELECT state, COUNT(*) FROM enrollments GROUP BY state"` の合計が、12/23 以降に登録した人数と同じ（テスター11人は入らない）
   - **本物の Stripe での確認（必須。手元では確かめられていない）**: 1人が登録 → スタンダード → カード登録 → 画面が「12月31日まで無料で使えます」になる。Stripe の画面で購読が「トライアル中」・終了が 2027-01-01 0:00（日本時間）・請求 0円。続けて「チケットに変える」で購読が消える、「取りやめる」でカードが外れる

### 元に戻す

- カードを登録した人がまだいないとき: 控えた `code-before-2026-12.tgz` を展開し、`before-2026-12` のイメージで `face-mosaic-app` だけ起動し直す。DB は戻さなくてよい（増えた表は前のコードが無視する）
- カードを登録した人がいるとき: **前のコードには戻さない**。前のコードは新しいプランを知らず、1/1 に請求された人が使えなくなる。直して出し直す。どうしても戻すなら、先に Stripe でトライアル中の購読を全部キャンセルして請求を止める
- 新規登録だけ止める: `settings.py set signup_remaining 0`

## 第2段階（1/1 の自動購入・チケット・1日の上限・LINE の上限・管理画面）

**12/31 までに必ず入れる**（遅くとも 12/29）。worker のコードも変わるので、アプリと worker の両方を入れ替える。

1. 第1段階の手順 1〜4 と同じ（控えの名前は `…-phase2`）。画像は「説明書の画像」の43枚（第1段階で送っていれば不要）
2. `docker compose build` → `docker compose up -d --no-deps face-mosaic-app` → `/health` を見てから `docker compose up -d --no-deps face-mosaic-worker`（表と列の追加が同時に走らないように、この順で）。worker は処理中のジョブを終えるまで止まらない（最大60分）
3. 表と列は起動時に自動で増える（既存の値は変わらない）。確かめる: `sqlite3 -readonly data/app.db ".tables"` に `ticket_lots`・`ticket_uses`・`usage_daily`・`line_sent` がある
4. 手動の購入と申し込みを開ける: `docker exec face-mosaic-app python scripts/settings.py set billing_start 2026-12-26`（開けたい日。空のままなら閉じている）
5. 確かめる
   - 管理画面の利用者の詳細で、チケットを1枚追加 → 取り消し（記録が残る）
   - **本物の Stripe での確認（必須）**: 運営がチケットを1回買い、10枚付くこと・Stripe の Webhook が 200 であること。確認後は Stripe で返金し、管理画面で10枚取り消す
   - `docker logs face-mosaic-app` に「年内無料の定期処理 … 失敗」が無い
6. **12/28 の昼**: 事前の知らせが届いたか。`SELECT COUNT(*) FROM enrollments WHERE noticed_at IS NOT NULL`。送り直しの途中の人は `notice_first_at IS NOT NULL AND noticed_at IS NULL AND notice_error IS NULL`、あきらめた人は `notice_error IS NOT NULL`（Discord の alerts にも1回出る）
7. **1/1 の 0:10 と 2:00**
   - `SELECT state, choice, charge_error, COUNT(*) FROM enrollments GROUP BY 1,2,3`。チケットの人は数分で `started` か `charge_failed`、サブスクの人は Stripe の通知で `started`
   - Stripe の支払い一覧で、1人1件・金額が選んだものと同じ。サブスクの引き落としは 1:00 ごろ
   - `charging` のまま残っている人がいたら Stripe でその人の支払いを見る（アプリは5分ごとに確かめ直す）

### 元に戻す
- 第2段階だけ戻すとき: 第1段階のコードとイメージに戻す（DB はそのまま）。ただし**戻している間はチケットを使えず、1/1 の自動購入も動かない**
- 1/1 の自動購入だけ止めるとき: 上の「戻し方」の表の「1/1 の請求を止める」と同じ
- 手動の購入だけ閉じるとき: `settings.py set billing_start ""`
