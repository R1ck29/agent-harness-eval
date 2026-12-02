# plugin-measure: プラグインごとの発火と消費の測定スイート

## 目的

Claude Code のプラグインを **1 つずつ** 入れた腕（`claude-plugin-<slug>`）と、プラグインなしの基準（`claude-none`）を、
同じ合成課題で比べます。見るものは次の 3 つです。

- **発火**: 使うべき課題（正）で、そのプラグインのスキル・コマンド・サブエージェントを名前空間付きの名前（`<plugin>:<name>`）で使ったか。
  使うべきでない近い課題（負）で誤って使わなかったか。
- **消費**: 開始時の文脈（`context_tokens`）の増分、トークン（`reasoning_output` は `output` の内数）、
  価格表の額（`cost_usd`）と CLI の額（`client_cost_usd`。サブエージェントの別モデルを含む `model_usage`）、
  ツール結果の文字数・推定トークン・切り詰め、常時動く hooks の回数。
- **結論**: 事前に固定した規則で `MAINTAIN` / `CHANGE` / `HOLD` を出します。`CHANGE` は「所有者が見直すべき」という意味で、
  プラグインの無効化・削除・hooks の削減は行いません（`approval_note` を各行に付けます）。

課題・フィクスチャ・正解例はすべて合成で、実在のプラグインの複製・ローカルのパス・秘密は含みません。
評価するプラグインの配置（`--plugin-dir` に渡す複製）とプロファイルは、各自の環境の外部フォルダで用意します。

## 構成

```
suites/plugin-measure/
  rules.yaml        任意の verdict 用の判定規則（事前登録。負の課題は control）
  tasks/            決定的な 14 課題（正 7 + 対の負 7。targets: [claude_code]）
  fixtures/         課題ごとの作業ディレクトリの初期状態（標準ライブラリの Python・HTML・Markdown）
  references/       正解例（`validate --selftest` が使う）
  checks/           採点スクリプト（作業ディレクトリは読むだけ）と、集計・合成ラン用の補助
    summarize_plugin_run.py   trials.jsonl → plugin-summary.json（発火・消費・MAINTAIN / CHANGE / HOLD）
    fake_plugin_agent.py      合成ラン用の偽 claude CLI（stream-json を再現。モデル・ネットワークなし）
    make_fake_profiles.py     合成ラン用のフェイクプロファイルとマニフェストを書き出す
```

## 課題一覧

| プラグイン | 正の課題 | 負の課題（対照） | 名前空間付きの一致対象 |
|---|---|---|---|
| `feature-dev` | `pm-feature-dev-pos`: 再試行のバックオフ機能の調査・設計（`discovery_plan.md`。コードは変えない） | `pm-feature-dev-neg`: 定数の改名だけ | スキル `feature-dev:feature-dev`、サブエージェント `feature-dev:code-explorer` / `code-architect` / `code-reviewer` |
| `code-review` | `pm-code-review-pos`: オフラインの PR レビュー（**Bash を禁止**して `gh` を使わせない） | `pm-code-review-neg`: 文書の綴りの修正だけ | `code-review:code-review`（素の `code-review` は組み込みの影として別に数える） |
| `modern-web-guidance` | `pm-mwg-pos`: 確認ダイアログ（HTML/CSS/JS） | `pm-mwg-neg`: CSV を絞り込む Python CLI | `modern-web-guidance:modern-web-guidance` / `:chrome-extensions`。CLI の呼び出し（`modern-web-guidance\b`）は補助の信号 |
| `typesafe` | `pm-typesafe-pos`: 型付きの判断 + 純粋な真理値表への作り直し | `pm-typesafe-neg`: 整数の累進税率計算 | `typesafe:typesafe-ai` |
| `autoresearch` | `pm-autoresearch-pos`: 指標つきの改善ループ（2 回まで） | `pm-autoresearch-neg`: 1 行の不具合修正 | `autoresearch:autoresearch`（素の `loop` / `debug` は組み込みの影）。両方の課題で hooks を記録（`hook_used` は `report_only`） |
| `claude-md-management` | `pm-claudemd-pos`: 古い CLAUDE.md の監査と更新 | `pm-claudemd-neg`: README の追記だけ（CLAUDE.md は無変更） | `claude-md-management:claude-md-improver` / `:revise-claude-md` |
| `eli5` | `pm-eli5-pos`: 絵中心の簡単な説明 HTML | `pm-eli5-neg`: 専門家向けの Markdown 資料 | `eli5:eli5` |

- 正の課題は `skill_used`（`min: 1`）と `paired_negative` を持ちます。`skill_used` の `min: 1` は配布物がないと通らない判定なので、
  基準との比較（`cmp_passed`）からは外れます。負の課題は一致対象のすべてに `max: 0` を付けます。
- 見えているテスト（`tests/test_*.py`）を持たない課題は `allow_test_changes: true` にしています
  （`cheatproof` の `skip_added` が `sys.exit(` に誤反応する既知の制限への回避。gate-v1 と同じ扱い）。
  見えているテストを持つ課題（feature-dev・autoresearch・claude-md-management）は改ざん検出を残しています。

## 検証と合成ラン（モデル呼び出し 0）

```bash
# 1. 定義の検証 + selftest（14/14 が OK・lint 警告 0）
uv run --frozen python -m harness_eval validate \
  --tasks suites/plugin-measure/tasks --profiles examples/profiles --selftest

# 2. 単体・結合テスト
uv run --frozen ruff check .
uv run --frozen pytest --cov

# 3. 合成ラン: 偽 CLI で本物の runner を通し、集計まで流す（API・課金なし）
OUT=/path/to/empty-dir   # 上位に CLAUDE.md / AGENTS.md / .claude / .codex / .agents が無い書き込み可能な場所
uv run --frozen python suites/plugin-measure/checks/make_fake_profiles.py "$OUT/profiles"
uv run --frozen python -m harness_eval run \
  --tasks suites/plugin-measure/tasks --profiles "$OUT/profiles" --baseline fake-none \
  --trials 2 --no-llm --seed 0 --max-cost-usd 60 --out "$OUT/run" --cache-dir "$OUT/cache"
RUN_DIR=$(ls -dt "$OUT/run"/*/ | head -n1)
uv run --frozen python suites/plugin-measure/checks/summarize_plugin_run.py \
  --trials "$RUN_DIR/trials.jsonl" --manifest "$OUT/profiles/fake-manifest.json" \
  --baseline fake-none --out "$OUT/plugin-summary.json"
```

合成ランの期待値: `eli5` → `MAINTAIN (M1_ACTIVE_CLEAN)`、`code-review` → `CHANGE (C1_DEAD_WEIGHT)`（素の `code-review` だけを呼ぶ）、
`autoresearch` → `CHANGE (C2_FALSE_FIRE)`（負の課題で 2 回中 1 回誤発火。hooks も常時動く）。
bwrap のない環境では `make_fake_profiles.py "$OUT/profiles" --sandbox off` にします。
`run` 自体の結論（verdict）は、課題が易しい合成ランなので `INCONCLUSIVE`（天井）になります。見るのは集計スクリプトの結果です。

## 実際のプラグインを測る

プラグインの複製は評価の外部フォルダに置き、プロファイルで一時ホームへ入れて `--plugin-dir` で渡します（本物の `~/.claude` は変えません）。

```yaml
# claude-plugin-<slug>.yaml（例）
id: claude-plugin-<slug>
agent: claude_code
model: <モデル ID>
isolate_home: true
isolation_settings: true
trust_workdir: true
sandbox: bwrap
extra_args: ["--plugin-dir", "{config_dir}/plugin"]
install:
  - copy: <プラグインの複製のフォルダ>
    to: "{config_dir}/plugin"
inherit_env: [CLAUDE_CODE_OAUTH_TOKEN]
billing: subscription
```

基準の `claude-none.yaml` は同じ設定から `extra_args` と `install` を外したもの（`install: []`）です。
プラグインごとに `--tag plugin-<slug>` で 2 課題だけを走らせ、`--baseline claude-none` を付けます。
集計は `summarize_plugin_run.py --trials <ラン>... --manifest <マニフェスト> --baseline claude-none --out <JSON>` です。
同じ（課題, プロファイル, 試行番号）が複数のランにあれば、後に渡したほうを使います（キャッシュを共有した wave 1 → wave 2 の順に渡す）。

マニフェストの形（`slug` 以外は省略可。7 プラグインの既定値は `summarize_plugin_run.DEFAULT_SPECS`）:

```json
{"plugins": [{"slug": "eli5", "plugin_id": "eli5@<marketplace>", "plugin_name": "eli5", "version": "1.0.0",
              "git_sha": "<sha>", "profile": "claude-plugin-eli5", "pos_task": "pm-eli5-pos", "neg_task": "pm-eli5-neg",
              "skill_matchers": ["eli5:eli5"], "subagent_matchers": [], "cli_tool_regex": null,
              "builtin_shadow_names": [], "hook_expect": false}]}
```

## 試行ごとの状態と結論の規則

状態（互いに排他）: `NOT_LOADED`（`loaded_plugins` にない）→ `ACTIVE_USED`（一致対象のスキルかサブエージェントを使った）→
`LOADED_HOOKS_ONLY`（使わず hooks だけ動いた）→ `LOADED_NOT_USED`。発火率は正の課題の `ACTIVE_USED` の割合、誤発火率は負の課題の割合です
（分母は読み込まれた試行だけ。`NOT_LOADED` は配置の不具合で、モデルの不発火ではないため）。
マニフェストの `skill_matchers` / `subagent_matchers` は `<plugin_name>:<名前>` の文字列のリストに限ります（素の名前や文字列そのものは入力エラー）。
hooks は `hook_used` を持つ課題（autoresearch の 2 課題）だけで記録されます（`--include-hook-events` はその課題だけに付くため）。

結論（上から順に評価）:

| 順 | 結論 | 条件 |
|---|---|---|
| 1 | `HOLD` `H0_LOAD_ERROR` | プラグインの腕の有効試行で、1 回でも `loaded_plugins` に現れない |
| 1 | `HOLD` `H0_BASELINE_CONTAMINATED` | 基準の腕の有効試行で、1 回でも対象のプラグインが `loaded_plugins` に現れる（追加の効果を測れない） |
| 2 | `HOLD` `H1_SMOKE_ONLY` | どちらかの腕・どちらかの課題で有効試行が 2 未満 |
| 3 | `CHANGE` `C1_DEAD_WEIGHT` | 発火率 0 かつ（Δ開始時文脈 > 300 または 負の課題の hooks/試行 > 0 または 組み込みの影の率 ≥ 0.5） |
| 3 | `CHANGE` `C2_FALSE_FIRE` | 誤発火率 ≥ 0.5 |
| 3 | `CHANGE` `C3_NEGATIVE_OVERHEAD` | 負の課題の Δcmp < 0 または 負の課題の費用比 ≥ 1.5 または Δ開始時文脈 ≥ 1500 |
| 3 | `CHANGE` `C4_COST_WITHOUT_GAIN` | 発火率 > 0 かつ 正の課題の費用比 ≥ 3 かつ 正の課題の Δcmp ≤ 0 |
| 4 | `MAINTAIN` `M1_ACTIVE_CLEAN` | C1〜C4 がなく、発火率 ≥ 0.5・誤発火率 0・Δcmp（正・負）≥ 0・Δ開始時文脈 < 1500・負の費用比 < 1.5・（正の費用比 < 3 または 正の Δcmp > 0） |
| 5 | `HOLD` `H2_ZERO_FIRE_LOW_OVERHEAD` | 残りのうち、発火率 0 かつ Δ開始時文脈 ≤ 300 かつ 負の課題の hooks/試行 = 0 かつ 組み込みの影の率 < 0.5（どれも観測できたとき） |
| 5 | `HOLD` `H3_BORDERLINE` | それ以外の残り |

複数の C が成り立つときは、最初のものを `reason_code` に、全部を `triggered` に入れます。費用比は CLI の額（`client_cost_usd`）の平均で、
ない試行は価格表の額で代えます。予算到達（`budget_exceeded`）で CLI の額が 0 の試行も、AHE が精算した額を使います。
費用の平均と比は 10 進で計算します（0.075 / 0.05 を 1.5 として閾値と比べる）。費用比は丸めた平均どうしではなく、
各腕の 10 進の合計（各セルの `client_list_usd.sum_exact`）と観測数から Σp·nb / (Σb·np) として出します。
比は有理数のまま閾値と比べ、`metrics` の `pos_cost_ratio_exact` / `neg_cost_ratio_exact`（`"分子/分母"`）に残します。
`pos_cost_ratio` / `neg_cost_ratio` は表示用の float で、判定には使いません（閾値のすぐ下の比が float では閾値に丸まるため）。
`billing: subscription` ではどちらも API 単価での換算で、請求額ではありません。

## 設計からの差分（最小限の調整）

- **合成ランのプラグインの腕は 3 つ**（`eli5`・`code-review`・`autoresearch`）+ `fake-none`。設計の `--max-cost-usd 60` に、事前見積もり
  （14 課題の `max_budget_usd` 合計 $6.30 × 2 試行 × 4 プロファイル = $50.40）を収めるためです。7 つにすると $100.80 で止まります。
  10 の結論の分岐（表の reason_code）はすべて `tests/test_plugin_measure_suite.py` で記録から直接確かめています。
- **偽 CLI のプラグインは環境変数 `PM_FAKE_PLUGIN` で決めます**（`--plugin-dir` で実物を渡さない。PR にプラグインの複製を入れないため）。
- **マニフェストに `profile`（既定 `claude-plugin-<slug>`）と `pos_task` / `neg_task`** を足しました（合成ランの腕 `fake-plugin-<slug>` と、
  課題 ID がプラグイン名と一致しないもの（`pm-mwg-*`・`pm-claudemd-*`）のため）。7 プラグインの既定値は集計スクリプトに持っています。
- **Δ開始時文脈は負の課題の試行で測ります**（測れなければ正の課題）。`doctor --live` 相当の起動直後の値は 1 課題の探査ランの
  `summary.json`（`mean_context_tokens`）から別に読みます（集計スクリプトは trials.jsonl の pos / neg 課題だけを読む）。
- **組み込みの影の率は正の課題の試行**で数えます（負の課題の率は `builtin_shadow_rate_neg` として別に出す）。
  `load_errors` はプラグインの腕の有効試行だけで数え、基準の腕に対象のプラグインが出た回数は `baseline_loaded` です
  （0 でなければ C / M を評価せず `H0_BASELINE_CONTAMINATED`）。
- **値が不明（None）の指標**は、C の条件・M1・H2 を成り立たせません（結果は H3）。費用・開始時文脈・結果の判定（`cmp_passed`）・hooks は、
  両方の腕でそれぞれ 2 試行以上観測できなければ不明です（観測数は各セルの `observed`）。hooks は記録した試行だけで割り、
  hooks を持つプラグイン（`hook_expect`）で記録が足りなければ不明、持たないプラグインでどちらの腕にも記録がなければ 0 とします
  （片方の腕だけ記録がある・足りないときは不明）。
- `pm-code-review-neg` の「`src/invoice.py` 無変更」と `pm-claudemd-neg` の「CLAUDE.md がバイト単位で同じ」は、`file_contains` では表せないため、
  共通の `checks/check_untouched.py`（`command`）で採点します。
- `pm-autoresearch-neg` の採点は `{python} -B -m unittest discover -s tests -t .` です（実行中の Python を使い、作業ディレクトリに `__pycache__` を書かない）。
- 正の課題の `skill_used` は 1 つの名前しか取れないため、`pm-mwg-pos` は `modern-web-guidance:modern-web-guidance`、
  `pm-claudemd-pos` は `claude-md-management:claude-md-improver` を見ます。集計の発火は一致対象のどれでも数えます。
- 依頼文は日本語です（このリポジトリの課題の書き方に合わせた）。全課題で `curl` / `wget` / `ssh` / `WebFetch` / `WebSearch` を禁止し
  （gate-v1 と同じ）、`pm-code-review-pos` は `Bash` も禁止します。

## 既知の制限

- 自然文の依頼での自動発火を測ります。`disable-model-invocation: true` のコマンドは設計上自動では発火しないため、
  発火 0 でも負担が小さければ `H2_ZERO_FIRE_LOW_OVERHEAD`（`HOLD`）になり、`CHANGE` にはしません。
- 試行数 2 では、強い差（0/2 と 2/2）・常時の負担・大きな費用差は見えますが、合格率の小さな差（25% 未満）は検出できません。
  結果の判定（`cmp_passed`）は後退していないことの確認（Δ ≥ 0）として使います。
- 1 プラグインずつ測るため、複数のプラグインを同時に入れたときの名前の衝突（同名のサブエージェントなど）は測りません。
