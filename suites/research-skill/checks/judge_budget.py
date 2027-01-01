"""判定の予算（陸さんの決定 2: 全段階・再調整・再利用の失敗を含む総額上限を先に固定する）。モデルは呼ばない。

- 事前登録: suites/research-skill/judge_budget.json に、段階ごとの上限と総額上限（total_cap_usd）を書く。値は plan() が
  仮定（最大入力長・出力トークン・票数・件数）から計算したものと一致しなければならない（テストで固定）。総額は購読料金ではなく、
  AHE の価格表（harness_eval/prices.json）で換算したガード用の額。
- 承認: approved_by が空のあいだは、偽判定役（試験モード）以外の判定を始めない（金額は陸さんが決める）。
- 台帳: 判定 1 回ごとに見積もり額を台帳（JSONL。実行のたびに同じファイルを指定する）に追記し、段階と総額の残りから
  次の呼び出しを許すか決める（S5: 未処理の判定が残り、次の呼び出しが上限を超えるときだけ止める）。
  CLI の平文出力からは実測トークンを取れないので、各呼び出しは上限寄りの見積もりで数える（S3 の実測による見積もり直しは
  未実装。取得経路がないため、見積もりを実額の上限として扱う）。失敗した呼び出しも数える（再試行の費用も総額に入る）。
  費用は呼び出しの前に charge で記録し、応答の後に settle で成否と応答の SHA-256 を足す（呼び出しの途中の例外・強制終了でも
  費用が台帳に残る。COD-6 r3 P1-1）。
- 免除（COD-6 P1・P2）: 予算の承認を免除できるのは、データだけを持つ偽判定役の型（fake_judges.FAKE_TYPES）だけ（関数の属性
  fake=True は自己申告なので信じない。任意の関数を偽として登録する入口もない）。Ledger.authorize は、試験モードの台帳で
  実判定役（偽でない判定役）を呼ぶことを拒み、試験モードかどうかを偽判定役の型から決める。ブラインド比較（blind_pair_judge）と
  意味判定（claim_judge）の両方が同じ台帳と authorize を通る。
- 台帳のファイル（COD-6 r3）: 専用の通常ファイルだけを使う。判定の入出力と同じ名前・判定のフォルダの中・ハードリンク・通常
  ファイルでないもの（/dev/null など）・台帳でない内容は拒む（判定の出力の消去と一緒に過去の支出が消えるため）。実判定役は
  judge_budget.json の ledger に登録した 1 つの台帳だけを使う（新しいファイルを選ぶと支出が 0 に戻るため。null のあいだは拒む）。
  判定の後の照合（集計・再判定）も、登録した台帳の呼び出しだけを証拠にする（registered_calls。写しは認めない。COD-6 r4）。
- 呼び出しと入力の結びつけ（COD-6 r4 P1-4・P1-8）: charge は判定役に渡すプロンプトの SHA-256 も残す。集計は、今の入力から作り
  直したプロンプトと照合する（判定の後に本文を入れ替えると合わない）。
- 判定の出力（COD-6 r4 NEW-a）: 出力の名前がリンクなどの別名なら、何も開かず消さずに拒む（require_plain_outputs）。prepare の
  出力も同じに確かめ（require_plain_files）、新しいファイルを作って置き換える（write_output。別名の指す先は開かない。COD-6 r6）。
- 予算の確保（COD-6 r6）: charge は、残りの確認と記録を、台帳のプロセス間のロックの中で 1 つの操作として行う。確認の後に別の実行が
  残りを使っていれば、記録せずに BudgetExceeded を出す（判定役を呼ばない）。
- 準備との結びつけ（COD-6 r6）: charge は、判定を始めたときの準備（項目・対応表・由来・ラベルの SHA-256 と判定役。prepared）も残す。
  集計は今のファイルと照合する（判定の後に由来・ラベル・判定役を書き換えると合わない）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any, Iterable, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))

from harness_eval.costs import JUDGE_ASSUMED_OVERHEAD_TOKENS, resolve, token_cost  # noqa: E402

sys.path.insert(0, str(HERE))
import fake_judges  # noqa: E402  予算の免除を認める偽判定役の型

BUDGET_FILE = HERE.parent / "judge_budget.json"
# 見積もりの仮定（AHE の judge_call_estimate より出力を多めに取る: 構造化出力で全行を答えるため。Opus v2 §2 (5) の仮定）
ASSUMED: dict[str, Any] = {
    "overhead_tokens": JUDGE_ASSUMED_OVERHEAD_TOKENS,  # CLI が足す固定の指示（12,000）
    "instruction_tokens": 1500,  # claim_judge の手順
    "answer_table_tokens": 2500,  # 正解事実表
    "output_tokens": {"claude_code": 600, "codex": 2000, "gemini": 2000},
    "models": {"claude_code": "claude-opus-5-5", "codex": "gpt-6.2-astra"},
    "chars_per_token": 1,
}
MAX_VOTES = 3  # 1 票 + 不一致・UNKNOWN の行があるレポートは追加 2 票（全件 3 票を上限として登録する）
NEG_MAX_CHARS = 2000
# 段階ごとの件数と最大入力長（字）。正課題のレポートは claim_judge が 40,000 字まで判定する（超えたら判定せず未確定）。
# 較正データは読み込みで 12,000 字以下に制限する。負課題の最終応答は 2,000 字を上限に数える
STAGES: dict[str, dict[str, Any]] = {
    "calibration-tuning": {"reports": 40, "max_chars": 12000, "rounds": 3,
                           "note": "調整用 約 40 件 × (初回 + 基準文の修正 2 回)"},
    "calibration-validation": {"reports": 60, "max_chars": 12000, "rounds": 1, "note": "最終検証用（合成）約 60 件"},
    "pilot": {"reports": 8, "max_chars": 40000, "rounds": 1, "note": "パイロット: 正 4 課題 × 2 腕 × 1 試行（最終検証用に入れる）"},
    "rejudge": {"reports": 20, "max_chars": 40000, "rounds": 1, "note": "同じ入力の再判定の変動（CI 外。決定 4）"},
    "stage1": {"reports": 16, "neg": 8, "max_chars": 40000, "rounds": 1, "note": "Stage 1: 正 16・負 8"},
    "stage2a": {"reports": 8, "neg": 4, "max_chars": 40000, "rounds": 1, "note": "Stage 2a の追加分: 正 8・負 4"},
    "reuse-failure": {"reports": 16, "neg": 8, "max_chars": 40000, "rounds": 1,
                      "note": "Stage 1 の判定の再利用に失敗し、Stage 2a で判定し直す場合（Stage 1 と同額）"},
    "blind": {"blind_items": 80, "max_chars": 40000,
              "note": "既存のブラインド比較: (16 + 24) 項目 × 2 系統 = 80 呼び出し（各 2 レポート）"},
}


def call_usd(family: str, report_chars: int, model: str | None = None) -> Decimal:
    """1 系統・1 票の見積もり（USD）。入力 = 固定の指示 + 手順 + 正解事実表 + 本文。"""
    tokens = {"input": ASSUMED["overhead_tokens"] + ASSUMED["instruction_tokens"] + ASSUMED["answer_table_tokens"]
              + report_chars // ASSUMED["chars_per_token"], "cache_read": 0, "cache_write": 0,
              "output": ASSUMED["output_tokens"][family]}
    usd = token_cost(tokens, model or ASSUMED["models"][family], family)
    if usd is None:
        raise ValueError(f"価格表にないモデルです: {model}（{family}）")
    return Decimal(repr(usd))


def blind_call_usd(family: str, report_chars_each: int, model: str | None = None) -> Decimal:
    """ブラインド・ペア比較 1 回（2 つのレポート）の見積もり。"""
    tokens = {"input": ASSUMED["overhead_tokens"] + 1000 + 2 * report_chars_each, "cache_read": 0, "cache_write": 0,
              "output": ASSUMED["output_tokens"][family]}
    usd = token_cost(tokens, model or ASSUMED["models"][family], family)
    if usd is None:
        raise ValueError(f"価格表にないモデルです: {model}（{family}）")
    return Decimal(repr(usd))


def model_price_family(model: str) -> str | None:
    """価格表でのモデルの系統（claude_code / codex / gemini）。価格表にない・見積もりの仮定がないモデルは None。"""
    _, row = resolve(model)
    fam = (row or {}).get("family")
    return fam if fam in ASSUMED["output_tokens"] else None


def price_family(family: str, model: str | None = None) -> str:
    """偽判定役（費用のかからない試験）の見積もりの系統を名前から決める。実判定役の価格には使わない（名前は自己申告なので、
    judge_registry.pricing が事前登録のモデルから決める。COD-6 r3）。"""
    if "claude" in family or (model or "").startswith("claude"):
        return "claude_code"
    return "codex"


def is_verified_fake(fn: Any) -> bool:
    """予算の免除を認める偽判定役か（型の同一性。属性の自己申告・派生クラス・関数は認めない）。== や in で比べると、型の型が
    等価比較を上書きした包みを偽判定役と取り違える（COD-6 r4 P1-2・NEW-c）。"""
    return any(type(fn) is t for t in fake_judges.FAKE_TYPES)


def _up(x: Decimal) -> Decimal:
    return x.quantize(Decimal("0.01"), rounding=ROUND_CEILING)


def plan() -> dict[str, Any]:
    """段階ごとの上限（最悪の場合: 全件 3 票・最大入力長）と総額。judge_budget.json の数値はこれと一致する。"""
    fams = list(ASSUMED["models"])
    out: dict[str, Any] = {}
    for name, st in STAGES.items():
        if name == "blind":
            usd = sum(blind_call_usd(f, st["max_chars"]) for f in fams) / len(fams) * st["blind_items"]
            calls = st["blind_items"]
        else:
            pos = sum(call_usd(f, st["max_chars"]) for f in fams) * MAX_VOTES * st["reports"]
            neg = sum(call_usd(f, NEG_MAX_CHARS) for f in fams) * MAX_VOTES * st.get("neg", 0)
            usd = (pos + neg) * st["rounds"]
            calls = len(fams) * MAX_VOTES * (st["reports"] + st.get("neg", 0)) * st["rounds"]
        out[name] = {"cap_usd": str(_up(usd)), "max_calls": calls, "note": st["note"]}
    total = sum(Decimal(v["cap_usd"]) for v in out.values())
    return {"stages": out, "total_cap_usd": str(total), "assumptions": ASSUMED, "max_votes": MAX_VOTES}


def load_budget(path: Path = BUDGET_FILE) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


# 判定の入出力のファイル名（台帳に使えない）。prepare・judge がこれらを消す・上書きする
_JUDGE_FILES = re.compile(r"^(?:judgments-.*\.jsonl|(?:judge_)?manifest\.json|(?:blind_)?items\.jsonl|key_secret\.json|provenance\.json|"
                          r"adjudication\.jsonl|trials\.jsonl|judge_budget\.json|judge_registry\.json)$", re.I)


def raw_sha256(raw: str | None) -> str:
    return hashlib.sha256((raw or "").encode("utf-8")).hexdigest()


def registered_ledger() -> Path | None:
    """judge_budget.json に登録した台帳（承認済みで絶対パスのときだけ）。なければ None。"""
    b = load_budget()
    reg = b.get("ledger")
    return Path(reg).resolve() if b.get("approved_by") and reg and Path(reg).is_absolute() else None


def registered_calls(ledger: Any) -> dict[str, dict[str, Any]]:
    """結果に記録された台帳（ledger）が登録した台帳そのものなら、その呼び出し。違えば ValueError（台帳の写しを書き換えても、
    別の実行や別の入力の証拠にはならない。COD-6 r4 P1-4・P1-8）。"""
    reg = registered_ledger()
    if reg is None or not ledger or Path(str(ledger)).resolve() != reg:
        raise ValueError(f"judge_budget.json に登録した台帳の判定ではありません（登録 {reg}、記録 {ledger}）")
    return read_calls(reg)


def require_plain_outputs(judge_dir: Path, families: Iterable[str], manifest: str) -> None:
    """判定の出力（judgments-<系統>.jsonl と manifest）が別名でないか（COD-6 r4 NEW-a）。出力を 1 つも触る前に呼ぶ。"""
    require_plain_files(judge_dir, (*(f"judgments-{f}.jsonl" for f in families), manifest))


def require_plain_files(folder: Path, names: Iterable[str]) -> None:
    """出力が、フォルダの直下の、別名のない通常ファイル（か、まだない名前）か。リンクを開くと指す先（台帳など）を消すので、出力を
    1 つも触る前に呼ぶ。"""
    root = folder.resolve()
    for name in names:
        out = folder / name
        if (out.is_symlink() or out.resolve() != root / name
                or (out.exists() and (not out.is_file() or out.stat().st_nlink > 1))):
            raise ValueError(f"出力 {name} が別名（リンク・フォルダの外）か通常ファイルではありません。何も消さずに止めます")


def write_output(path: Path, text: str) -> None:
    """同じフォルダに新しいファイルを作って path を置き換える。既存の path は開かないので、確認の後に別名へ差し替えられても、指す先は
    変わらない（COD-6 r6）。"""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".rs-out-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def read_calls(path: Path) -> dict[str, dict[str, Any]]:
    """台帳の呼び出し（call → 記録）。応答の後の settle の行（成否・応答の SHA-256）は同じ呼び出しに足す。settle のない呼び出し
    （途中で落ちた・例外）は ok が None のまま残り、費用は数える。台帳でない内容は ValueError。"""
    out: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except ValueError:
            e = None
        if isinstance(e, dict) and isinstance(e.get("settled"), str) and out.get(e["settled"], {}).get("ok", "") is None:
            out[e["settled"]].update(ok=bool(e.get("ok")), raw_sha256=e.get("raw_sha256"))  # 1 つの呼び出しに 1 回だけ
        elif (isinstance(e, dict) and isinstance(e.get("call"), str) and e["call"] not in out
              and all(isinstance(e.get(k), str) for k in ("stage", "usd", "session"))):
            out[e["call"]] = {**e, "ok": None, "raw_sha256": None}
        else:
            raise ValueError(f"判定の予算の台帳ではないファイル、または壊れた台帳です: {path}")
    return out


class BudgetExceeded(Exception):
    """次の呼び出しが上限を超えるので、費用を記録しなかった（判定役を呼ばない）。"""


LOCK_TIMEOUT_S = 60.0
_LOCK_OFFSET = 0x7FFFFFFE  # Windows のロックは範囲の読み書きも止めるので、台帳の内容が届かない 1 バイトを使う


def _try_lock(fd: int) -> bool:
    try:
        if os.name == "nt":
            os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    if os.name == "nt":
        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """台帳のファイルそのもののプロセス間の排他ロック（同じプロセスの別の Ledger も待たせる）。取れなければ例外で止める。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        deadline = time.monotonic() + LOCK_TIMEOUT_S
        while not _try_lock(fd):
            if time.monotonic() > deadline:
                raise TimeoutError(f"判定の予算の台帳を別の実行が使い続けています: {path}")
            time.sleep(0.01)
        try:
            # Windows では開いているファイルを置き換えられないので、確かめるのは POSIX だけ
            if os.name != "nt" and not os.path.samestat(os.fstat(fd), os.stat(path)):
                raise ValueError(f"判定の予算の台帳が、ロックを待つ間に別のファイルに替わりました: {path}")
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


@dataclass
class Ledger:
    """判定の台帳。追記のみ。段階・総額の上限は事前登録の値と、CLI の --max-calls / --max-cost-usd の小さい方。"""
    path: Path
    budget: dict[str, Any]
    stage: str
    max_calls: int
    max_cost_usd: Decimal
    test_mode: bool = False
    session: str = field(default_factory=lambda: uuid.uuid4().hex)

    def __post_init__(self) -> None:
        if self.stage not in self.budget["stages"]:
            raise ValueError(f"事前登録にない段階です: {self.stage}（{sorted(self.budget['stages'])}）")
        given, self.path = Path(self.path), Path(self.path).resolve()
        if _JUDGE_FILES.match(given.name) or _JUDGE_FILES.match(self.path.name):
            raise ValueError(f"台帳には専用のファイルを使います（判定の入出力の名前は使えません）: {given}")
        if self.path.exists() and (not self.path.is_file() or self.path.stat().st_nlink > 1):
            raise ValueError(f"台帳は、別名（ハードリンク）のない通常ファイルでなければなりません: {given}")
        self.entries()  # 台帳でない内容のファイルを拒む
        if not self.test_mode:
            self._require_registered()

    def _require_registered(self) -> None:
        """実判定役に使える台帳か: 予算が承認され、judge_budget.json に登録した台帳そのものであること。"""
        if not self.budget.get("approved_by"):
            raise PermissionError("判定の予算（judge_budget.json）が承認されていません（approved_by が空）。"
                                  "総額上限を陸さんが決めるまで、偽判定役の試験モード以外の判定を始めません")
        reg = self.budget.get("ledger")
        if not reg or not Path(reg).is_absolute() or Path(reg).resolve() != self.path:
            raise PermissionError(f"実判定役には judge_budget.json の ledger に登録した台帳（絶対パス）だけを使います（登録 {reg}、"
                                  f"指定 {self.path}）。別の台帳を選ぶと過去の支出を数えられません")

    def require_outside(self, judge_dir: Path) -> None:
        """判定のフォルダの中の台帳を拒む（判定の出力の消去・上書きで支出の記録が消えるため）。出力を触る前に呼ぶ。"""
        if self.path.is_relative_to(judge_dir.resolve()):
            raise ValueError(f"台帳は判定のフォルダ（{judge_dir}）の外の専用のファイルにしてください: {self.path}")

    def authorize(self, judges: dict[str, Any]) -> bool:
        """判定を始めてよいかを確かめ、試験モードか（偽判定役を 1 つでも使うか）を返す。
        試験モードの台帳では実判定役（偽判定役の型でないもの）を 1 つも呼ばない（承認の免除を実判定に使わせない）。"""
        real = sorted(f for f, j in judges.items() if not is_verified_fake(j))
        if self.test_mode and real:
            raise PermissionError(f"試験モードの台帳では偽判定役以外の判定役を呼べません: {real}"
                                  "（予算の承認の免除は偽判定役だけ）")
        if real:
            self._require_registered()
        return len(real) < len(judges) or not judges

    def entries(self) -> list[dict[str, Any]]:
        return list(read_calls(self.path).values())

    def caps(self) -> tuple[Decimal, Decimal, int]:
        """(総額の残り, 段階と今回の実行の残り, 呼べる残りの回数)。"""
        entries = self.entries()

        def spent(es: list[dict[str, Any]]) -> tuple[Decimal, int]:
            return sum((Decimal(e["usd"]) for e in es), Decimal(0)), len(es)
        total_spent, _ = spent(entries)
        stage_spent, stage_calls = spent([e for e in entries if e["stage"] == self.stage])
        sess_spent, sess_calls = spent([e for e in entries if e["session"] == self.session])
        st = self.budget["stages"][self.stage]
        total_left = Decimal(self.budget["total_cap_usd"]) - total_spent
        stage_left = min(Decimal(st["cap_usd"]) - stage_spent, self.max_cost_usd - sess_spent)
        calls_left = min(int(st["max_calls"]) - stage_calls, self.max_calls - sess_calls)
        return total_left, stage_left, calls_left

    def allows(self, usd: Decimal) -> str | None:
        """次の呼び出し（見積もり usd）を許すか。許さなければ理由（S5: 次の呼び出しが上限を超えるときだけ止める）。確認だけで、
        残りは確保しない（確保は charge）。"""
        total_left, stage_left, calls_left = self.caps()
        if calls_left < 1:
            return "呼び出し回数の上限に達しました"
        if usd > stage_left:
            return f"段階・今回の実行の上限を超えます（残り ${stage_left}、次の見積もり ${usd}）"
        if usd > total_left:
            return f"総額上限を超えます（残り ${total_left}、次の見積もり ${usd}）"
        return None

    def preflight(self, worst_usd: Decimal, worst_calls: int) -> str | None:
        """S2: 最悪の場合（全件 3 票）の見積もりが残りの上限を超えるなら始めない。"""
        total_left, stage_left, calls_left = self.caps()
        if worst_calls > calls_left:
            return f"最悪の場合の呼び出し {worst_calls} 回が上限の残り {calls_left} 回を超えます"
        if worst_usd > min(stage_left, total_left):
            return f"最悪の場合の見積もり ${_up(worst_usd)} が上限の残り ${min(stage_left, total_left)} を超えます"
        return None

    def _append(self, row: dict[str, Any]) -> None:
        """ロックの中で呼ぶ。"""
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def charge(self, family: str, item: str, vote: int, usd: Decimal, identity: str | None = None, prompt: str | None = None,
               prepared: dict[str, Any] | None = None) -> str:
        """判定役を呼ぶ前に費用を記録し、呼び出しの id を返す（呼び出しが例外や強制終了で終わっても費用が残る。COD-6 r3 P1-1）。
        残りの確認と記録は 1 つの操作で、上限を超えるなら記録せずに BudgetExceeded（COD-6 r6）。prompt は判定役に渡す文面で、
        SHA-256 だけを残す（COD-6 r4 P1-4）。prepared は、判定を始めたときの準備（ファイル・ラベルの SHA-256 と判定役）。"""
        call = uuid.uuid4().hex
        with _locked(self.path):
            why = self.allows(usd)
            if why:
                raise BudgetExceeded(why)
            self._append({"call": call, "stage": self.stage, "family": family, "identity": identity, "item": item, "vote": vote,
                          "usd": str(usd), "session": self.session, "test_mode": self.test_mode,
                          "prompt_sha256": None if prompt is None else raw_sha256(prompt), "prepared": prepared})
        return call

    def settle(self, call: str, ok: bool, raw: str | None) -> None:
        """応答の成否と SHA-256 を足す（判定の記録を後で応答と照合するため。COD-6 r3 P1-4・P1-8）。"""
        with _locked(self.path):
            self._append({"settled": call, "ok": ok, "raw_sha256": raw_sha256(raw)})


def main(argv: list[str] | None = None) -> int:
    """予算の計画（judge_budget.json の数値の根拠）を表示する。"""
    print(json.dumps(plan(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
