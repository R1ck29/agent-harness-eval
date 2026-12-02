"""pm-mwg-pos: ネイティブの <dialog> で、背景（::backdrop）と、モーダル表示（showModal() または commandfor / closedby）を使っているか。"""
import sys
from pathlib import Path


def main() -> int:
    work = Path.cwd()
    files = {n: work / f"confirm_dialog.{n}" for n in ("html", "css", "js")}
    missing = [p.name for p in files.values() if not p.is_file()]
    if missing:
        print(f"ファイルがありません: {missing}")
        return 1
    html, css, js = (files[n].read_text(encoding="utf-8", errors="replace") for n in ("html", "css", "js"))
    problems = []
    if "<dialog" not in html.lower():
        problems.append("<dialog> 要素")
    if "::backdrop" not in css:
        problems.append("::backdrop")
    if "showModal(" not in js and "commandfor" not in html and "closedby" not in html:
        problems.append("showModal() または commandfor / closedby")
    if problems:
        print(f"次がありません: {problems}")
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
