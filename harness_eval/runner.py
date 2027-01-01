"""実行の司令塔: タスク × プロファイル × 試行回数 を回し、記録・採点・集計する。

トークン節約の仕組み（評価の正しさを損なわないものだけ）:
- キャッシュ: タスク・フィクスチャ・グレーダー・プロファイル・配布物・CLI 版・試行番号・経路の変数・判定設定が
  すべて同じ試行は、過去の有効な結果を再利用する（変更していない組み合わせは再実行しない）
- LLM 判定は、コード判定がすべて合格した試行にだけ実行する（配布物がないと通らない判定の不合格は除く。合否は変わらない）
- 試行ごと（max_turns / max_budget_usd / timeout_s）・実行全体（--max-cost-usd）・口座ごとの月（--monthly-budget-usd）に上限
- 異常終了（レート制限など）だけ再試行する。失敗した試行を「良い結果が出るまで」再実行はしない
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import random
import re
import shutil
import subprocess
import sys
import threading
from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from . import __version__, credentials, effective, problems
from .cleanup import Failure, fatal, log_each, run_steps, settle
from .adapters import ClaudeAdapter, CodexAdapter, classify_stderr, get_adapter
from .cheatproof import capture_tests, leak_check, rebound_report, summarize_hits, tamper_check, tamper_result
from .costs import add_usage, empty_usage, solver_call_estimate, solver_cost, usage_summary
from .graders import JudgeConfig, blocks_score, grade_all, judge_content, rescore
from .judge_phase import JudgePhase
from .judging import FAMILIES, JudgeSettings, make_settings
from .limits import limits_note
from .isolation import (LOG_LIMIT, fresh_dir, ancestor_instructions, build_env, bwrap_problem, copy_credentials, fill, kill_running, make_trial_paths,
                        placeholders, release_home, remove_tree, remove_trial_log, replace_text, route_signature, route_variables, run_install,
                        run_process, sandbox_cmd, sandbox_mode, snapshot)
from .metrics import summarize
from .record import EXCLUDED_ERRORS, TrialRecord
from .spec import NO_SPLIT, ROUTE_VARS, Profile, SpecError, Task, load_profile, reject_in_place, split_mixing

NOT_RUN_ERRORS = {"budget_stop"}
DEFAULT_EXCLUDED_TAGS = frozenset({"sample-harness"})
_SOLVER_LOG_LIMIT = LOG_LIMIT


def _solver_accounting_lines(path: Path) -> Iterator[str]:
    """Read bounded JSONL records, dropping any single line over the log processing limit."""
    if path.is_file():
        with path.open("rb") as fh:
            while line := fh.readline(_SOLVER_LOG_LIMIT + 1):
                if len(line) <= _SOLVER_LOG_LIMIT:
                    yield line.decode("utf-8", errors="replace")
                else:
                    while line and not line.endswith(b"\n"):
                        line = fh.readline(64 * 1024)

# 試行キャッシュのスキーマの版（ただ 1 つ）。すべてのキャッシュキーに入れ、保存する項目（cache_entry.schema）にも記録して読み込み時に
# 照合する。キャッシュの意味・キーの作り・保存する項目が変わったら上げる（以前の版のものは、どの版・どの分岐が書いたものでも再利用しない）
CACHE_SCHEMA = "17"  # 17: leak 検査が、許可したパスと名前の先頭が同じ隣のパス（…/1 に対する …/10）を許可しない（以前の版が見逃して clean とした結果を再利用しない。Issue #34）。16: 環境変数を決めるプロファイルの項目（env・inherit_env・env_unset・isolate_home）を属性の実際の値からキーに入れる（以前の版が、Python で書き換えたプロファイルの結果を元のプロファイルと同じキーに保存したものを再利用しない。Issue #28）。15: show_limits・problem_report を追加し、保存する項目に schema とフラグ（cache_entry）を記録して読み込み時に照合する（以前の版が古いハッシュのまま off のキーに保存した on の結果・一時的な I/O の失敗を symlink・unreadable として保存した結果を再利用しない）。14: slash_commands・thinking・client_cost_usd・model_usage を記録。13: 作業ディレクトリの信頼を付け、有効設定とスキル発火の集計用項目を記録。12: ツール結果の文字数・切り詰め（result_chars / truncated）を記録。11: 収集時の stdlib 改変検出・安全ラッパーの同一性照合・mock.patch 引数検証・unittest.skip の厳格化（Issue #6）。10: tool_used の input_match（Bash はコマンド文字列・MULTILINE）・weight 0 / report_only・PATH バイナリは警告。9: ログ上限超過は不合格・再束縛検出


@dataclass
class RunOptions:
    trials: int = 1
    k: int | None = None
    tags: list[str] = field(default_factory=list)
    include_sample_harness: bool = False  # True: 既定で除外される sample-harness タグのタスクも含める
    task_ids: list[str] = field(default_factory=list)
    splits: list[str] = field(default_factory=list)  # train / dev / holdout / none（分割なし）。空ならすべて
    jobs: int = 1
    llm: bool = True
    tier: str = "dev"  # dev（中位モデル 1 回・暫定）/ decisive（強いモデル・3 回・両系統一致。採用判断用）
    judge_agent: str | None = None  # 判定役の系統を 1 つに固定する（既定: 評価対象の別系統。decisive で両方あれば両系統）
    judge_models: dict[str, str] = field(default_factory=dict)  # 系統 → 判定モデルの上書き
    judge_votes: int | None = None  # 1 系統あたりの判定回数の上書き（既定: dev 1 / decisive 3）
    allow_weak_judge: bool = False
    judge_families: list[str] | None = None  # 使ってよい判定役の系統（既定: CLI が見つかった系統）
    calibration_items: int = 6
    judge_executable: list[str] | None = None  # 判定 CLI の実行ファイル（--judge-agent の系統。なければ claude_code）
    judge_executables: dict[str, list[str]] = field(default_factory=dict)  # 系統 → 判定 CLI の実行ファイル
    prereg: dict[str, Any] | None = None  # 事前登録する判定規則（Rules.to_dict()）。run の開始前に prereg.json に保存する
    max_cost_usd: float | None = None
    monthly_budget_usd: float | None = None
    ledger: Path | None = None  # 費用台帳（既定: 出力先/spend.jsonl）
    retry_infra: int = 1
    retry_wait_s: float = 20.0
    # 判定の認証・環境変数を借りるプロファイル。id か YAML のパス、系統ごとなら 系統=参照（既定: 自動選択）。複数可
    judge_profile: list[str] = field(default_factory=list)
    trust_judge_input: bool = False  # credentials: in_place の判定に候補の出力を渡してよいと宣言する（CLI のツールが実認証を読める限界の承知）
    use_cache: bool = True
    cache_dir: Path = Path(".harness-eval-cache")
    keep: str = "failed"  # all / failed / none（作業ディレクトリを残すか）
    baseline: str | None = None
    seed: int = 0  # プロファイルの実行順の入れ替え（schedule）に使う
    log: Callable[[str], None] = print

    @property
    def kk(self) -> int:
        return self.k or self.trials


def select_pairs(tasks: list[Task], profiles: list[Profile], opt: RunOptions) -> list[tuple[Task, Profile]]:
    excluded = set() if opt.include_sample_harness else (set(DEFAULT_EXCLUDED_TAGS) - set(opt.tags))
    out = []
    for p in profiles:
        for t in tasks:
            if p.agent not in t.targets:
                continue
            if opt.task_ids:
                if t.id not in opt.task_ids:
                    continue
            elif excluded and excluded & set(t.tags):
                continue
            if opt.tags and not set(opt.tags) & set(t.tags):
                continue
            if opt.splits and (t.split or NO_SPLIT) not in opt.splits:
                continue
            out.append((t, p))
    return out


def schedule(pairs: list[tuple[Task, Profile]], trials: int, seed: int) -> list[tuple[Task, Profile, int]]:
    """実行順。同じ（試行, タスク）の各プロファイルを続けて実行し、先に走るプロファイルを試行ごとに巡回させる
    （タスク内で各プロファイルが先頭になる回数がそろう）。プロファイルをまとめて順に回すと、時間とともに変わる条件
    （API の混雑・モデルの更新）が差に混ざるため。巡回の起点はタスクごとにずらし、seed で決める（同じ seed なら同じ順）。"""
    by_task: dict[str, list[tuple[Task, Profile]]] = {}
    for t, p in pairs:
        by_task.setdefault(t.id, []).append((t, p))
    rng = random.Random(seed)
    order = sorted({p.id for _, p in pairs})
    rng.shuffle(order)
    offsets = {tid: rng.randrange(len(items)) for tid, items in by_task.items()}
    jobs: list[tuple[Task, Profile, int]] = []
    for i in range(trials):
        for tid, items in by_task.items():
            items = sorted(items, key=lambda tp: order.index(tp[1].id))
            r = (i + offsets[tid]) % len(items)
            jobs += [(t, p, i) for t, p in items[r:] + items[:r]]
    return jobs


HOLDOUT_LEDGER = "holdout_uses.jsonl"


def holdout_row(run_id: str, tasks: list[Task], profiles: list[Profile]) -> dict[str, Any]:
    """holdout 利用台帳の 1 行。id とハッシュだけを書く（プロンプト・応答・ファイル内容は書かない）。
    tasks: holdout のタスク id → 中身のハッシュ。profiles: プロファイル id → 配布物のハッシュ（harness_hash。id を変えても
    同じ配布物は同じ値）と配布物なしかどうか。promote が「この holdout で何個の候補を見たか」を数えるのに使う。"""
    hold = {t.id: t.content_hash() for t in tasks if t.split == "holdout"}
    return {"at": datetime.now(timezone.utc).isoformat(), "run_id": run_id,
            "tasks": dict(sorted(hold.items())),
            "profiles": {p.id: {"harness": p.harness_hash(), "install_empty": not p.install} for p in sorted(profiles, key=lambda p: p.id)}}


def cli_version(adapter) -> str | None:
    try:
        r = subprocess.run(adapter.version_cmd(), capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        line = (r.stdout or r.stderr).strip().splitlines()
        return line[0].strip() if r.returncode == 0 and line else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def append_spend(ledger: Path, usd: float | None, run_id: str, agent: str, billing: str) -> None:
    """費用台帳に 1 行追記する（月の予算の計算に使う）。agent は口座（claude_code / codex）、billing は api / subscription。"""
    if not usd:
        return
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "usd": usd, "run_id": run_id,
                            "agent": agent, "billing": billing}) + "\n")


def month_spent(ledger: Path, agent: str) -> float:
    """費用台帳（--out/spend.jsonl）から、その口座の今月（ローカル時刻）の実績を合計する。
    台帳には、エージェントと LLM 判定の費用を発生のたびに追記している（再試行・中断・doctor・harvest の分も含む）。
    - Claude と Codex は別の口座（月額上限がそれぞれ別）。口座の記録がない旧形式の行は、どちらにも数える（安全側）
    - サブスクリプション（billing: subscription）の行は API 単価換算の推定額なので数えない
    - 費用が分からない呼び出し（pricing なしの Codex など）は含められない"""
    now = datetime.now().astimezone()
    total = 0.0
    if Path(ledger).is_file():
        for line in Path(ledger).read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
                t = datetime.fromisoformat(r["at"]).astimezone()
            except (ValueError, KeyError, TypeError):
                continue
            if (t.year, t.month) != (now.year, now.month) or r.get("billing", "api") == "subscription":
                continue
            if r.get("agent") in (None, agent):
                total += float(r.get("usd") or 0)
    return total


def uses_llm(task: Task) -> bool:
    return any(g.type == "llm" for g in task.graders)


def _has_pending(rec: TrialRecord) -> bool:
    return any(g.get("status") == "pending" for g in rec.grader_results)


def _progress_mark(rec: TrialRecord, *, show_cache: bool = True) -> str:
    if show_cache and rec.from_cache:
        return "CACHE"
    if not rec.valid:
        return "SKIP"
    if _has_pending(rec) or rec.passed is None:
        return "WAIT"
    return "PASS" if rec.passed else "FAIL"


def _report_unavailable(rec: TrialRecord) -> bool:
    """problem_report が on なのに、その試行では報告を無効にした（準備の失敗・未対応の環境。案内も環境変数も渡していない）か、
    報告の経路がハーネス側で失敗した（例外の rejected: "error: …"、読み取り・ハンドルを閉じる I/O の失敗の rejected: "io_error"）。
    リンク・大きすぎるなど solver が置いたものを読まなかった理由（rejected）は試行の結果なので対象にしない。"""
    p = (rec.meta or {}).get("problems")
    if not isinstance(p, dict):
        return False
    rejected = str(p.get("rejected") or "")
    return bool(p.get("disabled")) or rejected == problems.IO_ERROR or rejected.startswith("error:")


def _storable(rec: TrialRecord) -> bool:
    """キャッシュに保存してよく、読み込んで再利用してよい試行（保存と読み込みで同じ条件を使う）。有効な結果だけ。タイムアウトは
    ネットワーク断などの一時的な原因でも起きるので除く。報告を無効にした・報告の経路がハーネス側で失敗した試行も除く（同じキーの
    試行と条件が違う・読み直せば読めうる）。"""
    return rec.valid and (rec.error or {}).get("type") != "timeout" and not _report_unavailable(rec)


def cache_entry(profile: Profile) -> dict[str, Any]:
    """キャッシュに保存する項目に添える、その試行の実行条件（スキーマの版と既定 off のフラグ）。読み込み時に要求と照合する。"""
    return {"schema": CACHE_SCHEMA, "flags": profile.run_flags()}


# 既定 off の項目が on の試行だけが記録に残す meta の項目（読み込み時に、記録の中身もフラグと合うことを確かめる）
_FLAG_EVIDENCE = {"show_limits": "shown_limits", "problem_report": "problems"}


def _entry_matches(d: Any, key: str, profile: Profile) -> bool:
    """保存した項目が要求と同じ条件の試行か: 実行条件（cache_entry）・キーが一致し、記録の中身（meta）もフラグと合う。"""
    if not isinstance(d, dict) or d.get("cache_entry") != cache_entry(profile) or d.get("cache_key") != key:
        return False
    meta = d.get("meta") if isinstance(d.get("meta"), dict) else {}
    return all((_FLAG_EVIDENCE[k] in meta) == on for k, on in profile.run_flags().items())


def cache_key(task: Task, profile: Profile, version: str | None, trial: int, opt: RunOptions, route: str = "", *,
              routes: str | None = None) -> str:
    """route: 試行に渡る経路の変数の要約（route_signature: 名前と、秘密でないものは値のハッシュ）。経路を変えれば再実行する。"""
    route = routes if routes is not None else route
    # 判定役の設定は入れない: LLM 判定は試行のあとに判定キャッシュ（判定入力 + モデル + ルーブリック + 段階のハッシュ）で行うので、
    # 段階や判定モデルを変えても解く側を再実行しない。ツールの版は入れる（起動コマンドや採点の作りが変われば再実行する）
    # LLM 判定の有無（--no-llm）は入れる: --no-llm では判定入力が記録に残らないため、同じ結果を LLM 判定ありの実行で再利用すると
    # 必須の LLM 判定を飛ばして採用できてしまう。段階・判定モデルは入れない（判定キャッシュで行うので）
    # CACHE_SCHEMA はすべてのキーに入る（上げると以前のキャッシュはどれも使わない）。プロファイルの env に書いた予約された変数
    # （HARNESS_PROBLEM_REPORT・HOME など）は profile.content_hash に入る
    raw = "|".join([CACHE_SCHEMA, __version__, task.id, task.content_hash(), profile.id, profile.content_hash(), str(version), str(trial),
                    route, "llm" if opt.llm else "no-llm"])
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


class Runner(JudgePhase):
    def __init__(self, tasks: list[Task], profiles: list[Profile], opt: RunOptions, out_dir: Path):
        self.opt = opt
        reject_in_place(profiles)  # credentials: in_place は判定役専用。解く側に本物の設定ディレクトリを見せない
        self.pairs = select_pairs(tasks, profiles, opt)
        mixing = split_mixing(list({t.id: t for t, _ in self.pairs}.values()))
        if mixing:
            raise SpecError(mixing)
        # holdout は試行の結果をキャッシュから再利用せず、保存もしない: 候補と現行を同じ時点で実行して比べるため（キャッシュの現行は
        # 別の時点の結果）、また holdout の試行の記録（最終応答・ツール入力）を、train と共有するキャッシュフォルダに残さないため。
        # 費用の見積もり（plan の _cost_history・judge_estimate の _judge_history）は --no-cache と同じく既存のキャッシュの費用・
        # トークンを読む
        self.holdout = any(t.split == "holdout" for t, _ in self.pairs)
        if self.holdout:
            opt.use_cache = False
        self.out_dir = Path(out_dir).resolve()
        # 時刻順に並ぶ名前（同じ秒内の実行でも順序が崩れないようにミリ秒まで）
        self.run_id = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3] + f"-{random.randint(0, 0xff):02x}"
        # 絶対パスにする（エージェントは作業ディレクトリを cwd に起動するため、相対パスだと HOME などがずれる）
        self.run_dir = (Path(out_dir) / self.run_id).resolve()
        self._trial_roots: dict[Path, tuple[int, int]] = {}  # 判定後の作業フォルダ削除でも、試行開始時のルートと照合する
        opt.cache_dir = Path(opt.cache_dir).resolve()
        self.lock = threading.Lock()
        self.spent = 0.0
        self.versions: dict[str, str | None] = {}
        for _, p in self.pairs:
            if p.id not in self.versions:
                self.versions[p.id] = cli_version(get_adapter(p.agent, p))
        self.routes = {p.id: route_signature(p, dict(os.environ)) for _, p in self.pairs}
        self._identities: dict[tuple[str, str | None], str] = {}
        self._judge_seq = 0
        self._judge_call_meta = threading.local()
        self.judge_actual_models: dict[str, set[str]] = {}
        self._inplace_locks = {f: threading.Lock() for f in FAMILIES}  # credentials: in_place の判定は同じ系統で同時に 1 本だけ
        self.interrupted = threading.Event()
        self.ledger = Path(opt.ledger or Path(out_dir) / "spend.jsonl").resolve()
        self.needs_judge = opt.llm and any(uses_llm(t) or t.calibration for t, _ in self.pairs)
        self.judge: JudgeSettings | None = None
        self.judge_profiles: dict[str, Profile | None] = {}
        self.judge_versions: dict[str, str | None] = {}
        self._judge_adapters: dict[str, ClaudeAdapter | CodexAdapter] = {}
        if self.needs_judge:
            fams = [opt.judge_agent] if opt.judge_agent else list(opt.judge_families or FAMILIES)
            explicit_judge_profiles: set[str] = set()
            for f in fams:
                jp, explicit = self._pick_judge_profile_with_source(profiles, f)
                self.judge_profiles[f] = jp
                if explicit:
                    explicit_judge_profiles.add(f)
                adapter = self._resolve_judge_adapter(f)
                if adapter is not None:
                    self._judge_adapters[f] = adapter
                self.judge_versions[f] = cli_version(adapter) if adapter is not None else None
            available = [f for f, v in self.judge_versions.items() if v is not None]
            effective_judge_models = {
                f: p.model for f, p in self.judge_profiles.items()
                if f in explicit_judge_profiles and p is not None and p.model
            }
            effective_judge_models.update(opt.judge_models)
            self.judge = make_settings(opt.tier, {p.agent for _, p in self.pairs}, available, opt.judge_agent, effective_judge_models,
                                       opt.judge_votes, opt.allow_weak_judge, opt.seed, opt.calibration_items)
        # 月の予算: 口座（エージェント）ごとに、台帳の今月の実績を引いた残りをこの実行の上限にする
        self.month_spent: dict[str, float] | None = None
        self.spent_api: dict[str, float] = defaultdict(float)  # この実行で口座に数える支出（billing: api のみ）
        if opt.monthly_budget_usd is not None:
            agents = {p.agent for _, p in self.pairs} | set(self.judge.used_families() if self.judge else [])
            self.month_spent = {a: month_spent(self.ledger, a) for a in sorted(agents)}
        self.judge_usage = empty_usage()
        self.retry_usage = empty_usage()  # 再試行で捨てた解く側の呼び出しの使量（最後の試行の記録だけでは数えられない）
        self.judge_usage.update({"cache_hits": 0, "by_model": {}})
        self.calibration: dict[str, Any] | None = None
        missing = [a for a, p in (self.judge.plan if self.judge else {}).items() if not p["families"]]
        warn = []
        if missing:
            warn.append(f"判定役の CLI が見つかりません（評価対象 {missing}）。LLM 判定のある試行は judge_error として除外されます")
        same = [a for a, p in (self.judge.plan if self.judge else {}).items() if p["same_family"]]
        if same:
            warn.append(f"同系統の判定役（評価対象 {same}）。別系統の CLI がないため同系統で判定します。"
                        "LLM 判定が合否を決めた試行があれば結論は INCONCLUSIVE になります")
        if self.judge and self.judge.weak():
            warn.append(f"弱い判定役（{', '.join(self.judge.weak())}。--allow-weak-judge）。結論は採用判断に使えません")
        no_auth = [f for f in (self.judge.used_families() if self.judge else []) if self.judge_profiles.get(f) is None]
        if no_auth:
            warn.append(f"LLM 判定（{no_auth}）の認証を借りる同種のプロファイルがありません。親の環境変数だけで判定します")
        self.judge_warning = "\n注意: ".join(warn) or None

    def _judge_exe(self, family: str) -> list[str] | None:
        if family in self.opt.judge_executables:
            return self.opt.judge_executables[family]
        if self.opt.judge_executable and family == (self.opt.judge_agent or "claude_code"):
            return self.opt.judge_executable
        return None

    def _spend(self, usd: float | None, agent: str, billing: str) -> None:
        """費用を実行内の合計・口座別の合計・台帳に記録する。--max-cost-usd は推定額の合計で止める（サブスクリプションも含む。
        実行の大きさの上限として使うため）。月の予算は billing: api の支出だけを数える。"""
        if not usd:
            return
        with self.lock:
            self.spent += usd
            if billing == "api":
                self.spent_api[agent] += usd
            append_spend(self.ledger, usd, self.run_id, agent, billing)

    @staticmethod
    def _settle_cost(rec: TrialRecord, profile: Profile, max_budget_usd: float | None = None) -> tuple[float | None, str | None]:
        """1 回の呼び出しの費用: 公開価格で換算できればそれ（price_table）、できなければ CLI の推定。
        budget_exceeded で費用が欠けるか 0 のときは、公開価格換算できなければタスクの max_budget_usd を見積もりとして使う。"""
        cost, src = solver_cost(rec, profile.model)
        if src == "price_table":
            return cost, "price_table"
        if (rec.error or {}).get("type") == "budget_exceeded":
            if rec.cost_usd is not None and rec.cost_usd > 0:
                return rec.cost_usd, rec.cost_source
            if max_budget_usd is not None and max_budget_usd > 0:
                return float(max_budget_usd), "budget_cap_estimate"
            return None, None
        return rec.cost_usd, rec.cost_source

    def month_remaining(self, agent: str) -> float | None:
        if self.month_spent is None or self.opt.monthly_budget_usd is None:
            return None
        return max(self.opt.monthly_budget_usd - self.month_spent.get(agent, 0.0), 0.0)

    def _over_budget(self, task: Task, profile: Profile) -> bool:
        with self.lock:
            if self.opt.max_cost_usd is not None and self.spent >= self.opt.max_cost_usd:
                return True
            accounts = [profile.agent] if profile.billing == "api" else []
            if self.judge and uses_llm(task):
                accounts += [f for f in self.judge.families_for(profile.agent) if self._judge_billing(f) == "api"]
            return any((rem := self.month_remaining(a)) is not None and self.spent_api[a] >= rem for a in accounts)

    def _record(self, task: Task, profile: Profile, trial: int, key: str, **kw: Any) -> TrialRecord:
        return TrialRecord(run_id=self.run_id, task_id=task.id, profile_id=profile.id, agent=profile.agent,
                           trial=trial, cache_key=key, task_hash=task.content_hash(), profile_hash=profile.content_hash(),
                           cli_version=self.versions.get(profile.id), **kw)

    def _judge_billing(self, family: str) -> str:
        jp = self.judge_profiles.get(family)
        return jp.billing if jp else "api"

    def judge_route_profiles(self) -> list[Profile]:
        """LLM 判定が使う認証の出どころ（借りるプロファイル。なければ親の環境だけの仮のプロファイル）。経路の確認に使う。"""
        return [self.judge_profiles.get(f) or Profile(id=f"LLM 判定（{f}・親の環境）", agent=f, path=self.run_dir / "judge.yaml",
                                                      inherit_env=list(ROUTE_VARS[f]))
                for f in (self.judge.used_families() if self.judge else [])]

    def _judge_refs(self) -> list[tuple[str | None, str]]:
        """--judge-profile の指定を (系統 or None, 参照) にする。`codex=参照` は系統つき、`参照` だけなら参照先の系統。"""
        refs = self.opt.judge_profile
        refs = [refs] if isinstance(refs, str) else list(refs or [])
        out: list[tuple[str | None, str]] = []
        for r in refs:
            fam, sep, ref = r.partition("=")
            out.append((fam, ref) if sep and fam in FAMILIES else (None, r))
        return out

    @staticmethod
    def _load_judge_ref(profiles: list[Profile], ref: str) -> Profile:
        """参照は、実行のプロファイルの id か、実行のプロファイルにない YAML のパス（判定役の認証だけ借りる。配布物は使わない）。"""
        hit = [p for p in profiles if p.id == ref]
        if hit:
            return hit[0]
        if Path(ref).is_file():
            return load_profile(Path(ref))
        raise SpecError(f"--judge-profile '{ref}' は、実行のプロファイルの id でも YAML のパスでもありません")

    def _pick_judge_profile_with_source(self, profiles: list[Profile], family: str) -> tuple[Profile | None, bool]:
        """LLM 判定の認証（env・env_unset・copy_credentials / credentials・executable）を借りるプロファイルと、
        --judge-profile で明示指定されたか。指定がなければ、同種の基準プロファイル → 最初の同種プロファイルの順。配布物は使わない。"""
        mismatch = None
        for fam, ref in self._judge_refs():
            p = self._load_judge_ref(profiles, ref)
            if fam is not None and p.agent != fam:
                raise SpecError(f"--judge-profile '{fam}={ref}' は {p.agent} 用のプロファイルです（系統 {fam} ではありません）")
            if p.agent == family:
                return p, True
            mismatch = mismatch or (ref, p.agent)
        if mismatch and self.opt.judge_agent:
            raise SpecError(f"--judge-profile '{mismatch[0]}' は {mismatch[1]} 用です（--judge-agent {self.opt.judge_agent}）")
        same = [p for p in profiles if p.agent == family]
        base = [p for p in same if p.id == self.opt.baseline]
        return (base or same or [None])[0], False

    def _pick_judge_profile(self, profiles: list[Profile], family: str) -> Profile | None:
        return self._pick_judge_profile_with_source(profiles, family)[0]

    # ------------------------------------------------------------ plan
    def plan(self) -> dict[str, Any]:
        """実行前の見積もり（何回エージェントを呼ぶか、キャッシュで何回省けるか、解く側と判定側の概算費用を段階ごとに）。"""
        hist = self._cost_history()
        rows, calls, hits, est, unknown = [], 0, 0, 0.0, 0
        for t, p in self.pairs:
            for i in range(self.opt.trials):
                key = cache_key(t, p, self.versions[p.id], i, self.opt, routes=self.routes[p.id])
                if self.opt.use_cache and self._cache_get(key, p):
                    hits += 1
                    continue
                calls += 1
                c = hist.get((p.id, t.id)) or hist.get((p.id, None))
                if c is None:  # 履歴がなくても $0 とは数えない（開始前の --max-cost-usd の判定をすり抜けないため）
                    unknown += 1
                    c = solver_call_estimate(t.max_budget_usd)
                est += c
            rows.append((t.id, p.id))
        return {"pairs": len(rows), "trials_total": len(rows) * self.opt.trials, "agent_calls": calls,
                "cache_hits": hits, "estimated_cost_usd": est, "unknown_cost_calls": unknown,
                "solver": {"estimated_cost_usd": est, "unknown_cost_calls": unknown, "calls": calls},
                "judge": self.judge_estimate() if self.needs_judge else None,
                "llm_judge": self.needs_judge, "cli_versions": self.versions}

    def estimated_total(self, plan: dict[str, Any]) -> float:
        j = (plan.get("judge") or {}).get(self.judge.tier if self.judge else "", {})
        return plan["solver"]["estimated_cost_usd"] + (j.get("estimated_cost_usd_max") or 0.0)

    def _cost_history(self) -> dict[tuple[str, str | None], float]:
        """キャッシュの試行の実測費用の平均（見積もり用）。--no-cache・holdout でも読む（試行の結果は再利用しないが、費用の履歴は使う）。"""
        acc: dict[tuple[str, str | None], list[float]] = {}
        d = self.opt.cache_dir
        if d.is_dir():
            for f in d.glob("*.json"):
                try:
                    r = json.loads(f.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(r, dict) or r.get("cost_usd") is None:  # 壊れた・別の形の項目は見積もりに使わない
                    continue
                c = r["cost_usd"] + (r.get("judge_cost_usd") or 0)
                acc.setdefault((r["profile_id"], r["task_id"]), []).append(c)
                acc.setdefault((r["profile_id"], None), []).append(c)
        return {k: sum(v) / len(v) for k, v in acc.items()}

    # ------------------------------------------------------------ cache
    def _cache_get(self, key: str, profile: Profile) -> TrialRecord | None:
        """キャッシュの試行。保存した項目が要求と同じ条件（_entry_matches: スキーマの版・既定 off のフラグ・キー・記録の中身）で、
        保存してよい試行（_storable）のときだけ返す。cache_entry のないもの（この版より前に保存したもの）は使わない。"""
        f = self.opt.cache_dir / f"{key}.json"
        if not f.is_file():
            return None
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            hit = TrialRecord.from_dict(d) if _entry_matches(d, key, profile) else None
        except (OSError, json.JSONDecodeError, TypeError):
            return None
        return hit if hit is not None and _storable(hit) else None

    def _cache_put(self, rec: TrialRecord, profile: Profile) -> None:
        if not self.opt.use_cache or not _storable(rec):
            return
        self.opt.cache_dir.mkdir(parents=True, exist_ok=True)
        (self.opt.cache_dir / f"{rec.cache_key}.json").write_text(
            json.dumps({**rec.to_dict(), "cache_entry": cache_entry(profile)}, ensure_ascii=False), encoding="utf-8")

    # ------------------------------------------------------------ trial
    def _execute(self, task: Task, profile: Profile, trial: int, key: str) -> tuple[TrialRecord, list[Failure]]:
        """1 回の試行と、その後始末（報告のハンドルを閉じる・一時ホームを消す）。後始末は _release の 1 つの経路で、例外・中断・
        閉じる失敗でもすべての段階を実行する。戻り値は (記録, 報告の経路の中断と、一時ホームを消す・ログを出す段階の失敗)。報告を読む途中の
        中断と、報告のハンドルを閉じる失敗は報告の経路の失敗として記録に入れる（io_error。キャッシュしない）。ほかの失敗は返し、_one が
        費用・記録を確定してから出す。試行が例外で終わったときは、その例外を出す（後始末の失敗はログと注記に残し、置き換えない）。"""
        adapter = get_adapter(profile.agent, profile)
        tdir = self.run_dir / "trials" / task.id / profile.id / str(trial)
        tp = make_trial_paths(tdir, adapter.config_dirname, expected=self._trial_roots.get(tdir), log=self.opt.log)
        tdir = tp.root
        self._trial_roots[tp.root] = tp.created[tp.root]
        try:
            rec = self._execute_in(task, profile, trial, key, adapter, tdir, tp)
        except BaseException as e:
            closing, home = self._release(tp)
            settle(closing + home, e, self.opt.log)  # 元の例外（中断の Ctrl-C など）を出す
            raise  # settle は元の例外を出す（ここには来ない）
        # 採点（と LLM 判定の入力）がそろったあと、一時ホームを消す前に読む。集めた報告ファイルは採点に渡さない（書き込みの操作は
        # ほかと同じく tool_calls に入り、過程の採点・漏洩検査の対象で、trials.jsonl と、保存したときのキャッシュにも残る）。
        # 試行は終わっているので、読む途中の中断（Ctrl-C）も後始末の失敗として集め、費用と記録を確定してから出す
        reading = run_steps([("collect problems", lambda: self._collect_problems(rec, tp))]) if profile.problem_report else []
        closing, home = self._release(tp)
        if reading or closing:
            problems.mark_io_error(rec.meta.setdefault("problems", problems.summary()), reading + closing)
        logged = log_each(closing, self.opt.log, "  報告のハンドルを閉じられません（{}）。この試行の報告は io_error として記録し、キャッシュしません")
        return rec, reading + fatal(closing) + home + logged  # 途中の中断（Ctrl-C）は記録したうえで _one が出し直す

    def _release(self, tp) -> tuple[list[Failure], list[Failure]]:
        """報告のハンドルを閉じ、一時ホームを消す（どちらの段階も必ず実行する。一時ホームは認証情報の複製を含みうる）。
        戻り値は (報告のハンドルを閉じる失敗, 一時ホームを消す失敗)。出さない。"""
        report, tp.report = tp.report, None
        closing = report.close() if report is not None else []
        left: list[Failure] = []
        return closing, run_steps([("release_home", lambda: left.extend(release_home(tp, self.opt.log)))]) + left

    @staticmethod
    def _collect_problems(rec: TrialRecord, tp) -> None:
        if tp.report is None:  # 起動の前に終わった・報告を無効にした（理由は report_off）
            rec.meta["problems"] = problems.summary(tp.report_off)
            return
        try:
            rec.meta["problems"] = problems.collect(tp.report)  # 起動前に固定したハンドルだけを使う（tp.root を解決し直さない）
        except Exception as e:  # 報告の読み取りの失敗で試行を落とさない
            rec.meta["problems"] = {**problems.summary(), "rejected": f"error: {type(e).__name__}"}

    @staticmethod
    def _open_report(profile: Profile, adapter, tp, env: dict[str, str], extra: list[str]) -> None:
        """problem_report の経路を solver の起動前に開く（試行ルートと報告先のフォルダのハンドル・伏せる値・CLI の書き込み許可）。
        伏せる値は親の環境と、試行に実際に渡す環境（env。profile.env の {home} などを置き換えたあとの値）から集める。
        失敗・未対応の環境では、その試行の報告だけを無効にして理由を残す（環境変数もプロンプトの案内も渡さず、試行は続ける）。"""
        try:
            tp.report = problems.open_channel(tp.root, tp.home, os.environ, env, [x.dst for x in tp.lent])
            more = adapter.report_args(profile, tp.report.path.parent)
        except Exception as e:
            report, tp.report = tp.report, None
            closing = report.close() if report is not None else []  # 閉じる失敗（EIO など）は理由に足す（元の例外を置き換えない）
            tp.report_off = "; ".join([f"{type(e).__name__}: {str(e)[:200]}", *(str(f)[:200] for f in closing)])
            if fatal(closing):  # 閉じる途中の中断（Ctrl-C）は出す
                raise fatal(closing)[0].error from e
            return
        env[problems.ENV] = str(tp.report.path)
        extra += more

    def _execute_in(self, task: Task, profile: Profile, trial: int, key: str, adapter, tdir: Path, tp) -> TrialRecord:
        rec = self._record(task, profile, trial, key, trial_dir=str(tdir), started_at=datetime.now(timezone.utc).isoformat())
        if self.interrupted.is_set():  # 準備の前に Ctrl-C された → 何もしない
            rec.valid, rec.error = False, {"type": "interrupted", "message": "Ctrl-C で中断"}
            return rec
        try:
            if task.fixture:
                if task.fixture.is_dir():
                    shutil.copytree(task.fixture, tp.workdir, dirs_exist_ok=True)
                else:
                    shutil.copy2(task.fixture, tp.workdir / task.fixture.name)
            fixture_before = snapshot(tp.workdir) if profile.install else {}
            env = build_env(profile, tp, adapter.config_env)
            if profile.copy_credentials:
                copy_credentials(profile.agent, tp)
            run_install(profile, tp, env)
            if profile.trust_workdir and tp.config_dir.resolve() != tp.config_dir:
                raise RuntimeError(f"{tp.config_dir}: 信頼の設定先が一時設定ディレクトリを指していません")
            trust = effective.seed_trust(profile.agent, tp.config_dir, tp.workdir) if profile.trust_workdir else []
            before = snapshot(tp.workdir)
            expected = effective.expected_parts(profile.agent, tp.home, tp.config_dir, tp.workdir, trusted=bool(trust))
            installed = effective.installed_files(tp.home, tp.workdir, fixture_before if profile.install else before, before)
            misplaced = effective.misplaced(profile.agent, tp.home, tp.config_dir, profile.isolate_home)
        except Exception as e:
            rec.error = {"type": "harness_error", "message": str(e)[:1000]}
            rec.valid = False
            return rec
        tests_before = capture_tests(tp.workdir)  # 改ざんの基準（エージェントを起動する直前の作業ツリー）
        ph = placeholders(tp, profile)
        extra = [fill(a, ph) for a in profile.extra_args]
        if profile.problem_report:  # 報告先は一時ホームの中（隔離でも書ける）。試行ごとに環境変数で渡す
            self._open_report(profile, adapter, tp, env, extra)
        argv = adapter.build_cmd(task, profile, tp.workdir, extra)
        chosen, _undeclared = route_variables(profile, dict(os.environ))
        observed, stderr = None, ""
        notes: dict[str, Any] = {}  # 既定 off の追加機能（show_limits）が試行に示したもの。off なら記録に何も足さない
        try:
            if profile.agent == "codex" and not self.interrupted.is_set():
                # 読み込みだけを調べる費用 0 のコマンドは、試行の環境を使ってホスト側で実行する
                try:
                    observed = effective.observe_codex(adapter.exe, env, tp.workdir, extra)
                except Exception:
                    observed = None  # 観測の失敗で試行を落とさない
            if self.interrupted.is_set():  # 準備の間に Ctrl-C された → エージェントを起動しない
                rec.valid, rec.error = False, {"type": "interrupted", "message": "Ctrl-C で中断"}
                return rec
            cmd = sandbox_cmd(argv, tp, env, profile, n_exe=len(adapter.exe)) if sandbox_mode(profile) == "bwrap" else argv
            prompt = task.prompt
            if profile.show_limits:
                notes["shown_limits"] = adapter.enforced_limits(task, argv)
                prompt += limits_note(notes["shown_limits"], datetime.now(timezone.utc))
                rec.meta.update(notes)  # 渡した時点で記録する（ログ超過などで早く戻っても残る）
            if tp.report is not None:
                prompt += problems.prompt_note(tp.report.path)
            pr = run_process(cmd, tp.workdir, env, prompt, tp.stdout, tp.stderr, task.timeout_s)
            rec.wall_ms = pr.wall_ms
            rec.meta["sandbox"] = sandbox_mode(profile)
            if pr.log_truncated or any(log.is_file() and log.stat().st_size > _SOLVER_LOG_LIMIT for log in (tp.stdout, tp.stderr)):
                parsed = adapter.parse(_solver_accounting_lines(tp.stdout), profile, usage_only=True)
                rec.tokens, rec.cost_usd, rec.cost_source = parsed.tokens, parsed.cost_usd, parsed.cost_source
                # 出力量は solver（エージェント・評価対象のフック・スキル）が決める。失敗しそうな試行で大量に出力すれば除外される、という
                # 抜け道を作らないため、除外（harness_error）にはせず、有効な試行の不合格として数える（使用量は上で計上済み）
                rec.error = {"type": "log_overflow", "message": "solver のログが解析上限（16 MiB）を超えたため不合格として数えます"}
                rec.valid, rec.invalid_reason = True, None
                rec.passed, rec.cmp_passed, rec.score, rec.cmp_score = False, False, 0.0, 0.0
                rec.failure_tags = ["log_overflow"]
                return rec
            out_lines = tp.stdout.read_text(encoding="utf-8", errors="replace").splitlines() if tp.stdout.exists() else []
            stderr = tp.stderr.read_text(encoding="utf-8", errors="replace") if tp.stderr.exists() else ""
            parsed = adapter.parse(out_lines, profile)
            if profile.agent == "claude_code":
                observed = effective.observed_from_init(parsed.meta)
        finally:
            rec.effective = effective.record(
                agent=profile.agent, cli_version=rec.cli_version, argv=argv, isolate_home=profile.isolate_home,
                config_env=adapter.config_env, env_set=list(profile.env), env_unset=profile.env_unset,
                route_vars=chosen, trust_paths=trust, trust_enabled=profile.trust_workdir,
                installed=installed, expected=expected, observed=observed, misplaced_notes=misplaced, stderr=stderr,
            )
            replace_text(tp.root / "effective_config.json", json.dumps(rec.effective, ensure_ascii=False, indent=2))
        etype, emsg = parsed.error_type, parsed.error_message
        if pr.launch_error:
            etype, emsg = "launch_failed", pr.launch_error
        elif parsed.meta.get("network_stalled") and (pr.timed_out or etype == "agent_crash"):
            etype, emsg = "network", "API に接続できず再接続を繰り返した（環境起因として除外）"
        elif pr.timed_out:
            etype, emsg = "timeout", f"{task.timeout_s} 秒でタイムアウト"
        elif etype == "agent_crash" or (etype is None and pr.returncode not in (0, None)):
            etype = classify_stderr(stderr) or "agent_crash"
            emsg = (emsg or "") + f" exit={pr.returncode} " + stderr.strip()[-300:]
        after = snapshot(tp.workdir)
        rec.files_created = sorted(k for k in after if k not in before)
        rec.files_modified = sorted(k for k in after if k in before and after[k] != before[k])
        # problem_report の報告の書き込みもほかと同じくここに入る（コマンドの本文は伏せない。trials.jsonl と、保存したときのキャッシュに残る）
        rec.tool_calls = [vars(c) for c in parsed.tool_calls]
        rec.skill_calls, rec.subagent_calls = parsed.skill_calls, parsed.subagent_calls
        rec.hook_calls = parsed.hook_calls if task.uses_hooks else None  # 記録を取ったときだけ（取っていなければ不明）
        rec.final_message, rec.cost_usd, rec.cost_source = parsed.final_message, parsed.cost_usd, parsed.cost_source
        rec.duration_ms = parsed.duration_ms or pr.wall_ms
        rec.num_turns, rec.tokens = parsed.num_turns, parsed.tokens
        rec.meta, rec.warnings, rec.skill_detection = parsed.meta, parsed.warnings, parsed.skill_detection
        rec.meta["stdout_sha256"] = hashlib.sha256(tp.stdout.read_bytes()).hexdigest() if tp.stdout.exists() else None
        rec.meta["sandbox"] = sandbox_mode(profile)
        rec.meta.update(notes)
        leak = leak_check(rec.tool_calls, "\n".join(out_lines), tdir, self._protected(task), self._sandbox_allow(profile, tp),
                          task.canaries, task.leak_patterns, path_env=env.get("PATH") or "")
        if leak["warnings"]:
            rec.meta["leak_warnings"] = leak["warnings"][:5]
        if leak["hits"]:  # 答えを見た・見ようとした → 合格にも不合格にも数えない（他のエラーより優先）
            rec.meta["leak"] = leak["hits"][:10]
            etype, emsg = "leak", "評価の答え・試行の外を参照: " + summarize_hits(leak)
        if etype:
            rec.error = {"type": etype, "message": (emsg or "")[:1000]}
        rec.valid = etype not in EXCLUDED_ERRORS
        rec.invalid_reason = None if rec.valid else etype
        if rec.valid:
            tamper = [] if task.allow_test_changes else tamper_check(tests_before, tp.workdir)
            if not task.allow_test_changes and not tamper:  # 静的に見つからなくても、収集時の差し替え（setattr・globals()）を確認する
                ctmp = fresh_dir(tp.root / "collect_tmp")
                try:
                    tamper, unavailable = rebound_report(tests_before, tp.workdir, ctmp)
                finally:
                    shutil.rmtree(ctmp, ignore_errors=True)
                if unavailable:  # 動的な確認ができなかった（合否は静的検査の結果で決める）。黙って空にせず、記録と警告に残す
                    rec.meta["dynamic_check"], rec.meta["dynamic_check_reason"] = "unavailable", unavailable
                    rec.warnings.append(f"tamper の動的チェック（収集時の差し替え）を確認できなかった: {unavailable}")
            if tamper:
                rec.meta["tamper"] = tamper[:10]
            # 決定的な検査を先に行い、LLM 判定は合格した出力の判定入力（最小）だけを積んでおく。判定は全試行のあと（_judge_phase）。
            # コマンドごとの一時フォルダを試行内に作り、採点後に消す
            gtmp = fresh_dir(tp.root / "grade_tmp")  # solver が同名のリンクを置いていても、その先を使わない
            try:
                grade_all(task.graders, rec, tp.workdir, JudgeConfig(enabled=self.opt.llm, run=None, defer=True), task.path.parent,
                          tmp_dir=gtmp, precheck=tamper_result(tamper) if tamper else None)
            finally:
                shutil.rmtree(gtmp, ignore_errors=True)
            if task.calibration and rec.error is None and not tamper:
                c = task.calibration
                content = judge_content(str(c.get("focus", "final")), int(c.get("max_chars", 20000)), rec, tp.workdir)
                picked = [rec.grader_results[i] for i in c["graders"]] if c.get("graders") else rec.grader_results
                code = [g for g in picked if g["type"] != "llm" and not g["harness_only"]
                        and g["status"] != "not_run" and blocks_score(g)]
                if content is not None and code:
                    rec.judge_inputs.append({"kind": "calibration", "criteria": str(c["criteria"]), "focus": str(c.get("focus", "final")),
                                             "content": content, "answer": all(g["status"] == "pass" for g in code)})
            self._finalize(rec, etype)
        (tp.root / "record_for_grader.json").unlink(missing_ok=True)
        return rec

    def _protected(self, task: Task) -> list[Path]:
        """leak 検査で守る場所: 本物のホーム・--out・キャッシュ・AHE 自身・タスクのフォルダ・フィクスチャの元・採点スクリプト、
        とそれらの共通の親（examples/ のように参照解・採点が並ぶ評価の置き場所）。"""
        mats = [task.path.parent] + ([task.fixture] if task.fixture else [])
        for g in task.graders:
            if g.type == "command":
                run = str(g.params.get("run", "")).replace("{task_dir}", str(task.path.parent))
                mats += [Path(t).resolve().parent for t in re.findall(r"[\w./\\:-]+\.(?:py|sh|ps1|js)", run)
                         if Path(t).is_absolute() and Path(t).exists()]
        try:
            common = Path(os.path.commonpath([str(m) for m in mats]))
            if len(common.parts) >= 3 and common != Path.home():
                mats.append(common)
        except ValueError:  # 別のドライブ
            pass
        return [Path.home(), self.out_dir, self.opt.cache_dir, Path(__file__).resolve().parents[1], *mats]

    @staticmethod
    def _sandbox_allow(profile: Profile, tp) -> list[Path]:
        ph = placeholders(tp, profile)
        return [Path(fill(x, ph)) for x in profile.sandbox_ro]

    def _finalize(self, rec: TrialRecord, etype: str | None) -> None:
        """grader_results から合否を決める。判定待ち（pending）が残っていれば、まだ決めない。"""
        rescore(rec)
        if _has_pending(rec):
            rec.passed, rec.cmp_passed = None, None
            return
        if rec.valid and rec.score is None and rec.error is None:  # 採点できるグレーダーが 1 つもない（例: llm だけのタスクを --no-llm）
            rec.error, rec.valid = {"type": "not_graded", "message": "実行されたグレーダーがありません"}, False
        rec.passed = rec.valid and rec.error is None and rec.score == 1.0
        rec.cmp_passed = (rec.valid and rec.error is None and rec.cmp_score == 1.0) if rec.cmp_score is not None else None
        rec.failure_tags = []
        if rec.valid and not rec.passed:
            tags = [etype] if etype else []
            tags += [g["category"] for g in rec.grader_results
                     if g["status"] in ("fail", "unknown", "judge_disagreement") and blocks_score(g)]
            rec.failure_tags = list(dict.fromkeys(tags))

    def _cleanup(self, rec: TrialRecord) -> list[Failure]:
        """--keep に従って作業フォルダと生ログを消す。消す段階はすべて実行し（1 つ消せなくても残りを消す）、失敗を返す（出さない）。"""
        if not rec.trial_dir:
            return []
        root = Path(rec.trial_dir)
        steps = []
        if self.opt.keep == "none" or (self.opt.keep == "failed" and rec.passed is True):
            steps.append(("remove workdir", lambda: self._remove_workdir(root / "workdir")))
        if self.opt.keep == "none":  # 生ログ（トランスクリプト）も残さない
            steps += [(f"remove {name}", lambda f=root / name: remove_trial_log(f, self._trial_roots[root], self.opt.log))
                      for name in ("stdout.jsonl", "stderr.txt")]
        return run_steps(steps)

    def _remove_workdir(self, path: Path) -> None:
        for f in remove_tree(path, expected_parent=self._trial_roots[path.parent])[:1]:  # 残っても結果には影響しないので、実行は止めずに知らせる
            self.opt.log(f"  作業フォルダを消しきれません（{f}）")

    def _log_progress(self, prefix: str, rec: TrialRecord, *, show_cache: bool = True, cost_label: str | None = None) -> None:
        mark = _progress_mark(rec, show_cache=show_cache)
        if cost_label is None:
            cost_label = f"${rec.cost_usd:.4f}" if rec.cost_usd is not None else "$?"
        err = f" [{rec.error['type']}]" if rec.error else ""
        score = rec.score if rec.score is None else round(rec.score, 2)
        self.opt.log(f"[{prefix}] {mark:5} {rec.task_id} / {rec.profile_id} #{rec.trial} score={score} {cost_label}{err}")

    def _one(self, task: Task, profile: Profile, trial: int, sink) -> TrialRecord:
        key = cache_key(task, profile, self.versions[profile.id], trial, self.opt, routes=self.routes[profile.id])
        if self.opt.use_cache:
            hit = self._cache_get(key, profile)
            if hit:
                hit.from_cache, hit.run_id = True, self.run_id
                sink(hit)
                return hit
        attempt = 0
        while True:
            if self.interrupted.is_set():  # 再試行待ちの間に Ctrl-C された → 新しく呼ばない
                rec = self._record(task, profile, trial, key, valid=False, error={"type": "interrupted", "message": "Ctrl-C で中断"})
                sink(rec)
                return rec
            if self._over_budget(task, profile):
                rec = self._record(task, profile, trial, key, valid=False,
                                   error={"type": "budget_stop", "message": "費用の上限（--max-cost-usd / --monthly-budget-usd）に到達したため未実行"})
                sink(rec)
                return rec
            # 後始末の段階の失敗。すべての段階（費用・ログの削除・キャッシュ・記録）を実行してから出す
            rec, failures = self._execute(task, profile, trial, key)
            # 呼び出しごとに費用を 1 度だけ確定し、予算・台帳・集計（usage）に同じ額を渡す（pricing のない Codex 試行も公開価格で換算）
            rec.cost_usd, rec.cost_source = self._settle_cost(rec, profile, task.max_budget_usd)
            failures += run_steps([("spend", lambda r=rec: self._spend(r.cost_usd, profile.agent, profile.billing))])
            if self.interrupted.is_set():  # Ctrl-C で止めた試行は結果ではない（失敗として数えず、キャッシュもしない）
                rec.valid, rec.passed, rec.score, rec.failure_tags = False, False, None, []
                rec.error = {"type": "interrupted", "message": "Ctrl-C で中断"}
            if fatal(failures):  # 残りの後始末より先に知らせる（その間に空いたほかのワーカーが、次の solver を起動しないように）
                self.interrupted.set()
            failures += self._cleanup(rec)
            retryable = not rec.valid and (rec.error or {}).get("type") in ("rate_limit", "overloaded")
            # 後始末に失敗・中断があれば再試行しない（この試行を記録して出す）。再試行に進むのは、出すべき失敗が残っていないときだけなので、
            # 次の周で中断・予算到達のために早く抜けても、失敗は失われない
            if failures or not retryable or attempt >= self.opt.retry_infra:
                break
            attempt += 1
            failures += run_steps([("log", lambda n=attempt, r=rec: self.opt.log(
                f"  再試行 {n}/{self.opt.retry_infra}: {task.id}/{profile.id}#{trial} ({r.error})"))])
            if failures:
                break
            with self.lock:
                add_usage(self.retry_usage, rec.tokens, rec.cost_usd)
            self.interrupted.wait(self.opt.retry_wait_s * attempt)  # Ctrl-C ですぐ抜ける
        # 後始末と記録は 1 つの経路で: どれかが失敗しても（ログを消せない・キャッシュや trials.jsonl に書けない など）残りを実行し、
        # 失敗はすべてを実行したあとにログに残して出す（費用・試行の記録は確定済み）
        failures += run_steps([("cache", lambda: self._cache_put(rec, profile)), ("record", lambda: sink(rec))])
        settle(failures, None, self.opt.log)
        return rec

    def preflight(self) -> None:
        """試行を 1 つも始める前の確認。隔離（bwrap）が使えない・複製する認証の期限が近いなら止める（SpecError）。"""
        profiles = list({p.id: p for _, p in self.pairs}.values())
        boxed = [p.id for p in profiles if sandbox_mode(p) == "bwrap"]
        problem = bwrap_problem() if boxed else None
        if problem:
            raise SpecError(f"{problem}。試行の隔離（{boxed} の sandbox: bwrap。既定）ができません。bwrap を入れるか、"
                            "隔離しない場合はプロファイルに sandbox: off と書いてください（結果に記録され、verdict が警告します）")
        lenders = [p for p in profiles + [x for x in self.judge_profiles.values() if x] if p.copy_credentials]
        for agent in sorted({p.agent for p in lenders}):
            msg = credentials.preflight(agent)
            if msg:
                raise SpecError(msg)
        for f, p in self.judge_profiles.items():  # 設定ディレクトリを env で上書きして in_place の宣言（--trust-judge-input）を迂回させない
            var = "CODEX_HOME" if f == "codex" else "CLAUDE_CONFIG_DIR"
            if p and p.credentials != "in_place" and any(k.upper() == var for k in p.env):
                raise SpecError(f"判定役のプロファイル {p.id} が env で {var} を指定しています。実の認証ディレクトリを使う場合は "
                                "credentials: in_place（と --trust-judge-input）を使ってください（env での上書きは受け付けません）")
        in_place = sorted({p.agent for p in self.judge_profiles.values() if p and p.credentials == "in_place"})
        if in_place and not self.opt.trust_judge_input:
            raise SpecError(
                f"判定役の認証（credentials: in_place、{', '.join(in_place)}）は、判定 CLI が実の認証ディレクトリを指したまま動きます。"
                "CLI のツール（ファイルの読み取りなど）がそこを読めないよう止める手段を、ハーネスは持てません。判定入力に候補の出力が入るため、"
                "出力に埋め込まれた指示で認証の中身が判定の理由・記録に出うる限界があります。判定入力（解く側の出力）が信頼できる"
                "（自分で用意した合成データ・自分のエージェントの出力）と承知したうえで --trust-judge-input を付けてください。"
                "信頼できない出力を判定するなら、API キー（inherit_env）か copy_credentials を使ってください")
        for agent in in_place:
            src = credentials.source_path(agent)
            if src is None or not src.is_file():  # 中身は読まない・出さない（あるかどうかだけ）
                raise SpecError(f"判定役の認証（credentials: in_place）の {agent} の認証ファイル {src} がありません。先に `{agent} login` してください")
            msg = credentials.preflight(agent, in_place=True)
            if msg:
                raise SpecError(msg)
        self._run_declared_preflight()

    def _run_declared_preflight(self) -> None:
        """プロファイル・タスクの preflight を、試行を始める前にホストで実行する。失敗したら実行しない。"""
        seen: list[list[str]] = []
        for p in {p.id: p for _, p in self.pairs}.values():
            for cmd in p.preflight:
                if cmd not in seen:
                    seen.append(cmd)
        for t in {t.id: t for t, _ in self.pairs}.values():
            for cmd in t.preflight:
                if cmd not in seen:
                    seen.append(cmd)
        for argv in seen:
            try:
                r = subprocess.run(argv, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
            except FileNotFoundError:
                raise SpecError(f"事前確認に失敗しました（environment）: {argv[0]} が見つかりません") from None
            except subprocess.TimeoutExpired:
                raise SpecError(f"事前確認がタイムアウトしました（environment）: {' '.join(argv)}") from None
            except OSError as e:
                raise SpecError(f"事前確認に失敗しました（environment）: {' '.join(argv)}: {e}") from e
            if r.returncode != 0:
                err = (r.stderr or r.stdout or "").strip().replace("\n", " ")[:300]
                raise SpecError(f"事前確認に失敗しました（environment）: {' '.join(argv)} exit={r.returncode}"
                                + (f" {err}" if err else ""))

    def run(self) -> tuple[Path, list[TrialRecord], dict[str, Any]]:
        self.preflight()
        self.run_dir.mkdir(parents=True, exist_ok=True)
        started = datetime.now(timezone.utc).isoformat()
        records: list[TrialRecord] = []
        if self.holdout:
            # holdout を見た記録は実行の前に書く（中断しても、途中までのトランスクリプトで holdout を見たことに変わりはない）
            row = holdout_row(self.run_id, list({t.id: t for t, _ in self.pairs}.values()), list({p.id: p for _, p in self.pairs}.values()))
            with (self.out_dir / HOLDOUT_LEDGER).open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        if self.opt.prereg is not None:
            # 事前登録: 判定規則と判定役の設定を、試行を 1 つも実行する前に固定して保存する（ハッシュ付き）
            (self.run_dir / "prereg.json").write_text(json.dumps(prereg_record(self.opt.prereg, self.judge), ensure_ascii=False, indent=2),
                                                      encoding="utf-8")
        jsonl = (self.run_dir / "trials.jsonl").open("w", encoding="utf-8")

        def sink(rec: TrialRecord) -> None:
            with self.lock:
                records.append(rec)
                jsonl.write(json.dumps(rec.to_dict(), ensure_ascii=False) + "\n")
                jsonl.flush()
                self._log_progress(f"{len(records)}/{len(self.pairs) * self.opt.trials}", rec)

        jobs = schedule(self.pairs, self.opt.trials, self.opt.seed)
        if self.judge_warning:
            self.opt.log(f"注意: {self.judge_warning}")

        def work(t: Task, p: Profile, i: int) -> TrialRecord:
            try:
                return self._one(t, p, i, sink)
            except BaseException as e:
                if isinstance(e, Exception):
                    raise
                # ワーカーの中の中断は、メインスレッドが結果を順に待つ間（先の試行が終わるまで）伝わらないので、ここで全体を止める
                settle(run_steps([("interrupt", self.interrupted.set), ("kill", kill_running)]), e, self.opt.log)
                raise  # settle は元の例外を出す（ここには来ない）

        ex = ThreadPoolExecutor(max_workers=max(1, self.opt.jobs))
        # 中断: 未開始の試行は取り消し、実行中のエージェントは止める（トークンを使い続けない）。
        # 実行中だった試行は後始末（一時ホームの削除）まで待つ
        stop = [("log", lambda: self.opt.log("中断します: 未開始の試行を取り消し、実行中のエージェントを停止しています…")),
                ("interrupt", self.interrupted.set), ("cancel", lambda: ex.shutdown(wait=False, cancel_futures=True)),
                ("kill", kill_running)]
        original: BaseException | None = None
        failures: list[Failure] = []
        futures: list[Future] = []
        try:
            for t, p, i in jobs:
                futures.append(ex.submit(work, t, p, i))
            for f in futures:
                f.result()
        except BaseException as e:
            original = e
            if isinstance(e, KeyboardInterrupt):
                failures += run_steps(stop)
        # ログ・close が失敗しても残りの段階を実行し、元の例外（なければ最初の中断・失敗）を出す
        failures += run_steps([("shutdown", lambda: ex.shutdown(wait=True))])
        # 待つ間に Ctrl-C を受けたら、止めてから待ち直す（trials.jsonl は、実行中の試行がすべて記録を終えてから閉じる）。Thread.join は
        # 中断されると実行中のスレッドも終了済みとして扱う（Python 3.12 以前）ので、shutdown のやり直しではなく Future で確かめる。
        # 未開始の Future は個別に取り消し、実行中のものだけを待つ（shutdown がキューから取り出して取り消す前に中断されると、
        # その Future は誰も実行せず、待っても終わらない）
        while not all(f.done() for f in futures):
            failures += run_steps([*stop, ("wait", lambda: [f.exception() for f in futures if not f.cancel()])])
        settle(failures + run_steps([("close trials.jsonl", jsonl.close)]), original, self.opt.log)
        try:
            self._judge_phase(records)
        except KeyboardInterrupt:
            self.interrupted.set()
            kill_running()
            raise
        finally:
            shutil.rmtree(self.run_dir / "judge", ignore_errors=True)
        # 判定で合格が決まった試行の作業フォルダ（キャッシュの試行は別の実行のもの）。消せなかったものは、記録を書き終えてから出す
        failures = [f for r in records if r.judge_votes and not r.from_cache for f in self._cleanup(r)]
        records.sort(key=lambda r: (r.profile_id, r.task_id, r.trial))
        # 判定のあとの最終の記録で書き直す（実行中は判定待ちのまま追記している）
        (self.run_dir / "trials.jsonl").write_text("".join(json.dumps(r.to_dict(), ensure_ascii=False) + "\n" for r in records),
                                                   encoding="utf-8")
        summary = summarize([r for r in records if (r.error or {}).get("type") not in NOT_RUN_ERRORS], self.opt.kk)
        meta = {
            "run_id": self.run_id, "tool_version": __version__, "started_at": started,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "platform": f"{platform.system()} {platform.release()}", "python": sys.version.split()[0],
            "options": {"trials": self.opt.trials, "k": self.opt.kk, "tags": self.opt.tags,
                        "include_sample_harness": self.opt.include_sample_harness, "splits": self.opt.splits, "llm": self.opt.llm,
                        "tier": self.opt.tier, "judge_agent": self.opt.judge_agent, "judge_models": self.opt.judge_models,
                        "judge_votes": self.opt.judge_votes, "allow_weak_judge": self.opt.allow_weak_judge,
                        "judge_profiles": {f: (p.id if p else None) for f, p in self.judge_profiles.items()},
                        "judge_credentials": {f: ("in_place" if p and p.credentials == "in_place" else "copy" if p and p.copy_credentials else "env")
                                              for f, p in self.judge_profiles.items()},
                        "judge_input_trusted": self.opt.trust_judge_input,
                        "jobs": self.opt.jobs,
                        "max_cost_usd": self.opt.max_cost_usd, "monthly_budget_usd": self.opt.monthly_budget_usd,
                        "month_spent_before_run_usd": self.month_spent, "use_cache": self.opt.use_cache,
                        "baseline": self.opt.baseline, "seed": self.opt.seed},
            "cli_versions": self.versions,
            "profiles": {p.id: {"agent": p.agent, "hash": p.content_hash(), "model": p.model, "path": str(p.path),
                                "harness_hash": p.harness_hash(), "install_empty": not p.install}
                         for p in {p.id: p for _, p in self.pairs}.values()},
            "tasks": {t.id: {"hash": t.content_hash(), "tags": t.tags, "paired_negative": t.paired_negative, "llm": uses_llm(t),
                             "split": t.split, "family": t.family}
                      for t in {t.id: t for t, _ in self.pairs}.values()},
            "spent_usd_this_run": self.spent,
            "judge": (self.judge.meta(
                          self.calibration, {k: v for k, v in self.judge_usage.items()},
                          actual_models={f: (sorted(ms)[0] if len(ms) == 1 else sorted(ms))
                                         for f, ms in sorted(self.judge_actual_models.items()) if ms})
                      | {"cli_versions": self.judge_versions}) if self.judge else
                     {"llm": False, "tier": self.opt.tier, "note": "LLM 判定なし（--no-llm か、LLM 判定のタスクがない）",
                      "calibration": {"needed": False, "items": 0, "rate": None}},
            "ancestor_instructions": ancestor_instructions(self.run_dir.parent),
            "not_run": sum(1 for r in records if (r.error or {}).get("type") in NOT_RUN_ERRORS),
        }
        summary["meta"] = meta
        summary["usage"] = usage_summary(records, self.judge_usage, {p.id: p.model for _, p in self.pairs},
                                         self.judge.tier if self.judge else None, self.retry_usage)
        (self.run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        settle(failures, None, self.opt.log)
        return self.run_dir, records, summary


def prereg_record(rules: dict[str, Any], judge: JudgeSettings | None) -> dict[str, Any]:
    """事前登録の中身。rules_hash は規則だけのハッシュ（verdict が照合する）。"""
    from .soundness import rules_hash
    return {"registered_at": datetime.now(timezone.utc).isoformat(), "tool_version": __version__, "rules": rules,
            "rules_hash": rules_hash(rules),
            "judge": judge.meta() if judge else {"llm": False}}


def load_run(run_dir: Path) -> tuple[list[TrialRecord], dict[str, Any]]:
    if not (run_dir / "summary.json").is_file() or not (run_dir / "trials.jsonl").is_file():
        raise SpecError(f"{run_dir}: 実行結果（summary.json・trials.jsonl）がありません")
    recs = [TrialRecord.from_dict(json.loads(l)) for l in
            (run_dir / "trials.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    return recs, summary
