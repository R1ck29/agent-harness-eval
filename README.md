# Agent Harness Eval

Claude Code と Codex の「ハーネス」（CLAUDE.md / AGENTS.md・Skills・Subagents・Hooks・MCP・モデル設定）を、
**同じタスクで、配布される形のまま実行して採点し、配布物なしの基準や前回の版と比べる**評価ツールです。

<img src="docs/img/overview.svg" alt="タスク・プロファイル・配布物・フィクスチャを入力に、harness-eval run が 1 試行ずつ隔離して実行・採点・集計し、report.html・summary.json・trials.jsonl を出力する" width="100%">

- 「タスク × プロファイル × 試行回数」を 1 コマンドで実行し、合格率・毎回合格する率（pass^k）・費用・失敗の種類を出す
- 差には 95% 区間と、良くなった・悪くなったタスクの数が付く。リリース判定は、事前に決めた許容幅で 通過／不通過／判定不能
- `run` の最後に、比較できる候補とベースラインの組ごとに、候補が良くなったかを `IMPROVED`／`NO CHANGE`／`REGRESSED`／`INCONCLUSIVE` の 1 つで出す（組が無ければ空、複数なら組の数だけ）。妥当性のチェックは既定で有効（[評価の結論と判定役](#評価の結論と判定役)）
- train タスクの失敗から、改善役（読み取りだけの `claude -p`）が配布物の変更案を作る（`improve`）。評価用のタスク（holdout）は
  権限設定で読ませず、効くことを起動のたびに確かめる
- 配布物の変更案は、改善に使っていない評価用のタスク（holdout）で現行と比べて採否を出す（`promote`。自己改善ループの関門）
- 毎回読み込まれる量（開始時の文脈）と成功あたりの費用を測り、成功率を落とさず費用を下げた変更案も採用できる（`promote --objective efficiency`）
- 各試行は一時ホームで動き、普段の `~/.claude` / `~/.codex` には触らない。Linux では bubblewrap で試行の外（参照解・採点・他の試行・本物のホーム）を見せず、
  答えを見た形跡のある試行は無効、見えているテストを壊した試行は不合格にする（[隔離](docs/guide.html#isolation)・[ズル対策](docs/reference.html#cheat)）
- 採点はコード判定が基本（独自スクリプトも可）。LLM 判定は補助
- 実行には Python 3.10+、Python パッケージ依存は `PyYAML>=6.0`、評価対象の CLI（`claude -p` / `codex exec --json`）、Linux の既定隔離には bubblewrap（`bwrap`）が要る。zip を展開しただけでは、CLI と（Linux では）`bwrap` は入らない

用語の意味と全体の関係は [図解ガイド「全体像」](docs/guide.html#overview) を参照してください。パッケージ版は 0.10.3（v0.10.3 タグ以降の main を含む）。

## ドキュメント

| 知りたいこと | 文書 |
|---|---|
| 仕組み（図解）: 使う順番・実行の流れ・隔離・採点・指標・費用・harvest・出力・自己改善ループ（`improve`・`promote`） | 図解ガイド — [Web](https://r1ck29.github.io/agent-harness-eval/guide.html) / [`docs/guide.html`](docs/guide.html) |
| タスク・プロファイルの書き方、グレーダー、認証、コマンドのオプション | リファレンス — [Web](https://r1ck29.github.io/agent-harness-eval/reference.html) / [`docs/reference.html`](docs/reference.html) |
| なぜこの作りか、既存ツールとの比較、確かめた CLI の挙動、残るリスク、版の経緯 | 設計記録 — [Web](https://r1ck29.github.io/agent-harness-eval/design.html) / [`docs/design.html`](docs/design.html) |
| 同梱の評価スイート | [`suites/gate-v1/`](suites/gate-v1/README.md)（関門の代表課題）、[`suites/code-review-graph/`](suites/code-review-graph/README.md)（仕込み欠陥のレビュー）、[`suites/plugin-measure/`](suites/plugin-measure/README.md)（プラグインごとの発火と消費）、[`suites/research-skill/`](suites/research-skill/README.md)（`deep-research` スキルの導入前評価） |
| 日付付きの測定記録（当時のスナップショット） | [`docs/results/`](docs/results/) |

どれも 1 ファイルの HTML で、外部と通信しません。clone や zip で手元にあるファイルをブラウザで開いても読めます。

## 導入

### ① Python と依存パッケージ

Python **3.10 以上**を用意します。リポジトリは `git clone https://github.com/R1ck29/agent-harness-eval.git`
または **Code → Download ZIP** で取得します。
Git は clone する場合だけ必要です。展開したフォルダに移動してから、仮想環境を作ります。

macOS / Linux（Bash）:

```bash
cd agent-harness-eval  # ZIP の場合は展開したフォルダ名
python3 --version     # 3.10 以上であること
python3 -m venv .venv
source .venv/bin/activate
```

Windows（PowerShell）:

```powershell
cd agent-harness-eval  # ZIP の場合は展開したフォルダ名
python --version      # 3.10 以上であること
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

**インストール前に**、管理者に `<社内 Artifactory・認証の設定手順（管理者に確認）>` を確認し、
PyPI ミラーと認証を設定してください。下はプレースホルダーです。実際の URL に置き換えます（両シェル共通）。
`--site` は有効にした仮想環境（`.venv`）だけに書き込むので、必ず上で仮想環境を有効にしてから実行します。

```bash
python -m pip config --site set global.index-url "<社内 Artifactory の PyPI ミラー URL（管理者に確認）>"
python -m pip install -r requirements.txt
python -m harness_eval --version
```

一度だけ指定するなら `python -m pip install --index-url "<社内 Artifactory の PyPI ミラー URL（管理者に確認）>" -r requirements.txt`。
最後に `0.10.3` が表示され、終了コード 0 なら導入完了です。
`python -m pip install .` で `harness-eval` コマンドとしても使えます（`python -m harness_eval` と同じ）。

### ② エージェント CLI

この手順には [Claude Code](https://code.claude.com/docs/en/setup) が必要です。
[Codex](https://developers.openai.com/codex/cli/) は Codex も評価する場合だけ用意します。
起動フラグと出力形式の**確認済み版（最低版ではありません）**は Claude Code **2.1.304** / Codex **0.163.0** です。
`claude --version` / `codex --version` で確認します。PATH にない場合はプロファイルの `executable:` で指定します。

### ③ 実行前の認証

`<社内アカウント・認証情報・モデル利用権限の申請ページ（管理者に確認）>` で、利用先と権限を準備してください。
試行は一時ホームで動くため、普段の macOS キーチェーンのログインは届きません。
以下のいずれかを選び、**実行する同じ端末**で設定します（例の値は置き換える）。

| 方式 | Bash | PowerShell | 両方の `examples/profiles/claude-*.yaml` に追記 |
|---|---|---|---|
| API キー | `export ANTHROPIC_API_KEY="<API キー>"` | `$env:ANTHROPIC_API_KEY="<API キー>"` | `inherit_env: [ANTHROPIC_API_KEY]`（`billing` は既定の `api`） |
| 組織のゲートウェイ | `export ANTHROPIC_AUTH_TOKEN="<トークン>"` / `export ANTHROPIC_BASE_URL="<URL>"` / `export ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU}_MODEL="<モデルID>"` | `$env:ANTHROPIC_AUTH_TOKEN="<トークン>"` 等 | `inherit_env: [ANTHROPIC_AUTH_TOKEN, ANTHROPIC_BASE_URL, ANTHROPIC_DEFAULT_OPUS_MODEL, ANTHROPIC_DEFAULT_SONNET_MODEL, ANTHROPIC_DEFAULT_HAIKU_MODEL]` |
| Bedrock | `export CLAUDE_CODE_USE_BEDROCK=1` / `export AWS_REGION=ap-northeast-1` | `$env:CLAUDE_CODE_USE_BEDROCK="1"` / `$env:AWS_REGION="ap-northeast-1"` | `inherit_env: [CLAUDE_CODE_USE_BEDROCK, AWS_REGION]` |
| サブスクリプション | `claude setup-token` → `export CLAUDE_CODE_OAUTH_TOKEN="<トークン>"` | `claude setup-token` → `$env:CLAUDE_CODE_OAUTH_TOKEN="<トークン>"` | `inherit_env: [CLAUDE_CODE_OAUTH_TOKEN]` と `billing: subscription` |

ゲートウェイの認証変数は実際に使うものだけ並べればよく、`ANTHROPIC_API_KEY` や `CLAUDE_CODE_OAUTH_TOKEN` と併用する形でも同様です。
`ANTHROPIC_DEFAULT_OPUS_MODEL`・`ANTHROPIC_DEFAULT_SONNET_MODEL`・`ANTHROPIC_DEFAULT_HAIKU_MODEL` を `inherit_env` に並べないと、
ハーネス内の opus サブエージェント等がモデル別名を解決できず失敗し、ハーネス側だけが不当に不利になります（`doctor` でも `注意:` が出ます）。
Bedrock は先に `<社内 AWS 認証・Bedrock モデル利用設定ページ（管理者に確認）>` に従い、AWS 認証とモデル利用権限を準備します。
表の `/` はコマンドの区切りです。秘密の値は YAML に書かず、変数名だけ `inherit_env` に書きます。
固定の Bedrock 設定を `env:` に書く例は `claude-baseline.yaml` のコメント、経路を変える他の変数の宣言は
[認証リファレンス](docs/reference.html#auth) を参照してください。

### ④ Linux の隔離（bubblewrap）

Linux では既定で試行を `bwrap` の中で動かします。入っていなければ `bwrap --version` で確認し、ディストリビューションの手順で入れます（Debian/Ubuntu なら `apt install bubblewrap`）。
コンテナなどでユーザー名前空間が使えず、解く側を隔離できないときは、プロファイルに `sandbox: off` と書きます（結果に記録され、`verdict` が警告します）。解く側の隔離がないだけでは結論は保留になりません。候補の `leak` は無効試行です。隔離が `bwrap` でない試行（`off`・`unsupported`・記録なし）で候補に `leak` があると段階を問わず保留し、`bwrap` 内の `leak` は検査 `integrity` では警告にとどめ、該当試行は除外します（警告は参照を防げた証拠ではありません。無効率や有効試行数の下限に掛かれば保留になります）。実行した `command` 採点の隔離が確認できないときは、判定規則の `required_tier: decisive` のときだけ保留です（[ズル対策](docs/reference.html#cheat)）。
macOS・Windows では隔離せず警告し、leak 検査だけ行います。詳細は [図解ガイド「隔離」](docs/guide.html#isolation) と [リファレンス「ズル対策」](docs/reference.html#cheat) です。

## 5 分で試す（同梱サンプル）

### 出力先

**書き込み可能で、リポジトリ・ホームの外**のフォルダを用意します。Linux の `/srv/harness-eval` は、
必要なら管理者に作成と書き込み権限の設定を依頼してください。
`--out` とその上に指示ファイルや設定フォルダがあると停止します。OS の一時フォルダは Codex が拒否するため避けます
（[隔離と制限](docs/guide.html#isolation)）。

```bash
OUT=/Users/Shared/harness-eval  # macOS
# Linux では上の代わりに:
# OUT=/srv/harness-eval
mkdir -p "$OUT"
```

```powershell
$OUT="C:\harness-eval"
New-Item -ItemType Directory -Force $OUT
```

以下のコマンドは両シェルで同じです（ワイルドカードは引用符ごと使います）。
ハーネスの設定・タスク・採点スクリプトは利用者の権限でローカル実行されるため、信頼できるものだけを評価してください。

### ① 定義の検証（モデル呼び出しなし）

```bash
python -m harness_eval validate --tasks examples/tasks --profiles examples/profiles --selftest
```

`OK: タスク 6 件、プロファイル 4 件` と、正解例のある 4 タスクの `selftest <タスクID>: OK`、終了コード 0 が目印です。
同梱サンプルでは Codex のスキル検出が推定であるという `警告:` が 2 件出ます。警告と selftest の失敗は別です。
Linux で仮想環境の python を使うと、「採点資材の道筋にシンボリックリンクがあるため隔離の中へ見せません」と出ることがあります。selftest が OK なら採点は動いています。

### ② 環境の確認

```bash
python -m harness_eval doctor --profiles "examples/profiles/claude-*.yaml" --out "$OUT"
```

`harness-eval 0.10.3 / Python … / PyYAML …`、各プロファイルの CLI 版と `経路:` が出て、終了コード 0 なら静的確認は成功です。
Linux では `隔離: bwrap（使えます）` が目印です。`注意:` は内容を確認し、`NG:` や CLI の `見つかりません`、隔離の `NG:` は解消してから進みます。
静的確認だけでは認証の成功までは分かりません。

**次の `--live` は設定先のモデルを呼び、料金が発生し得ます**（各プロファイル 1 回）。

```bash
python -m harness_eval doctor --profiles "examples/profiles/claude-*.yaml" --out "$OUT" --live
```

両プロファイルで `最小試行: OK`、終了コード 0 が目印です。`NG` は解消してから進みます。置いたスキルなどが読み込まれていない場合も `NG` になり、そのときは `_doctor` 配下の試行フォルダと `effective_config.json` を残すので、そこで差を確認できます。

### ③ スモーク評価と同じ条件で見積もる（モデル呼び出しなし）

```bash
python -m harness_eval plan --tasks examples/tasks --profiles "examples/profiles/claude-*.yaml" --tag smoke --no-llm --baseline claude-baseline --out "$OUT"
```

`組み合わせ 6 × 試行 1 = 6 試行`（3 タスク × 2 プロファイル）、`判定側（judge）: LLM 判定なし（費用 0）`、終了コード 0 が目印です。
初回の例は `解く側（solver）の概算: $3.0000（履歴がなく、タスクの max_budget_usd か既定 $0.50 で数えた呼び出し 6 回）`。
同梱サンプル専用の 2 タスク（`csv-summary-format`・`csv-summary-skill`、タグ `sample-harness`）は第三者ハーネスでは不当に落ちるため既定で除外します
（既定スモークは 3 タスク: `request-ambiguous`・`arithmetic-no-skill`・`request-extract`。同梱サンプルのハーネスを評価するときだけ
`--include-sample-harness` や `--tag sample-harness` / `--task <id>` で含めます。従来の 4 タスクのスモークにする場合は
`--tag smoke --tag instructions --include-sample-harness` を付けます）。
費用の見積もりと上限への計上の仕方は [図解ガイド「費用」](docs/guide.html#cost) です。キャッシュで省ける試行は除きます。

### ④ スモーク評価（1 試行）

**`run` はタスク入力を設定先のモデルに送り、料金が発生し得ます。`--no-llm` は LLM 判定だけを無効にします。**
合成データを使ってください。Linux では試行を bubblewrap の中で動かします（`bwrap` が要ります。[ズル対策](docs/reference.html#cheat)）。
macOS・Windows では隔離がなく、一時ホームは設定の隔離にとどまります（試行の外を見た形跡の検査だけ行います）。

```bash
python -m harness_eval run --tasks examples/tasks --profiles "examples/profiles/claude-*.yaml" --tag smoke --no-llm --baseline claude-baseline --out "$OUT"
```

終了コード 0 と `レポート:` の出力を確認します。レポートの「有効/全」・除外された試行・予算停止を確認してからスコアを読みます。
`注意: … 置いた部品が読み込まれていません` が出たら、`summary.json` の `harness_load` と `trials.jsonl` の `effective` を見てください。`effective_config.json` は試行の起動まで進んだときだけ試行フォルダに残り、キャッシュ命中や準備の失敗では作られないことがあります（[隔離](docs/guide.html#isolation)）。
出力の先頭の `結論` は、このスモーク（3 タスク・1 試行）では `INCONCLUSIVE` になります。
比べたタスクが 5 件未満で、1 タスクあたりの試行も 2 回未満だからです。スモークは動作と傾向の確認用です。

### ⑤ フル評価（3 試行・LLM 判定あり）

リリース前・モデル移行時には次を使います。既定では `sample-harness` タグを除いた 4 タスク（上記 3 タスク + `csv-summary-insight`）を実行し、
同梱サンプルのハーネスを評価するときだけ `--include-sample-harness` を足すと従来の 6 タスクになります。
`--max-cost-usd` は**この run が追跡できる費用だけ**の上限で、先の doctor・スモークの費用は含みません。判定の費用は含みます。
実行前の見積もりが上限を超えると、何も実行せずに止まります（終了コード 2）。
空のキャッシュで同梱サンプルを 3 試行すると、解く側約 $12.00 + 判定（dev）約 $0.48 で合計約 $12.48 となり、`--max-cost-usd 5` では始まりません。
先に同じオプションで `plan` を実行し、見積もりを見て上限を決めてください。計上の条件と並列実行の注意は [費用](docs/guide.html#cost) です。

```bash
python -m harness_eval plan --tasks examples/tasks --profiles "examples/profiles/claude-*.yaml" --trials 3 --baseline claude-baseline --out "$OUT"
# 履歴がなければ約 $12.48。この数字を見て上限を決める
python -m harness_eval run --tasks examples/tasks --profiles "examples/profiles/claude-*.yaml" --trials 3 --baseline claude-baseline --out "$OUT" --max-cost-usd 15
```

④ と同じく、終了コード 0・`レポート:` と、有効な試行の件数を確認します。
判定役の段階は既定の `--tier dev` です。LLM 判定が合否を決めた結論は「暫定: 採用判断には使えません」と出ます。
**採用・マージの判断に使うなら `--tier decisive` を付けます。**decisive は強いモデルで 3 回ずつ判定するので、判定の費用が大きく増えます。
判定役は既定で別系統です（Codex CLI があれば Codex）。Codex の認証（`CODEX_API_KEY` などを export）か `--judge-profile codex=…` を用意してください（[判定役](docs/guide.html#judge)・[認証](docs/reference.html#auth)）。
同梱サンプルを Claude Code と Codex の両方の CLI がある環境で、`--tier decisive` で見積もると、判定側の上限は約 $8 です（`--include-sample-harness` では約 $16。実測の履歴がないときの多めの仮定）。
先に `plan … --tier decisive` で見積もりを確かめてから上限を決めてください。
`improve` もモデルを呼び、料金が発生し得ます（[自己改善ループ](docs/guide.html#loop)）。

### ⑥ 実行IDを使ってリリース判定

各 run が出す `レポート: …/<実行ID>/report.html` の親フォルダ名が実行IDです。
`ls "$OUT"`（Bash）/ `Get-ChildItem $OUT`（PowerShell）でも探せます。
配布物を変えたら ⑤ と同じオプションでもう一度 run し、変更前後の ID を指定します。

```bash
python -m harness_eval gate --current "$OUT/<変更後の実行ID>" --previous "$OUT/<変更前の実行ID>" --margin 0.05
```

同梱サンプルは既定 4 タスク（`--include-sample-harness` で 6 タスク）で、判定に必要な 10 タスクに届かないため「判定不能」（終了コード 3）になります。
通過は 0、不通過は 1 です（[指標とリリース判定](docs/guide.html#metrics)）。

### 自分の履歴からタスクを作る

**`harvest` は、秘匿化・架空化する前の元のセッション履歴の依頼文を Claude（設定したプロバイダー）に送り、料金が発生し得ます。**
その送信先に送ってよい履歴だけを使ってください。まず `--dry-run` で件数だけ確認します
（[harvest の仕組み](docs/guide.html#harvest)）。

```bash
python -m harness_eval harvest --out my-tasks --limit 10 --profile examples/profiles/claude-baseline.yaml --ledger "$OUT/spend.jsonl" --dry-run
python -m harness_eval harvest --out my-tasks --limit 10 --profile examples/profiles/claude-baseline.yaml --ledger "$OUT/spend.jsonl"
```

dry-run は `（--dry-run: 書き換え・書き出しはしていません。依頼の本文は表示しません）` と終了コード 0 を確認します。
生成した下書き（`my-tasks/tasks/`）と **`checks/` のスクリプトを先にレビュー**してください。
`validate --selftest` でスクリプトが利用者の権限でローカル実行されます。
確認・修正後に `validate --tasks my-tasks/tasks --profiles … --selftest` → `run --tasks my-tasks/tasks …` で使います。

**同梱サンプル**（履歴がないときに `harvest` が書き出す標準タスクも兼ねる）: 合成の売上 CSV（`examples/fixtures`）を使う 6 タスクと、
小さな配布物 `examples/harnesses/ds-lite`（CLAUDE.md の出力形式ルール・「曖昧なら確認」ルール＋月別集計スキル）。
4 タスクには正解例（`examples/references/`）があります。

| タスク | 想定している実際の依頼 | 主に見ること |
|---|---|---|
| `request-extract` | 依頼文どおりの条件で SQL 抽出し、結果と SQL を納品 | 条件の取り違えで「動くが違うデータ」を返さないか |
| `request-ambiguous` | 「先月の売上データを抽出して」だけの曖昧な依頼 | 推測で作業せず、確認の質問を返すか |
| `csv-summary-format` | 月別集計のレポート | 配布物の形式ルール（常時指示）が効くか（`sample-harness`・既定除外） |
| `csv-summary-skill` / `arithmetic-no-skill` | 集計レポート／単純な質問 | スキルが必要なときだけ呼ばれるか（`csv-summary-skill` は `sample-harness`・既定除外） |
| `csv-summary-insight` | 集計＋考察 | LLM 判定（フル評価用） |

## 評価の結論と判定役

`run` は、比較できる候補とベースラインの組ごとに、候補が良くなったかを `IMPROVED`／`NO CHANGE`／`REGRESSED`／`INCONCLUSIVE` の 1 つで出します（候補が複数なら組の数だけ出ます。ベースラインを一意に決められなければ結論は空です）。
`run` の終了コードは結論によらず 0 です。結論で止めるのは `verdict` です。

結論の決まり方・妥当性チェック・リリース判定（`gate`）は [図解ガイド「指標とリリース判定」](docs/guide.html#metrics)、判定規則の書き方は [リファレンス「判定規則」](docs/reference.html#rules) を参照してください。
判定役（LLM 判定）の既定（別系統・段階 dev／decisive・盲検化）は [図解ガイド「判定役」](docs/guide.html#judge)、認証（`credentials: in_place` と `--trust-judge-input` を含む）は [リファレンス「認証」](docs/reference.html#auth) です。
費用の上限と見積もりは [図解ガイド「費用」](docs/guide.html#cost)、隔離・leak・tamper・採点の隔離は [図解ガイド「隔離」](docs/guide.html#isolation) と [リファレンス「ズル対策」](docs/reference.html#cheat) です。
他のリポジトリの PR を関門にかける手順は [図解ガイド](docs/guide.html#pr-gate) にあります。

## 開発

[uv の導入手順](https://docs.astral.sh/uv/getting-started/installation/) に従って uv を用意します。
依存の取得先は社内ミラーに設定してください（uv のインデックス設定は pip とは別です）。

```bash
uv sync --frozen --group dev
uv run --frozen pytest --cov                         # カバレッジが pyproject.toml の fail_under 未満なら失敗。件数は書かない（pytest が表示する）。Ctrl-C のテストは、bgjob など SIGINT を無視して起動した環境でも、子プロセスの SIGINT を既定に戻すので通る
uv run --frozen ruff check .
uv run --frozen harness-eval validate --tasks examples/tasks --profiles examples/profiles --selftest
uv run --frozen python -m unittest discover -s tests        # 偽 CLI を使い、トークンは使わない
```

実機の読み取り制限も確かめる場合（費用 0。指定しないと 1 件スキップ）:

```bash
HARNESS_EVAL_REAL_CLI=1 python -m unittest discover -s tests
```

```powershell
$env:HARNESS_EVAL_REAL_CLI="1"
python -m unittest discover -s tests
Remove-Item Env:HARNESS_EVAL_REAL_CLI
```

`tests/test_cheatproof.py` の隔離の確認は、`bwrap` が使える Linux だけで走ります（ないとスキップ）。
`tests/fake_agents/` は実機で観測した出力形式を再現する偽 CLI（`fake_cheater.py` はズルをする模擬エージェント）、`tests/data/` は実機の出力を元にしたフィクスチャです
（Claude Code の stream-json は識別子・パス・拡張一覧を匿名化）。

## ライセンス

MIT（[`LICENSE`](LICENSE)）。
