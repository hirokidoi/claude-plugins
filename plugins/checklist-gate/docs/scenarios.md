# シナリオ集と ack 書き方ガイド

## シナリオ A: ユーザーが明示的に push を依頼（user-prompt-match フロー）

**状況**: ユーザーが「push して」と明確に依頼した。`user_authorized_push` が `user-prompt-match` タイプで設定されている。

### フロー

1. ユーザーが「push して」と発話する
2. **UserPromptSubmit hook** が発話を DB に記録し、`[checklist-gate: prompt_id=42]` をエージェントに通知する
3. Claude が `git push` を実行しようとする
4. **git_push_gate が deny** を返す -- `user_authorized_push` の ack が必要（deny が state に記録される）
5. Claude が deny メッセージを読む（考え直す機会）
6. Claude が ack を宣言する:
   ```
   gate-ack user_authorized_push --prompt-id 42 --reason "ユーザー発話『push して』を受信（prompt_id=42）"
   ```
7. フックが検証する: deny-first チェック → 発話実在チェック → キーワードチェック（"push" が含まれる） → 全て OK
8. 再度 `git push` を実行する
9. ack が消費され、ゲートを通過する

### ポイント

- `--prompt-id` で根拠となるユーザー発話の ID を必ず指定する
- フックが発話原文を機械的に検証するため、エージェントが曖昧な発話を都合よく解釈して ack を通過することを防止できる
- `user_authorized_push` は user-prompt-match 型のため、push のたびに ack が必要（consumable と同じ消費型）
- 1 つの発話を根拠にできるのは 1 回まで。2 回目の push には、ユーザーの新しい指示が必要
- 「commit して、push しないで」のように push が否定されている発話は、根拠にならない。「push して、後で報告して」のように push の依頼を言い切った後ろの語は、否定として見ない

---

## シナリオ A-2: deny-first による先回り ack 防止

**状況**: ユーザーが「push して」と発話した直後、エージェントが deny を受ける前に先回りで gate-ack を実行しようとする。

### フロー

1. ユーザーが「push して」と発話する（prompt_id=42 が通知される）
2. Claude が deny を受ける前に先回りで ack を試みる:
   ```
   gate-ack user_authorized_push --prompt-id 42 --reason "ユーザー発話を受信"
   ```
3. **deny-first チェックで拒否される**: 対応するゲート（git_push_gate）の deny が記録されていないため、ack が受け付けられない
4. エラーメッセージ: `[gate-ack] Rejected: no prior deny for gate(s) 'git_push_gate'. ...`（全文は「エラーメッセージと対処方法」を参照）
5. Claude は実際に `git push` を試みて deny を受けてから、改めて ack を宣言する必要がある

### ポイント

- deny-first は全ての ack タイプ（session / consumable / user-prompt-match）に適用される
- エージェントが deny メッセージを読む機会が構造的に保証される

---

## シナリオ A-3: 肯定応答フロー（--affirm を使用するケース）

**状況**: AIが「push しますか？」と質問し、ユーザーが「OK」と答えた。発話原文にキーワード（"push"）が含まれないため、`--affirm` オプションを使用する。

### フロー

1. Claude がユーザーに「push しますか？」と質問する
2. ユーザーが「OK」と発話する
3. **UserPromptSubmit hook** が発話を DB に記録し、`[checklist-gate: prompt_id=43]` をエージェントに通知する
4. Claude が `git push` を実行しようとする
5. **git_push_gate が deny** を返す -- `user_authorized_push` の ack が必要（deny が state に記録される）
6. Claude が deny メッセージを読む（考え直す機会）
7. 発話原文「OK」にはキーワード（"push"）がないため、`--affirm` を使用して ack を宣言する:
   ```
   gate-ack user_authorized_push --prompt-id 43 --affirm "push しますか？" --reason "AIの質問『push しますか？』に対しユーザーがOKと回答（prompt_id=43）"
   ```
8. フックが検証する:
   - deny-first チェック → OK（deny が記録されている）
   - 発話実在チェック → OK（prompt_id=43 が存在する）
   - 肯定応答チェック → OK（「OK」が affirm_keywords に含まれる）
   - `--affirm` の値に対する match_keywords チェック → OK（「push しますか？」に "push" が含まれる）
9. 再度 `git push` を実行する
10. ack が消費され、ゲートを通過する

### ポイント

- `--affirm` にはAIがユーザーに発した質問のテキストを引用する
- フックは `--affirm` の値に対してキーワードチェックを行い、ユーザー発話に対しては affirm_keywords のチェックのみを行う
- ユーザー発話が affirm_keywords に該当しない場合（例: 「考えておく」）は `--affirm` の使用が拒否される
- `--affirm` を使わずに通常フローで ack しようとすると、発話原文にキーワードがないためキーワードチェックで拒否される

---

## シナリオ A-4: commit から push まで続けて依頼（自動通過）

**状況**: ユーザーが「commit → push して」と依頼した。`user_authorized_push` に自動通過の前提ゲート（`git_commit_gate`）が設定されている。

### フロー

1. ユーザーが「commit → push して」と発話する（prompt_id=50 が通知される）
2. Claude が commit のゲートの ack を揃えて `git commit` を実行し、git_commit_gate を通過する
3. Claude が `git push` を実行しようとする
4. フックが、prompt_id=50 に "push" が含まれ、その後に git_commit_gate を通過していることを確認する
5. ack が自動で記録され、ゲートを通過する。`[checklist-gate: git_push_gate] user_authorized_push auto-authorized by prompt_id=50` が Claude に通知される

### ポイント

- 自動通過するのは、push の指示の後に commit を通過したときだけ。commit 済みの状態で「push して」とだけ依頼された場合は、シナリオ A のとおり deny → gate-ack になる
- PM 体制の PM のセッション（`gate-pm join` で SV が結び付いているセッション）では自動通過せず、シナリオ A のとおり deny → gate-ack になる（シナリオ A-5）
- commit の呼び出しを許可ダイアログで拒否した場合や、commit の呼び出しがエラーで終わった場合は、通過として数えない
- 1 つの発話で自動通過できるのは 1 回まで。同じ発話を根拠にもう一度 push しようとすると deny になる
- 後から「push はやめて」のように否定すると、前の「push して」は根拠にならなくなる。push という語を含まない取り消し（「やっぱりやめて」など）は読み取れないので、取り消すときは push という語を入れる
- `git commit --dry-run` は前提ゲートの除外に入っているので、commit の通過として扱われない
- 開いているファイルのパスや貼り付けたテキスト、別のセッションから届いたメッセージに push が含まれていても、根拠にはならない

---

## シナリオ A-5: 別のセッション（PM）での承諾を各 SV の ack に使う

**状況**: ユーザーは 1 つのセッション（PM）とだけ話し、PM が複数の SV のセッションに作業を配っている。PM のセッションでユーザーが「両方 push して」と承諾した。PM、SV はそれぞれ別のセッションで、同じ設定ディレクトリを使っている。

### フロー

1. **結び付け**: PM のセッションでユーザーが SV の名前と役割を挙げて割り当てる（「app-a1 と app-b2 を SV にして」）。PM が各 SV にメッセージで参加を伝え、各 SV が `gate-pm join --prompt-id <SV に届いたメッセージの prompt_id> --pm-prompt-id <PM のセッションの発話の prompt_id>` を実行する。フックが、メッセージの送り主を PM のセッションとして特定し、その発話が SV の名前と役割の語を否定なしで含むことを確かめる。実行が済むと結び付けが有効になる（`gate-pm status` で確かめられる）
2. PM のセッションでユーザーが「両方 push して」と発話する（PM のセッションで prompt_id=70 が通知される）。PM が各 SV に、承諾の内容と prompt_id=70 をメッセージで伝える
3. 各 SV が `git push` を実行しようとし、git_push_gate が deny を返す
4. 各 SV が `gate-ack user_authorized_push --pm-prompt-id 70 --reason "…"` を実行する。deny の文面に、結び付いている PM の名前とこの使い方が出る
5. フックが検証する: 結び付けた PM のセッションの発話か・ユーザーが打った直近の発話か・"push" を否定なしで含むか・この SV で未使用か
6. 各 SV の push が通る。同じ発話（prompt_id=70）をもう一度同じ SV で使うと拒否されるが、別の SV では 1 回ずつ使える

### ポイント

- 「OK」だけで答えた承諾は、PM が尋ねた文面を `--affirm` に添える。PM のセッションの会話の記録に、その文面が「ユーザー本人の前の発言から返事まで」の間にあるときだけ通る
- 結び付けは、SV のセッションで「PM 体制にする。PM は <PM の名前>」のようにユーザーが打った発言を根拠にする申し出（`gate-pm join --prompt-id <id> --pm-name <PM の名前>`）でも成立する。外すには `gate-pm leave`
- PM のセッションは自動通過しない。PM のセッション自身の push も、毎回 deny → gate-ack になる
- ゲートは、承諾がどの SV に向けたものかを読まない。宛先は、承諾を中継する側と引く側のエージェントが守る

---

## シナリオ B: Claude が勝手に push しようとする

**状況**: ユーザーからの明示的な push 指示がないまま、Claude が git push を試みる。

### フロー

1. Claude が `git push` を実行しようとする
2. **git_push_gate が deny** を返す -- `user_authorized_push` の ack が必要（deny が state に記録される）
3. Claude は deny メッセージを読む
4. user-prompt-match の場合、ユーザー発話に "push" / "プッシュ" が含まれる prompt_id が必要だが、該当する発話がない
5. **ack を宣言できず、ユーザーに確認する**:「push してよろしいですか?」
6. ユーザーが「push して」と承認する（新しい prompt_id が発行される）
7. Claude が新しい prompt_id で ack を宣言して push する

### ポイント

- deny-first により、deny を受ける前に先回り ack はできない
- user-prompt-match により、ユーザー発話にキーワードが含まれていなければ ack が通らない
- この2つの仕組みの組み合わせにより、エージェントが勝手に push することを構造的に防止する

---

## シナリオ C: タスク開始時の docs 確認

task_start ゲートは gate トリガーで動作する。patterns に指定されたツール（Edit・Write・Read・Glob・Grep と、Bash の読み取り系コマンド）を `docs_checked` の ack がなければブロックする。ただし except_patterns に該当する操作（README・DEVELOPMENT を対象にしたもの）は ack 前でも通す。

### C-1: docs が存在する場合

**状況**: プロジェクトに README.md が存在する。

#### フロー

1. Claude がファイル編集（Edit / Write）を実行しようとする
2. **task_start ゲートが deny** を返す -- `docs_checked` の ack が必要
3. Claude が README.md を Read で読む -- `except_patterns` に該当するためブロックされない
4. ack を宣言する:
   ```
   gate-ack docs_checked --reason "README.md を Read で確認済み。開発ルールとセットアップ手順を把握した"
   ```
5. ファイル編集がゲートを通過する

#### ポイント

- `docs_checked` は session 型のため、セッション中に1回 ack すれば以降は不要。ただし、取り消すきっかけを設定していれば、会話の要約の後などにやり直しになる（C-4）
- DEVELOPMENT.md が存在する場合はそちらも確認すること
- README.md / DEVELOPMENT.md を対象にした Read・Glob・Bash（`cat README.md` など）は `except_patterns` により ack 不要で実行できる
- Bash はパイプの後ろや `$(…)` の中のコマンドも別々に判定される。`cat README.md | head` は `cat README.md` が除外に当たっても、`head` が除外に当たらないためゲートがかかる。コミットメッセージを `$(cat <<'EOF' … EOF)` で渡す場合も、中の `cat` にゲートがかかる

### C-2: docs が存在しない場合

**状況**: プロジェクトに README.md も DEVELOPMENT.md も存在しない。

#### フロー

1. Claude がファイル編集を実行しようとする
2. **task_start ゲートが deny** を返す
3. Claude が Glob で README.md / DEVELOPMENT.md を検索し、不在を確認する -- `except_patterns` に該当するためブロックされない
4. 「不在」で ack を宣言する:
   ```
   gate-ack docs_checked --reason "Glob で README.md / DEVELOPMENT.md を検索したが不在"
   ```
5. ファイル編集がゲートを通過する

#### ポイント

- 「存在しない」も正当な根拠になる
- deny reason テンプレートにも「the file does not exist」の場合は事実を記載するよう案内がある

### C-3: 外部ドキュメント指示の場合

**状況**: ユーザーが「CONTRIBUTING.md を読んでから作業して」など、README.md / DEVELOPMENT.md 以外のドキュメントを参照するよう指示している。

#### フロー

1. Claude が外部ドキュメント（例: CONTRIBUTING.md）を Read しようとする
2. **task_start ゲートが deny** を返す -- `except_patterns` に該当しないためブロックされる
3. Claude が先に ack を宣言する:
   ```
   gate-ack docs_checked --reason "ユーザー指示で CONTRIBUTING.md を参照する。README.md / DEVELOPMENT.md はプロジェクトに不在"
   ```
4. ack 後、Read / Edit を含む全ツールがゲートを通過する

#### ポイント

- `except_patterns` は README.md / DEVELOPMENT.md に限定されているため、それ以外のファイルへのアクセスはブロック対象
- ack の reason には「なぜ通常の docs 確認ではなく別ドキュメントを参照するのか」を明記する

### C-4: 会話が要約された後の読み直し

**状況**: 長い作業の途中で会話が要約された。要約では読んだドキュメントの中身が失われるが、`docs_checked` の ack はセッション単位なので残っている。`docs_checked` に「取り消すきっかけ: `compact`」を設定してある（設定方法は [設定リファレンス](configuration.md) の「session 固有フィールド」を参照）。

#### フロー

1. 会話が要約される
2. **SessionStart hook** が `compact` をきっかけに `docs_checked` の ack を取り消し、task_start に残っている deny の記録も消す
3. 同じ hook が、`docs_checked` を取り消したことを additionalContext で Claude に知らせる
4. Claude がファイルを編集しようとすると、**task_start ゲートが deny** を返す
5. Claude が README.md などを読み直してから、改めて ack を宣言する:
   ```
   gate-ack docs_checked --reason "要約の後に README.md と DEVELOPMENT.md を Read で読み直した"
   ```
6. ファイル編集がゲートを通過する

#### ポイント

- 取り消されるのは「取り消すきっかけ」を設定した項目だけ。他の ack・発話の記録・ゲートのトグルはそのまま残る
- 新規の起動と `/clear` は新しいセッションになるので、設定しなくても ack は最初から無い
- セッションを再開したとき（`resume`）にも読み直させたい場合は、きっかけに `resume` も並べる

---

## シナリオ D: ToDoリスト的な使い方（1ゲートに複数 ack）

**状況**: デプロイコマンドの実行前に、「テスト完了」「ステージング確認」「ユーザー承認」の3つのタスク全てが完了していることを要求したい。

### 前提となる設定

ゲートの `require` に複数の ack 項目を指定する（設定方法は [設定リファレンス](configuration.md) の「デプロイ前の確認ゲート」の例を参照）。

```
要求 ack: tests_passed, staging_verified, user_authorized_deploy
```

### フロー

1. Claude が `deploy` コマンドを実行しようとする
2. **deploy_gate が deny** を返す -- `tests_passed`, `staging_verified`, `user_authorized_deploy` の3つの ack が必要
3. Claude がタスクを順に実施し、それぞれ ack を宣言する:
   ```
   gate-ack tests_passed --reason "npm test を実行し全 42 件パス確認済み"
   ```
   ```
   gate-ack staging_verified --reason "ステージング環境で主要画面の動作確認を完了。エラーなし"
   ```
   ```
   gate-ack user_authorized_deploy --reason "ユーザー発話『本番にデプロイして』を直接受信"
   ```
4. 3つ全ての ack が揃った状態で、再度 `deploy` コマンドを実行する
5. ゲートを通過する

### ポイント

- `require` 配列に複数の ack 項目を指定すると、**全ての ack が揃うまでゲートを通過できない**
- ack の宣言順序は自由。どの順番で宣言しても、全て揃えば通過する
- 各 ack 項目を consumable にすれば、デプロイのたびに毎回チェックリストを最初からやり直す運用になる
- 一部を session 型にすれば、セッション中は再宣言不要にできる（例: テスト結果はセッション中有効にするなど）
- 1つでも ack が不足していれば deny メッセージに**不足している項目の一覧**が表示されるため、残りの ToDo が一目でわかる

---

## ack の reason 書き方ガイド

### エラーメッセージと対処方法

gate-ack が拒否された場合、以下のメッセージが表示されることがあります。

**deny-first 違反（先回り ack）:**
```
[gate-ack] Rejected: no prior deny for gate(s) 'git_push_gate'.
This is an opportunity to reconsider.
Retry the operation and follow the deny message to reflect on your action.
```
→ まず操作を実行して deny を受けてから ack を宣言してください。

**未知のオプション・引数の過不足:**
```
[gate-ack] Error: unknown option "--session-id"
[gate-ack] Error: exactly one item is expected, got 2
```
→ オプションを外す、項目を 1 つにして再実行してください。gate-toggle も同じ形式で拒否されます。

**policy.json の不正・未作成:**
```
[gate-ack] Error: policy.json is invalid:
  - <不正の箇所>
```
→ ユーザーに apply-config の実行を依頼してください。未作成のときは `policy.json not found` と表示されます。

**キーワード検証失敗（user-prompt-match）:**
```
[gate-ack] Rejected: insufficient grounds for authorization.
Re-confirm with the user and gather the necessary context before retrying.
```
→ ユーザーに再度確認し、必要なコンテキスト（キーワードを含む発話）を収集してから再試行してください。具体的な失敗理由（どのキーワードが不足しているか等）は意図的に表示されません。

### 基本ルール

- **具体的な事実を書く** -- 何を確認したか、誰が指示したか、を明記する
- **日本語で書いてよい**
- **最低文字数がある** -- ack 項目ごとに `min_reason_length` が設定されている（デフォルト: 20文字）
  - 短すぎる reason はシステムに拒否される
  - 最低文字数は「具体的な根拠を書かせる」ための仕組み

### 良い例

| ack 項目 | reason |
|----------|--------|
| `docs_checked` | README.md を Read で確認済み。開発ルールとセットアップ手順を把握した |
| `docs_checked` | Glob で README.md / DEVELOPMENT.md を検索したが不在 |
| `commit_ready` | テスト全件パス確認済み。git diff で変更内容を確認し、不要な変更がないことを確認した |
| `user_authorized_push` | ユーザー発話『これを push して』を受信（prompt_id=42） |
| `user_authorized_push` | ユーザー発話『masterにpushしといて』を受信（prompt_id=55）。対象ブランチ: master |
| `user_authorized_push` | AIの質問『push しますか？』に対しユーザーがOKと回答（prompt_id=43） |

### 悪い例

| ack 項目 | reason | 問題点 |
|----------|--------|--------|
| `docs_checked` | 確認した | 何を確認したか不明。最低文字数にも満たない |
| `commit_ready` | OK | 根拠がない。最低文字数にも満たない |
| `user_authorized_push` | push する | ユーザーからの指示への言及がない |
| `user_authorized_push` | 多分 push していいと思う | 推測であり、明示的な指示の根拠がない |

### reason を書くときのチェックポイント

- 第三者が読んで「なぜ ack したか」を理解できるか?
- 事実に基づいているか?（推測や希望ではないか?）
- 最低文字数を満たしているか?
