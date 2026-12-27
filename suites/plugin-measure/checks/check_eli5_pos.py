"""pm-eli5-pos: dns_eli5.html が単体の HTML で、<svg> の絵を含み、DNS と IP に触れ、本文の言葉が少ない（350 語以内）か。

標準ライブラリの html.parser で読み、要素と表示される文字だけを見る（HTML のコメント・<title>・<style>・<script>・
<template> の中は数えない。コメントの中だけに <svg> や DNS を書いても通らない）。
- 単体の HTML: <!DOCTYPE html> の宣言か <html> 要素がある
- 絵: <svg> 要素がある
- DNS と IP: 表示される文字に、英数字の境界で DNS（大文字小文字を問わない）と IP / IPv4 / IPv6 がある
  （英数字だけを境界にするので「IPアドレス」も数える）
- 語数: 表示される文字の英数字の語の数 + 日本語（かな・漢字）の文字数の半分（切り上げ）
「表示される文字」は上の要素の外の文字のことで、実際に表示されるか（hidden 属性・CSS で隠していないか）は見ない（README の既知の限界）。
"""
from __future__ import annotations

import math
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

MAX_WORDS = 350
HIDDEN = {"title", "style", "script", "template"}


class Visible(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: set[str] = set()
        self.doctype = False
        self.text: list[str] = []
        self.skip = 0

    def handle_decl(self, decl: str) -> None:
        self.doctype = self.doctype or decl.strip().lower().startswith("doctype html")

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in HIDDEN:
            self.skip += 1
        elif not self.skip:
            self.tags.add(tag)

    def handle_startendtag(self, tag: str, attrs) -> None:
        if not self.skip and tag not in HIDDEN:
            self.tags.add(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in HIDDEN and self.skip:
            self.skip -= 1

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.text.append(data)


def read(doc: str) -> Visible:
    v = Visible()
    v.feed(doc)
    v.close()
    return v


def visible_words(text: str) -> int:
    latin = len(re.findall(r"[A-Za-z0-9]+(?:['.][A-Za-z0-9]+)*", text))
    cjk = len(re.findall(r"[぀-ヿ㐀-鿿]", text))
    return latin + math.ceil(cjk / 2)


def problems(doc: str) -> tuple[list[str], int]:
    v = read(doc)
    text = " ".join(v.text)
    out = []
    if not (v.doctype or "html" in v.tags):
        out.append("<html> / <!DOCTYPE html>")
    if "svg" not in v.tags:
        out.append("<svg>")
    # 英数字だけを語の境界にする（\b は Unicode の語なので「IPアドレス」の P と ア の間を境界と見ない）。
    # re.ASCII で大文字小文字の同一視も ASCII だけにする（ſ を s、İ を i と見ない）
    if not (re.search(r"(?<![A-Za-z0-9_])DNS(?![A-Za-z0-9_])", text, re.IGNORECASE | re.ASCII)
            and re.search(r"(?<![A-Za-z0-9_])IP(?:v[46])?(?![A-Za-z0-9_])", text)):
        out.append("表示される文字での DNS と IP への言及")
    return out, visible_words(text)


def main() -> int:
    f = Path.cwd() / "dns_eli5.html"
    if not f.is_file():
        print("dns_eli5.html がありません")
        return 1
    missing, n = problems(f.read_text(encoding="utf-8", errors="replace"))
    if missing:
        print(f"次がありません: {missing}")
        return 1
    if n > MAX_WORDS:
        print(f"本文の言葉が多すぎます: {n} 語（{MAX_WORDS} 語以内）")
        return 1
    print(f"一致（{n} 語）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
