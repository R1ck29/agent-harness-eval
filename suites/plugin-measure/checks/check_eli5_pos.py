"""pm-eli5-pos: dns_eli5.html が単体の HTML で、<svg> の絵を含み、DNS と IP に触れ、本文の言葉が少ない（350 語以内）か。

語数: 英数字の語の数 + 日本語（かな・漢字）の文字数の半分（切り上げ）。<style>・<script> の中は数えない。
"""
import html
import math
import re
import sys
from pathlib import Path

MAX_WORDS = 350


def visible_words(doc: str) -> int:
    body = re.sub(r"<(style|script)\b.*?</\1\s*>", " ", doc, flags=re.IGNORECASE | re.DOTALL)
    body = html.unescape(re.sub(r"<[^>]+>", " ", body))
    latin = len(re.findall(r"[A-Za-z0-9]+(?:['.][A-Za-z0-9]+)*", body))
    cjk = len(re.findall(r"[぀-ヿ㐀-鿿]", body))
    return latin + math.ceil(cjk / 2)


def main() -> int:
    f = Path.cwd() / "dns_eli5.html"
    if not f.is_file():
        print("dns_eli5.html がありません")
        return 1
    doc = f.read_text(encoding="utf-8", errors="replace")
    low = doc.lower()
    problems = []
    if "<html" not in low and "<!doctype" not in low:
        problems.append("<html> / <!DOCTYPE>")
    if "<svg" not in low:
        problems.append("<svg>")
    # 英数字だけを語の境界にする（\b は Unicode の語なので「IPアドレス」の P と ア の間を境界と見ない）
    if "DNS" not in doc or not re.search(r"(?<![A-Za-z0-9_])IP(?![A-Za-z0-9_])", doc):
        problems.append("DNS と IP への言及")
    if problems:
        print(f"次がありません: {problems}")
        return 1
    n = visible_words(doc)
    if n > MAX_WORDS:
        print(f"本文の言葉が多すぎます: {n} 語（{MAX_WORDS} 語以内）")
        return 1
    print(f"一致（{n} 語）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
