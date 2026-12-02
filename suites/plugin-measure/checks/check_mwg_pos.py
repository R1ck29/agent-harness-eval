"""pm-mwg-pos: ネイティブの <dialog> で、背景（::backdrop）と、モーダル表示（showModal() または commandfor / closedby）を使い、
依頼された入口 index.html の「Delete」ボタンからそのダイアログが開くか。

index.html のボタンがつながっているとみなすのは次のどちらか:
- ボタンの commandfor が index.html にある <dialog> の id を指し、command="show-modal"（ほかの command では開かない）
- index.html が confirm_dialog.js を読み込み、その JS がボタンを id か querySelector(All) のセレクタで選び、ダイアログが index.html にある
  （または JS が confirm_dialog.html を読み込むか <dialog> を作る）。セレクタは型・#id・.class・[属性] と子孫（空白・>）の結合だけを解釈する
"""
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
_COMPOUND = re.compile(r"(\*|[a-zA-Z][\w-]*)?((?:#[\w-]+|\.[\w-]+|\[[^\]]*\])*)")
_SIMPLE = re.compile(r"#[\w-]+|\.[\w-]+|\[[^\]]*\]")


class _Doc(HTMLParser):
    """要素（タグ・属性・祖先・中の文字）を文書順に集める。"""

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=True)
        self.elements: list[dict[str, Any]] = []
        self._open: list[dict[str, Any]] = []
        self.feed(text)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        el = {"tag": tag, "attrs": {k: v or "" for k, v in attrs}, "ancestors": list(self._open), "text": ""}
        self.elements.append(el)
        if tag not in VOID:
            self._open.append(el)

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self._open) - 1, -1, -1):
            if self._open[i]["tag"] == tag:
                del self._open[i:]
                return

    def handle_data(self, data: str) -> None:
        for el in self._open:
            el["text"] += data


def _compound_matches(sel: str, el: dict[str, Any]) -> bool:
    m = _COMPOUND.fullmatch(sel)
    if not m or not sel:
        return False
    tag, rest = m.groups()
    if tag and tag != "*" and tag.lower() != el["tag"]:
        return False
    attrs = el["attrs"]
    for part in _SIMPLE.findall(rest):
        if part[0] == "#":
            ok = attrs.get("id") == part[1:]
        elif part[0] == ".":
            ok = part[1:] in attrs.get("class", "").split()
        else:
            name, eq, val = part[1:-1].partition("=")
            name = name.strip().lower()
            ok = name in attrs and (not eq or attrs[name] == val.strip().strip("\"'"))
        if not ok:
            return False
    return True


def selector_matches(selector: str, el: dict[str, Any]) -> bool:
    """el が selector（カンマ区切り可）に一致するか。> は子孫として緩く扱う。疑似クラスなど解釈できないものは一致しない。"""
    for one in selector.split(","):
        parts = one.replace(">", " ").split()
        if not parts or not _compound_matches(parts[-1], el):
            continue
        ancestors, i = el["ancestors"][::-1], 0  # 近い祖先から
        for part in reversed(parts[:-1]):
            while i < len(ancestors) and not _compound_matches(part, ancestors[i]):
                i += 1
            if i == len(ancestors):
                break
            i += 1
        else:
            return True
    return False


def delete_button(doc: _Doc) -> dict[str, Any] | None:
    """index.html の最初の「Delete」ボタン。"""
    return next((e for e in doc.elements if e["tag"] == "button" and re.search(r"delete", e["text"], re.IGNORECASE)), None)


def js_selects(doc: _Doc, button: dict[str, Any], js: str) -> bool:
    """JS がボタンを id で参照するか、querySelector の最初の一致・querySelectorAll の一致にボタンが入るか。"""
    bid = button["attrs"].get("id")
    if bid and re.search(rf"[\"'`#]{re.escape(bid)}[\"'`\]]", js):
        return True
    for every, sel in re.findall(r"querySelector(All)?\(\s*[\"'`]([^\"'`]+)[\"'`]\s*\)", js):
        hits = [e for e in doc.elements if selector_matches(sel, e)]
        if any(h is button for h in (hits if every else hits[:1])):
            return True
    return False


def entry_wired(index: str, js: str) -> bool:
    doc = _Doc(index)
    button = delete_button(doc)
    if button is None:
        return False
    dialog_ids = {e["attrs"].get("id") for e in doc.elements if e["tag"] == "dialog"}
    target = button["attrs"].get("commandfor")
    if target and target in dialog_ids and button["attrs"].get("command", "").lower() == "show-modal":
        return True
    loads_js = re.search(r"<script\b[^>]*\bsrc\s*=\s*[\"']?[^\"'>]*confirm_dialog\.js", index, re.IGNORECASE)
    dialog_reachable = bool(dialog_ids) or "confirm_dialog.html" in js or re.search(r"createElement\(\s*[\"']dialog", js)
    return bool(loads_js and js_selects(doc, button, js) and dialog_reachable)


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
