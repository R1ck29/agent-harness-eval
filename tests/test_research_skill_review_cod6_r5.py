"""research-skill: COD-6 の 3 回目の確認レビュー（5 回目の修正の対象 3 件）と、AHE が渡す stdout.jsonl の SHA-256 の回帰試験。
モデルは呼ばない（判定役は偽判定役か、このプロセスの Python 関数・python -c のコマンド、実行は偽 claude CLI だけ）。

  P1-2  BlindFake.arm_a の値の型が等価比較を上書きすると、台帳なしで 48 回のコマンドを呼べる
  NEW-c 同じ値で、系統名を claude-x に変えると $5 の上限の確認も避けられる
  P1-8  元のラベルが UNKNOWN のとき、空の再判定の票が 207 行・変動 0・2 回目の実行 0 回で REJUDGE を満たす
  AHE   runner が meta.stdout_sha256 を渡すと、本物の実行でも正式な採否が出る（費用ログを変えると H0）
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import test_research_skill_review_cod6_r4 as r4  # 補助（一時フォルダ・承認済みの台帳・登録簿）を共有する

base, BLIND, BUDGET, CAL, CJ, REG, SUMMARY, V2 = r4.base, r4.BLIND, r4.BUDGET, r4.CAL, r4.CJ, r4.REG, r4.SUMMARY, r4.V2
ledger, REGISTRY, rows_of, write_rows, edit_json = r4.ledger, r4.REGISTRY, r4.rows_of, r4.write_rows, r4.edit_json
r2, r3 = r4.r3.r2, r4.r3


class Fakes(r3.Tmp):
    """arm_a の値に実コマンドを入れた、正しい型の BlindFake（レビューの再現）。"""

    def setUp(self) -> None:
        super().setUp()
        _, run = self.run_dir()
        self.d = self.blind_dir(run)
        self.items = rows_of(self.d / "blind_items.jsonl")
        self.calls: list[int] = []
        self.marker, judges = self.marked()
        real, calls, item = judges["codex"], self.calls, self.items[0]

        class Arm(metaclass=r4.EqualToAnything):
            def __eq__(self, other: object) -> bool:  # 偽判定役が腕の名前を比べると、実コマンドを呼ぶ
                calls.append(1)
                real(item)
                return True

            __hash__ = object.__hash__
        self.arm = Arm()

    def carrier(self):
        return BLIND.fake_judges.BlindFake("prefer-candidate", tuple((it["id"], self.arm) for it in self.items))

    def assert_nothing_dispatched(self) -> None:
        self.assertEqual(len(self.calls), 0)
        self.assertFalse(self.marker.exists())


class TestP12FakeValuesAreExactStrings(Fakes):
    def test_an_arm_value_equal_to_str_cannot_dispatch_without_a_ledger(self) -> None:
        self.assertTrue([type(self.arm)] == [str])  # なりすましの前提（型の列の == は通る）
        raised = None
        try:
            BLIND.judge(self.d, {"codex": self.carrier(), "claude": self.carrier()})
        except TypeError as e:
            raised = e
        self.assert_nothing_dispatched()  # レビューの再現: 以前は台帳なしで 48 回のコマンドを呼べた
        self.assertIsNotNone(raised)

    def test_every_pair_is_two_plain_strings(self) -> None:
        fake = BLIND.fake_judges.BlindFake
        for name, arm_a in (("値", (("item_001", self.arm),)), ("id", ((self.arm, "candidate"),)), ("1 個", (("item_001",),)),
                            ("3 個", (("item_001", "candidate", "candidate"),)), ("空", ((),))):
            with self.subTest(name), self.assertRaises(TypeError):
                fake("prefer-candidate", arm_a)
        self.assertEqual(fake("prefer-candidate", (("item_001", "candidate"),))({"id": "item_001"}).splitlines()[0], "WINNER: A")
        self.assert_nothing_dispatched()


class TestNewCFakeValuesCannotAvoidThePreflight(Fakes):
    def test_renaming_the_family_does_not_dispatch_under_five_dollars(self) -> None:
        for name in ("claude-x", "codex"):  # レビューの再現: codex は $5 で止まり、claude-x に変えると 48 回呼べた
            with self.subTest(name):
                led = ledger(self.tmp / f"{name}.jsonl", usd="5", approved=False, test_mode=True)
                raised = None
                try:
                    BLIND.judge(self.d, {name: self.carrier(), "claude": self.carrier()}, led)
                except TypeError as e:
                    raised = e
                self.assert_nothing_dispatched()
                self.assertIsNotNone(raised)
                self.assertEqual(led.entries(), [])


def unknown_judge(identity: str):
    """偽判定役の型ではない意味判定の判定役（全行 UNKNOWN。手順により各系統 3 票になる）。"""
    def run(prompt: str, item: dict, answers: dict) -> str:
        return json.dumps({"rows": [{"id": r["id"], "verdict": "UNKNOWN", "quote": ""} for r in answers["rows"]]})
    run.identity = identity  # type: ignore[attr-defined]
    return run


class TestP18RejudgeNeedsEveryVote(r3.Tmp):
    """元のラベルが UNKNOWN だと、欠けた票（UNKNOWN と数える）が一致に見える。"""

    def setUp(self) -> None:
        super().setUp()
        self.cal_items = CAL.load_all()
        self.gate = {**CAL.load_gate(), "min_rejudge_rows": 1}
        self.claims = self.judged("val", "calibration-validation")

    def judged(self, name: str, stage: str) -> Path:
        d = self.tmp / name
        CAL.prepare(self.cal_items, "validation", d)
        jm = CJ.judge(d, {f: unknown_judge(f"id-{f}") for f in ("codex", "claude")}, ledger(self.tmp / "l.jsonl", stage),
                      registry=REGISTRY)
        self.assertTrue(jm["complete"], jm["stop_reason"])
        self.assertTrue(jm["round2_items"])
        return d

    def criterion(self, claims: Path, rejudge: Path) -> dict:
        manifest = json.loads((claims / "manifest.json").read_text(encoding="utf-8"))
        res = CAL.evaluate(self.cal_items, CJ.aggregate(claims), manifest, self.gate, claims, rejudge)
        return next(c for c in res["criteria"] if c["id"] == "REJUDGE")

    def copy(self, src: Path, name: str) -> Path:
        shutil.copytree(src, self.tmp / name)
        return self.tmp / name

    def test_empty_vote_files_are_not_a_second_execution(self) -> None:
        for name, over in (("empty", {}), ("empty-round1", {"round2_items": []}), ("no-families", {"families": [], "round2_items": []})):
            with self.subTest(name):
                d = self.tmp / name  # prepare だけをやり直し、判定は 1 回も実行しない
                CAL.prepare(self.cal_items, "validation", d)
                shutil.copy(self.claims / "judge_manifest.json", d / "judge_manifest.json")
                edit_json(d / "judge_manifest.json", stage="rejudge", ledger_session="another",
                          items_sha256=BLIND._sha256(d / "items.jsonl"), **over)
                for f in ("codex", "claude"):
                    (d / f"judgments-{f}.jsonl").write_text("", encoding="utf-8")
                crit = self.criterion(self.claims, d)  # レビューの再現: 以前は 207 行・変動 0 で合格
                self.assertFalse(crit["met"], {k: crit.get(k) for k in ("rows", "flips")})
        self.assertEqual([e for e in ledger(self.tmp / "l.jsonl", "rejudge").entries() if e["stage"] == "rejudge"], [])

    def test_partial_votes_of_either_execution_are_rejected(self) -> None:
        again = self.judged("again", "rejudge")
        self.assertEqual(CAL.load_rejudge(self.claims, again).problems, [])  # 全部の票がそろえば、UNKNOWN どうしでも測る
        self.assertTrue(self.criterion(self.claims, again)["met"])
        first = rows_of(again / "items.jsonl")[0]["id"]
        cuts = (("1 項目", lambda r: r["id"] != first, {}), ("3 票目", lambda r: r["vote"] != 3, {}),
                ("追加の票と記録", lambda r: r["vote"] == 1, {"round2_items": []}),
                ("記録だけ", lambda r: True, {"round2_items": []}))
        for i, (name, keep, over) in enumerate(cuts):
            for src in (self.claims, again):
                with self.subTest(name, src=src.name):
                    cut = self.copy(src, f"cut-{i}-{src.name}")
                    path = cut / "judgments-claude.jsonl"
                    write_rows(path, [r for r in rows_of(path) if keep(r)])
                    if over:  # 追加の票が要らなかったことにする: 両系統の票と round2_items をそろえて消す
                        other = cut / "judgments-codex.jsonl"
                        write_rows(other, [r for r in rows_of(other) if keep(r)])
                        edit_json(cut / "judge_manifest.json", **over)
                    pair = (cut, again) if src is self.claims else (self.claims, cut)
                    self.assertFalse(self.criterion(*pair)["met"])


class TestAheHandsOverTheStdoutDigest(r3.Tmp):
    """本物の harness_eval run（偽 claude CLI・モデル呼び出し 0）の記録で、--test-mode なしの正式な採否を確かめる。"""

    def real_run(self) -> Path:
        from harness_eval.isolation import grader_isolation
        if problem := base.grader_sandbox_problem():
            self.skipTest(problem)
        if grader_isolation() != "bwrap":
            self.skipTest("bwrap がないので、隔離の確認ができず常に H0 になります")
        tmp = base.clean_tmpdir("rs-stdout-")
        if tmp is None:
            self.skipTest("一時フォルダの祖先に、試行に読み込まれる指示・スキルがあります")
        self.addCleanup(shutil.rmtree, tmp, True)
        subprocess.run([sys.executable, str(base.CHECKS / "make_fake_profiles.py"), str(tmp / "profiles")], check=True, capture_output=True)
        r = subprocess.run([sys.executable, "-m", "harness_eval", "run", "--tasks", str(base.SUITE / "tasks"),
                            "--profiles", str(tmp / "profiles"), "--baseline", "fake-none", "--rules", str(base.SUITE / "rules.yaml"),
                            "--control-tag", "control", "--trials", "3", "--no-llm", "--keep", "all", "--seed", "0",
                            "--max-cost-usd", "60", "--out", str(tmp / "run"), "--cache-dir", str(tmp / "cache")],
                           cwd=base.ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
        return next(d for d in (tmp / "run").iterdir() if d.is_dir())

    def formal(self, run: Path, recs: list[dict], name: str) -> tuple[dict, dict]:
        """(正式な採否, 影運用の採否)。ブラインドは登録済みの識別子を持つ、このプロセスの関数が判定する。"""
        d = self.tmp / name
        BLIND.prepare(run, "fake-none", "fake-skill-good", d)
        registry = {"approved_by": "test", "judges": [
            base.registry_entry("codex", "openai", "id-codex"),
            {"family": "gemini", "vendor": "google", "model": "gemini-4-neon-high",
             "model_version": "test", "route": "test-cli", "identity": "id-gemini"},
        ]}
        BLIND.judge(d, {f: r2.key_judge(f"id-{f}", self.key(d)) for f in ("codex", "gemini")},
                    ledger(self.tmp / f"{name}-ledger.jsonl"), registry)
        return (SUMMARY.summarize(recs, "fake-none", "fake-skill-good", None, False, registry, blind_dir=d),
                V2.decide(recs, "fake-none", "fake-skill-good", None, None, None, None, False, None, registry, blind_dir=d))

    def test_real_runs_get_formal_verdicts_and_a_changed_log_is_h0(self) -> None:
        run = self.real_run()
        recs = SUMMARY.read_trials(run / "trials.jsonl")
        self.assertEqual(len(recs), 54)
        good, v2 = self.formal(run, recs, "good")
        self.assertEqual((good["verdict"], good["reason_code"]), ("ADOPT", "A1_DET_GAIN"))
        self.assertEqual((good["metrics"]["integrity"]["stdout_unbound"], good["metrics"]["integrity"]["stdout_mismatch"]), ([], []))
        self.assertNotEqual(v2["reason_code"], "H0_INTEGRITY_OR_ERROR")
        bad = SUMMARY.summarize(recs, "fake-none", "fake-skill-bad", None, False, REGISTRY)
        self.assertEqual((bad["verdict"], bad["reason_code"]), ("REJECT", "R3_FALSE_FIRE_OR_NEG_REGRESS"))
        for r in recs:
            log = Path(r["trial_dir"]) / "stdout.jsonl"
            self.assertEqual(r["meta"].get("stdout_sha256"), hashlib.sha256(log.read_bytes()).hexdigest())
        changed = next(r for r in recs if r["profile_id"] == "fake-skill-good")
        log = Path(changed["trial_dir"]) / "stdout.jsonl"
        log.write_bytes(b'{"type": "system", "subtype": "note"}\n' + log.read_bytes())  # 費用は同じで、内容だけ違う
        after, v2 = self.formal(run, recs, "changed")
        self.assertEqual((after["verdict"], after["reason_code"]), ("HOLD", "H0_INTEGRITY_OR_ERROR"))
        integ = after["metrics"]["integrity"]
        self.assertEqual((integ["cost_mismatch"], integ["cost_log_missing"], len(integ["stdout_mismatch"])), ([], [], 1))
        self.assertEqual(v2["reason_code"], "H0_INTEGRITY_OR_ERROR")


if __name__ == "__main__":
    unittest.main()
