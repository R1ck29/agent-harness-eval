# 設計の原則

コードを変えるときに崩さない約束と、変更の確かめ方をまとめた文書です。
図と仕組みは [図解ガイド](guide.html)、判断の経緯と採らなかった案は [設計記録](design.html)、YAML とオプションは [リファレンス](reference.html) にあります。
この文書とコードが食い違うときは、コードが正です。

## 構成

すべて `harness_eval/` にあります（呼び出し関係の図は [図解ガイド 12 章](guide.html#modules)）。

| 役割 | ファイル | 約束 |
|---|---|---|
| 入力 | `spec.py` | YAML の未知のキーはエラーにする（書き間違いを「設定したつもり」にしない） |
| 実行 | `runner.py`・`isolation.py`・`credentials.py`・`cleanup.py`・`limits.py`・`problems.py`・`effective.py` | 試行の順序・予算・記録は `runner.py`、プロセスと隔離は `isolation.py`、制限表示・問題報告・有効設定の読み取りは専用モジュールに分ける |
| CLI の差 | `adapters.py` | Claude Code と Codex の出力を、`record.py` の同じ形に変換する。取れない値は `None` のままにする。例外: Codex の `turn.completed` に `usage` がないと、トークン数は 0 になる |
| 採点 | `graders.py`・`cheatproof.py`・`judge_phase.py`・`judging.py` | モデルを呼ばない検査を先に、LLM 判定は最後に行う |
| 集計・結論 | `metrics.py`・`soundness.py`・`costs.py`・`report.py` | 記録だけから計算し、モデルを呼ばない |
| 改善・タスク作り | `improve.py`・`candidate.py`・`mockapi.py`・`harvest.py` | 評価の本体とは別の経路にする |

## 試行の流れ

`Runner._one` が 1 試行を次の順に処理します。順序そのものに意味があります。

1. **キャッシュを見る**: 条件が同じ有効な結果があれば、それを使う。
2. **予算を見る**: 上限に達していれば、起動せず `budget_stop` にする。
3. **準備する**: 空の一時ホームと作業ディレクトリを作り、フィクスチャと配布物を置く。起動の直前に、テストの写しを改ざん検査の基準として取る。
4. **起動する**: プロンプトは標準入力で渡す。Linux では既定で `bwrap` の中で動かす。
5. **検査して採点する**: 答えを見た形跡（leak）→ テストの改ざん（tamper）→ グレーダーの順。leak は無効、tamper は不合格にする。
6. **確定する**: 費用を台帳に書き、作業フォルダを片付け、キャッシュと `trials.jsonl` に残す。

全試行が終わってから LLM 判定をまとめて行い、集計します。
比べるプロファイルは同じ（試行・タスク）で続けて実行し、先頭を入れ替えます（`schedule`）。時間とともに変わる条件を、差に混ぜないためです。

後始末は `cleanup.run_steps` の 1 つの経路で行います。1 つの段階が例外を出しても残りを実行し、元の例外を置き換えません。
後始末を足すときは、独自の `try` を並べずに、この経路の段階として足してください。

## 採点と判定

- 試行の合格は、異常終了がなく、合否に使う判定がすべて通ること（スコア 1.0）です。`weight: 0` と `report_only` は合否に使いません。
- スキル・サブエージェント・hook の使用を求める判定は、基準との差では、両側とも外します。
- LLM 判定に渡すのは、評価観点と、最終応答かファイル 1 つだけです。会話の記録は渡しません。
  条件が分かる語を伏せる（`judging.blind`）のは、対象の名前（`focus`）と中身（`content`）だけです。評価観点（`criteria`）はそのまま渡るので、プロファイル名などを書かないでください。
- LLM 判定が `UNKNOWN` のとき、または 2 系統で割れたときは、合格にしません。
- 比較の単位は試行ではなくタスクです。区間は、タスクを復元抽出するブートストラップで出します。
- 結論の既定値は `soundness.Rules` にまとめてあります。タスク 5 件以上、1 タスク・1 条件あたり有効な試行 2 回以上、
  ベースラインの合格率 20〜80%、最小効果 0.10、無効な試行 20% 以下です。

どの状態を合格・不合格・除外に数えるかは [図解ガイド 6 章](guide.html#grading) にあります。

## キャッシュ

- 試行のキャッシュ（既定 `.harness-eval-cache/`）のキーは `runner.cache_key` が作ります。タスクとプロファイルの中身、CLI とツールの版、
  試行番号、認証の経路、LLM 判定の有無が入ります。
- 結果に影響する項目を足したら、必ずキーに入れます。キーの作り・保存する項目・意味を変えたら `CACHE_SCHEMA` を上げます。
  古い版の項目を個別に見分ける処理は足しません。
- 保存と再利用は、同じ条件 `runner._storable` で決めます。無効な試行、タイムアウト、問題の報告の経路が失敗した試行は使いません。
- LLM 判定は別のキャッシュ（`judge/`）です。判定の段階やモデルを変えても、解く側は再実行しません。
- holdout を含む実行は、どちらのキャッシュの結果も使わず、保存もしません。候補と現行を同じ時点で比べるためです。
- モデルの別名が指す実体の変化は、キーに出ません。モデル移行の評価では、モデル ID を固定するか `--no-cache` を付けます。

## 費用の記録

- 費用は呼び出しごとに 1 度だけ確定し、同じ額を予算・台帳・集計に使います。再試行で捨てた呼び出しも数えます。
- 解く側は、公開価格表（`prices.json`）での換算を優先し、なければ CLI の推定などを使います。出どころは `cost_source` に残します。
- 台帳は `--out` ごとの `spend.jsonl` で、追記だけです。月の予算は、Claude と Codex を別の口座として数えます。
- 実行中の上限は、確定した額だけで判断します。費用の分からない呼び出しは数えられず、`--jobs` を 2 以上にすると実行中の分だけ超えることがあります。

見積もりと上限の詳細は [図解ガイド 8 章](guide.html#cost) にあります。

## 変更の確かめ方

リポジトリの直下で実行します。どれもモデルの API を呼ばず、費用はかかりません。

```bash
# 1. 静的検査とテスト
uv run --frozen ruff check .
uv run --frozen pytest -q --cov

# 2. 採点の自己検査（正解例で通り、何もしなければ落ちるか）
uv run --frozen python -m harness_eval validate --tasks examples/tasks --profiles examples/profiles --selftest

# 3. 通しのスモーク（偽のエージェントで、本物の run と結論までを通す）
OUT="$(mktemp -d)"
uv run --frozen python suites/gate-v1/checks/make_fake_profiles.py "$OUT/fake-profiles"
uv run --frozen python -m harness_eval run \
  --tasks suites/gate-v1/tasks --profiles "$OUT/fake-profiles" \
  --baseline fake-baseline --candidate fake-candidate \
  --rules suites/gate-v1/rules.yaml --control-tag control \
  --trials 2 --no-llm --seed 0 --max-cost-usd 35 \
  --out "$OUT/synthetic" --cache-dir "$OUT/cache"
```

次のすべてを満たしたら「確認できた」とします。

| コマンド | 確認できたとする条件 |
|---|---|
| `ruff check` | 終了コード 0 |
| `pytest` | 終了コード 0。スキップの理由を読み、変えた部分のテストがスキップされていない |
| `validate --selftest` | 終了コード 0 で、表示された `selftest <タスクID>` がすべて `OK`（`警告:` は失敗ではない） |
| スモーク | 終了コード 0 で、結論が `IMPROVED`、有効な試行が両プロファイルとも 24/24 |

- `run` は結論によらず終了コード 0 を返すので、スモークでは表示された結論も見ます。`--max-cost-usd 35` は見積もりを通すための値で、実際の費用は 0 です。
- `bwrap` が使えない環境では、隔離のテストはスキップされます。隔離・認証・採点の実行を変えたら、`bwrap` が動く Linux で確かめます。
- スモークで分かるのは、実行・採点・結論の経路が動くことだけです。実際の CLI の出力形式や、モデルの挙動は確かめられません。
- 実際の CLI を呼ぶ `doctor --live`・`run`・`improve`・`harvest`（`--dry-run` なし）は、料金が発生し得ます。この確認には含めません。
