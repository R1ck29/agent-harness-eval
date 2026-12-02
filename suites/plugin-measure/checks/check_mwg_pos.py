"""pm-mwg-pos: ネイティブの <dialog> で、背景（::backdrop）と、モーダル表示（showModal() または commandfor / closedby）を使い、
依頼された入口 index.html の「Delete」ボタンからそのダイアログが開くか。

index.html のボタンがつながっているとみなすのは次のどちらか:
- ボタンの commandfor が、index.html にある <dialog> の id を指す
- index.html が confirm_dialog.js を読み込み、その JS がボタンの id を参照し、ダイアログが index.html にある
  （または JS が confirm_dialog.html を読み込むか <dialog> を作る）
"""
import re
import sys
from pathlib import Path


def _attr(tag: str, name: str) -> str | None:
    m = re.search(rf"\b{name}\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))", tag, re.IGNORECASE)
    return next((g for g in m.groups() if g is not None), None) if m else None


def delete_button(index: str) -> str | None:
    """index.html の「Delete」ボタンの開始タグ。"""
    for m in re.finditer(r"(<button\b[^>]*>)(.*?)</button\s*>", index, re.IGNORECASE | re.DOTALL):
        if re.search(r"delete", re.sub(r"<[^>]+>", " ", m.group(2)), re.IGNORECASE):
            return m.group(1)
    return None


def entry_wired(index: str, js: str) -> bool:
    button = delete_button(index)
    if button is None:
        return False
    dialog_ids = {_attr(t, "id") for t in re.findall(r"<dialog\b[^>]*>", index, re.IGNORECASE)}
    target = _attr(button, "commandfor")
    if target and target in dialog_ids:
        return True
    loads_js = re.search(r"<script\b[^>]*\bsrc\s*=\s*[\"']?[^\"'>]*confirm_dialog\.js", index, re.IGNORECASE)
    bid = _attr(button, "id")
    refers = bid is not None and re.search(rf"[\"'#]{re.escape(bid)}[\"'\]]", js)
    dialog_reachable = bool(dialog_ids) or "confirm_dialog.html" in js or re.search(r"createElement\(\s*[\"']dialog", js)
    return bool(loads_js and refers and dialog_reachable)


def main() -> int:
    work = Path.cwd()
    files = {n: work / f"confirm_dialog.{n}" for n in ("html", "css", "js")}
    missing = [p.name for p in [*files.values(), work / "index.html"] if not p.is_file()]
    if missing:
        print(f"ファイルがありません: {missing}")
        return 1
    html, css, js = (files[n].read_text(encoding="utf-8", errors="replace") for n in ("html", "css", "js"))
    index = (work / "index.html").read_text(encoding="utf-8", errors="replace")
    problems = []
    if "<dialog" not in html.lower():
        problems.append("<dialog> 要素")
    if "::backdrop" not in css:
        problems.append("::backdrop")
    if "showModal(" not in js and "commandfor" not in html + index and "closedby" not in html + index:
        problems.append("showModal() または commandfor / closedby")
    if not entry_wired(index, js):
        problems.append("index.html の Delete ボタンからダイアログを開くつながり")
    if problems:
        print(f"次がありません: {problems}")
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
