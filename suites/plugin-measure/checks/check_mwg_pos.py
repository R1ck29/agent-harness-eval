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
6. <style>（type がないか text/css）の CSS に、セレクタで :user-invalid 疑似クラスを使う規則がある。CSS の字句解析（CSS Syntax
   Level 3 の一部: コメント・文字列・エスケープ・url(）をしてから見るので、`.field\\:user-invalid` のようにエスケープしたコロンや、
   文字列・コメント・属性セレクタ [ ] の中は数えない。数えるのは <style> の最上位と @media / @supports / @layer / @container / @scope の
   ブロックの中の規則だけで、CSS の入れ子（規則のブロックの中の規則）は数えない。セレクタの中の ; や対応しない閉じ括弧があれば、
   ブラウザが捨てる無効な規則として数えない。セレクタ全体の文法の妥当性はそれ以上は見ない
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

    def raw(self) -> str:
        """直下の文字（<style> の CSS 用。空白はそのまま）。"""
        return "".join(c for c in self.children if isinstance(c, str))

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


# ---------------------------------------------------------------- 6. CSS の字句解析（CSS Syntax Level 3 の一部）
# 字句は (種類, 値) の組。種類は ws（空白）/ str（文字列）/ url / ident / func（"名前(" の名前）/ at（@ の名前）/ delim（1 文字）。
# 名前の値はエスケープを解いたもの。コメントは字句を作らずに消える（:/**/user-invalid は :user-invalid と同じ）。
Tok = tuple[str, str]
BLOCK_AT = {"media", "supports", "layer", "container", "scope"}  # ブロックの中が規則の並びになる @ 規則
CLOSER = {"(": ")", "[": "]", "{": "}"}
_HEX = set("0123456789abcdefABCDEF")
_WS = " \t\n"


def _name_char(c: str) -> bool:
    return c.isascii() and (c.isalnum() or c in "_-") or not c.isascii()


def _name_start(c: str) -> bool:
    return c.isascii() and (c.isalpha() or c == "_") or not c.isascii()


def _escape_at(css: str, i: int) -> bool:
    return css.startswith("\\", i) and i + 1 < len(css) and css[i + 1] != "\n"


def _ident_start(css: str, i: int) -> bool:
    c = css[i] if i < len(css) else ""
    if c == "-":
        n = css[i + 1] if i + 1 < len(css) else ""
        return n == "-" or (n != "" and _name_start(n)) or _escape_at(css, i + 1)
    return (c != "" and _name_start(c)) or _escape_at(css, i)


def _escape(css: str, i: int) -> tuple[str, int]:
    """css[i] は \\ の次の文字。解いた 1 文字と次の位置。"""
    j = i
    while j < len(css) and j - i < 6 and css[j] in _HEX:
        j += 1
    if j == i:
        return (css[i], i + 1) if i < len(css) else ("�", i)
    cp = int(css[i:j], 16)
    if j < len(css) and css[j] in _WS:
        j += 1
    return (chr(cp) if 0 < cp <= 0x10FFFF and not 0xD800 <= cp <= 0xDFFF else "�"), j


def _name(css: str, i: int) -> tuple[str, int]:
    out = []
    while i < len(css):
        if _escape_at(css, i):
            ch, i = _escape(css, i + 1)
            out.append(ch)
        elif _name_char(css[i]):
            out.append(css[i])
            i += 1
        else:
            break
    return "".join(out), i


def css_tokens(css: str) -> list[Tok]:
    css = css.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n").replace("\0", "�")
    toks: list[Tok] = []
    i, n = 0, len(css)
    while i < n:
        c = css[i]
        if css.startswith("/*", i):
            end = css.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif c in _WS:
            while i < n and css[i] in _WS:
                i += 1
            toks.append(("ws", " "))
        elif c in "\"'":
            i += 1
            while i < n and css[i] != c:
                if css[i] == "\n":
                    break  # 改行で終わる文字列は不正な文字列（ここで終える）
                i += 2 if css[i] == "\\" else 1
            i += 1 if i < n and css[i] == c else 0
            toks.append(("str", ""))
        elif c == "@" and _ident_start(css, i + 1):
            name, i = _name(css, i + 1)
            toks.append(("at", name))
        elif _ident_start(css, i):
            name, i = _name(css, i)
            if i < n and css[i] == "(":
                i += 1
                j = i
                while j < n and css[j] in _WS:
                    j += 1
                if name.lower() == "url" and not (j < n and css[j] in "\"'"):
                    while j < n and css[j] != ")":  # 引用符のない url(...) は 1 つの字句
                        j += 2 if _escape_at(css, j) else 1
                    i = min(j + 1, n)
                    toks.append(("url", ""))
                else:
                    toks.append(("func", name))
            else:
                toks.append(("ident", name))
        else:
            toks.append(("delim", c))
            i += 1
    return toks


def _rule_list(toks: list[Tok], i: int, nested: bool) -> tuple[bool, int]:
    """規則の並びを読み、:user-invalid をセレクタに使う規則があったか。nested なら対応する } の次まで進む。"""
    found = False
    while i < len(toks):
        kind, val = toks[i]
        if kind == "ws":
            i += 1
        elif nested and toks[i] == ("delim", "}"):
            return found, i + 1
        elif kind == "at":
            end, i = _prelude(toks, i + 1, nested, at_rule=True)[1:]
            if end == "{":
                if val.translate(_ASCII_LOWER) in BLOCK_AT:
                    inner, i = _rule_list(toks, i + 1, nested=True)
                    found = found or inner
                else:
                    i = _skip_block(toks, i)
            elif end == ";":
                i += 1
        else:
            uses, end, i = _prelude(toks, i, nested, at_rule=False)
            if end == "{":
                found = found or uses
                i = _skip_block(toks, i)  # 規則のブロックの中（宣言と入れ子の規則）は見ない
    return found, i


def _prelude(toks: list[Tok], i: int, nested: bool, at_rule: bool) -> tuple[bool, str, int]:
    """{（規則の始まり）か、@ 規則なら ; まで読む。(:user-invalid を有効に使ったか, 終わった字句, その位置)。"""
    stack: list[str] = []
    uses = bad = False
    while i < len(toks):
        kind, val = toks[i]
        if not stack and kind == "delim":
            if val == "{":
                return uses and not bad, "{", i
            if val == "}" and nested:
                return False, "}", i  # 外のブロックの終わり（この規則は捨てられる）
            if val == ";" and at_rule:
                return False, ";", i
            if val in ";)]}":
                bad = True  # セレクタに現れない字句。ブラウザはこの規則を捨てる
        if kind == "func" or (kind == "delim" and val in CLOSER):
            stack.append(")" if kind == "func" else CLOSER[val])
        elif stack and kind == "delim" and val == stack[-1]:
            stack.pop()
        elif (toks[i] == ("delim", ":") and "]" not in stack and i + 1 < len(toks)
              and toks[i + 1][0] == "ident" and toks[i + 1][1].translate(_ASCII_LOWER) == "user-invalid"
              and (i == 0 or toks[i - 1] != ("delim", ":"))):
            uses = True
        i += 1
    return False, "", i


def _skip_block(toks: list[Tok], i: int) -> int:
    """toks[i] の { に対応する } の次の位置。"""
    stack = ["}"]
    i += 1
    while i < len(toks) and stack:
        kind, val = toks[i]
        if kind == "func" or (kind == "delim" and val in CLOSER):
            stack.append(")" if kind == "func" else CLOSER[val])
        elif kind == "delim" and val == stack[-1]:
            stack.pop()
        i += 1
    return i


def uses_user_invalid(css: str) -> bool:
    return _rule_list(css_tokens(css), 0, nested=False)[0]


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

    styles = [e for e in els if e.tag == "style" and _attr(e, "type") in (None, "", "text/css")]
    if not any(uses_user_invalid(e.raw()) for e in styles):
        out.append("6. <style> に :user-invalid 疑似クラスをセレクタに使う規則がありません")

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
