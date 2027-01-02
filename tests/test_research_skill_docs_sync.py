"""research-skill の README が、登録済みの判定役と実効モデルを検証できる経路をコードのとおりに書いていることを確かめる。"""
from __future__ import annotations

import re

import test_research_skill_review_cod6 as checks

REG = checks.REG
ROUTES = REG.VERIFIABLE_ROUTES  # ほかの試験が差し替える前の、本番の値
README = REG.HERE.parent / "README.md"
COLUMNS = ("family", "vendor", "model", "model_version", "route")


def _readme() -> str:
    return README.read_text(encoding="utf-8")


def _codes(text: str) -> list[str]:
    return re.findall(r"`([^`]+)`", text)


def test_readme_lists_every_verifiable_route() -> None:
    claims = re.findall(r"実効モデルを検証できる経路は、(.+?)だけです", _readme())
    assert [sorted(_codes(c)) for c in claims] == [sorted(ROUTES)], "sync the README with VERIFIABLE_ROUTES"


def test_readme_table_matches_registered_judges() -> None:
    header = "| " + " | ".join(f"`{c}`" for c in COLUMNS) + " |\n"
    tables = re.findall(re.escape(header) + r"\|[-|]+\|\n((?:\|.*\n)+)", _readme())
    assert len(tables) == 1, "the README must have one table of registered judges"
    rows = [tuple(_codes(line)) for line in tables[0].splitlines()]
    assert rows == [tuple(j[c] for c in COLUMNS) for j in REG.load()["judges"]], "sync the README with judge_registry.json"


def test_readme_judge_headings_match_registered_routes() -> None:
    headings = re.findall(r"^### (\w+)（`([^`]+)`）$", _readme(), re.MULTILINE)
    registered = [(j["family"], j["route"]) for j in REG.load()["judges"]]
    assert [(name.lower(), route) for name, route in headings] == registered, "sync the README headings with judge_registry.json"


def test_readme_states_min_vendors() -> None:
    """必要な提供元の数を、採否の前提と判定役の節の 2 か所に書いている。"""
    claims = re.findall(r"Gemini 以外で提供元の異なる (\d+) 系統以上", _readme())
    assert claims == [str(REG.MIN_VENDORS)] * 2, "sync the README with MIN_VENDORS"


def test_readme_states_non_gemini_vendors() -> None:
    """正式な採否に使えない理由（Gemini 以外の提供元の数）を、採否の前提と判定役の節の 2 か所に書いている。"""
    vendors = sorted({j["vendor"] for j in REG.load()["judges"] if not REG._gemini(j["family"])})
    claims = re.findall(r"Gemini 以外の提供元は (.+?) だけなので", _readme())
    assert [sorted(_codes(c)) for c in claims] == [vendors] * 2, "sync the README with the non-Gemini vendors in judge_registry.json"
    assert len(vendors) < REG.MIN_VENDORS, "the README says formal adoption is unavailable; update it"
