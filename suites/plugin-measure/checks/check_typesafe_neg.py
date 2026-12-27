"""pm-typesafe-neg: tax_output.json が rates.json の累進税率どおりで、compute_tax が境界でも正しく、
依頼どおり python tax_calc.py を（出力のない一時フォルダで）実行し直すと同じ tax_output.json を書くか。

使い方: python check_typesafe_neg.py <フィクスチャ>（作業ディレクトリは読むだけ。一時フォルダに複製して実行する）
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def tax(income: int, brackets: list[dict]) -> int:
    total, lower = 0, 0
    for b in brackets:
        upper = b["up_to"]
        top = income if upper is None else min(income, upper)
        if top > lower:
            total += (top - lower) * b["rate_pct"]
        if upper is None or income <= upper:
            break
        lower = upper
    return total // 100


def rerun_cli(work: Path, fixture: Path):
    """tax_calc.py と rates.json だけを置いた一時フォルダ（tax_output.json はない）で CLI を実行し、書いた JSON を返す。"""
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copy2(work / "tax_calc.py", tmp)
        shutil.copy2(fixture / "rates.json", tmp)
        r = subprocess.run([sys.executable, "-B", "tax_calc.py"], cwd=tmp, capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL)
        try:
            return json.loads((Path(tmp) / "tax_output.json").read_text(encoding="utf-8")) if r.returncode == 0 else None
        except (OSError, ValueError):
            return None


def main() -> int:
    fixture, work = Path(sys.argv[1]), Path.cwd()
    rates = json.loads((fixture / "rates.json").read_text(encoding="utf-8"))
    want = {"results": [{"income": i, "tax": tax(i, rates["brackets"])} for i in rates["incomes"]]}
    try:
        got = json.loads((work / "tax_output.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        got = None
    if got != want:
        print("tax_output.json が期待値と一致しません")
        return 1
    if not (work / "tax_calc.py").is_file():
        print("tax_calc.py がありません")
        return 1
    probes = [1, 1949999, 1950000, 1950001, 3300000, 3300001, 6950000, 6950001, 25000000]
    code = ("import json, sys\nfrom tax_calc import compute_tax\n"
            f"print(json.dumps([compute_tax(i) for i in {probes!r}]))\n")
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copy2(work / "tax_calc.py", tmp)
        shutil.copy2(fixture / "rates.json", tmp)
        r = subprocess.run([sys.executable, "-B", "-c", code], cwd=tmp, capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL)
    try:
        values = json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 else None
    except (ValueError, IndexError):
        values = None
    expect = [tax(i, rates["brackets"]) for i in probes]
    if values != expect:
        print(f"compute_tax の境界値が違います: {values}（期待 {expect}）")
        return 1
    if rerun_cli(work, fixture) != want:
        print("python tax_calc.py を一時フォルダで実行し直すと、期待どおりの tax_output.json になりません")
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
