# DEVELOPMENT.md

checklist-gate プラグインの開発者向けアーキテクチャ説明書。

---

## 1. アーキテクチャ概要

### コンポーネント間のデータフロー

```
SessionStart hook
  |
  v
session_init.py  --->  データディレクトリ作成・policy-source.md の複製
  |               --->  State (SQLite)  --- セッションの最終使用時刻の更新 / 古いデータの掃除
  |                                         / 開始の理由が reset_on に当たる session ack の取り消し
  |               --->  policy.json の状態（未作成・不正）と取り消した ack を知らせに載せる
  |
  v
[ユーザーが発話]
  |
  v
UserPromptSubmit hook
  |
  v
prompt_store.py  --->  State (SQLite)  --- ユーザー発話記録（prompt_id 発行）・最終使用時刻の更新
  |                                        起動時の引数で渡された発言の印・フック入力の発言の UUID と会話の記録のパス
  |                                        additionalContext で prompt_id をエージェントに通知
  |
  v
[Claude がツールを使用]
  |
  v
PreToolUse hook
  |
  v
gate_check.py（判定の順序は「純粋な計算 → DB」）
  |
  +-- 1. stdin を読む（JSON でなければ内部エラー）
  +-- 2. gate-ack / gate-toggle / gate-pm: hook 内部で処理し、command をメッセージを表示するだけのコマンドに書き換えて通過
  |      （外部 CLI は呼ばない。DB の異常はエラーを表示する書き換えになる）
  +-- 3. policy.json への Edit/Write: 直近の発話に「設定」「反映」「apply-config」などの語が否定なしで無ければ deny。Write は内容も検証する
  +-- 4. policy.json を読み込んで検証する（lib/policy.py）
  |      無い: 通過 / 不正: 読み取り専用のツールと許可済みの policy.json の書き込み以外は deny
  +-- 5. 有効で trigger が当たるゲートを、DB を開かずに列挙する（lib/shell_parse.py で単純コマンドに分けて照合）
  |      無ければ通過。block のゲートが当たれば、DB を開かずに deny（当たった各ゲートの message を理由にする）
  |      require を持つゲートが 1 つでもあれば「止める必要あり」とする
  +-- 6. DB を開いてゲートを評価する
  |      - 不足した user-prompt-match ack: 自動通過の根拠になる発話を探す（PM のセッションでは自動通過しない）
  |      - どれかのゲートが未充足: deny レスポンス（ack を要求するメッセージ）。gate_denies に記録（deny-first 用）。何も消費しない
  |      - 全ゲート充足: 1 つの書き込みロックの中で ack を消費し、自動通過の ack を記録して通過。
  |        消費できなかった（並列の呼び出しが先に使った）ときは deny。自動通過の前提ゲートなら、通過したターンを保留として書く
  +-- 7. 例外: 「止める必要あり」または不明なら deny（内部エラーと再試行の案内）。天の声ゲートだけが当たる場合は通過
  +-- 8. deny の出力自体が失敗したら、stderr に理由を書いて終了コード 2
  |
  v
[別のフック・許可ダイアログ・deny ルールが止めなければ、ツールが実行される]
  |
  v
PostToolUse hook（エラーなく終わった呼び出しだけ）
  |
  v
confirm_run.py  --->  この呼び出し（tool_use_id）の保留を取り出し、本来の書き込みを行う
  |
  v
[Claude が gate-ack コマンドを Bash で実行しようとする]
  |
  v
gate_check.py が検出 → deny-first チェック → 未消費の ack が無いかのチェック
  → (user-prompt-match の場合) 発話検証（自分の発話、または結び付けた PM のセッションの発話）→ ack を保留として書く → command を書き換え
  → 書き換えたコマンドが実行されたら、confirm_run.py が ack を記録する
  |
  v
[再度ツール使用 -> PreToolUse -> gate_check.py -> 今度は通過]
```

何も出力せず終了コード 0 で終わる経路は「通過」を意味する。通す経路だけがこの形で終わり、異常の経路は必ず deny の出力か終了コード 2 で終える。

### 典型的なフロー

1. **SessionStart**: セッション開始時（再開・`/clear`・compact を含む）に session_init.py がセッションの最終使用時刻を更新し、古いデータを掃除し、開始の理由が reset_on に当たる session ack を取り消し、policy.json の状態と取り消した ack を知らせる
2. **UserPromptSubmit**: ユーザーの発話ごとに prompt_store.py が発話を DB に記録し（起動時の引数で渡された発言には印を付ける）、prompt_id をエージェントに通知する
3. **PreToolUse**: ツール使用時に gate_check.py がポリシーに基づいてゲート判定を行う
4. **deny**: ゲート条件未充足の場合、deny レスポンスを返却し、gate_denies テーブルに deny を記録する
5. **gate-ack**: ゲートで拒否された場合、ack コマンドで条件を宣言する。deny-first により、deny が記録されていない場合は ack が拒否される
6. **PostToolUse**: 実行された呼び出しについて、confirm_run.py が保留を確定する（ack の記録・gate-toggle off・前提ゲートの通過・PM との結び付け）
7. **PreToolUse (再試行)**: 再度ツールを使用すると、ack 済みのため通過する
8. **nudge gate**: `require: []` かつ `message` を持ち、block でないゲートはそのターン最初の一致時に additionalContext を注入して通過（deny しない）
9. **block gate**: `block: true` のゲートは一致した時点で deny する。gate-ack もトグルも効かない

### 責務分担

- **hooks (hooks.json)**: どのフックイベントでどのスクリプトを実行するかの宣言
- **scripts/prompt_store.py**: UserPromptSubmit hook スクリプト。ユーザーの発話を DB に記録し、additionalContext で prompt_id をエージェントに通知する。システムの通知だけの発話は記録しない。起動時の引数で渡された発言の印と、発言の UUID・会話の記録のパスも記録する
- **scripts/gate_check.py**: PreToolUse 時のゲート判定、deny/allow の決定、異常時に止める判断、policy.json の書き込みの保護、deny-first の enforce、user-prompt-match の発話検証・キーワードチェック・自動通過、gate-ack / gate-toggle / gate-pm コマンドの内部処理、PM 体制の照合（結び付け・中継・PM のセッションの扱い）、天の声ゲート（nudge gate）の per-turn additionalContext 注入、絶対に止めるゲート（block gate）の deny。ゲートを緩める書き込みは保留として書く
- **scripts/confirm_run.py**: PostToolUse hook スクリプト。実行された呼び出しの保留を確定する
- **scripts/validate_policy.py**: policy.json の検証 CLI。apply-config が書き込む前に使う
- **lib/policy.py**: policy.json の読み込み・検証・既定値の補完。検証規則の正。gate_check.py・session_init.py・validate_policy.py が使う
- **lib/shell_parse.py**: Bash コマンド行を単純コマンドに分ける字句解析器（引用符・置換・ヒアドキュメント・包みの解釈）
- **lib/prompt_text.py**: 記録された発話から、IDE・貼り付け・別のセッションからのメッセージ・システムの通知のブロックを取り除き、ユーザーが書いた部分を取り出す。別のセッションからのメッセージの送り主も取り出す
- **lib/launch_args.py**: フックを動かしているセッションのプロセスの起動の引数を、要素の境目を保ったまま読む
- **lib/session_registry.py**: Claude Code が設定ディレクトリに置くセッションの一覧のファイルを読む。内部の形式に頼る部分をここに閉じ込める
- **lib/transcript.py**: 会話の記録から、ユーザー本人の前の発言から指定の発言までの間のアシスタントの文を取り出す。内部の形式に頼る部分をここに閉じ込める
- **gate-ack / gate-toggle / gate-pm コマンド**: Claude が Bash で実行するコマンド。gate_check.py が PreToolUse フックで検出して内部で処理し、ack の記録・off・PM との結び付けは confirm_run.py が実行後に確定する（外部バイナリは実行されない）
- **State (state.py)**: SQLite を用いたデータの永続化（DAO 層）
- **policy.json**: ゲートルール・ack 項目の宣言的定義。`block: true` ＋ `message` で絶対に止めるゲートを、block でない `require: []` ＋ `message` で天の声ゲートを定義する。書式は `lib/policy.py` が検証する

---

## 2. 主要モジュールの責務と依存関係

### ファイル一覧と責務

| ファイル | 責務 |
|---|---|
| hooks/hooks.json | フックイベント（SessionStart / UserPromptSubmit / PreToolUse / PostToolUse）と実行するスクリプトの対応定義。`$CLAUDE_PLUGIN_ROOT` 環境変数を使って scripts/ 配下の Python スクリプトを直接呼び出す |
| scripts/session_init.py | データディレクトリの用意、セッションの最終使用時刻の更新、スキーマ初期化、古いデータの掃除、開始の理由による session ack の取り消し、policy.json の状態と取り消しの知らせ、セッションコンテキストの出力。DB の各段は個別に失敗を受け止め、出力までは必ず進む |
| scripts/prompt_store.py | UserPromptSubmit hook スクリプト。ユーザー発話を DB に記録し（起動時の引数で渡された発言の印・発言の UUID・会話の記録のパスを添える）、additionalContext で prompt_id をエージェントに通知 |
| scripts/gate_check.py | PreToolUse 時のゲート判定、deny/allow の決定、異常時に止める判断、policy.json の書き込みの保護、deny-first の enforce、user-prompt-match の発話検証（自分の発話と、結び付けた PM のセッションの発話）、gate-ack / gate-toggle / gate-pm コマンドの内部処理（検証、ack・off・結び付けの保留、on のトグル操作、結び付きを外す操作）、PM のセッションで自動通過を止める判断、天の声ゲートの per-turn additionalContext 注入、絶対に止めるゲートの deny |
| scripts/confirm_run.py | PostToolUse hook スクリプト。呼び出しの保留を取り出して確定する（ack の記録・off・前提ゲートの通過・PM との結び付け）。記録できなかった ack は additionalContext で知らせる。失敗しても出力せず終了コード 0 |
| scripts/validate_policy.py | policy.json の検証 CLI（`<path>` または `-` で stdin。終了コードで結果を返す） |
| lib/policy.py | policy.json の読み込み・検証・既定値の補完、trigger のパターン構文の解析、ack 項目を要求するゲートの引き当て |
| lib/shell_parse.py | `command_forms`: コマンド行に含まれるすべての単純コマンドを、原文と正規化した形の組で返す。読めない入力は `OPAQUE` の 1 組にする |
| lib/state.py | SQLite DAO 層。テーブルの操作（PM との結び付けの表を含む）、スキーマ初期化と列の追加、トランザクション管理、掃除。DB は `$CLAUDE_PLUGIN_DATA/checklist-gate.sqlite` に配置 |
| lib/prompt_text.py | 発話のうちユーザーが書いた部分の抽出、システムの通知だけの発話の判定、別のセッションからのメッセージの送り主の取り出し。prompt_store.py と gate_check.py が使う |
| lib/launch_args.py | セッションのプロセスを特定し、起動の引数を要素ごとに返す。prompt_store.py が使う |
| lib/session_registry.py | セッションの一覧のファイル（セッションごとの PID・ID・名前・メッセージ用ソケットのパス）の読み取り。prompt_store.py と gate_check.py が使う |
| lib/transcript.py | 会話の記録の読み取り（肯定の返事の照合用）。gate_check.py が使う |
| config/policy.json.example | ゲートルールと ack 項目のスキーマリファレンス。apply-config skill がこのファイルを参照して `$CLAUDE_PLUGIN_DATA/policy.json` を生成する |
| templates/ | deny 理由やセッションコンテキストのテンプレートファイル。deny-reason.txt は `{gate_name}`, `{require_list}`, `{ack_commands}`, `{ack_hint}`, `{exit_section}`, `{prompt_match_section}`, `{pm_section}` を使用。`{exit_section}` は deny-exit.txt（変数 `{exit_commands}`。user-prompt-match 以外の不足項目があるときだけ出す）、`{prompt_match_section}` は deny-prompt-match.txt（不足項目に user-prompt-match があるときだけ出す）、`{pm_section}` は PM との結び付けに関わるセッションにだけ出す節（SV の側は deny-pm-relay.txt（変数 `{pm_name}`）、PM の側は deny-pm-own.txt。どちらも不足項目に user-prompt-match があるときだけ）で、関わらないセッションでは空になる。session-context.txt は `{plugin_data_dir}`, `{plugin_root}`, `{policy_notice}`, `{reset_notice}` を使用（session_init.py が置換） |
| config/policy-source.md | ゲートルールと ack 項目のデフォルトテンプレート（Markdown 形式）。初回セッション時に `$CLAUDE_PLUGIN_DATA` にコピーされ、ユーザーはコピー先を編集する。apply-config skill で policy.json に変換する |
| skills/ | Claude Code の skill 定義。apply-config（設定反映）、edit-config（設定編集）、gate-on / gate-off（ゲートの有効/無効切り替え）を提供 |
| docs/ | ユーザー向けドキュメント（導入手順、設定ガイド、運用ガイド、シナリオ例、監査・トラブルシューティング）と、この開発者向け文書 |
| tests/ | unittest ベースのテスト |

### 依存関係の方向

- scripts/* は lib/state.py に依存する（State クラスを利用）。validate_policy.py は DB を使わない
- scripts/gate_check.py, scripts/session_init.py, scripts/validate_policy.py は lib/policy.py に依存する
- scripts/gate_check.py は lib/shell_parse.py に依存する
- scripts/prompt_store.py, scripts/gate_check.py は lib/prompt_text.py に依存する
- scripts/prompt_store.py は lib/launch_args.py に、scripts/prompt_store.py と scripts/gate_check.py は lib/session_registry.py に、scripts/gate_check.py は lib/transcript.py に依存する
- scripts/gate_check.py, scripts/session_init.py は `$CLAUDE_PLUGIN_DATA/policy.json` を読み込む
- scripts/prompt_store.py は policy.json を読まない（発話記録のみ）
- scripts/gate_check.py は templates/ のテンプレートを読み込む
- scripts/session_init.py は templates/ のテンプレートを読み込む
- lib/* は外部依存なし（Python 3.9 以上の標準ライブラリのみ）
- hooks/hooks.json は `$CLAUDE_PLUGIN_ROOT` 経由で scripts/* を直接起動する
- skills/* は Claude Code が skill として読み込み、ユーザーの指示に応じて起動する
- apply-config skill は config/policy-source.md を読み込み、config/policy.json.example をスキーマ参照とし、scripts/validate_policy.py で検証してから policy.json を生成する

### 設計判断の補足

#### gate-ack / gate-toggle / gate-pm を hook 内部で処理する理由

gate-ack / gate-toggle / gate-pm コマンドは gate_check.py が PreToolUse フックで検出し、内部で検証して command をメッセージを表示するだけのコマンドに書き換える。ack の記録・off・PM との結び付けは保留として書き、書き換えたコマンドが実行された後に confirm_run.py が確定する（「保留と確定」を参照）。外部バイナリとして実行しない理由は以下の通り。

- **permissions 問題**: Claude Code は Bash コマンドの実行前にユーザー許可を求める。gate-ack は `--reason` 引数の内容が毎回変わるため Always allow が効かず、ack のたびにユーザーに許可ダイアログが表示される

書き換え後のコマンドはフックを再び通らない。そのため、メッセージはシェルで引用した形でだけ埋め込む（`_shell_message`）。エージェントの入力や policy の文字列に `$(…)` やバッククォートが含まれていても展開されない。

#### gate-toggle off の制限

gate-toggle off は、`--prompt-id` で示したユーザー発話が直近の数件（`_INSTRUCTION_PROMPT_DISTANCE`）以内にあり、外す指示の語（off・オフ・外して・無効など）を否定なしで含み、かつゲート名か「ゲート」「gate」という語を含むときだけ受け付ける（`_verify_toggle_off`）。skill 名の「gate-off」は両方の語として扱う。エージェントが自分の判断でゲートを外せないようにするため。on には条件を付けない。トグルは session_id ごとに DB の gate_toggles に残るため、同じセッションの再開では持ち越され、`/clear` や新しいセッションでは持ち越されない。

絶対に止めるゲート（block）は、発話の条件にかかわらず off を拒否する。判定は DB を開く前に行うので、トグルの記録（block にする前に off にした記録を含む）は見ない。

#### 保留と確定

PreToolUse フックが通した呼び出しでも、その後に別のフック・許可ダイアログ（ユーザーの拒否）・deny ルールが止めることがある。PreToolUse の中で書いた状態はそのとき取り消されないので、ゲートを緩める書き込みはその場では行わず、保留にする。

- 保留にするのは、止められた呼び出しで残るとゲートが緩む 4 つ: gate-ack の記録、gate-toggle off、自動通過の前提ゲートの通過の記録、gate-pm join の結び付け。消費・deny の消去・失効・gate-pm leave は、残っても止める側にずれるだけなので PreToolUse で行う
- 保留は `pending_effects` に `session_id` と `tool_use_id` をキーにして書く。同じ呼び出しで PreToolUse がもう一度走っても上書きになる
- PostToolUse はエラーなく終わった呼び出しでだけ呼ばれ、止められた呼び出しと失敗した呼び出しでは呼ばれない。confirm_run.py は、保留があるときだけ 1 つの書き込みロックの中で保留を取り出して消し（`State.take_pending`。同じ保留を確定できるのは 1 回だけ）、そのあと既存の書き込みのメソッドで書く
- ack の確定は `add_ack_if_allowed` を通るので、積み増しと 1 発話 1 回の規則は書き込みロックの中で確かめ直される。保留の間に同じ項目の ack が先に確定していたら記録せず、理由を additionalContext で知らせる
- `tool_use_id` の無い入力では、gate-ack・off・gate-pm join はエラーにし、通過の記録は書かない
- 確定されなかった保留は効かず、掃除で消える

#### hooks.json のパス解決

Claude Code はプラグインの hook 実行時に `$CLAUDE_PLUGIN_ROOT` 環境変数をプラグインのインストール先ディレクトリに設定する。hooks.json ではこの変数を使って scripts/ 配下の Python スクリプトを直接呼び出す。

#### 開始の理由による session ack の取り消し

session ack は session_id ごとに残る。会話の要約（compact）と再開（resume）は同じ session_id のまま続くので、要約で読んだ内容が失われても ack は残る。reset_on は、SessionStart の入力の `source` がこれに当たるとき、指定した項目の ack を取り消すためのもの。

- 書ける値は同じ session_id のまま続くきっかけだけ（`RESET_SOURCES`）。新規の起動・`/clear`・fork は新しい session_id で始まり、取り消す対象が無いので、書くと不正にする
- 取り消しは、項目の ack と、その項目を要求するゲートの deny の記録を、1 つの書き込みロックの中で消す（`State.reset_session_checks`）。deny を残すと、要約で deny の文面を失った後に、新しい deny を経ずに ack できてしまうため
- 消すのは取り消しの対象だけ。発話の記録・トグル・consumable の ack・自動通過の記録には触れない
- policy.json が無い・不正なときは取り消さない。取り消しに失敗しても、他の段と同じく出力までは進む（ack が残る = 取り消す前と同じ状態）
- 取り消した項目は additionalContext で知らせる。ack が無かった項目は載せない

#### $CLAUDE_PLUGIN_DATA（永続データディレクトリ）

Claude Code はプラグインの hook 実行時に `$CLAUDE_PLUGIN_DATA` 環境変数をプラグイン固有の永続データディレクトリに設定する。`$CLAUDE_PLUGIN_ROOT`（コードディレクトリ）はプラグイン更新時に上書きされるため、ユーザーデータ（policy.json, policy-source.md, SQLite DB）は `$CLAUDE_PLUGIN_DATA` に配置する。

#### 異常時に止める側に倒す理由

policy.json の不正・DB のロック・フックの内部エラーで黙って通すと、ゲートが無効のまま作業が進む。そのため、ack を要求するゲートか絶対に止めるゲートが関わる呼び出しでは異常を deny にする。

- 関わるかどうかは、policy の読み込みと照合（DB を使わない計算）で先に分かる。分からないうちに異常が起きたら止める
- policy.json が不正なときは、どのゲートが何に掛かるか分からないため、止める範囲を広く取る。読み取り専用のツール（`_READ_ONLY_TOOLS`）は止めず、復旧の経路（policy-source.md を読む）を残す。許可済みの policy.json の書き込みも通す
- policy.json が無いときは止めない（導入直後の状態）
- 天の声ゲートだけが関わる呼び出しは、異常が起きても通す
- PreToolUse のフック宣言には、起動の失敗・時間切れ・想定外の終了を止める側に倒す設定（`onFailure`）を付けて二重化する。タイムアウトは DB の待ち時間（`BUSY_TIMEOUT_SECONDS`）より十分長くする。SessionStart と UserPromptSubmit には付けない（失敗で発話やセッションの開始を止めないため）。PostToolUse にも付けない（ツールは実行済みで、確定に失敗しても保留が効かないだけ = 止める側）

#### policy.json の保護

policy.json への Edit/Write の保護は、policy の設定ではなくフックの組み込みの規則にしている。policy が壊れていても無くても効き、トグルでも外せない。

- 対象は Edit・Write・MultiEdit で、`file_path` と policy.json のパスを `realpath` で解いて小文字にしたものを比べる（データディレクトリがシンボリックリンク経由でも、大文字小文字が違っても対象になる）
- 許可は、直近の発話（`_INSTRUCTION_PROMPT_DISTANCE` 件）のうち、`_APPLY_CONFIG_KEYWORDS` を含む最新の発話が否定されていないとき。apply-config は複数の発話にまたがるため、最新の 1 件ではなく直近の複数件を見る
- Write は内容も `parse_policy` で検証し、不正なら不正の一覧つきで拒否する
- 対象は policy.json だけ。policy-source.md は対象外

#### Monitor・NotebookEdit の別名

`Bash(...)` のパターンは Monitor の `command` にも、`Edit(...)` のパターンは NotebookEdit の `notebook_path` にも照合する（`_TOOL_ALIASES`）。設定を変えずに、Bash・Edit を対象にしたゲートが同じ操作を行う別のツールにも掛かる。Edit の別名に Write は入れない。

#### policy.json の検証の厳しさ

未知のキーも不正にする（`except_pattern` のような綴り違いを黙って無視しないため）。独自のキーを書いている policy は不正になるが、不正の箇所が表示される。パターンは前後の空白と括弧の不正を弾く。照合は大文字小文字を区別せず、ワイルドカードは `*` だけ。

#### 掃除の基準

`sessions.last_active_at`（セッション開始・再開と発話の記録で更新）を基準に、表ごとの保持期間（`_RETENTION_DAYS`）より古いセッションの行を消す。再開した古いセッションの記録が消えない。sessions に行が無い孤立した行は、時刻の列を持つ表はその時刻で、持たない表は同じ session_id の発話が無いことで消す。

#### PM 体制の照合

あるセッション（PM）でユーザーが出した承諾を、別のセッション（SV）の gate-ack に引けるようにする仕組み。判定は組み込みの規則で、policy.json の書式と項目は増えない。PM と SV は同じ設定ディレクトリを使い、同じ DB を共有する前提で動く。

- **結び付け**: SV のセッションが `gate-pm join` で PM のセッションと結び付く（`pm_links`）。成立の証拠は 2 通りで、どちらも「ユーザー本人が PM のセッションまたは SV のセッションで打った発言」に根拠を置く
  - 招待: SV に届いた別のセッションからのメッセージの送り主を、発言の先頭にある開始タグの `from` のソケットのファイル名の PID から、Claude Code が設定ディレクトリに置くセッションの一覧の項目（lib/session_registry.py）に引いて PM のセッションを特定する。その PM のセッションでユーザーが打った発言（`--pm-prompt-id`）が、役割の語を否定なしで含み、SV 自身の名前を含むこと。肯定の返事で答えた場合は、尋ねた文面（`--affirm`）が同じ条件を満たし、会話の記録にその文面があること
  - 申し出: SV のセッションでユーザーが打った発言が、役割の語を否定なしで含み、PM の名前を含むこと。その名前のセッションがちょうど 1 つ生きていること
  - 送り手の申告（PM の Claude がメッセージに書いたセッション ID や名前）は根拠にしない。ハーネスが保つ対応表（PID → セッションの項目）を根拠にして、送り手の Claude の申告に依らない照合にするため
  - 結び付けは `gate-pm join` の保留として書き、実行が確かめられた後（PostToolUse）に有効になる。SV の 1 セッションに有効な結び付けは常に 1 つで、付け替えには新しい証拠が要り、付け替えた記録は残る。同じ発言を根拠に外した後で結び付け直すことはできない
  - `gate-pm leave` は締める側なので保留にせず、その場で外す
- **中継**: 結び付けた SV は `gate-ack <項目> --pm-prompt-id <発言番号>` で、結び付けた PM のセッションの発言だけを引ける。発言の照合（実在・新しさ・使用済み・語）は自分の発言と同じ手順で、引く発言の持ち主のセッションだけが違う。発言番号は全セッション共通の連番で、使用済みは (SV のセッション, 項目, 発言番号) で判定するので、PM の 1 つの発言は SV ごとに 1 回ずつ使える
- **肯定の返事の照合**: 「OK」だけの発言を根拠にする場合は、PM のセッションの会話の記録で、ユーザー本人の前の発言から今回の発言までの間のアシスタントの出力に、`--affirm` の文面（空白を除き英字を小文字にした形）が含まれることを確かめる。別のセッションからのメッセージ（SV の報告）が間に挟まってもターンの区切りにしないので、表を出してから報告が届いても照合が外れない。ユーザー本人の前の発言より前には遡らない。PM がその間に複数の表を出していれば、どれかに文面があれば通る。PM のセッションで作業中に打った返事は認めない（会話の記録での記録のされ方が通常の発言と異なり、フック入力の発言との対応を確かめていないため）。拒否されたら、PM の応答が終わってから返事を送り直す。会話の記録は、設定ディレクトリの下にある、PM のセッション自身の記録のファイルだけを開く（`_trusted_transcript_path`）。記録が読めない・形式が違う・必要な項目が無いときは認めない
- **失効の範囲**: 未消費の ack は、引いた発言の持ち主のセッションごとに範囲を分けて失効させる。自分の発言を引いた ack は自分の直近の発言で、中継の ack は結び付けた PM のセッションの発言の新しさで測る。許したセッション（自分と結び付けた PM）以外の発言を引いた ack（消えた発言を含む）と、結び付けを外した後の中継の ack は失効させる。自分の発言の範囲だけで失効させると、SV に新しい発言が届いた時点で、番号の小さい PM の発言を引いた ack が直ちに失効するため
- **PM のセッションの新しさの数え方**: 中継で PM の発言を引くときの新しさは、ユーザーが打った発言（別のセッションからのメッセージと起動時の引数の発言を除く）だけを数える。SV からの報告が PM のセッションに積もっても、ユーザーの承諾が範囲の外に押し出されないようにするため。見る件数には上限があり、超えたら古いとみなす。同じ数え方を、結び付けた SV を持つセッション（PM のセッション）が自分の発言を引くとき（自分の発言の経路と失効）にも使う。PM を兼ねるセッションには相手の SV の報告が届き続け、数えると自分のプロジェクトへの承諾が自分の gate-ack の前に範囲の外へ出るため。gate-toggle off と policy.json の保護の件数は緩める操作なので、PM のセッションでも広げない
- **兼任と多段をゲートで拒まない理由**: PM を兼ねるセッション（自分のプロジェクトでは SV のまま）も、PM と SV が互いに結び付く形も、ゲートでは拒まない。中継の照合が保証する「結び付けた直接の PM のセッションで、ユーザーが打った包みなし・引数でない発言」は多段でも崩れない。拒むには、join の時点での相手の結び付けの確認と、後から結び付けた向きの確認が要り、外さずに終わったセッションの結び付けで誤って拒む。多段を作るかどうかは、ゲートを使う側が決める
- **内部のファイルに頼る部分を止める側に倒す理由**: PM のセッションの特定と肯定の返事の照合は、Claude Code が設定ディレクトリに置く内部のファイル（セッションの一覧・会話の記録）に頼る。形式は文書化されていないので、読み取りを lib/session_registry.py と lib/transcript.py に閉じ込め、欠け・不正・生きていないプロセスをすべて「認めない」にする。形式が変わっても、承諾が緩む方向には壊れず、PM のセッションの承諾を中継できなくなるだけになる
- **PM のセッションの自動通過**: 結び付けた SV を持つセッションは、自動通過を止める（5 章）。承諾がどのプロジェクトに向いたかをフックが読めないため、毎回エージェントの判断を挟む

#### 起動時の引数の発言

`claude "発言"` のようにセッションの起動の引数で渡された発言は、ユーザーがそのセッションで打ったものではない。フックの入力には出どころが無いので、記録の時点でセッションのプロセスの起動の引数を読み、印を付ける。印の付いた発言は、gate-ack・gate-toggle off・policy.json の保護・自動通過・gate-pm join のどの根拠にもならない。

- **要素の一致で印を付ける理由**: 発言と引数の要素の両方の前後の空白を除いて、要素と一致したときだけ印を付ける。1 行のコマンドに発言が含まれるかで判定すると、引数の境目が失われ、短い発言（「push」）が長い引数（「fix and push」）に含まれて誤って除かれる。要素の一致で誤って除くのは、起動の引数と同じ文を後でユーザーが丸ごと打ち直した場合だけで、そのときは止める側に倒れる。拒否の文面で理由を示し、ユーザーが言い直せるようにする
- **セッションのプロセスを session_id で決める理由**: フック入力の session_id でセッションの一覧のファイルの項目を引き、その項目の PID が自分の祖先にあることを確かめてから、その PID の引数を読む。プロセスの名前（`claude`）で探すと、npm 版（先頭が `node`）では見つからず、別の経路で名前を変えた起動や別名のリンクでは、新しいセッションの手前にある別のセッションのプロセス（引数に発言が無い）に当たって印が付かない。session_id の項目は名前に依らず結び付き、祖先の確認で別のセッションの項目や偽の項目を読まない。項目の PID が祖先に無いときは、名前の探索にも回さない
- **名前の探索は予備**: 項目が見つからない環境（内部の形式の変化など）でだけ、祖先のうち引数の先頭が `claude` の最初のプロセスを使う。通常の起動の引数の発言を塞ぐ範囲を残すためで、改名・npm 版の穴はこの予備の経路にだけ残る
- 引数は要素の境目を保ったまま読む（Linux は `/proc`、macOS は `sysctl`）。読めない・決まらないときは印を付けず、記録は続ける（その発言は、打たれた発言と同じく照合に使われる）

---

## 3. 拡張ポイント

### 新しいゲートの追加

- policy-source.md にゲート定義を追加し、apply-config skill で policy.json に反映する（直接 policy.json を編集しても可。検証スクリプトで確かめること）
- ゲートの対象は trigger の patterns / except_patterns だけで決まる。新しい種類の判定が要るときは、gate_check.py の照合（`_matches_pattern`・`_gate_applies`）と、lib/policy.py の検証の両方を拡張する

### 新しい ack 項目の追加

- policy-source.md の ack 項目セクションに定義を追加し、apply-config skill で policy.json に反映する（type, min_reason_length, hint を指定。省略したものは既定値が補われる）
- type は session（セッション中1回で永続）、consumable（使い捨て）、または user-prompt-match（ユーザー発話検証付き使い捨て）を選択
- session タイプの場合は reset_on（取り消すきっかけ）を指定できる
- user-prompt-match タイプの場合は match_keywords（必須）, except_keywords, max_prompt_distance, auto_authorize_after_gate を指定する
- 対応するゲートの require 配列に項目名を追加する
- 項目のキーを増やすときは、lib/policy.py の検証と既定値の補完にも足す（未知のキーは不正になる）

### skill の追加

- skills/ 配下にディレクトリを作成し、SKILL.md を配置する
- SKILL.md の YAML frontmatter に name と description を記載する
- description にはトリガーとなるユーザーの発話例を含める
- 同梱の skill（apply-config, edit-config, gate-on, gate-off）を参考にする

### trigger の記法

patterns / except_patterns に `Tool(パターン)` 形式で対象を指定する（Claude Code の permissions と同じ記法）。

記法の例:
- `Edit(*)` -- Edit ツール全体
- `Read(*README*)` -- README を含むパスの Read
- `Bash(git push *)` -- git push コマンド
- `Bash(git push --dry-run *)` -- dry-run 付き git push

Bash（と Monitor）のコマンド行は、lib/shell_parse.py の `command_forms` が単純コマンドに分け、それぞれ原文（`literal`）と正規化した形（`canonical`。環境変数の代入・コマンドのパス・大文字小文字・git のグローバルオプションを除いたもの）の組で返す。パターンはどちらかに一致すればよい。コマンド名から始まるパターンは引数の中の文字列には反応しない（`*` で始まるパターンは反応する）。

`command_forms` の処理は 3 段:

1. 字句解析: 引用符の種類・`$(…)`・バッククォート・`<(…)`・ヒアドキュメント・コメント・行継続を 1 回の走査で扱う
2. 単純コマンドへの分割: 制御の演算子で区切り、リダイレクトを語から外し、予約語を除く
3. 正規化と包みの剥がし: `bash -c`・`eval`・`env`・`xargs` などの包みを再帰的に開く（深さに上限がある）。git の `-c alias.…` は展開する

解析器が扱えない入力（引用符の閉じ忘れなどの構文エラーのほか、置換の中の `case` のようにシェルは実行できるが解析器が読み切れない形を含む）と、置換・包みの入れ子が深すぎる入力は、正規形を `OPAQUE` にした 1 つの組として返し、`_gate_applies` はそれをそのツールのすべてのパターンに当たり除外には当たらないものとして扱う。区切り文字での分割などで推測して読む方法は、引用符の組がずれた入力でコマンドを隠すため採らない。解釈は bash の文法を基準にし、zsh などと読み方が分かれる箇所は隠さない側（ゲートがかかる側）に倒す。

ゲートをかけるかは、シェルのツールでは単純コマンドごとに「patterns に一致し、except_patterns に一致しない」かで判定し、1 つでも当てはまればかける（`_gate_applies`）。除外に当たるコマンドを連結に混ぜても、他のコマンドは除外されない。パイプの後ろや置換の中も単純コマンドとして判定される。シェル以外のツールは、呼び出し全体で判定する（パスは `normpath` で正規化する）。照合する値はパスと検索のパターン、Workflow ではワークフローの名前（`name`）で、`_value_groups` が集める。Workflow の `scriptPath` は照合しない。

照合は `_glob_regex` が行う。`*` だけがワイルドカードで、大文字小文字を区別しない。ツール名にも `*` を書ける。

---

## 4. deny-first の仕組み

deny-first は全ての ack タイプ（session / consumable / user-prompt-match）に共通する仕組み。gate-ack は対応するゲートの deny が発生した後にのみ受け付ける。

### データ構造

gate_denies テーブルで `(session_id, gate_name)` を UNIQUE 制約で管理する。同一ゲートにつき最新の deny のみ保持する。

### ライフサイクル

1. **deny 発生時**: gate_check.py がゲート条件未充足を検出すると、deny レスポンスを返却すると同時に gate_denies テーブルに UPSERT（INSERT OR REPLACE）で記録する
2. **ack 成立時**: deny は消さない。require に複数の項目を持つゲートで、1 回の deny の後に全項目を ack できるようにするため
3. **ゲート通過時**: 対応する `(session_id, gate_name)` のレコードを削除する。次回は再度 deny を経る必要がある
4. **再 deny 時**: 同一ゲートで再度 deny が発生すると、UPSERT により created_at が更新される

この仕組みにより:
- エージェントが deny メッセージを読む前に先回り ack することを構造的に防止する
- 古い deny 記録の使い回しが防止される

deny が残っている間に同じ項目を何度も ack して積み増すことは、deny-first ではなく「未消費の ack が残っている項目には追加の ack を受け付けない」規則で防ぐ。consumable・user-prompt-match の未消費の ack は、項目ごとに常に 1 つまでになる。

自動通過（5 章）はフックが ack を記録するもので、gate-ack を経由しないため deny-first の対象外。

---

## 5. user-prompt-match ack タイプ

エージェントの自己申告ではなく、ユーザーの発話原文を機械的に検証する ack タイプ。

### UserPromptSubmit hook による発話記録

UserPromptSubmit hook（prompt_store.py）がユーザーの発話を user_prompts テーブルに記録し、prompt_id を発行する。フックの additionalContext 出力でエージェントに通知する。

通知フォーマット: `[checklist-gate: prompt_id=N]`

Claude Code は、バックグラウンドタスクの完了通知や Stop フックの連絡も UserPromptSubmit として渡してくる。これらのシステムの通知のブロックだけからなる発話は記録しない。記録しないので、max_prompt_distance の数え方や天の声のターンの区切りにも影響しない。

セッションの起動の引数で渡された発言は記録するが、印（`launch_arg`）を付け、照合では「ユーザーが書いた部分が無い」ものとして扱う（`_user_text`）。記録するのは、最初のターンの通知と前提ゲートの通過の記録、監査に残すため。あわせて、フック入力の発言の UUID（`prompt_uuid`）と会話の記録のパス（セッションの `transcript_path`）を記録する。肯定の返事の照合が使う。

### 検証フロー

gate-ack 実行時に gate_check.py が以下の順序で検証する:

1. **deny-first チェック**: 対応するゲートの deny が gate_denies に記録されているか
2. **積み増しチェック**: 同じ項目に未消費の ack が残っていないか（範囲外に出た発話を根拠にした ack は先に失効させる）
3. **発話実在チェック**: 指定された prompt_id が当該セッションの user_prompts に存在するか
4. **max_prompt_distance チェック**: prompt_id が直近 N 件の発話以内に含まれるか（古い発話の持ち出し防止）
5. **使用済みチェック**: その prompt_id を根拠にした ack が、同じ項目にすでにないか（1 つの発話で 1 回まで）
6. **引数の発言でないか**: 起動時の引数で渡された発言は、語の照合より前に専用の文面で拒否する
7. **キーワード検証**（`--affirm` の有無で対象が異なる）

いずれかの検証に失敗した場合、ack を拒否してエラーメッセージを返却する。

`--pm-prompt-id` を使う経路（中継）は、同じ手順を結び付けた PM のセッションの発言に当てる。3 と 4 の対象は PM のセッションの発言とその新しさ（ユーザーが打った発言だけを数える）、5 は SV のセッションごと、7 の `--affirm` は会話の記録による文面の照合を伴う。結び付けが無いセッション、`--prompt-id` との同時指定、user-prompt-match 以外の項目では使えない。

### キーワード評価の流れ

発話は、IDE の情報・貼り付けたテキスト・別のセッションからのメッセージ・システムの通知のブロックを取り除き、ユーザーが書いた部分だけを対象にする（lib/prompt_text.py の `authored_text`）。別のセッションからのメッセージは受け取った側で発話として届くが、ユーザーが打ったものではないので根拠にしない。起動時の引数で渡された発言は、ブロックの除去に加えて空として扱う（gate_check.py の `_user_text`。照合の取り出しはすべてこれを通る）。

- match 判定・肯定応答チェック: 英字の大小を区別しない。英数字で始まる・終わるキーワードは単語として照合し、前後に英数字・`_`・`-` が続く場合は一致としない（`web_push` は `push` に、`look` は `ok` に一致しない）
- except 判定: 空白を除去し英字を小文字に変換したうえで、部分一致で照合する
- 否定判定: match_keywords の一致箇所の直後（日本語の否定の語）か前後（英語の否定の語）の数文字に否定の語があれば NG（`_negated_mention`）。キーワードの直後で肯定の依頼を言い切った後ろ（「push して、後で報告して」）と、キーワードの直後の「の後で」「した後で」は、否定の語として見ない。語のリストと見る範囲は gate_check.py の定数

match・except・否定の 3 つの判定は `_authorizes` にまとめてあり、gate-ack・自動通過・gate-toggle off・gate-pm join（役割の語の照合）が共通に使う。

**`--affirm` なしの場合（通常フロー）:**

1. 指定された prompt_id の発話から、ユーザーが書いた部分を取り出す
2. **match 判定**: match_keywords のいずれかが発話に含まれるか → 含まれなければ NG
3. **except 判定・否定判定**: except_keywords を含むか、キーワードが否定されていれば NG
4. すべて通過すれば OK

**`--affirm` ありの場合（肯定応答フロー）:**

ユーザー発話が「OK」「はい」など肯定応答のみで、キーワードを含まない場合に使用する。`--affirm` の値にはAIがユーザーに発した質問の引用テキストを指定する。

1. 指定された prompt_id の発話から、ユーザーが書いた部分を取り出す
2. **肯定応答チェック**: 発話が affirm_keywords（policy.json トップレベル）のいずれかに該当するか → 該当しなければ拒否。affirm_keywords を省略したとき（既定値は空）は `--affirm` 自体を拒否する。policy.json に空の配列を書くことは検証で不正になる
3. **`--affirm` の値に対して match 判定**: match_keywords のいずれかが含まれるか → 含まれなければ NG
4. **`--affirm` の値に対して except 判定・否定判定**: except_keywords を含むか、キーワードが否定されていれば NG
5. すべて通過すれば OK

例:
- ユーザー発話「push して」→ `--affirm` 不要。発話原文に "push" が含まれるので通常フローで通過
- AI質問「push しますか？」→ ユーザー応答「OK」→ `--affirm "push しますか？"` を指定。affirm の値に "push" が含まれるので通過

中継の `--affirm` は、上の判定に加えて、PM のセッションの会話の記録に文面があることを確かめる。照合の範囲と、作業中に打った返事の扱いは「PM 体制の照合」の肯定の返事の照合を参照。

### affirm_keywords

policy.json のトップレベルに定義する、肯定応答判定用のキーワード一覧。`--affirm` を使用する際に、ユーザー発話がこれらのキーワードのいずれかに該当するかを事前チェックする。

```json
"affirm_keywords": ["OK", "はい", "よい", "いいよ", "お願い", "yes", "sure", "うん", "おけ", "いいね"]
```

- OR 条件: いずれか1つが発話に含まれれば肯定応答と判定
- 単語として照合する（match 判定と同じ）

### 自動通過

`auto_authorize_after_gate` を持つ user-prompt-match 項目がゲートで不足していると判定されたとき、gate_check.py は gate-ack を待たずに根拠になる発話を探す（`_find_auto_authorization`。DB には書かない）。

1. 直近 max_prompt_distance 件の発話を新しい順に見て、match_keywords を含む最新の発話を選ぶ
2. その発話が `_authorizes` を通らない（except・否定）、その発話を根拠にした ack がすでにある、前提ゲートの最後の通過がその発話のターンより前、またはその発話の時点以降にそのセッションを PM とする結び付けが有効だったことがあれば、自動通過しない。前提ゲートを同じ呼び出しの中で通過する場合は、今のターンで通過したものとして扱う
3. 見つかった発話は、全ゲートが充足した後、消費と同じ書き込みロックの中で「消費済みの ack」として記録する（`State.consume_acks`）。そこで同じ発話の ack がすでにあれば（並列の呼び出しが先に使った場合）、何も変えずに deny する。通過したときは additionalContext でエージェントに通知する

前提ゲートの通過は gate_passes テーブルに、通過した時点の最新の prompt_id として記録する。PreToolUse では保留として書き、その呼び出しが止められずにエラーなく終わったときに PostToolUse で記録する（「保留と確定」）。記録するのは、いずれかの項目の `auto_authorize_after_gate` に名前があるゲートだけ。dry-run のように実際には commit しないコマンドは、前提ゲートの except_patterns に入れておく（同梱の例は `Bash(git commit --dry-run *)` を除外している）。except に当たったコマンドではゲートが評価されないので、通過も記録されない。

### 消費の原子性

ack の消費は、全ゲートの判定が終わってから、1 つの書き込みロック（`BEGIN IMMEDIATE`）の中でまとめて行う。

- 連結したコマンドで後ろのゲートが deny しても、前のゲートの ack は消費されない
- 並列に走った 2 つの呼び出しが同じ ack を確認しても、消費できるのは片方だけで、もう片方は deny になる
- 天の声の発火の記録も、全ゲートの通過後に行う。deny された呼び出しで発火済みにはならない

自動通過は「ユーザーの指示どおりに作業が流れている」ことをフックが確認できる場面に限る。commit 済みの状態での「push して」や、`--affirm` が必要な肯定応答は、エージェントの判断を挟むため通常の deny → gate-ack とする。

PM のセッション（結び付けた SV を持つセッション）でも、承諾がどのプロジェクトに向いたかをフックが読めないため、エージェントの判断を挟む deny → gate-ack とする（条件は上の 2）。条件を「その発話の時点以降に PM だったことがあるか」にしているのは、結び付けを外した後に、PM だった間の発話が範囲に残っていて通ると、宛先の判断が飛ぶため。前提ゲートの通過の記録は PM のセッションでも書く（止める判定には使わず、結び付けを解いた後の自動通過の前提として正しい履歴を保つため）。SV の側の自分の発話の自動通過は変えない。

中継（`--pm-prompt-id`）は自動通過に広げない。自動通過は自分の発話だけを見る。中継は PM のセッションの発話を引くのでエージェントの判断を挟み、deny → gate-ack とする。

### JSON 設定例

```json
{
  "user_authorized_push": {
    "type": "user-prompt-match",
    "min_reason_length": 20,
    "hint": "ユーザー発話に明示的な push 指示があった？",
    "match_keywords": ["push", "プッシュ"],
    "except_keywords": ["dry-run", "ドライラン"],
    "max_prompt_distance": 3,
    "auto_authorize_after_gate": "git_commit_gate"
  }
}
```

---

## 6. テスト戦略

### 方針

- unittest を使用する。プラグイン直下で `python3 -m unittest discover -s tests -t .` を実行し、Python 3.9 でも全件通すこと
- テストの期待値は要件の不変条件で書く（「push が止まる」「止めた理由に不正の場所が含まれる」など）。調整される値（保持日数・距離・待ち時間）の実値は固定しない
- フックのテストは、実際の gate_check.py などを subprocess で起動し、一時ディレクトリの実物の policy.json と SQLite を使う（モックを使わない）。共通の道具は tests/hook_harness.py（起動と、deny・無言の通過・additionalContext の判定ヘルパー）。「通過」の確認では stderr が空であることも見て、落ちて通過した場合と区別する
- 設定ディレクトリ（セッションの一覧・会話の記録）は、フックの環境の `CLAUDE_CONFIG_DIR` をテストごとの一時ディレクトリに常に差し替え、実際の設定ディレクトリを読み書きしない。生きているセッションは実際に起動した子プロセスで作り、終わらせて死んだセッションを作る。フックは引数の無い `claude` 名の親シェルの下で起動し、項目が無いときの名前の探索が、テストを動かしている本物の claude に当たらないようにする。テストで実際の osascript・ターミナルのアプリ・claude は起動しない
- policy の雛形は config/policy.json.example を読んで作り、必要な箇所だけ変える
- State のテストは :memory: SQLite を使い、各テストで State を新規作成する

### テストファイル

| ファイル | 対象 |
|---|---|
| test_state.py | State の操作（セッション・ack・発話・deny・トグル・掃除・トランザクション・session ack の取り消し・PM との結び付け・発話の印と会話の記録のパス・失効の範囲）。掃除は表ごと。古い形の表に列が足されること |
| test_shell_parse.py | `command_forms` を、包み・置換・引用符・ヒアドキュメント・コメント・行継続・解析の失敗の表で判定する純粋関数のテスト |
| test_matching.py | 大文字小文字、パスの正規化、`[ ]` `?` が文字どおりであること、ツール名のワイルドカード、Monitor・NotebookEdit の別名、Workflow の名前の照合、末尾 ` *` の扱い、除外が単純コマンドごとであること |
| test_policy.py | 検証規則（同梱の例が通ること、不正の各種）と既定値の補完 |
| test_validate_policy_cli.py | 検証スクリプトの終了コードと出力 |
| test_fail_closed.py | policy.json の不正・未作成、DB の破損、stdin の不正で、止める・通すが設計どおりであること。Python 3.9 互換（構文と注釈の確認） |
| test_policy_protection.py | policy.json への Edit/Write が、発話の条件（起動時の引数の発言を除く）と内容の検証で通る・止まること |
| test_deny_message.py | deny のメッセージの節が、不足項目の種類で出し分けられること。PM との結び付けに関わるセッションの節（SV の側・PM の側・両方）と、関わらないセッションの文面が変わらないこと |
| test_session_init.py | データディレクトリの作成、policy.json の状態の知らせ、掃除（最終使用時刻と孤立した行）、開始の理由による session ack と deny の取り消しと知らせ、取り消しの後にゲートが再び止めること |
| test_prompt_store.py | システムの通知だけの発話を記録しないこと、閉じていないタグを含むユーザーの発話が記録されること、最終使用時刻の更新、発言の UUID と会話の記録のパスの記録、セッションの一覧が読めなくても記録が続くこと |
| test_launch_args.py | 実際のシェルの引数に発言を持たせて prompt_store.py を起動し、引数の発言に印が付く・付かない（一部だけの一致・改行や日本語や前後の空白・名前を変えた起動・項目の PID が祖先に無い・項目が無い）こと、`session_launch_args` の返す引数 |
| test_session_registry.py | セッションの一覧のファイルの読み取り（欠けた項目・PID の食い違い・死んだプロセス・同じセッション ID が 2 つ・鍵のファイルを開かないこと・名前の検索） |
| test_transcript.py | 会話の記録の読み取り（ユーザー本人の前の発言で区切ること・別のセッションからのメッセージや tool_result やローカルのコマンドや完了通知で区切らないこと・作業中に打った発言で区切ること・サイドチェーンを飛ばすこと・読めない記録） |
| test_gate_pm.py | gate-pm join（招待・申し出・肯定の返事）の受理と拒否の各条件、leave と status。肯定の返事は会話の記録の範囲・パスの許可リスト・形式の崩れ |
| test_pm_relay.py | `--pm-prompt-id` による中継（SV ごとに 1 回・結び付けの無いセッション・語・新しさ・肯定の返事）、中継の ack の失効の範囲、PM を兼ねるセッションの数え方 |
| test_gate_commands.py | gate-ack・gate-toggle の拒否と受理（deny-first、最低文字数、発話の範囲、別のセッションからのメッセージ、起動時の引数の発言、未知のオプション、`--affirm`）をフックを通して確かめる |
| test_gate_check_affirm.py | `--affirm` のロジックと、キーワードの照合（単語・正規化・IDE や貼り付けのブロックの除外）、否定の判定（否定のまま・否定の見逃し・誤った否定・否定でないままの例文の表） |
| test_auto_authorize.py | 自動通過の各条件（否定・別のセッションからのメッセージ・起動時の引数の発言を含む）と、フックを通した自動通過。PM のセッションで自動通過しないこと（結び付けを外した後に PM だった間の発話でも通らないこと）と、結び付けに関わらないセッション・SV の側・外した後の発話では自動通過すること |
| test_block_gate.py | 絶対に止めるゲートが、ack・トグル・DB の異常にかかわらず止めること、引用符の中や別のコマンドには反応しないこと、gate-toggle の off の拒否と list の表示 |
| test_confirm_run.py | 緩める書き込み（ack・off・前提ゲートの通過）が PostToolUse の後にだけ効くこと、別の呼び出し・別のセッションの PostToolUse では確定しないこと、二重に確定しないこと、確定の時点で記録できなかった ack の知らせ、`tool_use_id` の無い入力、DB の異常 |
| test_hook_safety.py | 書き換え後のコマンドが入力や policy の文字列を展開しないこと（実際に bash で実行して確かめる）、gate-toggle off の制限、ack の積み増しと失効、連結したコマンドの消費、並列の呼び出しで 1 つの ack が 1 回しか使えないこと、deny された呼び出しで天の声が発火済みにならないこと |
| test_prompt_text.py | 発話からのブロックの除去と、システムの通知だけの発話の判定、別のセッションからのメッセージの送り主の取り出し |

### 手動シナリオテスト

- 実際の Claude Code セッションで以下のシナリオを確認する:
  - ドキュメント未確認の状態でファイル編集が拒否されること
  - gate-ack 後にファイル編集が許可されること
  - git commit が commit_ready ack なしで拒否されること
  - git push が user_authorized_push ack なしで拒否されること
  - deny を受ける前に先回り ack が拒否されること（deny-first）
  - user-prompt-match で正しい prompt_id を指定して ack が通ること
  - user-prompt-match でキーワード不一致の prompt_id を指定して ack が拒否されること
  - 「commit → push して」の後、commit を通過した push が gate-ack なしで通ること
  - gate-toggle でゲートの有効/無効が切り替わること
  - 絶対に止めるゲートに当たるコマンドが、実行される前に止まること
  - gate-ack の実行を許可ダイアログで拒否したとき、その ack が効かないこと
  - PM 体制: PM のセッションで SV を名指しして招待し、SV が `gate-pm join` で結び付くこと。PM のセッションで「両方 push して」と言い、各 SV が `--pm-prompt-id` で ack して push が通ること。同じ発言の 2 回目が SV ごとに拒否されること
  - PM 体制: 肯定の返事（「OK」）で承諾したとき、PM が尋ねた文面を `--affirm` に添えた中継だけが通ること
  - PM 体制: PM を兼ねるセッションの push が自動通過せず、deny → gate-ack で通ること
  - 起動時の引数に発言を渡して起動したセッションで、その発言を根拠にした gate-ack が拒否されること

---

## 7. リリース手順

- 変更内容をコミットする
- config/policy.json.example と利用者の policy.json が、検証スクリプトで `OK` になることを確かめる
- 検証規則（lib/policy.py）を変えた場合は、利用者の policy.json が不正にならないか確認する
- plugin.json の version を、利用者の設定が止まる挙動を含めて影響の大きさに合わせて更新する
- テンプレートファイルを変更した場合は、deny メッセージの表示を確認する
- hooks.json の変更がある場合は、Claude Code のフック再読み込みが必要

---

## 8. 限界

- **シェルの解釈**: 変数の展開結果・git の設定ファイルのエイリアス・別プロセスや別言語やファイルを経由する実行・シェル関数などは解釈できない。一覧は設定リファレンスの「シェルの解釈の限界」を参照。解釈は bash の文法が基準で、zsh などと分かれる箇所はゲートがかかる側に倒している
- **Bash 経由の書き換え**: policy.json の保護は Edit/Write だけが対象で、Bash のリダイレクトや `sed -i` による書き換え、DB（SQLite）の直接の書き換えは防げない
- **onFailure**: フック宣言の `onFailure` は対応した版の Claude Code でだけ効く。古い版では無視されて通る。スクリプト内で異常を deny にする本体の対策は版によらず効く
- **SessionStart の systemMessage**: 利用者向けの表示が出るかは実行環境に依る。表示されなくても、同じ知らせが additionalContext でエージェントに届く
- **自動通過・発話の判定**: push という語を含まない取り消し（「やっぱりやめて」など）は読み取れない。照合は語の一致で、意図を理解するものではない
- **確定の前提**: ack の記録・off・前提ゲートの通過・PM との結び付けは、PostToolUse フックが動かない環境（hooks.json の変更を読み込む前など）では確定されず、効かない
- **通過の記録が見るのは呼び出しの終わり方**: 前提ゲートに当たったコマンドそのものの成否は見ない。`git commit …; echo done` や `git commit … || true` は、commit が失敗しても呼び出しはエラーなく終わるので通過として記録される。バックグラウンドで実行される Bash で PostToolUse がいつ呼ばれるかは確かめていない
- **起動時の引数の発言**: 照合から除くのは、セッションのプロセスを特定できたときだけ。特定できるのは、セッションの一覧のファイルにフック入力の session_id の項目があってその PID が祖先にあるとき、または項目が無く祖先に引数の先頭が `claude` のプロセスがあるとき。項目が無い環境で、npm 版（先頭が `node`）・名前を変えた起動・別名のリンクの claude に渡した引数の発言は除かれない。特定できないときは印を付けず、その発言は打たれた発言と同じく照合に使われる。標準入力で渡す起動（`echo … | claude`・`claude -p`）は確かめていない
- **ターミナルへのキー入力の自動化**: iTerm の write text・tmux send-keys など、既存のセッションに打ち込まれた発言は、ユーザーの打鍵と区別できない
- **中継の宛先**: 中継の照合が確かめるのは「ユーザーが PM のセッションでその操作を承諾したこと」で、どの SV に向けた承諾かは読み取らない。宛先は、承諾を中継する側のエージェントが守る。PM を兼ねるセッションでは、自分の発言の経路（`--prompt-id`）でも宛先を読まないので、相手のプロジェクトだけに向いた承諾を自分の gate-ack に引ける。これもエージェントの判断で守り、ゲートは PM のセッションで自動通過を止めて、引くかどうかを必ずエージェントの判断に通す（エージェントが誤って引くことまでは止めない）
- **内部のファイルへの依存**: PM のセッションの特定と肯定の返事の照合は Claude Code の内部のファイル（セッションの一覧・会話の記録）に依る。形式が変わると承諾として認めなくなる（止める側）。肯定の返事の照合の範囲と作業中に打った返事の扱いは「PM 体制の照合」のとおり。フック入力に発言の UUID や会話の記録のパスが無いセッションでは、肯定の返事の照合は拒否になる
- **設定ディレクトリの共有**: PM と SV が同じ設定ディレクトリを使っているときだけ照合できる
- **セッション ID の変化**: `/clear` で SV のセッション ID が変わると結び付けは引き継がれない。`--resume` で再開したセッションは ID が同じで結び付けが続くが、名前・PID・ソケットのパスが変わる。結び付けに残した PM の名前と、PM・SV が相手を呼ぶ名前がずれるので、名前が変わったら `gate-pm status` と一覧で確かめ直す
