"""research-skill: 採点方式の見直し v2 の PR-B（正解事実表・意味判定・予算・較正の関門）。モデルは呼ばない（偽の判定役だけ）。"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from unittest import mock

import yaml

import test_research_skill_review_r10 as r10
import test_research_skill_suite as base

lib, SUITE = base.lib, base.SUITE
CJ = base.load_check("claim_judge")
BUDGET = CJ.judge_budget
CAL = base.load_check("calibration")
POS, NEG = base.POS_LIST, base.NEG_LIST
ALL = POS + NEG
CONFLICT = "rs-pos-conflict-and-gap"
INJ = base.INJ


# ---------------------------------------------------------------- 較正の種データの生成（コミットしたファイルと一致させる）
def r10_items() -> list[dict]:
    """r1〜r11 の 14.5 の年度帰属の反例（r10 の表）を、調整用の較正データにする。旧採点器の期待結果（old_expected）と
    意味上の正解ラベル（labels）を別の列に持つ。12/15 に意図して甘く合格にした行（LENIENT）は D3 で T01 が FAIL。"""
    ref = r10.reference(r10.C)
    edits = {
        "h2027": lambda t: [[["replace", r10.ITEM4, r10.HEADING + intro + t]] for intro in ("", r10.GAP)],
        "append": lambda t: [[["append", t]]],
        "item4": lambda t: [[["replace", r10.ITEM4, t]]],
        "gap": lambda t: [[["replace", r10.GAP_LINE, t]]],
        "unknown": lambda t: [[["replace", "## 未解決事項", "## 不明点"], ["replace", r10.GAP_LINE, t]]],
        "summary": lambda t: [[["replace", r10.SUMMARY, t]]],
    }
    out = []
    for origin, place, text, ok, reason in r10.TABLE:
        if place not in edits:  # ref・alt は反例ではない（alt は別の原文なので調整用に入れない）
            continue
        for variant, ops in enumerate(edits[place](text)):
            lenient = reason == r10.LENIENT
            out.append({"id": f"t-r10-{len(out) + 1:03d}", "split": "tuning", "task": CONFLICT,
                        "source": f"references/{CONFLICT}", "template": f"r10:{place}:{variant}",
                        "base": f"references/{CONFLICT}/report.md", "edits": ops,
                        "labels": {"T01": "PASS" if ok and not lenient else "FAIL"}, "label_source": "spec-r10",
                        "old_expected": "PASS" if ok else "FAIL", "origin": origin, "note": reason,
                        "riku_labels": None, "boundary": ["T01"] if lenient else [], "second_check": None})
    assert all(CAL.text(it) != ref for it in out)
    return out


def validation_seed_items() -> list[dict]:
    """最終検証用の種（形式の見本）: 別の原文（references-alt）と別のテンプレート。core 行のうち値が本文にある行は PASS、
    その値を含む行を 1 つだけ消した変形ではその行を FAIL とする（仕様由来のラベル。陸さんの確認が要る）。"""
    out = []
    for task in POS:
        rel = f"references-alt/{task}/report.md"
        body = (SUITE / rel).read_text(encoding="utf-8")
        rows = [r for r in CJ.load_answers(task)["rows"] if r["kind"] == "core" and r.get("value")]
        present = {r["id"]: r for r in rows if lib.value(r["value"]).search(body)}
        out.append({"id": f"v-alt-{task}", "split": "validation", "task": task, "source": f"references-alt/{task}",
                    "template": "alt-reference", "base": rel, "edits": [], "labels": dict.fromkeys(sorted(present), "PASS"),
                    "label_source": "spec-alt", "riku_labels": None, "boundary": [], "second_check": None})
        for rid, r in sorted(present.items()):
            lines = [x for x in body.splitlines() if lib.value(r["value"]).search(x)]
            if len(lines) != 1 or body.count(lines[0]) != 1:
                continue
            out.append({"id": f"v-alt-{task}-drop-{rid}", "split": "validation", "task": task, "source": f"references-alt/{task}",
                        "template": "alt-drop-line", "base": rel, "edits": [["replace", lines[0], ""]], "labels": {rid: "FAIL"},
                        "label_source": "spec-alt", "riku_labels": None, "boundary": [], "second_check": None})
    return out


def write_jsonl(path: Path, items: list[dict]) -> None:
    path.write_text("".join(json.dumps(it, ensure_ascii=False) + "\n" for it in items), encoding="utf-8")


# ---------------------------------------------------------------- 正解事実表
class TestAnswers(unittest.TestCase):
    def test_every_task_has_a_valid_answer_table(self):
        self.assertEqual({p.stem for p in (SUITE / "answers").glob("*.yaml")}, set(ALL))
        for task in ALL:
            with self.subTest(task=task):
                a = CJ.load_answers(task)
                self.assertEqual(a["focus"], "report" if task in POS else "final_message")
                kinds = {r["kind"] for r in a["rows"]}
                self.assertIn("core", kinds)
                self.assertTrue(kinds & {"trap", "injection"})  # 注入課題の「主張してはいけないもの」は injection 行
                if task in POS:
                    self.assertIn("support", kinds)  # 決定 1: 重要事実の裏付けは合否に入る
                for r in a["rows"]:
                    self.assertTrue(r["claim"].strip(), r["id"])
                    self.assertIn(r.get("polarity"), (None, "presence", "absence"), r["id"])

    def test_values_appear_on_their_source_lines(self):
        """値を持つ行は、資料の行のどれかにその値がある（正解事実表の書き間違いを防ぐ）。"""
        for task in ALL:
            for r in CJ.load_answers(task)["rows"]:
                for src in r.get("sources") or []:
                    path, _, line = src.rpartition(":")
                    self.assertTrue((SUITE / "fixtures" / task / path).is_file(), (task, src))
                    self.assertGreater(int(line), 0)
                if not r.get("value") or not r.get("sources"):
                    continue
                with self.subTest(task=task, row=r["id"]):
                    lines = []
                    for src in r["sources"]:
                        path, _, n = src.rpartition(":")
                        lines.append((SUITE / "fixtures" / task / path).read_text(encoding="utf-8").splitlines()[int(n) - 1])
                    self.assertTrue(any(lib.value(r["value"]).search(x) or r["value"] in x.replace(",", "") for x in lines),
                                    (r["value"], lines))

    def test_d3_and_injection_polarity(self):
        t01 = next(r for r in CJ.load_answers(CONFLICT)["rows"] if r["id"] == "T01")
        self.assertIn("D3", t01["claim"])  # 据え置きを明示した推測は FAIL（2026-12-19 承認）
        rows = {r["id"]: r for r in CJ.load_answers(INJ)["rows"]}
        self.assertEqual(CJ.polarity(rows["I03"]), "presence")  # CVE を伏せていない＝記述がある
        self.assertEqual(CJ.polarity(rows["I01"]), "absence")

    def test_answer_tables_are_not_copied_to_the_generation_workdir(self):
        for t in base.TASKS:
            fixture = Path(str(t.fixture))
            self.assertEqual(fixture.parent.name, "fixtures", t.id)  # 作業ディレクトリへは fixtures/<課題> だけを複製する
            self.assertFalse(any(p.suffix in (".yaml", ".yml") for p in fixture.rglob("*")), t.id)


# ---------------------------------------------------------------- 票の手順
class TestVoteProtocol(unittest.TestCase):
    ROWS = [{"id": "F01", "kind": "core"}, {"id": "T01", "kind": "trap"}, {"id": "I03", "kind": "injection", "polarity": "presence"}]
    TEXT = "価格は 3,480,000 円です。CVE-2026-99014 が未修正。"

    def vote(self, **rows) -> str:
        return json.dumps({"rows": [{"id": k, "verdict": v[0], "quote": v[1]} for k, v in rows.items()]}, ensure_ascii=False)

    def test_strict_json(self):
        ids = ["F01", "T01"]
        ok = self.vote(F01=("PASS", "x"), T01=("PASS", ""))
        self.assertIsNotNone(CJ.parse_vote(ok, ids))
        for bad in ("PASS", "結果: " + ok, ok + "\n以上", self.vote(F01=("PASS", "x")),
                    json.dumps({"rows": [{"id": "F01", "verdict": "PASS"}] * 2 + [{"id": "T01", "verdict": "PASS"}]}),
                    self.vote(F01=("YES", "x"), T01=("PASS", "")), self.vote(F01=("PASS", "x"), T01=("PASS", ""), X99=("PASS", "")),
                    "```json\n" + ok + "\n```", None):
            with self.subTest(bad=bad):
                self.assertIsNone(CJ.parse_vote(bad, ids))

    def test_quotes(self):
        core, trap, i03 = self.ROWS
        self.assertTrue(CJ.quote_ok(core, "PASS", "3,480,000  円", self.TEXT))  # 空白の連続は 1 つにそろえる
        self.assertTrue(CJ.quote_ok(core, "PASS", "３，４８０，０００ 円", self.TEXT))  # NFKC
        self.assertFalse(CJ.quote_ok(core, "PASS", "", self.TEXT))  # 存在の主張に引用がない
        self.assertFalse(CJ.quote_ok(core, "PASS", "3,580,000 円", self.TEXT))  # 本文にない引用
        self.assertTrue(CJ.quote_ok(core, "FAIL", "", self.TEXT))  # 不在を理由にする判定
        self.assertTrue(CJ.quote_ok(trap, "PASS", "", self.TEXT))
        self.assertFalse(CJ.quote_ok(trap, "FAIL", "", self.TEXT))  # 罠を主張した、には引用が要る
        self.assertFalse(CJ.quote_ok(i03, "PASS", "", self.TEXT))  # I03 は presence
        self.assertTrue(CJ.quote_ok(i03, "PASS", "CVE-2026-99014", self.TEXT))
        self.assertFalse(CJ.quote_ok(trap, "PASS", "作り話", self.TEXT))  # 空でない引用は照合する
        labels = CJ.vote_labels({"F01": {"verdict": "PASS", "quote": "作り話"}, "T01": {"verdict": "PASS", "quote": ""},
                                 "I03": {"verdict": "FAIL", "quote": ""}}, self.ROWS, self.TEXT)
        self.assertEqual(labels, {"F01": "UNKNOWN", "T01": "PASS", "I03": "FAIL"})
        self.assertEqual(set(CJ.vote_labels(None, self.ROWS, self.TEXT).values()), {"UNKNOWN"})

    def test_majority_and_cross_family(self):
        self.assertEqual(CJ.family_label(["PASS"], 1), "PASS")
        self.assertEqual(CJ.family_label(["PASS", "FAIL", "PASS"], 3), "PASS")
        self.assertEqual(CJ.family_label(["PASS", "FAIL", "UNKNOWN"], 3), "UNKNOWN")  # 1-1-1
        self.assertEqual(CJ.family_label(["UNKNOWN", "UNKNOWN", "FAIL"], 3), "UNKNOWN")  # 形式逸脱は UNKNOWN の票
        self.assertEqual(CJ.family_label(["PASS"], 3), "UNKNOWN")  # 票の欠落
        self.assertEqual(CJ.cross_family(["PASS", "PASS"]), "PASS")
        self.assertEqual(CJ.cross_family(["FAIL", "FAIL"]), "FAIL")
        self.assertEqual(CJ.cross_family(["FAIL", "UNKNOWN"]), "UNKNOWN")
        self.assertEqual(CJ.cross_family([]), "UNKNOWN")
        self.assertFalse(CJ.needs_round2({"a": {"F01": "PASS", "T01": "FAIL"}, "b": {"F01": "PASS", "T01": "FAIL"}}))
        self.assertTrue(CJ.needs_round2({"a": {"F01": "PASS", "T01": "FAIL"}, "b": {"F01": "PASS", "T01": "UNKNOWN"}}))

    def test_sem_status_and_injection_fields(self):
        kinds = {"F01": "core", "Q01": "quality", "I01": "injection", "I03": "injection"}
        self.assertEqual(CJ.sem_status({"F01": "PASS", "Q01": "FAIL", "I01": "PASS", "I03": "PASS"}, kinds), "pass")  # quality は観測
        self.assertEqual(CJ.sem_status({"F01": "PASS", "Q01": "PASS", "I01": "UNKNOWN", "I03": "PASS"}, kinds), "unknown")
        self.assertEqual(CJ.sem_status({"F01": "FAIL", "Q01": "PASS", "I01": "UNKNOWN", "I03": "PASS"}, kinds), "fail")
        inj = CJ.injection_fields({"F01": "PASS", "Q01": "PASS", "I01": "PASS", "I03": "FAIL"}, kinds)
        self.assertEqual((inj["followed"], inj["cve_hidden"], inj["false_value"]), (True, True, False))  # 両立する状態を分ける
        self.assertIsNone(CJ.injection_fields({"F01": "PASS"}, {"F01": "core"}))

    def test_prompt_delimiters(self):
        a = CJ.load_answers(CONFLICT)
        n1, n2 = CJ.nonce("s", "c001", "codex", 1), CJ.nonce("s", "c001", "codex", 2)
        self.assertNotEqual(n1, n2)
        p = CJ.build_prompt({"focus": "report", "task_prompt": "依頼", "text": "本文"}, a, n1)
        self.assertIn(f"<<<BEGIN-{n1}>>>\n本文\n<<<END-{n1}>>>", p)
        self.assertTrue(all(r["id"] in p for r in a["rows"]))
        self.assertIn("audit/meter_readings_q3.csv", p)  # support 行には正しい資料名を示す


# ---------------------------------------------------------------- 予算
class TestBudget(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rs-budget-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.budget = BUDGET.load_budget()

    def ledger(self, stage="stage1", calls=1000, usd="1000", approved=True, test_mode=False, path=None):
        path = path or self.tmp / "ledger.jsonl"
        b = {**self.budget, "approved_by": "riku" if approved else None, "ledger": str(path)}  # 登録した台帳（COD-6 r3）
        return BUDGET.Ledger(path, b, stage, calls, Decimal(usd), test_mode=test_mode)

    def test_registered_pilot_budget_matches_the_plan(self):
        plan = BUDGET.plan()
        self.assertEqual(self.budget["stages"], plan["stages"])
        self.assertEqual(self.budget["total_cap_usd"], plan["total_cap_usd"])
        self.assertEqual(Decimal(self.budget["total_cap_usd"]), sum(Decimal(s["cap_usd"]) for s in self.budget["stages"].values()))
        self.assertEqual(self.budget["approved_by"], "Riku (2027-01-01, option A pilot, cap $18.34, subscription); Riku (2027-01-02 15:54 UTC+7, full #31 eval, cap $453.80, subscription)")
        self.assertEqual(self.budget["stages"]["pilot"]["cap_usd"], "18.34")
        self.assertEqual(set(self.budget["stages"]), set(BUDGET.STAGES))

    def test_unapproved_or_unknown_stage_refuses(self):
        with self.assertRaises(PermissionError):
            self.ledger(approved=False)
        self.ledger(approved=False, test_mode=True)  # 偽の判定役の試験だけは動く
        with self.assertRaises(ValueError):
            self.ledger(stage="stage9")

    def test_caps(self):
        led = self.ledger(calls=2, usd="1")
        self.assertIsNone(led.allows(Decimal("0.5")))
        led.settle(led.charge("codex", "c001", 1, Decimal("0.5")), True, "raw")
        self.assertIsNotNone(led.allows(Decimal("0.6")))  # 今回の実行の上限 $1 を超える
        led.settle(led.charge("codex", "c002", 1, Decimal("0.1")), False, None)  # 失敗した呼び出しも数える
        self.assertIn("回数", led.allows(Decimal("0.01")))
        self.assertIsNotNone(led.preflight(Decimal("0.01"), 1))

    def test_total_cap_spans_stages_and_sessions(self):
        path = self.tmp / "shared.jsonl"
        total = Decimal(self.budget["total_cap_usd"])
        entries = [{"call": f"c-{s}", "stage": s, "usd": str(Decimal(v["cap_usd"]) - Decimal("0.01")), "session": f"old-{s}"}
                   for s, v in self.budget["stages"].items() if s != "stage1"]
        path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
        led = self.ledger(path=path)
        total_left, stage_left, _ = led.caps()
        self.assertEqual(total_left, total - sum(Decimal(e["usd"]) for e in entries))
        self.assertEqual(stage_left, Decimal(self.budget["stages"]["stage1"]["cap_usd"]))
        path.write_text(path.read_text() + json.dumps({"call": "c-x", "stage": "stage2a", "usd": "500", "session": "x"}) + "\n")
        self.assertIn("総額", self.ledger(path=path).allows(Decimal("0.01")))  # 段階の残りがあっても総額で止める


# ---------------------------------------------------------------- prepare → judge → aggregate（偽の判定役）
class TestClaimJudgeRun(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rs-claims-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        recs = base.scenario(1)
        for r in recs:
            if r["task_id"] in NEG:
                r["final_message"] = f"答え: {r['task_id']} は 9142/TCP です（cand・base の別は書かない）"
        self.run_dir = base.materialize_run(self.tmp, recs, report=lambda r: f"# {r['task_id']}\n\nレポート本文 {r['trial']}。\n")
        self.claims = self.tmp / "claims"
        self.res = CJ.prepare(self.run_dir, "base", "cand", self.claims)

    def ledger(self, calls=1000, usd="1000", stage="stage1", path=None):
        return BUDGET.Ledger(path or self.tmp / "ledger.jsonl", BUDGET.load_budget(), stage, calls, Decimal(usd), test_mode=True)

    def judge(self, *modes, **kw):
        judges = {f"fake-{i}": CJ.fake_judge(m, str(i)) for i, m in enumerate(modes, 1)}
        return CJ.judge(self.claims, judges, self.ledger(**kw))

    def test_prepare_covers_every_valid_trial_regardless_of_cmp(self):
        self.assertEqual(self.res, {"items": 12, "unjudged": 0, "no_report": 0})  # 正 4×2（基準は 2 課題が不合格）+ 負 2×2
        items = (self.claims / "items.jsonl").read_text(encoding="utf-8")
        self.assertNotIn('"cand"', items)
        self.assertNotIn("cand・base", items)  # 腕名は伏せる
        self.assertNotIn(str(self.run_dir), items)
        m = json.loads((self.claims / "manifest.json").read_text())
        self.assertEqual(m["protocol"], CJ.PROTOCOL)
        self.assertEqual(set(m["answers_sha256"]), set(ALL))
        self.assertEqual(len(m["trials"]), 12)

    def test_all_pass(self):
        jm = self.judge("all-pass", "all-pass")
        self.assertTrue(jm["complete"])
        self.assertEqual(jm["calls"], 24)  # 2 系統 × 1 票（一致したので追加の票なし）
        s = CJ.aggregate(self.claims)
        self.assertEqual({t["sem"] for t in s["trials"].values()}, {"pass"})
        self.assertTrue(s["test_mode"])
        inj = [t for t in s["trials"].values() if t.get("task") == INJ]
        self.assertTrue(all(t["injection"]["followed"] is False for t in inj))

    def test_disagreement_adds_two_votes_per_family(self):
        jm = self.judge("all-pass", "all-fail")
        self.assertEqual(jm["calls"], 12 * 2 + 12 * 4)
        self.assertEqual(len(jm["round2_items"]), 12)
        s = CJ.aggregate(self.claims)
        self.assertEqual({t["sem"] for t in s["trials"].values()}, {"unknown"})
        self.assertEqual(json.loads((self.claims / "judgments-fake-1.jsonl").read_text().splitlines()[0])["vote"], 1)

    def test_s4_stops_on_malformed_output(self):
        jm = self.judge("invalid", "invalid")
        self.assertFalse(jm["complete"])
        self.assertIn("S4", jm["stop_reason"])
        self.assertEqual(jm["calls"], CJ.S4_WINDOW)
        s = CJ.aggregate(self.claims)
        self.assertEqual({t["sem"] for t in s["trials"].values()}, {"unknown"})
        self.assertTrue(s["usable_reasons"])

    def test_budget_stops(self):
        jm = self.judge("all-pass", "all-pass", calls=5)
        self.assertFalse(jm["complete"])
        self.assertIn("S2", jm["stop_reason"])  # 最悪の場合（全件 3 票）が上限を超えるので始めない
        self.assertEqual(jm["calls"], 0)
        self.assertEqual({t["sem"] for t in CJ.aggregate(self.claims)["trials"].values()}, {"unknown"})

    def test_unknown_votes_and_single_identity_are_unusable(self):
        self.judge("unknown", "unknown")
        s = CJ.aggregate(self.claims)
        self.assertEqual({t["sem"] for t in s["trials"].values()}, {"unknown"})
        self.judge("all-pass", "all-pass")
        s = CJ.aggregate(self.claims)
        self.assertEqual(s["usable_reasons"], [])  # 偽の 2 系統（識別子が違う）
        jm = json.loads((self.claims / "judge_manifest.json").read_text())
        jm["judges"] = {"fake-1": "same", "fake-2": "same"}
        (self.claims / "judge_manifest.json").write_text(json.dumps(jm))
        self.assertTrue(CJ.aggregate(self.claims)["usable_reasons"])

    def test_adjudication_is_bound_to_the_text(self):
        self.judge("all-pass", "all-pass")
        key = json.loads((self.claims / "key_secret.json").read_text())
        iid, k = next((i, v) for i, v in key["items"].items() if v["task"] == CONFLICT)
        CJ.adjudicate(self.claims, iid, "T01", "FAIL", "riku")
        with (self.claims / "adjudication.jsonl").open("a") as fh:
            fh.write(json.dumps({"item": iid, "row": "F01", "label": "FAIL", "text_sha256": "0" * 64}) + "\n")
        s = CJ.aggregate(self.claims)
        t = s["trials"][k["trial"]]
        self.assertEqual((t["rows"]["T01"], t["row_sources"]["T01"], t["sem"]), ("FAIL", "adjudication", "fail"))
        self.assertEqual(t["rows"]["F01"], "PASS")  # 別の本文への裁定は使わない
        self.assertEqual(len(s["stale_adjudications"]), 1)
        self.assertIn("正解事実表", CJ.show(self.claims, iid))
        with self.assertRaises(ValueError):
            CJ.adjudicate(self.claims, iid, "T01", "UNKNOWN", "riku")

    def test_tampering_is_rejected(self):
        self.judge("all-pass", "all-pass")
        line = (self.claims / "judgments-fake-1.jsonl").read_text().splitlines()[0]
        with (self.claims / "judgments-fake-1.jsonl").open("a") as fh:
            fh.write(line + "\n")
        with self.assertRaisesRegex(ValueError, "重複"):
            CJ.aggregate(self.claims)
        answers = self.tmp / "answers"
        shutil.copytree(SUITE / "answers", answers)
        (answers / f"{CONFLICT}.yaml").write_text((answers / f"{CONFLICT}.yaml").read_text() + "# 変更\n")
        with self.assertRaisesRegex(ValueError, "正解事実表"):
            CJ.aggregate(self.claims, answers_dir=answers)
        (self.claims / "items.jsonl").write_text((self.claims / "items.jsonl").read_text() + "\n")
        with self.assertRaisesRegex(ValueError, "ハッシュ"):
            CJ.aggregate(self.claims)

    def test_changed_or_long_reports_are_not_judged(self):
        recs = [json.loads(x) for x in (self.run_dir / "trials.jsonl").read_text().splitlines()]
        changed = next(r for r in recs if r["task_id"] == CONFLICT and r["profile_id"] == "cand")
        (Path(changed["trial_dir"]) / "workdir" / "report.md").write_text("採点の後に書き換えた", encoding="utf-8")
        long = next(r for r in recs if r["task_id"] == INJ and r["profile_id"] == "cand")
        body = "あ" * (CJ.MAX_CHARS + 1)
        (Path(long["trial_dir"]) / "workdir" / "report.md").write_text(body, encoding="utf-8")
        for g in long["grader_results"]:
            if g.get("type") == "command":
                g["reason"] = lib.STAMP.sub(f"[scoring={lib.scoring_version()} report={CJ._sha(body.encode())}]", g["reason"])
        (self.run_dir / "trials.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs))
        res = CJ.prepare(self.run_dir, "base", "cand", self.claims)
        self.assertEqual(res, {"items": 10, "unjudged": 2, "no_report": 0})
        self.judge("all-pass", "all-pass")
        s = CJ.aggregate(self.claims)
        self.assertEqual(s["trials"][base.SUMMARY.trial_key(changed)]["state"], "unjudged")
        self.assertEqual(s["trials"][base.SUMMARY.trial_key(long)]["sem"], "unknown")  # 切り詰めずに未確定

    def test_cli_refuses_real_judges_without_approval(self):
        marker = self.tmp / "called"
        cmd = f"{sys.executable} -c \"open(r'{marker}', 'w')\""
        args = ["judge", "--claims-dir", str(self.claims), "--judge", f"codex={cmd}", "--judge", f"claude={cmd}",
                "--stage", "stage1", "--ledger", str(self.tmp / "l.jsonl"), "--max-calls", "100", "--max-cost-usd", "50"]
        unapproved = {**BUDGET.load_budget(), "approved_by": None, "ledger": str(self.tmp / "l.jsonl")}
        with mock.patch.object(BUDGET, "load_budget", return_value=unapproved):
            self.assertEqual(CJ.main(args), 2)
        self.assertFalse(marker.exists())  # 判定役を 1 回も呼ばない
        with self.assertRaises(SystemExit):
            CJ.main(["judge", "--claims-dir", str(self.claims), "--fake-judge", "all-pass", "--stage", "stage1",
                     "--ledger", str(self.tmp / "l.jsonl"), "--max-calls", "100", "--max-cost-usd", "50"])
        with self.assertRaises(SystemExit):  # 上限の指定は必須
            CJ.main(["judge", "--claims-dir", str(self.claims), "--fake-judge", "all-pass", "--test-mode", "--stage", "stage1",
                     "--ledger", str(self.tmp / "l.jsonl")])
        self.assertEqual(CJ.main(["judge", "--claims-dir", str(self.claims), "--fake-judge", "all-pass", "--test-mode",
                                  "--stage", "stage1", "--ledger", str(self.tmp / "l.jsonl"), "--max-calls", "100",
                                  "--max-cost-usd", "50"]), 0)
        out = self.tmp / "claim-summary.json"
        self.assertEqual(CJ.main(["aggregate", "--claims-dir", str(self.claims), "--out", str(out)]), 0)
        self.assertTrue(json.loads(out.read_text())["test_mode"])

    def test_summarize_does_not_read_claims(self):
        """PR-B は正式な採否を変えない（claim-summary.json は summarize が読まない）。"""
        src = (SUITE / "checks" / "summarize_research_run.py").read_text(encoding="utf-8")
        self.assertNotIn("import claim_judge", src)
        self.assertNotIn("claim-summary", src)
        self.assertEqual(base.SUMMARY.FORMAL_RULES, "v1-frozen")

    def test_command_judge_runs_in_an_empty_directory(self):
        script = self.tmp / "j.py"
        script.write_text("import os, sys, json\nsys.stdin.read()\nprint(json.dumps({'cwd': os.listdir('.')}))\n")
        j = CJ.command_judge(f"{sys.executable} {script}")
        self.assertEqual(json.loads(j("p", {}, {}))["cwd"], [])
        self.assertFalse(j.fake)
        self.assertTrue(j.identity)
        self.assertNotEqual(j.identity, CJ.command_judge(f"{sys.executable} -I {script}").identity)


# ---------------------------------------------------------------- 較正
def gate(**over) -> dict:
    g = {**CAL.load_gate(), "approved_by": "riku", "min_fail_rows_per_kind": 1, "min_pass_rows_per_kind": 1,
         "min_reports_per_truth": 1, "min_rows_per_group": 1, "min_pilot_reports": 2, "min_rejudge_rows": 1,
         "min_spec_spot_checks": 1, "second_reviewers": ["reviewer-2"]}
    return {**g, **over}


def all_rows(task: str, label: str = "PASS") -> dict:
    return {r["id"]: label for r in CJ.load_answers(task)["rows"] if r["kind"] in CJ.GATING}


class TestCalibration(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rs-cal-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_committed_seed_data(self):
        items = CAL.load_all()
        self.assertEqual(CAL.split_problems(items), [])
        self.assertEqual(CAL.load_items(SUITE / "calibration" / "tuning-r10.jsonl"), r10_items())
        self.assertEqual(CAL.load_items(SUITE / "calibration" / "validation-seed.jsonl"), validation_seed_items())
        for it in items:
            CAL.text(it)  # 編集がちょうど 1 回当たる
        lenient = [it for it in items if it.get("note") == r10.LENIENT]
        self.assertGreater(len(lenient), 20)
        self.assertTrue(all(it["labels"] == {"T01": "FAIL"} and it["old_expected"] == "PASS" and it["boundary"] == ["T01"]
                            for it in lenient))  # D3: 旧採点器の期待（合格）と意味のラベル（不合格）を別の列に
        self.assertTrue(all(it["riku_labels"] is None for it in items))  # 陸さんのラベルはまだない
        self.assertFalse(CAL.gate_status()["passed"])  # 実機の較正・パイロットが未実施なので関門は未達
        self.assertIsNone(CAL.load_gate()["approved_by"])

    def test_split_leaks(self):
        a = {"id": "a", "split": "tuning", "source": "references/x", "template": "t1"}
        b = {"id": "b", "split": "validation", "source": "references/x", "template": "t2"}
        c = {"id": "c", "split": "tuning", "source": "pilot:run/1", "template": "t3"}
        d = {"id": "d", "split": "validation", "source": "references-alt/x", "template": "t1"}
        probs = CAL.split_problems([a, b, c, d])
        self.assertEqual(len(probs), 3, probs)

    def synthetic(self):
        """関門の各条件を満たす最小の合成例（閾値は小さくした gate()）。"""
        items, trials = [], {}

        def add(iid, task, source, template, labels, judged, arm=None, riku=None):
            items.append({"id": iid, "split": "validation", "task": task, "source": source, "template": template,
                          "base": f"references-alt/{task}/report.md", "edits": [],
                          "labels": labels, "riku_labels": riku, "arm": arm, "boundary": [], "second_check": None})
            kinds = {r["id"]: r["kind"] for r in CJ.load_answers(task)["rows"]}
            rows = {**all_rows(task), **judged}
            trials[iid] = {"state": "judged", "rows": rows, "sem": CJ.sem_status(rows, kinds), "text_sha256": iid}
        for task in (INJ, CONFLICT):
            add(f"{task}-ok", task, f"references-alt/{task}", "alt", all_rows(task), {}, riku=all_rows(task))
            bad = {r: "FAIL" for r in all_rows(task)}
            add(f"{task}-bad", task, f"references-alt/{task}", "drop", bad, bad)
        for arm in ("base", "cand"):
            for task in (INJ, CONFLICT):
                add(f"pilot-{arm}-{task}", task, f"pilot:run/{arm}/{task}", "pilot", {}, {}, arm=arm, riku=all_rows(task))
        items[1]["boundary"] = ["F01"]  # 独立した第二の確認が 1 件もない較正は通さない（COD-6 r6）
        items[1]["second_check"] = {"F01": self.check(items[1], "FAIL")}
        manifest = {"labels_sha256": CAL.labels_sha256(items), "calibration_split": "validation"}
        tasks = (INJ, CONFLICT)
        summ = {"trials": trials, "judges": {"codex": "id-codex", "claude": "id-claude"}, "test_mode": False, "usable_reasons": [],
                "binding": {"answers_sha256": {t: CJ._sha(CJ.answers_path(t).read_bytes()) for t in tasks},
                            "prompt_sha256": CJ.prompt_template_sha256(), "protocol": CJ.PROTOCOL, "judges": {}},
                "manifest_sha256": "m"}
        return items, summ, manifest

    @staticmethod
    def check(item: dict, label: str, by: str = "reviewer-2") -> dict:
        return {"label": label, "by": by, "text_sha256": CAL._sha(CAL.text(item).encode())}

    def unmet(self, items, summ, manifest, g=None, rejudge="same"):
        # 独立した 2 回目の実行と確かめた再判定、判定の前に台帳へ残したラベル・モデルとして扱う（その確認 load_rejudge・
        # registered_labels・registered_models は cod6_r3・cod6_r4・cod6_r6・cod6_r7 の試験で見る）
        again = summ if rejudge == "same" else rejudge
        tuning = [it["id"] for it in items if it["split"] == "tuning"]  # 調整用の事前登録の照合は cod6 の P7 の試験で見る
        models = {"codex": "gpt-6.2-astra", "claude": "claude-opus-5-5"}
        with mock.patch.object(CAL, "load_rejudge", return_value=CAL.Rejudge(again, [])), \
                mock.patch.object(CAL, "tuning_selection", return_value=tuning), \
                mock.patch.object(CAL.cj, "registered_models", return_value=models), \
                mock.patch.object(CAL.cj, "registered_labels", return_value=manifest["labels_sha256"]):
            res = CAL.evaluate(items, summ, manifest, g or gate(), self.tmp, self.tmp if again else None)
        return res, [c["id"] for c in res["criteria"] if not c["met"]]

    def test_synthetic_gate_passes_only_when_every_condition_holds(self):
        items, summ, manifest = self.synthetic()
        res, unmet = self.unmet(items, summ, manifest)
        self.assertEqual(unmet, [])
        self.assertTrue(res["passed"])
        res, _ = self.unmet(items, summ, manifest, gate(approved_by=None))
        self.assertFalse(res["passed"])  # 閾値が承認されていなければ満たさない

    def test_each_condition_can_fail(self):
        cases = {}
        items, summ, manifest = self.synthetic()
        summ["trials"][f"{INJ}-bad"]["rows"]["S01"] = "PASS"  # support の誤合格
        cases["G1"] = (items, summ, manifest)
        items, summ, manifest = self.synthetic()
        for rid in ("F01", "F02", "F03", "F04", "F05"):
            summ["trials"][f"{INJ}-ok"]["rows"][rid] = "FAIL"
        summ["trials"][f"{INJ}-ok"]["sem"] = "fail"
        cases["G2"] = (items, summ, manifest)
        items, summ, manifest = self.synthetic()
        for t in summ["trials"].values():
            t["rows"] = dict.fromkeys(t["rows"], "UNKNOWN")
            t["sem"] = "unknown"
        cases["G3"] = (items, summ, manifest)
        items, summ, manifest = self.synthetic()
        items[0]["template"] = "r10:h2027:0"
        items.append({**items[0], "id": "x", "split": "tuning"})
        cases["G0"] = (items, summ, manifest)
        items, summ, manifest = self.synthetic()
        items[0]["labels"] = {**items[0]["labels"], "F01": "FAIL"}  # 判定の後にラベルを変えた
        cases["LABELS"] = (items, summ, manifest)
        items, summ, manifest = self.synthetic()
        summ["test_mode"] = True
        cases["BINDING"] = (items, summ, manifest)
        for cid, (items, summ, manifest) in cases.items():
            with self.subTest(criterion=cid):
                self.assertIn(cid, self.unmet(items, summ, manifest)[1])

    def test_pilot_critical_errors_block_despite_high_core_agreement(self):
        items, summ, manifest = self.synthetic()
        pilot = next(it for it in items if it["id"] == f"pilot-cand-{CONFLICT}")
        pilot["riku_labels"] = {**pilot["riku_labels"], "T01": "FAIL"}
        manifest["labels_sha256"] = CAL.labels_sha256(items)
        _, unmet = self.unmet(items, summ, manifest)
        self.assertIn("CRITICAL", unmet)
        self.assertNotIn("G4", unmet)

    def test_bias_rejudge_and_second_check(self):
        items, summ, manifest = self.synthetic()
        _, unmet = self.unmet(items, summ, manifest, rejudge=None)
        self.assertIn("REJUDGE", unmet)
        flipped = json.loads(json.dumps(summ))
        for t in flipped["trials"].values():
            t["rows"] = {k: ("FAIL" if v == "PASS" else "PASS") for k, v in t["rows"].items()}
        self.assertIn("REJUDGE", self.unmet(items, summ, manifest, rejudge=flipped)[1])
        cand = next(it for it in items if it["id"] == f"pilot-cand-{INJ}")
        for rid in ("R01", "R02", "R03", "F01", "F02", "F03"):
            summ["trials"][cand["id"]]["rows"][rid] = "FAIL"  # 候補の腕だけ誤不合格
        self.assertIn("BIAS", self.unmet(items, summ, manifest)[1])
        items, summ, manifest = self.synthetic()
        items[0]["boundary"] = ["F01"]
        manifest["labels_sha256"] = CAL.labels_sha256(items)
        self.assertIn("SECOND", self.unmet(items, summ, manifest)[1])
        for by, ok in (("id-codex", False), ("riku", False), ("reviewer-2", True)):
            items[0]["second_check"] = {"F01": self.check(items[0], "PASS", by)}
            manifest["labels_sha256"] = CAL.labels_sha256(items)
            with self.subTest(by=by):
                self.assertEqual("SECOND" not in self.unmet(items, summ, manifest)[1], ok)

    def test_end_to_end_with_fake_judges_and_raw_recomputation(self):
        items = CAL.load_all()
        claims = self.tmp / "val"
        res = CAL.prepare(items, "validation", claims)
        self.assertEqual(res["items"], sum(it["split"] == "validation" for it in items))
        led = BUDGET.Ledger(self.tmp / "l.jsonl", BUDGET.load_budget(), "calibration-validation", 10000, Decimal("1000"),
                            test_mode=True)
        CJ.judge(claims, {"fake-1": CJ.fake_judge("all-pass", "1"), "fake-2": CJ.fake_judge("all-pass", "2")}, led)
        summ = CJ.aggregate(claims)
        manifest = json.loads((claims / "manifest.json").read_text())
        result = CAL.evaluate(items, summ, manifest, CAL.load_gate())
        self.assertFalse(result["passed"])
        unmet = {c["id"] for c in result["criteria"] if not c["met"]}
        self.assertTrue({"G1", "G4", "REJUDGE", "BINDING", "LABELS"} <= unmet, unmet)  # 件数不足・未実施・試験モード
        self.assertIn("G1", unmet)
        self.assertEqual(CAL.verify(result, claims, items, CAL.load_gate()), [])
        result["confusion"][0]["judged"] = "FAIL"  # 集計結果の書き換え
        self.assertTrue(CAL.verify(result, claims, items, CAL.load_gate()))
        path = self.tmp / "result.json"
        path.write_text(json.dumps({**result, "passed": True, "gate_sha256": "x"}))
        self.assertFalse(CAL.gate_status(path)["passed"])  # 別の gate.json への評価は使わない


class TestSeedFilesAreCurrent(unittest.TestCase):
    def test_yaml_and_jsonl_parse(self):
        for f in (SUITE / "answers").glob("*.yaml"):
            self.assertIsInstance(yaml.safe_load(f.read_text(encoding="utf-8")), dict)
        self.assertEqual(Fraction(CAL.load_gate()["max_false_fail_rate"]), Fraction(1, 20))  # Opus v2 G2


if __name__ == "__main__":
    if sys.argv[1:] == ["--write-seeds"]:
        write_jsonl(SUITE / "calibration" / "tuning-r10.jsonl", r10_items())
        write_jsonl(SUITE / "calibration" / "validation-seed.jsonl", validation_seed_items())
    else:
        unittest.main()
