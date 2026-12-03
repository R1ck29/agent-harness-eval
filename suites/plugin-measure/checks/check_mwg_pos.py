"""pm-mwg-pos: signup.html が依頼文の 1〜7 を満たすか。標準ライブラリの html.parser で要素の木を作り、要素と属性を直接見る
（ブラウザも JS・CSS の動作の再現も使わない。HTML のコメントと <template> の中身は数えない）。

1. 文字が「Newsletter」の <h1> がちょうど 1 つ
2. メール欄・名前欄が同じ <form> の中にあり、その <form> が <main> の中にある（送信ボタンは 5 で同じ <form> の中を見る）
3. name="email" の <input> が 1 つで type="email"・autocomplete="email"・required。name="name" の <input> が 1 つで
   type は省略か text（空の値は text と同じ）・autocomplete="name"・required。type の値は列挙属性として ASCII の大文字小文字だけを
   区別せず、前後の空白は除かない（type=" email " は email ではない）。autocomplete は空白区切りの語の列として見て、語が 1 つだけ
4. 各欄に <label> が関連付いている（for が id を指すか、for のない <label> の最初のラベル付け可能な子孫）。
   ラベルの文字（空白をまとめて前後を除く）は「Email」「Name」。ラベルとその祖先に hidden 属性がない
5. その <form> の中に type="submit"（3 の type と同じ比べ方）で文字が「Subscribe」の <button> がある
6. 2 の <form> の method が post（3 の type と同じ比べ方。method="POST" も可、method=" post " は不可）
7. JavaScript を使わない: <script> 要素も、on で始まる属性（onclick・oninput などのイベントハンドラ）もどこにもない
   （<template> の中も含む）。作業ディレクトリのファイルは signup.html だけ（ほかのファイルを作らない・消さない）

木の作り方は HTML の解析規則の一部だけを使う（void 要素は閉じない、終了タグは開いている同名の要素まで閉じる、
属性の重複は最初の値、svg / math の中の <x/> は閉じる）。上の判定に使う祖先・子孫の関係はこれで決まる。

使い方: python check_mwg_pos.py <フィクスチャ>（作業ディレクトリで実行。読むだけ）
"""
from __future__ import annotations

import re
import sys
from html.parser import HTMLParser
from pathlib import Path

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
LABELABLE = {"button", "input", "meter", "output", "progress", "select", "textarea"}
MAX_BYTES = 1_000_000


class Node:
    def __init__(self, tag: str, attrs: dict[str, str], parent: Node | None) -> None:
        self.tag, self.attrs, self.parent = tag, attrs, parent
        self.children: list[Node | str] = []

    def ancestors(self):
        n = self.parent
        while n is not None:
            yield n
            n = n.parent

    def elements(self):
        """子孫の要素（文書順）。<template> の中身は描画されないので入らない。"""
        for c in self.children:
            if isinstance(c, Node) and c.tag != "template":
                yield c
                yield from c.elements()

    def text(self) -> str:
        """文字の内容（空白をまとめ、前後を除く）。<script> / <style> / <template> の中は入らない。"""
        parts: list[str] = []

        def walk(n: Node) -> None:
            for c in n.children:
                if isinstance(c, str):
                    parts.append(c)
                elif c.tag not in ("script", "style", "template"):
                    walk(c)
        walk(self)
        return " ".join("".join(parts).split())

    def hidden(self) -> bool:
        return "hidden" in self.attrs or any("hidden" in a.attrs for a in self.ancestors())


class Tree(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#document", {}, None)
        self.stack = [self.root]
        self.scripts = 0
        self.handlers: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {k: v or "" for k, v in reversed(attrs)}  # 重複した属性は最初の値
        # JavaScript の有無は <template> の中も含めて見る（木の外でも数える）
        self.scripts += tag == "script"
        self.handlers += [k for k in values if k.startswith("on")]
        node = Node(tag, values, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in VOID and any(n.tag in ("svg", "math") for n in self.stack[1:]):
            self.stack.pop()  # 外来の要素（svg / math）の中だけ <x/> で閉じる。HTML の <div/> は閉じない

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data: str) -> None:
        self.stack[-1].children.append(data)


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _attr(n: Node, name: str) -> str | None:
    """列挙属性の値: ASCII の大文字小文字だけを区別しない。前後の空白は除かない（" email " は無効な値）。"""
    v = n.attrs.get(name)
    return None if v is None else v.translate(_ASCII_LOWER)


def _tokens(n: Node, name: str) -> list[str] | None:
    """空白区切りの語の列の属性（autocomplete）: ASCII の空白で区切り、ASCII の大文字小文字を区別しない。"""
    v = n.attrs.get(name)
    return None if v is None else [t for t in re.split(r"[\t\n\f\r ]+", v.translate(_ASCII_LOWER)) if t]


def labeled_control(label: Node, by_id: dict[str, Node]) -> Node | None:
    def labelable(e: Node) -> bool:  # type="hidden" の input はラベル付けできない（HTML の規則）
        return e.tag in LABELABLE and not (e.tag == "input" and _attr(e, "type") == "hidden")
    if "for" in label.attrs:
        target = by_id.get(label.attrs["for"])
        return target if target is not None and labelable(target) else None
    return next((e for e in label.elements() if labelable(e)), None)


def parse(doc: str) -> Tree:
    tree = Tree()
    tree.feed(doc)
    tree.close()
    return tree


def problems(doc: str) -> list[str]:
    tree = parse(doc)
    els = list(tree.root.elements())
    by_id: dict[str, Node] = {}
    for e in els:
        if "id" in e.attrs:
            by_id.setdefault(e.attrs["id"], e)
    out: list[str] = []

    h1 = [e for e in els if e.tag == "h1"]
    if len(h1) != 1 or h1[0].text() != "Newsletter":
        out.append(f"1. 文字が「Newsletter」の <h1> が 1 つではありません（<h1> は {len(h1)} 個）")

    inputs = {k: [e for e in els if e.tag == "input" and e.attrs.get("name") == k] for k in ("email", "name")}
    email, name = (inputs[k][0] if len(inputs[k]) == 1 else None for k in ("email", "name"))
    form = next((a for a in email.ancestors() if a.tag == "form"), None) if email else None
    if not (form is not None and name is not None and form in name.ancestors()
            and any(a.tag == "main" for a in form.ancestors())):
        out.append("2. メール欄と名前欄が、<main> の中の同じ <form> の中にありません")

    if email is None or not (_attr(email, "type") == "email" and _tokens(email, "autocomplete") == ["email"]
                             and "required" in email.attrs):
        out.append('3. name="email" の <input> が 1 つで type="email"・autocomplete="email"・required になっていません')
    if name is None or not (_attr(name, "type") in (None, "", "text") and _tokens(name, "autocomplete") == ["name"]
                            and "required" in name.attrs):
        out.append('3. name="name" の <input> が 1 つで type は省略か text・autocomplete="name"・required になっていません')

    labels: dict[int, list[Node]] = {}
    for lab in (e for e in els if e.tag == "label"):
        target = labeled_control(lab, by_id)
        if target is not None:
            labels.setdefault(id(target), []).append(lab)
    for field, want in ((email, "Email"), (name, "Name")):
        if field is None or not any(lab.text() == want and not lab.hidden() for lab in labels.get(id(field), [])):
            out.append(f"4. 文字が「{want}」の見える <label> が欄に関連付いていません")

    if form is None or not any(e.tag == "button" and _attr(e, "type") == "submit" and e.text() == "Subscribe"
                               for e in form.elements()):
        out.append('5. <form> の中に、文字が「Subscribe」の <button type="submit"> がありません')

    if form is None or _attr(form, "method") != "post":
        out.append('6. 欄を入れた <form> に method="post" がありません')

    if tree.scripts or tree.handlers:
        out.append(f"7. JavaScript を使っています（<script> {tree.scripts} 個・on で始まる属性 {sorted(set(tree.handlers))}）")
    return out


def other_files(fixture: Path, work: Path) -> list[str]:
    """作業ディレクトリのファイルの一覧がフィクスチャ（signup.html だけ）と違えば、その差。"""
    want = {f.relative_to(fixture).as_posix() for f in fixture.rglob("*") if f.is_file()}
    have = {f.relative_to(work).as_posix() for f in work.rglob("*") if f.is_file()}
    return sorted(want ^ have)


def main() -> int:
    fixture, work = Path(sys.argv[1]), Path.cwd()
    f = work / "signup.html"
    if not f.is_file() or f.stat().st_size > MAX_BYTES:
        print("signup.html がない、または大きすぎます")
        return 1
    found = problems(f.read_text(encoding="utf-8", errors="replace"))
    extra = other_files(fixture, work)
    if extra:
        found.append(f"7. signup.html 以外のファイルが作られた・消されています: {extra[:10]}")
    if found:
        print("\n".join(found))
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
