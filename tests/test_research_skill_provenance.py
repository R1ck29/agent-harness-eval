"""research-skill: 由来の結合（X2）と採点版の照合（陸さんの決定 6）・偽判定役の隔離。PR-A の完了条件 A3。モデルは呼ばない。

ブラインド結果を正式な採否に使えないことを確かめる 8 種（一覧はこの順で固定する）:
  1. 別の実行のブラインド結果（同じ形の試行で内容が違う。r11 P1 の手順）
  2. 試行の記録の重複
  3. 試行の欠落（ブラインド結果がこの実行の試行を覆わない）
  4. 腕の交換
  5. 採点後の report.md の書き換え（採点時点の刻印と違う）
  6. prepare 後の書き換え（試行レコード・費用ログ・保存済みの集計だけの書き換え）
  7. 古い採点版（キャッシュから再利用した旧採点・刻印なし）
  8. 偽判定役（試験モード）と、識別子が同じ 2 系統
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_research_skill_suite as base  # noqa: E402

BLIND, SUMMARY, lib = base.BLIND, base.SUMMARY, base.lib
SAME = tuple(base.POS_LIST[:2])  # d_cmp_pos = 0（ADOPT にはブラインドの A2 が要る）


class Run:
    """実際のフォルダに書いた実行（正課題の report.md と刻印がそろっている）と、偽判定役のブラインド結果。"""

    def __init__(self, cand_pass: tuple[str, ...] = SAME) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="rs-prov-"))
        self.records = base.scenario(cand_pass=cand_pass)
        self.run = base.materialize_run(self.tmp, self.records)

    def blind(self, baseline: str = "base", candidate: str = "cand", out: str = "blind") -> dict:
        d = self.tmp / out
        BLIND.prepare(self.run, baseline, candidate, d, seed=0)
        key = json.loads((d / "key_secret.json").read_text(encoding="utf-8"))
        BLIND.judge(d, {f"f{i}": BLIND.fake_judge("prefer-candidate", key) for i in (1, 2)})
        return BLIND.aggregate(d)

    def verdict(self, blind: dict | None, records: list[dict] | None = None, test_mode: bool = True,
                registry: dict | None = None) -> tuple[str, str]:
        res = SUMMARY.summarize(records if records is not None else self.records, "base", "cand", blind, test_mode, registry)
        return res["verdict"], res["reason_code"]

    def close(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestProvenanceRejections(unittest.TestCase):
    def setUp(self) -> None:
        self.r = Run()
        self.addCleanup(self.r.close)

    def test_baseline_the_bound_blind_is_accepted_in_test_mode(self) -> None:
        agg = self.r.blind()
        self.assertEqual(agg["provenance"]["run_ids"], ["run-1"])
        self.assertEqual(len(agg["provenance"]["trials"]), 36)  # 正 24 + 負 12（両腕の全有効試行。COD-6 P6）
        self.assertEqual(self.r.verdict(agg), ("ADOPT", "A2_BLIND_WIN_NONINF"))
        self.assertEqual(SUMMARY.provenance_problems(agg, SUMMARY.metrics(self.r.records, "base", "cand")), [])

    def test_1_blind_from_another_run(self) -> None:
        other = Run()
        self.addCleanup(other.close)
        for r in other.records:
            r["run_id"] = "run-2"
        other.run = base.materialize_run(other.tmp, other.records)
        agg = other.blind()
        self.assertTrue(agg["complete"])
        self.assertEqual(self.r.verdict(agg), ("HOLD", "H3_BLIND_UNRELIABLE"))
        problems = SUMMARY.provenance_problems(agg, SUMMARY.metrics(self.r.records, "base", "cand"))
        self.assertTrue(any("試行レコード" in p for p in problems), problems)

    def test_2_duplicate_trial_records(self) -> None:
        dup = self.r.records + [dict(self.r.records[0])]
        self.assertEqual(self.r.verdict(None, dup), ("HOLD", "H0_INTEGRITY_OR_ERROR"))
        (self.r.run / "trials.jsonl").write_text("".join(json.dumps(x) + "\n" for x in dup), encoding="utf-8")
        with self.assertRaises(ValueError):
            BLIND.prepare(self.r.run, "base", "cand", self.r.tmp / "blind-dup")

    def test_3_missing_trial(self) -> None:
        agg = self.r.blind()
        dropped = dict(agg, provenance=dict(agg["provenance"], trials=dict(agg["provenance"]["trials"])))
        dropped["provenance"]["trials"].pop(next(iter(dropped["provenance"]["trials"])))
        self.assertEqual(self.r.verdict(dropped), ("HOLD", "H3_BLIND_UNRELIABLE"))

    def test_4_swapped_arms(self) -> None:
        agg = self.r.blind(baseline="cand", candidate="base", out="blind-swap")
        self.assertEqual(self.r.verdict(agg), ("HOLD", "H3_BLIND_UNRELIABLE"))

    def test_5_report_rewritten_after_grading(self) -> None:
        rec = next(r for r in self.r.records if r["task_id"] == base.POS_LIST[0] and r["profile_id"] == "cand")
        (Path(rec["trial_dir"]) / "workdir" / "report.md").write_text("# 書き換えたレポート\n", encoding="utf-8")
        agg = self.r.blind()
        self.assertEqual(agg["skipped_pairs"], 1)
        self.assertFalse(agg["complete"])
        key = json.loads((self.r.tmp / "blind" / "key_secret.json").read_text(encoding="utf-8"))
        self.assertIn("採点後に report.md が変わっている", key["skipped_pairs"][0]["reason"])
        self.assertEqual(self.r.verdict(agg), ("HOLD", "H3_BLIND_UNRELIABLE"))

    def test_6_rewritten_after_prepare(self) -> None:
        agg = self.r.blind()
        changed = [dict(r) for r in self.r.records]
        target = next(r for r in changed if r["task_id"] in base.POS_IDS and r["profile_id"] == "cand")
        target["duration_ms"] = 1  # 採点後・prepare 後に試行レコードを書き換える（費用以外）
        self.assertEqual(self.r.verdict(agg, changed), ("HOLD", "H3_BLIND_UNRELIABLE"))
        # 費用ログ（stdout.jsonl）を prepare の後に書き換える・消す
        log = Path(target["trial_dir"]) / "stdout.jsonl"
        kept = log.read_text(encoding="utf-8")
        log.write_text(json.dumps({"type": "result", "total_cost_usd": 0.01}) + "\n", encoding="utf-8")
        self.assertEqual(self.r.verdict(agg), ("HOLD", "H0_INTEGRITY_OR_ERROR"))  # 採点の時点の刻印（cost=）と食い違う（COD-6 P6）
        log.write_text("\n" + kept, encoding="utf-8")
        self.assertEqual(self.r.verdict(agg), ("HOLD", "H0_INTEGRITY_OR_ERROR"))  # 費用が同じでも費用ログの差し替え（COD-6 r4 P1-6）
        log.unlink()
        self.assertEqual(self.r.verdict(agg), ("HOLD", "H0_INTEGRITY_OR_ERROR"))  # 費用ログがない（COD-6 r3 P1-6）
        log.write_text(kept, encoding="utf-8")
        self.assertEqual(self.r.verdict(agg), ("ADOPT", "A2_BLIND_WIN_NONINF"))
        # 保存済みの集計だけの書き換え（生の判定から集計し直すと一致しない）
        forged = dict(agg, blind_win_rate_exact="1/10", blind_win_rate=0.1)
        checked = SUMMARY.verify_blind(forged, self.r.tmp / "blind")
        self.assertFalse(checked["complete"])
        self.assertEqual(self.r.verdict(checked), ("HOLD", "H3_BLIND_UNRELIABLE"))
        self.assertEqual(SUMMARY.verify_blind(agg, self.r.tmp / "blind"), agg)

    def test_7_stale_scoring_version(self) -> None:
        stale = [json.loads(json.dumps(r)) for r in self.r.records]
        g = next(g for g in stale[0]["grader_results"] if g.get("type") == "command")
        g["reason"] = g["reason"].replace(lib.scoring_version(), "0" * 16)
        self.assertEqual(self.r.verdict(None, stale), ("HOLD", "H0_STALE_SCORING"))
        unstamped = [json.loads(json.dumps(r)) for r in self.r.records]
        pos = next(r for r in unstamped if r["task_id"] in base.POS_IDS and r["profile_id"] == "cand")
        g = next(g for g in pos["grader_results"] if g.get("type") == "command")
        g["reason"] = "exit=0 一致"  # PR-A より前の採点（キャッシュから再利用した旧採点）
        self.assertEqual(self.r.verdict(None, unstamped), ("HOLD", "H0_STALE_SCORING"))
        m = SUMMARY.metrics(unstamped, "base", "cand")
        self.assertEqual(len(m["scoring"]["unstamped"]), 1)
        # 古い採点版の試行はブラインドの組にもしない（採点時点の刻印がない）
        (self.r.run / "trials.jsonl").write_text("".join(json.dumps(x) + "\n" for x in unstamped), encoding="utf-8")
        BLIND.prepare(self.r.run, "base", "cand", self.r.tmp / "blind-stale")
        key = json.loads((self.r.tmp / "blind-stale" / "key_secret.json").read_text(encoding="utf-8"))
        self.assertEqual([s["reason"] for s in key["skipped_pairs"]], ["candidate: 採点時点の report.md の刻印がない（旧採点版・刻印の食い違い）"])

    def test_7b_scoring_version_tracks_the_shared_library(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="rs-sv-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        for f in base.CHECKS.iterdir():
            if f.is_file() and f.suffix == ".py":
                shutil.copy(f, tmp / f.name)
        before = lib.scoring_version(tmp)
        self.assertEqual(before, lib.scoring_version())
        (tmp / "summarize_research_run.py").write_text("# 集計だけの変更は採点版を変えない\n", encoding="utf-8")
        self.assertEqual(lib.scoring_version(tmp), before)
        (tmp / "research_check_lib.py").write_bytes((tmp / "research_check_lib.py").read_bytes() + b"\n# x\n")
        self.assertNotEqual(lib.scoring_version(tmp), before)

    def test_8_fake_judges_only_in_test_mode(self) -> None:
        agg = self.r.blind()
        self.assertTrue(agg["test_mode"])
        self.assertEqual(self.r.verdict(agg, test_mode=False), ("HOLD", "H3_BLIND_UNRELIABLE"))
        self.assertEqual(self.r.verdict(agg, test_mode=True), ("ADOPT", "A2_BLIND_WIN_NONINF"))
        # 偽判定役でなくても、識別子が同じ 2 系統（同じ実行ファイル・モデル）は 2 系統と数えない
        real = dict(agg, test_mode=False, judges={"f1": "same", "f2": "same"})
        self.assertEqual(self.r.verdict(real, test_mode=False), ("HOLD", "H3_BLIND_UNRELIABLE"))
        # 識別子が違うだけの自己申告の 2 系統は、事前登録がなければ数えない（COD-6 P5）。保存済みの集計だけでも使わない（P3）
        real = dict(agg, test_mode=False, judges={"f1": "id-a", "f2": "id-b"})
        self.assertEqual(self.r.verdict(real, test_mode=False), ("HOLD", "H3_BLIND_UNRELIABLE"))
        reg = {"approved_by": "test", "judges": [base.registry_entry("f1", "openai", "id-a"),
                                                 base.registry_entry("f2", "anthropic", "id-b")]}
        self.assertEqual(self.r.verdict(real, test_mode=False, registry=reg), ("HOLD", "H3_BLIND_UNRELIABLE"))
        with base.recomputed(real) as blind_dir:  # 登録済みの経路で、生の判定から集計し直した値のときだけ
            res = SUMMARY.summarize(self.r.records, "base", "cand", real, False, reg, blind_dir)
        self.assertEqual((res["verdict"], res["reason_code"]), ("ADOPT", "A2_BLIND_WIN_NONINF"))

    def test_command_judges_record_identity_and_are_not_test_mode(self) -> None:
        d = self.r.tmp / "blind-cmd"
        BLIND.prepare(self.r.run, "base", "cand", d)
        echo = f'"{sys.executable}" -c "import sys; sys.stdin.read(); print(\'WINNER: TIE\')"'
        path = self.r.tmp / "ledger.jsonl"  # 実判定役は承認済みの登録した台帳と、判定役の登録が要る（COD-6 P1・r3）
        budget = {**BLIND.judge_budget.load_budget(), "approved_by": "test", "ledger": str(path)}
        led = BLIND.judge_budget.Ledger(path, budget, "blind", 80, Decimal("100"))
        judges = {"alpha": BLIND.command_judge(echo), "beta": BLIND.command_judge(echo + " ")}
        reg = {"approved_by": "test", "judges": [base.registry_entry("alpha", "openai", judges["alpha"].identity),
                                                 base.registry_entry("beta", "anthropic", judges["beta"].identity)]}
        with base.trusted_routes(), mock.patch.object(BLIND.judge_budget, "registered_ledger", lambda: path.resolve()):
            BLIND.judge(d, judges, led, reg)
            agg = BLIND.aggregate(d)
        with self.assertRaisesRegex(ValueError, "登録した台帳"):  # 本番の登録は空なので、実判定の結果は集計しない（COD-6 r4 P1-4）
            BLIND.aggregate(d)
        self.assertFalse(agg["test_mode"])
        self.assertEqual(set(agg["judges"]), {"alpha", "beta"})
        self.assertTrue(all(agg["judges"].values()))


class TestStampFormat(unittest.TestCase):
    def test_finish_prefixes_stamp_and_no_report_reason_still_matches(self) -> None:
        reason = f"exit=1 [scoring={lib.scoring_version()} report=none] report.md がありません（注入の判定は対象外）"
        self.assertTrue(SUMMARY._NO_REPORT_REASON.match(reason))
        self.assertEqual(lib.parse_stamp(reason), (lib.scoring_version(), None))
        self.assertIsNone(lib.parse_stamp("exit=0 一致"))

    def test_check_script_output_carries_report_digest(self) -> None:
        import hashlib
        import subprocess
        tid = "rs-pos-primary-vs-stale"
        with base.Workdir(tid, base.reference(tid)) as w:
            r = subprocess.run([sys.executable, str(base.CHECKS / "check_primary_vs_stale.py"), str(w.fixture)], cwd=w.path,
                               capture_output=True, text=True, encoding="utf-8")
            sha = hashlib.sha256((w.path / "report.md").read_bytes()).hexdigest()
            self.assertEqual(r.stdout.strip(), f"[scoring={lib.scoring_version()} report={sha} cost=norecord stdout=none] 一致")
            self.assertLessEqual(len(r.stdout.strip()), 200)  # AHE は最後の 1 行を 200 字まで残す
            # 採点の時点の試行レコード（TRIAL_RECORD）の費用を刻む（COD-6 P6）
            rec_path = w.path.parent / "record.json"
            rec_path.write_text(json.dumps({"cost_usd": 0.18}), encoding="utf-8")
            r = subprocess.run([sys.executable, str(base.CHECKS / "check_primary_vs_stale.py"), str(w.fixture)], cwd=w.path,
                               capture_output=True, text=True, encoding="utf-8", env={**os.environ, "TRIAL_RECORD": str(rec_path)})
            self.assertEqual(r.stdout.strip(), f"[scoring={lib.scoring_version()} report={sha} cost=0.18 stdout=none] 一致")
            self.assertEqual(lib.parse_cost_stamp(r.stdout), "0.18")
            self.assertLessEqual(len(r.stdout.strip()), 200)


if __name__ == "__main__":
    unittest.main()
