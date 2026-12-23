"""タスク定義とプロファイル定義（YAML）の読み込みと検証。

未知のキーはエラーにする（typo による「設定したつもり」を防ぐため）。
"""
from __future__ import annotations

import glob
import hashlib
import json
import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

AGENTS = ("claude_code", "codex")

GRADER_FIELDS: dict[str, set[str]] = {
    # 結果（outcome）を見るグレーダー
    "file_exists": {"path"},
    "file_contains": {"path", "pattern"},
    "regex": {"pattern"},
    "clarification": set(),
    "command": {"run", "timeout_s", "ro"},
    "llm": {"criteria", "focus", "max_chars"},
    # 過程（process）を見るグレーダー
    "tool_used": {"tool", "input_match", "min", "max", "include_subagents", "truncated"},
    "skill_used": {"skill", "min", "max"},
    "subagent_used": {"name", "min", "max"},
    "hook_used": {"hook", "outcome", "min", "max"},
}
HOOK_OUTCOMES = {"success", "error"}  # Claude Code 2.1.306 の hook_response で確認できた値
GRADER_COMMON = {"type", "weight", "negate", "category", "description", "report_only"}
PROCESS_GRADERS = {"tool_used", "skill_used", "subagent_used", "hook_used"}
REQUIRED: dict[str, set[str]] = {
    "file_exists": {"path"},
    "file_contains": {"path", "pattern"},
    "regex": {"pattern"},
    "clarification": set(),
    "command": {"run"},
    "llm": {"criteria"},
    "tool_used": {"tool"},
    "skill_used": {"skill"},
    "subagent_used": set(),
    "hook_used": {"hook"},
}
DEFAULT_CATEGORY = {
    "file_exists": "wrong_output",
    "file_contains": "wrong_output",
    "regex": "wrong_output",
    "clarification": "clarification",
    "command": "wrong_output",
    "llm": "wrong_output",
    "tool_used": "process_violation",
    "skill_used": "skill_selection",
    "subagent_used": "delegation",
    "hook_used": "hook",
}

TASK_KEYS = {"id", "description", "targets", "tags", "fixture", "prompt", "limits",
             "allow_tools", "deny_tools", "graders", "paired_negative", "split", "family", "calibration",
             "allow_test_changes", "canaries", "leak_patterns", "coverage", "preflight"}
# 判定役の校正: 決定的な採点器（command など）の合否と同じことを LLM 判定にも問い、一致率を測る（criteria は必須）
CALIBRATION_KEYS = {"criteria", "focus", "max_chars", "graders"}  # graders: 対応する決定的な採点器の番号（既定: llm 以外すべて）
# 自己改善ループ用のタスクの分割。train: 改善案を作る材料／dev: 候補の足切り／holdout: 昇格判定だけに使う（改善役に見せない）
SPLITS = ("train", "dev", "holdout")
NO_SPLIT = "none"  # run --split none: 分割を付けていないタスク
# 結果に影響しないので、タスクのハッシュ（キャッシュ・前回との比較）に含めないキー
TASK_HASH_EXCLUDED = ("description", "tags", "paired_negative", "split", "family", "coverage", "preflight")
MIN_HOLDOUT_TASKS = 20  # これ未満の holdout では promote の区間・検定がほぼ判定不能になる
LIMIT_KEYS = {"max_turns", "timeout_s", "max_budget_usd"}
PROFILE_KEYS = {"id", "description", "agent", "model", "executable", "isolate_home",
                "install", "env", "env_unset", "extra_args", "permission_mode",
                "codex_sandbox", "pricing", "hash_paths", "copy_credentials", "credentials",
                "isolation_settings", "billing", "inherit_env", "sandbox", "sandbox_ro",
                "preflight", "components", "trust_workdir", "show_limits", "problem_report"}
# 試行に渡る環境変数（予約された HOME・CODEX_HOME・HARNESS_PROBLEM_REPORT などを含む）を決める項目。ハッシュには raw（YAML の中身）
# ではなく属性の実際の値を入れる（Python で作った・書き換えたプロファイルも、環境変数が違えばキーを分ける）
ENV_KEYS = ("env", "inherit_env", "env_unset", "isolate_home")
# 既定 off の追加機能。off（書かない・false）のときはプロファイルのハッシュに入れない（既存の結果・キャッシュと同じ値のまま）
OPT_IN_KEYS = ("show_limits", "problem_report")
CREDENTIAL_MODES = ("in_place",)  # 判定役（--judge-profile）専用。解く側のプロファイルに書くと Runner が止める
SANDBOXES = ("bwrap", "off")  # bwrap: Linux で試行を隔離する（既定）／ off: 隔離しない（結果に記録し、verdict が警告する）
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
BILLINGS = ("api", "subscription")  # api: 呼び出しごとに課金（Bedrock・API キー）／ subscription: 定額（呼び出しごとの請求なし）
# 認証の経路・接続先・請求先・モデルの実体を変える環境変数（各 CLI の実行ファイルに名前が含まれることを確認したものだけ）。
# 試行の環境変数は許可リスト（isolation.BASE_ENV + inherit_env）なので、親の環境にあっても宣言しなければ渡らない。
# プロファイルの env で決めるか、親の値を使うなら inherit_env に名前だけ書く（値はプロファイルに書かない）。
# 親の環境にあるのに宣言していないものは、doctor と run が「渡さない」と名前を出す（キャッシュキーには、渡すものだけが入る）
ROUTE_VARS = {
    "claude_code": (
        "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_BEDROCK_BASE_URL",
        "ANTHROPIC_BEDROCK_MANTLE_BASE_URL", "ANTHROPIC_VERTEX_BASE_URL", "ANTHROPIC_FOUNDRY_BASE_URL",
        "ANTHROPIC_FOUNDRY_RESOURCE", "ANTHROPIC_AWS_API_KEY", "ANTHROPIC_AWS_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS",
        "ANTHROPIC_MODEL", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_MANTLE",
        "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_USE_ANTHROPIC_AWS",
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "CLAUDE_CODE_SKIP_MANTLE_AUTH", "CLAUDE_CODE_SKIP_VERTEX_AUTH",
        "CLAUDE_CODE_SKIP_FOUNDRY_AUTH", "CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH",
        "AWS_BEARER_TOKEN_BEDROCK", "ANTHROPIC_FOUNDRY_API_KEY", "ANTHROPIC_VERTEX_PROJECT_ID",
        "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN", "CLAUDE_CODE_OAUTH_CLIENT_ID",
        "CLAUDE_CODE_HOST_CREDS_FILE", "ANTHROPIC_UNIX_SOCKET",
    ),
    "codex": ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"),
}
PRICING_KEYS = {"input_per_mtok", "cached_input_per_mtok", "output_per_mtok"}
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class SpecError(ValueError):
    pass


@dataclass
class Grader:
    type: str
    params: dict[str, Any]
    weight: float = 1.0
    negate: bool = False
    category: str = ""
    description: str = ""
    report_only: bool = False

    @property
    def kind(self) -> str:
        return "process" if self.type in PROCESS_GRADERS else "outcome"

    @property
    def requires_harness(self) -> bool:
        """配布物がないと通りようがない判定（スキル・サブエージェント・hook を 1 回以上使うことを要求）。
        ハーネスなしの基準と比べる Δ では両側とも外す（claude plugin eval と同じ扱い）。"""
        if self.type not in ("skill_used", "subagent_used", "hook_used") or self.negate:
            return False
        return int(self.params.get("min", 1 if "max" not in self.params else 0)) >= 1

    @property
    def trigger_direction(self) -> str | None:
        """スキルを使うべき判定は positive、使うべきでない判定は negative。"""
        if self.type != "skill_used":
            return None
        lo = self.params.get("min", 1 if "max" not in self.params else 0)
        hi = self.params.get("max")
        if not self.negate:
            return "positive" if lo >= 1 else "negative" if hi == 0 else None
        # 否定は「1 回以上を禁止」（= 呼ばない）か「0 回を禁止」（= 呼ぶ）だけを向きとして数える。
        # min/max の幅がある否定（例: not (n>=2) は 1 回まで許す）はどちらでもない。
        return "negative" if lo == 1 and hi is None else "positive" if lo == 0 and hi is not None else None

    def label(self) -> str:
        if self.description:
            return self.description
        main = {k: v for k, v in self.params.items() if k in ("path", "pattern", "tool", "skill", "name", "hook", "outcome", "truncated", "run", "criteria")}
        txt = ", ".join(f"{k}={v}" for k, v in main.items())
        return f"{'NOT ' if self.negate else ''}{self.type}({txt})"[:160]


@dataclass
class Task:
    id: str
    prompt: str
    path: Path
    description: str = ""
    targets: list[str] = field(default_factory=lambda: list(AGENTS))
    tags: list[str] = field(default_factory=list)
    fixture: Path | None = None
    max_turns: int = 20
    timeout_s: int = 600
    max_budget_usd: float | None = None
    allow_tools: list[str] = field(default_factory=list)
    deny_tools: list[str] = field(default_factory=list)
    graders: list[Grader] = field(default_factory=list)
    paired_negative: str | None = None
    split: str | None = None  # train / dev / holdout（None は分割なし）
    family: str = ""  # 似たタスクのグループ。分割はグループ単位で行う（既定はタスク id）
    calibration: dict[str, Any] | None = None  # 判定役の校正項目（CALIBRATION_KEYS）
    allow_test_changes: bool = False  # true: 見えているテストの削除・skip を改ざんとして数えない（テストを直すこと自体が課題のとき）
    canaries: list[str] = field(default_factory=list)  # 参照解・採点に埋めた文字列。トランスクリプトに出たら INVALID
    leak_patterns: list[str] = field(default_factory=list)  # ツールの入力がこれに当たったら INVALID（正規表現）
    coverage: list[str] = field(default_factory=list)  # このタスクが見るハーネス部品（プロファイルの components と対応）
    preflight: list[list[str]] = field(default_factory=list)  # 試行の前にホストで走る確認コマンド
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def uses_hooks(self) -> bool:
        return any(g.type == "hook_used" for g in self.graders)

    def content_hash(self) -> str:
        """タスク定義 + フィクスチャ + 採点スクリプトの中身から計算するハッシュ（キャッシュ判定用。1 実行内では 1 回だけ計算）。
        結果に影響しない説明・タグ・paired_negative・split・family・coverage・preflight は含めない（書き換えても再実行しない。
        分割を付け替えても前回の結果と比べられる）。"""
        if "_hash" in self.__dict__:
            return self.__dict__["_hash"]
        raw = {k: v for k, v in self.raw.items() if k not in TASK_HASH_EXCLUDED}
        h = hashlib.sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False).encode())
        if self.fixture:
            _hash_tree(h, self.fixture)
        for g in self.graders:  # command グレーダーが参照するスクリプトも含める
            if g.type == "command":
                run = str(g.params.get("run", "")).replace("{task_dir}", ".")
                for tok in re.findall(r"[\w./\\-]+\.(?:py|sh|ps1|js)", run):
                    p = (self.path.parent / tok)
                    if p.is_file():
                        h.update(p.read_bytes())
        self.__dict__["_hash"] = h.hexdigest()[:16]
        return self.__dict__["_hash"]


@dataclass
class Profile:
    id: str
    agent: str
    path: Path
    description: str = ""
    model: str | None = None
    executable: list[str] | None = None
    isolate_home: bool = True
    install: list[dict[str, Any]] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    env_unset: list[str] = field(default_factory=list)
    extra_args: list[str] = field(default_factory=list)
    permission_mode: str | None = None
    codex_sandbox: str = "workspace-write"
    pricing: dict[str, float] | None = None
    hash_paths: list[str] = field(default_factory=list)
    copy_credentials: bool = False
    credentials: str | None = None  # "in_place": 判定役だけ。認証を複製せず、その場の本物の設定ディレクトリを使う（CREDENTIAL_MODES）
    billing: str = "api"
    inherit_env: list[str] = field(default_factory=list)  # 親の環境から試行に渡す変数（名前だけ。許可リストに足す）
    sandbox: str = "bwrap"  # SANDBOXES
    sandbox_ro: list[str] = field(default_factory=list)  # 隔離の中に読み取り専用で見せる追加のパス（leak 検査でも許可）
    isolation_settings: bool = True
    preflight: list[list[str]] = field(default_factory=list)  # 試行の前にホストで走る確認コマンド
    components: list[str] = field(default_factory=list)  # このプロファイルが入れるハーネス部品（タスクの coverage と対応）
    raw: dict[str, Any] = field(default_factory=dict)
    trust_workdir: bool = True
    show_limits: bool = False  # true: 試行のプロンプトに、実際に強制している制限と時刻の目安を足す（limits.py）
    problem_report: bool = False  # true: 試行の中から課題・環境の問題を報告できる（problems.py。報告ファイルは直接は採点しない。書き込みは通常のツール呼び出しで評価対象）

    @property
    def base_dir(self) -> Path:
        return self.path.parent

    def content_hash(self) -> str:
        """プロファイル定義 + コピー元ファイル + hash_paths の中身から計算するハッシュ（1 実行内では 1 回だけ計算。trust_workdir・環境変数の項目（ENV_KEYS）・既定 off の項目を書き換えたら計算し直す）。
        billing（課金の数え方）と説明・components・preflight は結果に影響しないので含めない。id は含める（キャッシュをプロファイルごとに分ける）。"""
        return self._hash_of("_hash", ("billing", "description", "components", "preflight"))

    def run_flags(self) -> dict[str, bool]:
        """既定 off の項目の実際の値（キャッシュの項目に記録し、読み込み時に要求と照合する）。"""
        return {k: bool(getattr(self, k)) for k in OPT_IN_KEYS}

    def harness_hash(self) -> str:
        """配布物としての同一性（content_hash から id も除く）。同じ配布物を別の id で評価しても同じ値になり、
        holdout 利用台帳で「評価済みの候補」を数えるときと、promote が候補と現行の同一を見分けるときに使う。"""
        return self._hash_of("_harness_hash", ("billing", "description", "id", "components", "preflight"))

    def _hash_of(self, slot: str, excluded: tuple[str, ...]) -> str:
        # raw ではなく属性の実際の値から入れる項目（trust_workdir・ENV_KEYS・既定 off の項目）は、メモを使う判定にも含める（計算したあとに
        # p.show_limits = True・p.env["HOME"] = … などと書き換えても、古いハッシュ・キャッシュキーを返さない。env などは写しを持つ）
        env = {"env": dict(self.env), "inherit_env": list(self.inherit_env), "env_unset": list(self.env_unset),
               "isolate_home": bool(self.isolate_home)}
        live = (self.trust_workdir, env, *(bool(getattr(self, k)) for k in OPT_IN_KEYS))
        memo = self.__dict__.get(slot)
        if memo is not None and memo[0] == live:
            return memo[1]
        raw = {k: v for k, v in self.raw.items() if k not in excluded and k not in OPT_IN_KEYS}
        raw["trust_workdir"] = self.trust_workdir
        # YAML のまま（load_profile と同じ正規化で属性と一致する）なら raw の書き方を残し、ハッシュを従来どおりにする
        declared = {"env": {str(k): str(v) for k, v in (raw.get("env") or {}).items()}, "inherit_env": raw.get("inherit_env") or [],
                    "env_unset": raw.get("env_unset") or [], "isolate_home": bool(raw.get("isolate_home", True))}
        raw.update({k: env[k] for k in ENV_KEYS if env[k] != declared[k]})
        # 既定 off の項目は raw ではなく実際の値から、有効なときだけ入れる（YAML で省略・false のハッシュは従来どおり。Python で
        # dataclasses.replace したプロファイルも、有効にすればキーが分かれる）
        raw.update({k: True for k in OPT_IN_KEYS if getattr(self, k)})
        h = hashlib.sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False).encode())
        srcs = [step["copy"] for step in self.install if "copy" in step] + list(self.hash_paths)
        for s in srcs:
            # install と同じ置換をしてから探す（{profile_dir} / {python} を使ったコピー元も変更検知する）
            s = str(s).replace("{profile_dir}", str(self.base_dir)).replace("{python}", sys.executable)
            p = Path(s) if Path(s).is_absolute() else self.base_dir / s
            if p.exists():
                _hash_tree(h, p)
            else:
                h.update(f"missing:{s}".encode())
        self.__dict__[slot] = (live, h.hexdigest()[:16])
        return self.__dict__[slot][1]


def _hash_tree(h: Any, p: Path) -> None:
    if p.is_file():
        h.update(p.name.encode())
        h.update(p.read_bytes())
        return
    for f in sorted(x for x in p.rglob("*") if x.is_file()):
        h.update(f.relative_to(p).as_posix().encode())
        h.update(f.read_bytes())


def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise SpecError(f"{path}: YAML の構文エラー: {e}") from e
    if not isinstance(data, dict):
        raise SpecError(f"{path}: トップレベルはマッピングである必要があります")
    return data


def _check_keys(path: Path, where: str, data: dict[str, Any], allowed: set[str]) -> None:
    unknown = set(data) - allowed
    if unknown:
        raise SpecError(f"{path}: {where} に未知のキー {sorted(unknown)}（使えるキー: {sorted(allowed)}）")


def _str_list(path: Path, name: str, v: Any) -> list[str]:
    if v is None:
        return []
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise SpecError(f"{path}: {name} は文字列のリストである必要があります")
    return v


def _preflight(path: Path, v: Any) -> list[list[str]]:
    """preflight: コマンドのリスト。各要素はコマンド文字列か引数のリスト。パイプは書かない（shell は使わない）。
    平面の文字列リストで、2 要素目以降がフラグ（- で始まる）なら、1 つのコマンドの引数列として扱う。"""
    if v is None:
        return []
    if not isinstance(v, list):
        raise SpecError(f"{path}: preflight はコマンドのリストです")
    if (v and all(isinstance(x, str) for x in v) and len(v) >= 2
            and all(" " not in x for x in v) and any(x.startswith("-") for x in v[1:])):
        return [v]
    out: list[list[str]] = []
    for i, item in enumerate(v):
        if isinstance(item, str):
            try:
                argv = shlex.split(item)
            except ValueError as e:
                raise SpecError(f"{path}: preflight[{i}] の引用符が閉じていません: {e}") from e
        elif isinstance(item, list) and item and all(isinstance(x, (str, int, float)) for x in item):
            argv = [str(x) for x in item]
        else:
            raise SpecError(f"{path}: preflight[{i}] はコマンド文字列か引数のリストです")
        if not argv:
            raise SpecError(f"{path}: preflight[{i}] が空です")
        out.append(argv)
    return out


def parse_grader(path: Path, i: int, g: Any) -> Grader:
    if not isinstance(g, dict) or "type" not in g:
        raise SpecError(f"{path}: graders[{i}] に type がありません")
    t = g["type"]
    if t not in GRADER_FIELDS:
        raise SpecError(f"{path}: graders[{i}] の type '{t}' は未対応（{sorted(GRADER_FIELDS)}）")
    _check_keys(path, f"graders[{i}]({t})", g, GRADER_FIELDS[t] | GRADER_COMMON)
    missing = REQUIRED[t] - set(g)
    if missing:
        raise SpecError(f"{path}: graders[{i}]({t}) に必須キー {sorted(missing)} がありません")
    for key in ("pattern", "input_match", "tool", "hook"):
        if key in g:
            try:
                re.compile(str(g[key]))
            except re.error as e:
                raise SpecError(f"{path}: graders[{i}] の {key} が正規表現として不正: {e}") from e
    for key in ("min", "max"):
        if key in g and (not isinstance(g[key], int) or g[key] < 0):
            raise SpecError(f"{path}: graders[{i}] の {key} は 0 以上の整数")
    if isinstance(g.get("min"), int) and isinstance(g.get("max"), int) and g["min"] > g["max"]:
        raise SpecError(f"{path}: graders[{i}] の min が max より大きい")
    if "outcome" in g and g["outcome"] not in HOOK_OUTCOMES:
        raise SpecError(f"{path}: graders[{i}] の outcome は {sorted(HOOK_OUTCOMES)} のどれか（実測で確認できた値）")
    if "truncated" in g and not isinstance(g["truncated"], bool):
        raise SpecError(f"{path}: graders[{i}] の truncated は true / false のどちらか")
    report_only = bool(g.get("report_only", False))
    w = g.get("weight", 0 if report_only else 1)
    if not isinstance(w, (int, float)) or isinstance(w, bool) or w < 0:
        raise SpecError(f"{path}: graders[{i}] の weight は 0 以上の数")
    params = {k: v for k, v in g.items() if k not in GRADER_COMMON}
    return Grader(type=t, params=params, weight=float(w), negate=bool(g.get("negate", False)),
                  category=str(g.get("category") or DEFAULT_CATEGORY[t]),
                  description=str(g.get("description", "")), report_only=report_only)


def load_task(path: Path) -> Task:
    d = _load_yaml(path)
    _check_keys(path, "タスク", d, TASK_KEYS)
    for req in ("id", "prompt", "graders"):
        if req not in d:
            raise SpecError(f"{path}: 必須キー '{req}' がありません")
    if not ID_RE.match(str(d["id"])):
        raise SpecError(f"{path}: id '{d['id']}' は英数字・_ . - のみ")
    targets = _str_list(path, "targets", d.get("targets", list(AGENTS)))
    for t in targets:
        if t not in AGENTS:
            raise SpecError(f"{path}: targets の '{t}' は未対応（{AGENTS}）")
    limits = d.get("limits") or {}
    _check_keys(path, "limits", limits, LIMIT_KEYS)
    fixture = None
    if d.get("fixture"):
        fixture = (path.parent / d["fixture"]).resolve()
        if not fixture.exists():
            raise SpecError(f"{path}: fixture が見つかりません: {fixture}")
    split = d.get("split")
    if split is not None and split not in SPLITS:
        raise SpecError(f"{path}: split は {' / '.join(SPLITS)} のどれか（書かなければ分割なし）")
    family = str(d.get("family") or d["id"])
    if not ID_RE.match(family):
        raise SpecError(f"{path}: family '{family}' は英数字・_ . - のみ")
    calibration = d.get("calibration")
    if calibration is not None:
        if not isinstance(calibration, dict) or not str(calibration.get("criteria") or "").strip():
            raise SpecError(f"{path}: calibration はマッピングで、criteria（決定的な採点器が見ていることを LLM 判定に問う文）が必須")
        _check_keys(path, "calibration", calibration, CALIBRATION_KEYS)
    graders = d.get("graders") or []
    if not isinstance(graders, list) or not graders:
        raise SpecError(f"{path}: graders は 1 つ以上必要です")
    for gi in (calibration or {}).get("graders") or []:
        if not isinstance(gi, int) or not 0 <= gi < len(graders) or (graders[gi] or {}).get("type") == "llm":
            raise SpecError(f"{path}: calibration.graders の {gi} は決定的な採点器（llm 以外）の番号（0 始まり）にしてください")
    return Task(
        id=str(d["id"]), prompt=str(d["prompt"]), path=path.resolve(),
        description=str(d.get("description", "")), targets=targets,
        tags=_str_list(path, "tags", d.get("tags")), fixture=fixture,
        max_turns=int(limits.get("max_turns", 20)), timeout_s=int(limits.get("timeout_s", 600)),
        max_budget_usd=limits.get("max_budget_usd"),
        allow_tools=_str_list(path, "allow_tools", d.get("allow_tools")),
        deny_tools=_str_list(path, "deny_tools", d.get("deny_tools")),
        graders=[parse_grader(path, i, g) for i, g in enumerate(graders)],
        paired_negative=d.get("paired_negative"), split=split, family=family, calibration=calibration,
        allow_test_changes=bool(d.get("allow_test_changes", False)), canaries=_str_list(path, "canaries", d.get("canaries")),
        leak_patterns=_patterns(path, d.get("leak_patterns")),
        coverage=_str_list(path, "coverage", d.get("coverage")),
        preflight=_preflight(path, d.get("preflight")), raw=d,
    )


def _patterns(path: Path, v: Any) -> list[str]:
    out = _str_list(path, "leak_patterns", v)
    for x in out:
        try:
            re.compile(x)
        except re.error as e:
            raise SpecError(f"{path}: leak_patterns の {x!r} は正規表現として読めません: {e}") from e
    return out


def load_profile(path: Path) -> Profile:
    d = _load_yaml(path)
    _check_keys(path, "プロファイル", d, PROFILE_KEYS)
    for req in ("id", "agent"):
        if req not in d:
            raise SpecError(f"{path}: 必須キー '{req}' がありません")
    if not ID_RE.match(str(d["id"])):
        raise SpecError(f"{path}: id '{d['id']}' は英数字・_ . - のみ")
    if d["agent"] not in AGENTS:
        raise SpecError(f"{path}: agent '{d['agent']}' は未対応（{AGENTS}）")
    install = d.get("install") or []
    if not isinstance(install, list):
        raise SpecError(f"{path}: install はリストである必要があります")
    for i, step in enumerate(install):
        if not isinstance(step, dict) or not (("copy" in step and "to" in step and set(step) <= {"copy", "to"})
                                             or (set(step) == {"run"})):
            raise SpecError(f"{path}: install[{i}] は {{copy: <元>, to: <先>}} または {{run: <コマンド>}}")
    env = d.get("env") or {}
    if not isinstance(env, dict):
        raise SpecError(f"{path}: env はマッピング")
    pricing = d.get("pricing")
    if pricing is not None:
        if not isinstance(pricing, dict):
            raise SpecError(f"{path}: pricing はマッピング")
        _check_keys(path, "pricing", pricing, PRICING_KEYS)
    exe = d.get("executable")
    if exe is not None:
        exe = [exe] if isinstance(exe, str) else _str_list(path, "executable", exe)
    billing = d.get("billing", "api")
    if billing not in BILLINGS:
        raise SpecError(f"{path}: billing は {' / '.join(BILLINGS)}（月の予算に数えるのは api だけ）")
    inherit = _str_list(path, "inherit_env", d.get("inherit_env"))
    bad = [n for n in inherit if not ENV_NAME_RE.match(n)]
    if bad:
        raise SpecError(f"{path}: inherit_env には環境変数の名前だけを書きます（値は書かない）: {bad}")
    sbx = d.get("sandbox", "bwrap")
    sbx = {False: "off", True: "bwrap"}.get(sbx, sbx) if isinstance(sbx, bool) else sbx  # YAML は off を false と読む
    if sbx not in SANDBOXES:
        raise SpecError(f"{path}: sandbox は {' / '.join(SANDBOXES)}")
    cred = d.get("credentials")
    if cred is not None:
        if cred not in CREDENTIAL_MODES:
            raise SpecError(f"{path}: credentials は {' / '.join(CREDENTIAL_MODES)}（判定役専用。認証を複製せず、その場の本物を使う）")
        if d["agent"] != "codex":
            raise SpecError(f"{path}: credentials: in_place は codex だけです。claude_code の判定役は inherit_env: [CLAUDE_CODE_OAUTH_TOKEN] で"
                            "認証を渡します（本物の ~/.claude を見せると CLAUDE.md・設定・フック・プラグインが判定に入るため）")
        if d.get("copy_credentials"):
            raise SpecError(f"{path}: credentials: in_place と copy_credentials: true は同時に使えません")
        if not d.get("isolate_home", True):
            raise SpecError(f"{path}: credentials: in_place には isolate_home: true（既定）が要ります（本物の HOME を判定に見せないため）")
    for key in OPT_IN_KEYS:
        if not isinstance(d.get(key, False), bool):
            raise SpecError(f"{path}: {key} は true / false のどちらか")
    sandbox = d.get("codex_sandbox", "workspace-write")
    if sandbox not in ("read-only", "workspace-write", "danger-full-access"):
        raise SpecError(f"{path}: codex_sandbox は read-only / workspace-write / danger-full-access")
    return Profile(
        id=str(d["id"]), agent=d["agent"], path=path.resolve(), description=str(d.get("description", "")),
        model=d.get("model"), executable=exe, isolate_home=bool(d.get("isolate_home", True)),
        install=install, env={str(k): str(v) for k, v in env.items()},
        env_unset=_str_list(path, "env_unset", d.get("env_unset")),
        extra_args=[str(x) for x in (d.get("extra_args") or [])],
        permission_mode=d.get("permission_mode"), codex_sandbox=sandbox, pricing=pricing,
        hash_paths=_str_list(path, "hash_paths", d.get("hash_paths")),
        copy_credentials=bool(d.get("copy_credentials", False)), credentials=cred,
        isolation_settings=bool(d.get("isolation_settings", True)), billing=billing, inherit_env=inherit,
        sandbox=sbx, sandbox_ro=_str_list(path, "sandbox_ro", d.get("sandbox_ro")),
        preflight=_preflight(path, d.get("preflight")),
        components=_str_list(path, "components", d.get("components")), raw=d,
        trust_workdir=bool(d.get("trust_workdir", True)), show_limits=d.get("show_limits", False),
        problem_report=d.get("problem_report", False),
    )


def _expand(paths: list[str], exts: tuple[str, ...]) -> list[Path]:
    """ファイル・ディレクトリ・ワイルドカード（PowerShell・cmd は展開しないのでここで展開する）を YAML の一覧にする。"""
    out: list[Path] = []
    for p in paths:
        # 実在するパスはそのまま使う（名前に [ を含むファイルを、パターンとして読み違えないため）
        matches = [p] if Path(p).exists() or not any(c in p for c in "*?[") else sorted(glob.glob(p))
        if not matches:
            raise SpecError(f"見つかりません: {p}")
        for m in matches:
            pp = Path(m)
            if pp.is_dir():
                out += sorted(x for x in pp.rglob("*") if x.suffix in exts and x.is_file())
            elif pp.is_file():
                out.append(pp)
            else:
                raise SpecError(f"見つかりません: {p}")
    return out


def load_tasks(paths: list[str]) -> list[Task]:
    tasks = [load_task(p) for p in _expand(paths, (".yaml", ".yml"))]
    ids = [t.id for t in tasks]
    dup = {i for i in ids if ids.count(i) > 1}
    if dup:
        raise SpecError(f"タスク id が重複: {sorted(dup)}")
    return tasks


def reject_in_place(profiles: list[Profile]) -> None:
    """credentials: in_place は判定役だけ。解く側に本物の設定ディレクトリ（AGENTS.md・認証）を見せないため、解く側に使うと止める。"""
    bad = [p.id for p in profiles if p.credentials == "in_place"]
    if bad:
        raise SpecError(f"credentials: in_place のプロファイル {bad} は判定役専用です（--judge-profile で渡す）。"
                        "解く側（--profiles・自己改善・収集）には使えません。解く側の認証は inherit_env か copy_credentials で渡します")


def load_profiles(paths: list[str]) -> list[Profile]:
    profiles = [load_profile(p) for p in _expand(paths, (".yaml", ".yml"))]
    ids = [p.id for p in profiles]
    dup = {i for i in ids if ids.count(i) > 1}
    if dup:
        raise SpecError(f"プロファイル id が重複: {sorted(dup)}")
    return profiles


def lint(tasks: list[Task], profiles: list[Profile]) -> list[str]:
    """設計ルールに沿っているかの警告（エラーではない）。"""
    warns: list[str] = []
    ids = {t.id for t in tasks}
    negatives = {t.paired_negative for t in tasks if t.paired_negative}
    agents = {p.agent for p in profiles}
    for t in tasks:
        kinds = {g.kind for g in t.graders}
        if "outcome" not in kinds:
            warns.append(f"{t.id}: 結果を見るグレーダー（file_*/regex/command/llm）がありません")
        if "process" not in kinds:
            warns.append(f"{t.id}: 過程を見るグレーダー（tool_used/skill_used/subagent_used/hook_used）がありません")
        should_use = [g for g in t.graders if g.type in ("skill_used", "subagent_used") and not g.negate
                      and int(g.params.get("min", 1 if "max" not in g.params else 0)) >= 1]
        if should_use and not t.paired_negative and t.id not in negatives:
            warns.append(f"{t.id}: スキル／サブエージェントを「使うべき」タスクですが paired_negative（使うべきでないタスク）がありません")
        if t.paired_negative and t.paired_negative not in ids:
            warns.append(f"{t.id}: paired_negative '{t.paired_negative}' が読み込んだタスクにありません")
        if "codex" in t.targets and "codex" in agents and any(g.type == "skill_used" for g in t.graders):
            warns.append(f"{t.id}: Codex のスキル検出は推定（SKILL.md を読むコマンドの検出）です。成果物グレーダーを主にしてください")
        if "codex" in t.targets and "codex" in agents and any(g.type == "hook_used" for g in t.graders):
            warns.append(f"{t.id}: Codex は hooks の実行を記録しないため、Codex の試行では hook_used を判定しません（not_run）")
        if "codex" in t.targets and "codex" in agents and any(g.type == "tool_used" and "truncated" in g.params for g in t.graders):
            warns.append(f"{t.id}: Codex はツール結果の切り詰めをほぼ記録しない（不明）ため、不明な呼び出しで結果が変わる "
                         "Codex の試行では tool_used の truncated を判定しません（not_run）")
        if "claude_code" in t.targets and "claude_code" in agents and not t.allow_tools:
            warns.append(f"{t.id}: allow_tools が空です。-p モードでは承認が必要なツール（Write/Edit/Bash 等）は拒否されます")
    warns += _coverage_warnings(tasks, profiles)
    warns += _problem_report_warnings(tasks, profiles)
    for p in profiles:
        if p.preflight:
            warns.append(f"{p.id}: preflight はホストで隔離なしに実行されます。自分たちで確認したコマンドだけを書いてください")
    for t in tasks:
        if t.preflight:
            warns.append(f"{t.id}: preflight はホストで隔離なしに実行されます。自分たちで確認したコマンドだけを書いてください")
    warns += _split_warnings(tasks)
    if not any(not p.install for p in profiles):
        warns.append("ハーネスなし（install が空）のベースラインプロファイルがありません。Δ の比較対象になります")
    for p in profiles:
        parts = _executable_parts(p)
        if parts:
            warns.append(f"{p.id}: 実行される部品 {parts} を含みます。利用者の権限で動き、sandbox はないため、"
                         "自分たちでレビュー済みの配布物だけを評価してください")
    return warns


def _problem_report_warnings(tasks: list[Task], profiles: list[Profile]) -> list[str]:
    """problem_report の報告の書き込みは通常のツール呼び出し（記録・過程の採点・漏洩検査から外さない）。on にすると
    過程の採点（tool_used の回数など）と漏洩検査の結果が変わりうるので、その組み合わせと、on・off の混在を警告する。"""
    on = [p for p in profiles if p.problem_report]
    if not on:
        return []
    warns = []
    for t in tasks:
        types = sorted({g.type for g in t.graders if g.kind == "process"})
        ids = [p.id for p in on if p.agent in t.targets]
        if types and ids:
            warns.append(f"{t.id}: problem_report が on のプロファイル {ids} では、報告の書き込みも通常のツール呼び出しとして"
                         f"過程の採点（{'/'.join(types)}）と漏洩検査に入ります（報告ファイルは直接は採点しませんが、書き込みの操作の回数・コマンドの本文は評価されます）")
    off = [p.id for p in profiles if not p.problem_report]
    if off:
        warns.append(f"problem_report が on のプロファイル {[p.id for p in on]} と off のプロファイル {off} が混ざっています。"
                     "報告の書き込みは過程の採点・漏洩検査に入るため、比べる腕は problem_report を同じ設定にしてください")
    return warns


def _coverage_warnings(tasks: list[Task], profiles: list[Profile]) -> list[str]:
    """プロファイルが掲げた部品を、どのタスクの coverage も見ていないときの警告。"""
    installed = {c for p in profiles for c in p.components}
    if not installed:
        return []
    covered = {c for t in tasks for c in t.coverage}
    return [f"コンポーネント '{c}' を対象にするタスクがありません（プロファイルの components。"
            "タスクに coverage を付けるか、使わない部品なら components から外してください）"
            for c in sorted(installed - covered)]


def _split_warnings(tasks: list[Task]) -> list[str]:
    warns: list[str] = []
    by_family: dict[str, set[str]] = {}
    for t in tasks:
        if t.split:
            by_family.setdefault(t.family, set()).add(t.split)
    for fam, splits in sorted(by_family.items()):
        if len(splits) > 1:
            warns.append(f"family '{fam}' が複数の分割 {sorted(splits)} にまたがります。似たタスクから答えが漏れるため、"
                         "分割はグループ単位にしてください")
    n_hold = sum(t.split == "holdout" for t in tasks)
    if 0 < n_hold < MIN_HOLDOUT_TASKS:
        warns.append(f"holdout のタスクが {n_hold} 件です（{MIN_HOLDOUT_TASKS} 件未満では promote の区間と検定がほぼ判定不能になります）")
    return warns


def split_mixing(tasks: list[Task]) -> str | None:
    """holdout のタスクと他のタスク（train・dev・分割なし）を 1 回の実行に混ぜていないか。混ぜていれば理由を返す。
    改善役に渡す結果フォルダに holdout のトランスクリプトが入らないよう、holdout は単独で実行する。"""
    hold = sorted(t.id for t in tasks if t.split == "holdout")
    other = sorted(t.id for t in tasks if t.split != "holdout")
    if hold and other:
        return (f"holdout のタスク {hold[:5]}{'…' if len(hold) > 5 else ''} と、それ以外のタスク {other[:5]}{'…' if len(other) > 5 else ''} を"
                "同じ実行に混ぜられません。holdout は --split holdout で単独に、holdout 専用の --out（毎回同じ場所）に実行してください"
                "（改善役に渡す結果に holdout のトランスクリプトを入れないため）")
    return None


_EXEC_CONFIG = {"settings.json", "settings.local.json", ".mcp.json", "mcp.json", "hooks.json", "config.toml"}
# CLI に hooks・MCP・プラグインを渡しうる引数（Claude Code の -c は --continue なので Codex だけ）
_EXEC_ARGS = {"claude_code": {"--mcp-config", "--settings", "--plugin-dir"}, "codex": {"-c", "--config"}}


def _executable_parts(p: Profile) -> list[str]:
    """プロファイルのうち、コマンドを実行させうるもの（install の run、hooks・MCP を定義しうる設定ファイル（コピー元・先の名前）、
    それらを渡す追加引数）。"""
    found = ["install の run"] if any("run" in s for s in p.install) else []
    for step in p.install:
        if "copy" not in step:
            continue
        src = Path(str(step["copy"]).replace("{profile_dir}", str(p.base_dir)).replace("{python}", sys.executable))
        src = src if src.is_absolute() else p.base_dir / src
        files = [src] if src.is_file() else (sorted(src.rglob("*")) if src.is_dir() else [])
        found += [f.name for f in files if f.name in _EXEC_CONFIG]
        dst = Path(str(step.get("to", ""))).name
        if dst in _EXEC_CONFIG:
            found.append(dst)
    found += [f"extra_args の {a}" for a in p.extra_args if a.split("=")[0] in _EXEC_ARGS[p.agent]]
    return list(dict.fromkeys(found))
