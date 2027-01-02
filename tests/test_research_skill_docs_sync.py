"""research-skill の README が、登録済みの判定役・実効モデルを検証できる経路・判定役を独立と数える条件を、コードのとおりに
書いていることを確かめる。条件は README の文を読み取って規則にし、verify() と呼び出し側の実際の結果と比べる。"""
from __future__ import annotations

import json
import re
from itertools import combinations
from pathlib import Path
from typing import Any, NamedTuple
from unittest import mock

import pytest
import test_research_skill_review_cod6 as checks

REG = checks.REG
ROUTES = REG.VERIFIABLE_ROUTES  # ほかの試験が差し替える前の、本番の値
README = REG.HERE.parent / "README.md"
COLUMNS = ("family", "vendor", "model", "model_version", "route")
CLAUDE = "claude_code"

# 提供元の条件の文。生成役の条件（前半）がない文は、どの生成役にも当てはまる条件として読む
CONDITION = re.compile(r"(?:生成役が `(?P<generator>\w+)` だけなら (?P<family>\w+)・(?P<vendor>\w+) を含まず提供元の異なる "
                       r"(?P<own_min>\d+) 系統以上、それ以外なら )?(?P<uncounted>\w+) 以外で提供元の異なる (?P<min>\d+) 系統以上")
# 登録済みの判定役が条件を満たすかの文（読み方は同じ）
STATUS = re.compile(r"(?:生成役が `(?P<generator>\w+)` だけなら条件を(?P<own>満たし|満たさず)、それ以外なら )?"
                    r"Gemini 以外の提供元は [^。]+? だけなので[^。）]*?(?P<other>ます|ません)")
# 条件を書いている箇所（行の目印）
PLACES = {"blind-provenance": "**ブラインド結果の由来**", "cod6-premises": "**COD-6 の追加の前提**",
          "h3-unreliable": "| `H3_BLIND_UNRELIABLE` | `--blind` 指定時", "judge-section": "で判定役を独立と数える条件",
          "v2-claims": "**意味判定を使う条件**"}


class Rule(NamedTuple):
    """README に書かれた条件: 1 つでもあれば使えない系統名・提供元、数えない系統名、必要な提供元の数。"""
    rejected_family: str | None
    rejected_vendor: str | None
    uncounted_family: str | None
    min_vendors: int

    def accepts(self, judges: tuple[dict[str, Any], ...]) -> bool:
        if any((self.rejected_family and self.rejected_family in j["family"]) or j["vendor"] == self.rejected_vendor for j in judges):
            return False
        counted = {j["vendor"] for j in judges if not (self.uncounted_family and self.uncounted_family in j["family"])}
        return len(counted) >= self.min_vendors


def _readme() -> str:
    return README.read_text(encoding="utf-8")


def _codes(text: str) -> list[str]:
    return re.findall(r"`([^`]+)`", text)


def _rule(m: re.Match[str], generator: str | None) -> Rule:
    if m["generator"] and generator == m["generator"]:
        return Rule(m["family"].lower(), m["vendor"].lower(), None, int(m["own_min"]))
    return Rule(None, None, m["uncounted"].lower(), int(m["min"]))


def _ids(judges: Any) -> dict[str, str]:
    return {j["family"]: j["identity"] for j in judges}


def _pool() -> list[dict[str, Any]]:
    """登録済みの判定役と、その登録を写して系統名・提供元だけを変えた判定役（規則の境目を覆う）。"""
    registered = REG.load()["judges"]
    variants = [("claude", "anthropic"), ("claude-x", "acme"), ("other", "anthropic"), ("neutral", "acme"),
                ("gemini-x", "initech"), ("second", registered[0]["vendor"])]
    return registered + [{**registered[0], "family": f, "vendor": v, "route": "test-cli", "identity": f"id-{f}"} for f, v in variants]


def _mismatches(rules: dict[str | None, Rule]) -> list[str]:
    """生成役ごとの規則と verify() の結果が違う、判定役の組。"""
    pool = _pool()
    registry = {**REG.load(), "judges": pool}
    out = []
    with mock.patch.object(REG, "VERIFIABLE_ROUTES", ROUTES | {"test-cli"}):
        for generator, rule in rules.items():
            for n in range(len(pool) + 1):
                for judges in combinations(pool, n):
                    ids = _ids(judges)
                    usable = not REG.verify(ids, registry, list(ids), generator=generator)
                    if usable != rule.accepts(judges):
                        out.append(f"generator={generator} judges={sorted(ids)}: README={rule.accepts(judges)} verify={usable}")
    return out


def _aggregate_accepts(claims: Path) -> bool:
    """登録済みの判定役が判定を終えた記録を置き、claim_judge.aggregate が正式に使えるとするか（モデルは呼ばない）。"""
    manifest = json.loads((claims / "manifest.json").read_text(encoding="utf-8"))
    ids = _ids(REG.load()["judges"])
    (claims / "judge_manifest.json").write_text(json.dumps({
        "items_sha256": manifest["items_sha256"], "families": list(ids), "judges": ids, "complete": True,
        "protocol": checks.CJ.PROTOCOL, "test_mode": False}), encoding="utf-8")
    for family in ids:
        (claims / f"judgments-{family}.jsonl").write_text("", encoding="utf-8")
    return not checks.CJ.aggregate(claims)["usable_reasons"]


def _callers_accept(agents: tuple[str | None, ...], tmp: Path) -> dict[str, bool]:
    """有効試行の agent が agents の実行で、verify() の呼び出し側それぞれが、登録済みの判定役を使えるとするか。"""
    recs = [{**r, "agent": agents[i % len(agents)]} for i, r in enumerate(checks.base.scenario(n=1))]
    run = checks.base.materialize_run(tmp, recs)
    ids = _ids(REG.load()["judges"])
    blind = {**checks.base.blind_summary(families=tuple(ids)), "judges": ids, "provenance": {}}
    view = checks.SUMMARY.blind_view(blind, checks.SUMMARY.metrics(recs, "base", "cand"))
    claims = {"baseline": "base", "candidate": "cand", "test_mode": False, "families": list(ids), "judges": ids,
              "trials": {checks.SUMMARY.trial_key(r): {} for r in recs}}
    checks.CJ.prepare(run, "base", "cand", tmp / "claims")
    return {"summarize_research_run.py": not view["judge_problems"],
            "claim_judge.py": _aggregate_accepts(tmp / "claims"),
            "decide_v2.py": not checks.V2.claims_problems(claims, recs, "base", "cand", False, {"passed": True})}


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


@pytest.mark.parametrize("place", PLACES.values(), ids=PLACES)
def test_readme_states_min_vendors_for_both_rules(place: str) -> None:
    """条件を書いている箇所のどれにも、生成役ごとの両方の条件と、必要な提供元の数がある。"""
    stated = [(m["own_min"], m["min"]) for line in _readme().splitlines() if place in line for m in CONDITION.finditer(line)]
    assert stated == [(str(REG.MIN_VENDORS),) * 2], f"{place}: state both judge rules with MIN_VENDORS"


def test_readme_conditions_match_verify() -> None:
    stated = list(CONDITION.finditer(_readme()))
    assert stated, "the README must state the judge rules"
    for m in stated:
        assert not _mismatches({g: _rule(m, g) for g in (CLAUDE, "codex", None)}), f"sync with judge_registry.verify: {m[0]}"


def test_readme_details_match_verify() -> None:
    """どの判定役を拒み、どれを数えないか（系統名で見るか、提供元で見るか）の説明。"""
    rejected = re.findall(r"系統名に `(\w+)` を含む判定役か、提供元が `(\w+)` の判定役が 1 つでもあれば", _readme())
    uncounted = re.findall(r"系統名に `(\w+)` を含む判定役を数えません", _readme())
    assert (len(rejected), len(uncounted)) == (1, 1), "the README must say which judges are rejected and which are not counted"
    other = Rule(None, None, uncounted[0], REG.MIN_VENDORS)
    assert not _mismatches({CLAUDE: Rule(*rejected[0], None, REG.MIN_VENDORS), "codex": other, None: other})


def test_readme_has_no_condition_without_a_generator() -> None:
    """Gemini を除く条件は、生成役ごとの条件の文の中だけに書く（片方の条件だけを書いた文を残さない）。"""
    rest = STATUS.sub("", CONDITION.sub(lambda m: "" if m["generator"] else m[0], _readme()))
    assert re.findall(r".{0,20}Gemini (?:以外|を除いた).{0,20}", rest) == []


def test_readme_states_non_gemini_vendors() -> None:
    """「それ以外」の条件を満たさない理由（Gemini 以外の提供元の数）を、採否の前提と判定役の節の 2 か所に書いている。"""
    vendors = sorted({j["vendor"] for j in REG.load()["judges"] if not REG._gemini(j["family"])})
    claims = re.findall(r"Gemini 以外の提供元は (.+?) だけなので", _readme())
    assert [sorted(_codes(c)) for c in claims] == [vendors] * 2, "sync the README with the non-Gemini vendors in judge_registry.json"
    assert len(vendors) < REG.MIN_VENDORS, "the README says this rule is not met; update it"


def test_readme_status_of_registered_judges_matches_callers(tmp_path: Path) -> None:
    """混在・不明の生成役を含め、登録済みの判定役が使えるかの説明が、呼び出し側 3 つの実際の結果と一致する。"""
    stated = list(STATUS.finditer(_readme()))
    assert stated, "the README must say whether the registered judges meet the rules"
    for i, agents in enumerate([(CLAUDE,), ("codex",), (CLAUDE, "codex"), (None,)]):
        actual = _callers_accept(agents, tmp_path / str(i))
        for m in stated:
            usable = m["own"] == "満たし" if agents == (m["generator"],) else m["other"] == "ます"
            assert actual == dict.fromkeys(actual, usable), f"agents={agents}: {m[0]}"


def test_readme_describes_partly_missing_agents(tmp_path: Path) -> None:
    stated = re.findall(r"混ざるときは、([^。]+?)は `claude_code` だけ、([^。]+?)は「それ以外」と扱います", _readme())
    actual = _callers_accept((CLAUDE, None), tmp_path)
    groups = [sorted(f for f, ok in actual.items() if ok is want) for want in (True, False)]
    assert [[sorted(_codes(part)) for part in m] for m in stated] == [groups], "sync the README with the callers' generator detection"


def test_readme_describes_calibration(tmp_path: Path) -> None:
    """較正の判定のフォルダは生成役を記録しないので、登録済みの判定役が使えるかは「それ以外」と同じになる。"""
    stated = re.findall(r"較正の判定のフォルダには生成役の記録がないので、[^。]*登録済みの判定役は較正の条件を満たし(ます|ません)", _readme())
    checks.CAL.prepare(checks.CAL.load_all(), "validation", tmp_path)
    assert stated == ["ます" if _aggregate_accepts(tmp_path) else "ません"], "sync the README with calibration.prepare"


def test_readme_blind_example_uses_accepted_judges() -> None:
    """Claude の腕を比べるブラインド判定の例は、正式に使える登録済みの判定役を指定している。"""
    example = _readme().split("## ブラインド判定の手順", 1)[1].split("\n## ", 1)[0]
    assert "--baseline claude-none" in example
    families = [(a or b).lower() for a, b in re.findall(r"""--judge ["'](?:\$(\w+)_JUDGE|(\w+)=)""", example)]
    registered = _ids(REG.load()["judges"])
    assert REG.verify({f: registered.get(f) for f in families}, None, families, generator=CLAUDE) == []
