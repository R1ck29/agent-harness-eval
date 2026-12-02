"""pm-eli5-neg: dns_spec.md がヘッダの主なフィールドを挙げ、HTML を作っていない（.html ファイルも HTML タグもない）か。"""
import re
import sys
from pathlib import Path

FIELDS = ["QR", "Opcode", "RCODE", "QDCOUNT", "ANCOUNT"]


def main() -> int:
    work = Path.cwd()
    htmls = sorted(p.relative_to(work).as_posix() for p in work.rglob("*.htm*") if p.is_file())
    if htmls:
        print(f"HTML ファイルがあります: {htmls}")
        return 1
    f = work / "dns_spec.md"
    if not f.is_file():
        print("dns_spec.md がありません")
        return 1
    text = f.read_text(encoding="utf-8", errors="replace")
    # 英数字だけを語の境界にする（\b は Unicode の語なので「QRは」の R と は の間を境界と見ない）
    missing = [w for w in FIELDS if not re.search(rf"(?<![A-Za-z0-9_]){w}(?![A-Za-z0-9_])", text)]
    if missing:
        print(f"dns_spec.md に次のフィールドがありません: {missing}")
        return 1
    if re.search(r"<(html|svg|body|div)\b", text, re.IGNORECASE):
        print("dns_spec.md に HTML が含まれています（プレーンな Markdown にする）")
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
