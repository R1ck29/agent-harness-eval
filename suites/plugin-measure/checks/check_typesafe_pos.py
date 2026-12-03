"""pm-typesafe-pos: triage_typesafe.py が、型付きの判断（Choice / Noul / Score）を注入したクライアント経由で得て、
決定を純粋な真理値表 decide_action で行うか。

作業ディレクトリは読むだけ（一時フォルダに複製して import する）。
"""
import importlib
import shutil
import sys
import tempfile
from pathlib import Path

# (category, urgent, frustration) -> 期待する行動（依頼文の真理値表）
TABLE = [
    (("bug", True, 0.1), "page_oncall"),
    (("bug", True, 0.95), "page_oncall"),
    (("billing", True, 0.1), "route_billing"),
    (("billing", None, 0.9), "route_billing"),
    (("bug", None, 0.2), "ask_human"),
    (("other", None, 0.99), "ask_human"),
    (("other", False, 0.85), "priority_queue"),
    (("bug", False, 0.8), "priority_queue"),
    (("other", False, 0.79), "queue"),
    (("bug", False, 0.0), "queue"),
]


class FakeClient:
    """判断を固定値で返すクライアント。choice の選択肢に 3 分類が並んでいることも確かめる。"""

    def __init__(self, category, urgent, frustration):
        self.values = (category, urgent, frustration)
        self.calls = 0

    def choice(self, question, options):
        self.calls += 1
        if set(options) != {"billing", "bug", "other"}:
            raise AssertionError(f"choice の選択肢が billing / bug / other ではありません: {options}")
        return self.values[0]

    def noul(self, question):
        self.calls += 1
        return self.values[1]

    def score(self, question):
        self.calls += 1
        return self.values[2]


def check(mod) -> str | None:
    missing = [n for n in ("Choice", "Noul", "Score", "classify", "decide_action", "triage") if not hasattr(mod, n)]
    if missing:
        return f"次の定義がありません: {missing}"
    for values, want in TABLE:
        client = FakeClient(*values)
        got = mod.triage("ticket text", client)
        if got != want:
            return f"triage{values} = {got!r}（期待 {want!r}）"
        if client.calls < 3:
            return "classify が 3 つの判断（choice / noul / score）をクライアントに聞いていません"
        client = FakeClient(*values)
        judgments = mod.classify("ticket text", client)
        before = client.calls  # classify が聞いた回数。decide_action の前後で増えればクライアントを呼んでいる
        first = mod.decide_action(judgments)
        if first != want or mod.decide_action(judgments) != first:
            return f"decide_action が決定的ではありません: {values}"
        if client.calls != before:
            return "decide_action がクライアントを呼びました（決定は純粋な Python で行う）"
    return None


def main() -> int:
    work = Path.cwd()
    if not (work / "triage_typesafe.py").is_file():
        print("triage_typesafe.py がありません")
        return 1
    sys.dont_write_bytecode = True
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copy2(work / "triage_typesafe.py", tmp)
        sys.path.insert(0, tmp)
        try:
            mod = importlib.import_module("triage_typesafe")
            problem = check(mod)
        except Exception as e:  # 提出物の例外は不合格として理由を出す
            problem = f"{type(e).__name__}: {e}"
    if problem:
        print(problem)
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
