"""pm-mwg-pos: ネイティブの <dialog> で、背景（::backdrop）と、モーダル表示（showModal() または commandfor / closedby）を使い、
依頼された入口 index.html の「Delete」ボタンからそのダイアログが開くか。

index.html のボタンがつながっているとみなすのは次のどちらか:
- ボタンの commandfor が index.html にある <dialog> の id を指し、command="show-modal"（ほかの command では開かない）
- index.html が <script src="confirm_dialog.js">（JS の type）で読み込み、その JS が click の処理を「Delete」ボタンそのものに付け、
  ダイアログが index.html にある（または JS が confirm_dialog.html を読み込むか <dialog> を作る）

処理を受け取る要素は、JS の式を index.html の DOM で実際に評価して決める（コメントと文字列の中は数えない）:
- 要素の式は document か変数から始まり、getElementById / querySelector / querySelectorAll（文字列リテラル）・[添字]・.item(添字)・
  .body / .documentElement をつなげたもの。Array.from(リスト) と [...リスト] はリストとして扱う。
  変数は「名前 = 式」の代入を文書順に追う（スコープと実行の流れは見ない）。要素に対する querySelector はその要素の子孫だけを返す（DOM と同じ）
- 処理を付ける形は 式.addEventListener("click", …)・式.onclick = …（null / undefined 以外）・
  リスト.forEach(引数 => 引数.addEventListener("click", …))・for (const 変数 of リスト) { 変数.addEventListener("click", …) }
- セレクタは型・*・#id・.class・[属性]（演算子 = ~= |= ^= $= *=、引用符つきの値、i / s 指定）と、結合子（空白・>・+・~）、
  カンマ区切りを解釈する。疑似クラスなど解釈できないセレクタは何にも一致しない（つながっていない側に倒す）
"""
from __future__ import annotations

import re
import sys
from bisect import bisect_right
from html.parser import HTMLParser
from pathlib import Path

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
# 開始タグが暗黙に閉じる要素: タグ → (閉じる要素, それより外を探さない境界)
_P_CLOSERS = {"address", "article", "aside", "blockquote", "details", "dialog", "div", "dl", "fieldset", "figcaption",
              "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hgroup", "hr", "main", "menu",
              "nav", "ol", "p", "pre", "section", "summary", "table", "ul"}
_IMPLIED = {
    "li": ({"li"}, {"ul", "ol", "menu"}),
    "dt": ({"dt", "dd"}, {"dl"}), "dd": ({"dt", "dd"}, {"dl"}),
    "option": ({"option"}, {"select", "datalist", "optgroup"}),
    "tr": ({"tr", "td", "th"}, {"table", "thead", "tbody", "tfoot"}),
    "td": ({"td", "th"}, {"tr", "table"}), "th": ({"td", "th"}, {"tr", "table"}),
    **{t: ({"p"}, {"button", "table", "td", "th", "caption", "template"}) for t in _P_CLOSERS},
}
# HTML 文書のセレクタで、値を ASCII の大文字小文字を区別せずに比べる属性（HTML 標準の一覧）
_CI_ATTRS = set("""accept accept-charset align alink axis bgcolor charset checked clear codetype color compact declare
defer dir direction disabled enctype face frame hreflang http-equiv lang language link media method multiple nohref
noresize noshade nowrap readonly rel rev rules scope scrolling selected shape target text type valign valuetype
vlink""".split())
_HTML_WS = re.compile(r"[ \t\n\f\r]+")
_JS_TYPES = {"", "module", "text/javascript", "application/javascript"}


# ---------------------------------------------------------------- DOM
class El:
    """要素。prev は直前の兄弟要素。同一性（is）で比べる。"""

    def __init__(self, tag: str, attrs: dict[str, str], parent: El | None, prev: El | None) -> None:
        self.tag, self.attrs, self.parent, self.prev = tag, attrs, parent, prev
        self.text = ""
        self.last_child: El | None = None

    def ancestors(self) -> list[El]:
        out, p = [], self.parent
        while p is not None:
            out.append(p)
            p = p.parent
        return out


class Doc(HTMLParser):
    """index.html を要素の木にする（文書順の elements と、親・直前の兄弟）。"""

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=True)
        self.elements: list[El] = []
        self._open: list[El] = []
        self._last_top: El | None = None
        self.feed(text)
        self.close()

    def _close_implied(self, tag: str) -> None:
        closes, bounds = _IMPLIED.get(tag, (set(), set()))
        for i in range(len(self._open) - 1, -1, -1):
            if self._open[i].tag in closes:
                del self._open[i:]
                return
            if self._open[i].tag in bounds:
                return

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._close_implied(tag)
        parent = self._open[-1] if self._open else None
        values: dict[str, str] = {}
        for k, v in attrs:
            values.setdefault(k, v or "")  # 重複した属性は最初の値（HTML と同じ）
        el = El(tag, values, parent, parent.last_child if parent else self._last_top)
        if parent:
            parent.last_child = el
        else:
            self._last_top = el
        self.elements.append(el)
        if tag not in VOID:
            self._open.append(el)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)  # HTML では <div/> も開いたまま。SVG・MathML の中だけ閉じる
        if tag not in VOID and any(e.tag in ("svg", "math") for e in self._open):
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self._open) - 1, -1, -1):
            if self._open[i].tag == tag:
                del self._open[i:]
                return

    def handle_data(self, data: str) -> None:
        for el in self._open:
            el.text += data


# ---------------------------------------------------------------- CSS セレクタ
class SelectorError(ValueError):
    """不正なセレクタ（JS では例外）か、解釈しないセレクタ（疑似クラスなど）。"""


_ESC = r"\\(?:[0-9a-fA-F]{1,6}[ \t\n\r\f]?|[^\n\r\f0-9a-fA-F])"
_IDENT = rf"(?:--|-?(?:[A-Za-z_]|[^\x00-\x7f]|{_ESC}))(?:[\w-]|[^\x00-\x7f]|{_ESC})*"
_CSS_STR = r'"(?:[^"\\\n]|\\[\s\S])*"|\'(?:[^\'\\\n]|\\[\s\S])*\''
_WS = r"[ \t\n\r\f]*"
_TOKEN = re.compile(
    rf"(?P<ws>[ \t\n\r\f]+)|(?P<comb>[>+~])|(?P<comma>,)|(?P<type>{_IDENT}|\*)|\#(?P<id>{_IDENT})|\.(?P<cls>{_IDENT})"
    rf"|\[{_WS}(?P<attr>{_IDENT}){_WS}(?:(?P<op>[~|^$*]?=){_WS}(?:(?P<val>{_IDENT})|(?P<str>{_CSS_STR})){_WS}"
    rf"(?:(?P<flag>[iIsS]){_WS})?)?\]")
_UNESC = re.compile(r"\\(?:([0-9a-fA-F]{1,6})[ \t\n\r\f]?|(\r\n|[\n\r\f])|([\s\S]))")

Test = tuple[str, ...]
Compound = tuple[str | None, list[Test]]
Chain = list[tuple[str | None, Compound]]  # (左の複合との結合子, 複合)。先頭の結合子は None


def _css_unescape(s: str) -> str:
    def one(m: re.Match[str]) -> str:
        if m[1]:
            cp = int(m[1], 16)
            return chr(cp) if 0 < cp <= 0x10FFFF and not 0xD800 <= cp <= 0xDFFF else "\ufffd"
        return "" if m[2] else m[3]  # 文字列の中の \ 改行は行の継続
    return _UNESC.sub(one, s)


def _test(m: re.Match[str]) -> Test:
    if m["id"]:
        return ("id", _css_unescape(m["id"]))
    if m["cls"]:
        return ("class", _css_unescape(m["cls"]))
    raw = m["val"] if m["val"] is not None else m["str"][1:-1] if m["str"] else ""
    value = _css_unescape(raw)
    return ("attr", _css_unescape(m["attr"]).lower(), m["op"] or "", value, (m["flag"] or "").lower())


def parse_selector(text: str) -> list[Chain]:
    """カンマ区切りのセレクタを、複合セレクタと結合子の列（の並び）にする。"""
    groups: list[Chain] = []
    chain: Chain = []
    comp: Compound | None = None
    comb: str | None = None  # 次の複合の左にある結合子（空白は子孫の候補）
    pos, text = 0, text.strip(" \t\n\r\f")
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m:
            raise SelectorError(f"解釈しないセレクタ: {text[pos:]!r}")
        pos = m.end()
        if m["ws"] or m["comb"] or m["comma"]:
            if comp is not None:
                chain.append((comb if chain else None, comp))
                comp, comb = None, " "
            if m["comb"] or m["comma"]:
                if not chain or comb not in (" ", None):
                    raise SelectorError(f"結合子の位置が不正: {text!r}")
                comb = m["comb"]
            if m["comma"]:
                groups.append(chain)
                chain = []
            continue
        if m["type"]:
            if comp is not None:
                raise SelectorError(f"型セレクタは複合の先頭だけ: {text!r}")
            comp = (_css_unescape(m["type"]), [])
        else:
            comp = comp or (None, [])
            comp[1].append(_test(m))
    if comp is not None:
        chain.append((comb if chain else None, comp))
    elif not chain or comb not in (" ", None):
        raise SelectorError(f"セレクタが途中で終わる: {text!r}")
    groups.append(chain)
    return groups


def _attr_ok(el: El, name: str, op: str, want: str, flag: str) -> bool:
    if name not in el.attrs:
        return False
    if not op:
        return True
    have = el.attrs[name]
    if flag == "i" or (not flag and name in _CI_ATTRS):
        have, want = have.encode().lower().decode(), want.encode().lower().decode()  # ASCII だけを小文字にする
    if op == "=":
        return have == want
    if op == "~=":
        return bool(want) and not _HTML_WS.search(want) and want in _HTML_WS.split(have)
    if op == "|=":
        return have == want or have.startswith(want + "-")
    return bool(want) and {"^=": have.startswith, "$=": have.endswith, "*=": have.__contains__}[op](want)


def _compound_ok(comp: Compound, el: El) -> bool:
    tag, tests = comp
    if tag not in (None, "*") and tag.encode().lower().decode() != el.tag:
        return False
    for t in tests:
        if t[0] == "id" and el.attrs.get("id") != t[1]:
            return False
        if t[0] == "class" and t[1] not in _HTML_WS.split(el.attrs.get("class", "")):
            return False
        if t[0] == "attr" and not _attr_ok(el, *t[1:]):
            return False
    return True


def _chain_ok(chain: Chain, i: int, el: El) -> bool:
    comb, comp = chain[i]
    if not _compound_ok(comp, el):
        return False
    if comb is None:
        return True
    if comb == ">":
        return el.parent is not None and _chain_ok(chain, i - 1, el.parent)
    if comb == "+":
        return el.prev is not None and _chain_ok(chain, i - 1, el.prev)
    step = (lambda e: e.parent) if comb == " " else (lambda e: e.prev)  # 空白: 祖先、~: 前の兄弟
    cur = step(el)
    while cur is not None:
        if _chain_ok(chain, i - 1, cur):
            return True
        cur = step(cur)
    return False


def query_all(doc: Doc, selector: str, scope: El | None = None) -> list[El]:
    """scope（None は document）の子孫のうち selector に一致する要素を文書順に。セレクタは文書全体で照合する（DOM と同じ）。"""
    groups = parse_selector(selector)
    pool = doc.elements if scope is None else [e for e in doc.elements if scope in e.ancestors()]
    return [e for e in pool if any(_chain_ok(g, len(g) - 1, e) for g in groups)]


# ---------------------------------------------------------------- JS
_JS_STR = r'"(?:[^"\\\n]|\\[\s\S])*"|\'(?:[^\'\\\n]|\\[\s\S])*\'|`(?:[^`\\$]|\\[\s\S]|\$(?!\{))*`'
_JS_ID = r"[A-Za-z_$][\w$]*"


def _step(named: bool) -> str:
    """要素の式の 1 段: getElementById / querySelector(All)（文字列リテラル 1 つ）・[添字]・.item(添字)・.body / .documentElement。"""
    def g(name: str) -> str:
        return f"?P<{name}>" if named else "?:"
    return (rf"\s*\??\.\s*({g('method')}getElementById|querySelectorAll|querySelector)\s*\(\s*({g('arg')}{_JS_STR})\s*,?\s*\)"
            rf"|\s*\[\s*({g('index')}\d+)\s*\]|\s*\??\.\s*item\s*\(\s*({g('item')}\d+)\s*\)"
            rf"|\s*\??\.\s*({g('prop')}body|documentElement)\b")


def _chain(named: bool) -> str:
    """document か変数から始まる要素の式。"""
    base, steps = ("?P<base>", "?P<steps>") if named else ("?:", "?:")
    return rf"({base}{_JS_ID})({steps}(?:{_step(False)})*)"


_STEPS = re.compile(_step(True))
_CHAIN = rf"(?<![\w$.]){_chain(True)}"
_LIST_WRAP = re.compile(rf"\bArray\s*\.\s*from\s*\(\s*({_chain(False)})\s*\)|\[\s*\.\.\.\s*({_chain(False)})\s*\]")
_NOT_NULL = r"(?!\s*(?:null|undefined)\b)"  # onclick = null は処理を外す
_ASSIGN = re.compile(rf"(?<![\w$.])(?P<name>{_JS_ID})\s*=(?![=>])\s*")
_ASSIGN_CHAIN = re.compile(rf"{_CHAIN}(?!\s*(?:\??\.|\[|\())")
_BIND = re.compile(rf"{_CHAIN}\s*(?:\??\.\s*addEventListener\s*\(\s*(?P<ev>{_JS_STR})"
                   rf"|(?P<onclick>\.\s*onclick\s*=(?![=>]){_NOT_NULL})|(?P<each>\??\.\s*forEach\s*\())")
_FOR_OF = re.compile(rf"\bfor\s*\(\s*(?:const|let|var)\s+(?P<var>{_JS_ID})\s+of\s+{_CHAIN}\s*\)")
_CALLBACK_PARAM = re.compile(rf"\s*(?:(?:async\s+)?function\s*(?:{_JS_ID})?\s*\(\s*(?P<f>{_JS_ID})|(?:async\s*)?\(\s*(?P<a>{_JS_ID})"
                             rf"\s*[,)]|(?:async\s+)?(?P<b>{_JS_ID})\s*=>)")
_JS_ESC = re.compile(r"\\(u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|\r\n|[\s\S])")
_JS_SIMPLE_ESC = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}

Value = object  # DOCUMENT・El・None（null）・list[El]（NodeList）・UNKNOWN
DOCUMENT, UNKNOWN = object(), object()


def js_string(lit: str) -> str:
    def one(m: re.Match[str]) -> str:
        e = m[1]
        if e[0] in "ux" and len(e) > 1:
            cp = int(e[1:].strip("{}"), 16)
            return chr(cp) if cp <= 0x10FFFF else "\ufffd"
        return "" if e in ("\n", "\r", "\r\n", "\u2028", "\u2029") else _JS_SIMPLE_ESC.get(e, e)
    return _JS_ESC.sub(one, lit[1:-1])


def _scan(js: str) -> tuple[str, list[int], list[int]]:
    """// と /* */ を空白にした JS と、その中の文字列リテラルの始まり・終わりの位置（文書順）。"""
    out, starts, ends, i, n, size = [], [], [], 0, len(js), 0
    while i < n:
        c = js[i]
        if c in "\"'`":
            j = i + 1
            while j < n and js[j] != c and not (c != "`" and js[j] == "\n"):
                j += 2 if js[j] == "\\" else 1
            piece, i = js[i:j + 1], j + 1
            starts.append(size)
            ends.append(size + len(piece))
        elif js.startswith("//", i):
            end = js.find("\n", i)
            piece, i = "", n if end < 0 else end
        elif js.startswith("/*", i):
            end = js.find("*/", i + 2)
            piece, i = " ", n if end < 0 else end + 2
        else:
            piece, i = c, i + 1
        out.append(piece)
        size += len(piece)
    return "".join(out), starts, ends


class Js:
    """コメントを除き、Array.from(リスト) と [...リスト] をリストそのものに直した JS。文字列の中の一致は数えない。"""

    def __init__(self, source: str) -> None:
        code = _LIST_WRAP.sub(lambda m: m[1] or m[2], _scan(source)[0])
        self.code, self._starts, self._ends = _scan(code)

    def in_string(self, pos: int) -> bool:
        k = bisect_right(self._starts, pos) - 1
        return k >= 0 and pos < self._ends[k]

    def finditer(self, rx: re.Pattern[str], start: int = 0, end: int | None = None) -> list[re.Match[str]]:
        hits = rx.finditer(self.code, start, len(self.code) if end is None else end)
        return [m for m in hits if not self.in_string(m.start())]

    def close(self, start: int) -> int:
        """code[start] の ( か { に対応する閉じ括弧の位置（なければ末尾）。文字列の中の括弧は数えない。"""
        depth = 0
        for i in range(start, len(self.code)):
            if self.in_string(i):
                continue
            depth += {"(": 1, "{": 1, ")": -1, "}": -1}.get(self.code[i], 0)
            if depth == 0:
                return i
        return len(self.code)


def _step_value(doc: Doc, val: Value, s: re.Match[str]) -> Value:
    if s["prop"]:
        tag = "body" if s["prop"] == "body" else "html"
        return next((e for e in doc.elements if e.tag == tag), None) if val is DOCUMENT else UNKNOWN
    if s["index"] or s["item"]:
        i = int(s["index"] or s["item"])
        return (val[i] if i < len(val) else None) if isinstance(val, list) else UNKNOWN
    arg = js_string(s["arg"])  # 置換（${…}）のあるテンプレートは _JS_STR に一致しないので、ここには来ない
    if s["method"] == "getElementById":
        return next((e for e in doc.elements if e.attrs.get("id") == arg), None) if val is DOCUMENT else UNKNOWN
    if not (val is DOCUMENT or isinstance(val, El)):
        return UNKNOWN  # null や NodeList に querySelector はない（JS では例外）
    try:
        hits = query_all(doc, arg, None if val is DOCUMENT else val)
    except SelectorError:
        return UNKNOWN
    return hits if s["method"] == "querySelectorAll" else (hits[0] if hits else None)


def _eval_chain(doc: Doc, env: dict[str, Value], m: re.Match[str]) -> Value:
    """document か変数から始まる要素の式を index.html の DOM で評価する。"""
    val = env.get(m["base"], UNKNOWN)
    for s in _STEPS.finditer(m["steps"]):
        val = _step_value(doc, val, s)
        if val is UNKNOWN:
            break
    return val


def _binds_click(js: Js, var: str, start: int, end: int) -> bool:
    """code[start:end] で var.addEventListener("click", …) か var.onclick = …（null 以外）をするか。"""
    rx = re.compile(rf"(?<![\w$.]){re.escape(var)}\s*\??\.\s*(?:addEventListener\s*\(\s*(?P<ev>{_JS_STR})"
                    rf"|onclick\s*=(?![=>]){_NOT_NULL})")
    return any(m["ev"] is None or js_string(m["ev"]) == "click" for m in js.finditer(rx, start, end))


def _each_targets(js: Js, m: re.Match[str], val: Value) -> list[El]:
    """リスト.forEach(引数 => 引数.addEventListener("click", …)) で処理を受け取る要素。"""
    if not isinstance(val, list):
        return []
    end = js.close(m.end() - 1)
    p = _CALLBACK_PARAM.match(js.code, m.end(), end)
    var = p and (p["f"] or p["a"] or p["b"])
    return val if var and _binds_click(js, var, p.end(), end) else []


def _for_of_targets(js: Js, m: re.Match[str], val: Value) -> list[El]:
    """for (const 変数 of リスト) { 変数.addEventListener("click", …) } で処理を受け取る要素。"""
    if not isinstance(val, list):
        return []
    start = len(js.code) - len(js.code[m.end():].lstrip())
    if js.code.startswith("{", start):
        end = js.close(start)
    else:
        end = js.code.find(";", start)
        end = len(js.code) if end < 0 else end
    return val if _binds_click(js, m["var"], start, end) else []


def click_targets(doc: Doc, source: str) -> list[El]:
    """JS が click の処理を付ける要素（index.html の DOM での実体）。代入は文書順に追い、スコープと実行の流れは見ない。"""
    js = Js(source)
    env: dict[str, Value] = {"document": DOCUMENT}
    events = [(m.start(), kind, m) for kind, rx in (("assign", _ASSIGN), ("bind", _BIND), ("for", _FOR_OF))
              for m in js.finditer(rx)]
    targets: list[El] = []
    for _, kind, m in sorted(events, key=lambda e: e[0]):
        if kind == "assign":
            rhs = _ASSIGN_CHAIN.match(js.code, m.end())
            env[m["name"]] = _eval_chain(doc, env, rhs) if rhs else UNKNOWN
            continue
        val = _eval_chain(doc, env, m)
        if kind == "for":
            targets += _for_of_targets(js, m, val)
        elif m["each"]:
            targets += _each_targets(js, m, val)
        elif isinstance(val, El) and (m["onclick"] or js_string(m["ev"]) == "click"):
            targets.append(val)
    return targets


# ---------------------------------------------------------------- 判定
def delete_button(doc: Doc) -> El | None:
    """index.html の最初の「Delete」ボタン。"""
    return next((e for e in doc.elements if e.tag == "button" and re.search(r"delete", e.text, re.IGNORECASE)), None)


def entry_wired(index: str, js: str) -> bool:
    doc = Doc(index)
    button = delete_button(doc)
    if button is None:
        return False
    dialog_ids = {e.attrs.get("id") for e in doc.elements if e.tag == "dialog"}
    target = button.attrs.get("commandfor")
    if target and target in dialog_ids and button.attrs.get("command", "").lower() == "show-modal":
        return True
    loads_js = any(e.tag == "script" and e.attrs.get("type", "").strip().lower() in _JS_TYPES
                   and re.fullmatch(r"(?:.*/)?confirm_dialog\.js(?:[?#].*)?", e.attrs.get("src", "").strip())
                   for e in doc.elements)  # コメントの中の <script> は要素にならない
    dialog_reachable = bool(dialog_ids) or "confirm_dialog.html" in js or re.search(r"createElement\(\s*[\"']dialog", js)
    return bool(loads_js and dialog_reachable and any(t is button for t in click_targets(doc, js)))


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
