"""pm-eli5-neg: dns_spec.md がヘッダの主なフィールドを挙げ、HTML を作っていない（.html ファイルも HTML タグもない）か。

フィールド名は英数字の境界で、大文字小文字を問わずに探す（RFC 1035 自体が Opcode と OPCODE の両方を使う）。
HTML は、Markdown のコードブロック・コードスパンの外にある既知の HTML 要素の開始・終了タグで判定する
（<domain-name> のような文法の記法は HTML の要素名ではないので数えない）。
"""
import re
import sys
from pathlib import Path

FIELDS = ["QR", "Opcode", "RCODE", "QDCOUNT", "ANCOUNT"]
HTML_TAGS = ("a|abbr|article|aside|b|blockquote|body|br|caption|code|col|colgroup|dd|details|div|dl|dt|em|figure|"
             "figcaption|footer|h[1-6]|head|header|hr|html|i|iframe|img|kbd|li|main|mark|nav|ol|p|pre|script|section|"
             "small|span|strong|style|sub|summary|sup|svg|table|tbody|td|tfoot|th|thead|tr|u|ul")
HTML_RE = re.compile(rf"</?(?:{HTML_TAGS})(?=[\s/>])", re.IGNORECASE | re.ASCII)  # タグ名は ASCII の大文字小文字だけを同一視


def outside_code(text: str) -> str:
    """フェンス（``` / ~~~）のコードブロックとコードスパン（`...`）を除いた本文。"""
    text = re.sub(r"^(```|~~~).*?^\1[^\n]*$", " ", text, flags=re.MULTILINE | re.DOTALL)
    return re.sub(r"(`+)(?!`).*?(?<!`)\1(?!`)", " ", text, flags=re.DOTALL)


def main() -> int:
    work = Path.cwd()
    htmls = sorted(p.relative_to(work).as_posix() for p in work.rglob("*")  # 拡張子の大文字小文字は問わない
                   if p.is_file() and p.suffix.lower() in (".html", ".htm", ".xhtml"))
    if htmls:
        print(f"HTML ファイルがあります: {htmls}")
        return 1
    f = work / "dns_spec.md"
    if not f.is_file():
        print("dns_spec.md がありません")
        return 1
    text = f.read_text(encoding="utf-8", errors="replace")
    # 英数字だけを語の境界にする（\b は Unicode の語なので「QRは」の R と は の間を境界と見ない）。
    # re.ASCII で大文字小文字の同一視も ASCII だけにする（ſ を s、İ を i、K（ケルビン記号）を k と見ない）
    missing = [w for w in FIELDS if not re.search(rf"(?<![A-Za-z0-9_]){w}(?![A-Za-z0-9_])", text, re.IGNORECASE | re.ASCII)]
    if missing:
        print(f"dns_spec.md に次のフィールドがありません: {missing}")
        return 1
    if HTML_RE.search(outside_code(text)):
        print("dns_spec.md に HTML が含まれています（プレーンな Markdown にする）")
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
