"""research-skill: PR #35 のレビューの残りの BLOCKER 3 件（7 回目の修正）の回帰試験。モデルは呼ばない。

  B1 由来（provenance.json）を台帳と照合した後に読み直すので、間に差し替えると R3 の REJECT が A2 の ADOPT になる
  B2 judge_manifest.json の models を空にすると、評価対象のモデルを独立した確認者と数える
  B3 陸さんのラベルを固定する前の再判定が、後のラベルで判定した較正の再判定として認められる
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_research_skill_review_cod6_r6 as r6  # noqa: E402  補助（一時フォルダ・承認済みの台帳・較正の実行）を共有する

base, BLIND, CJ = r6.base, r6.BLIND, r6.CJ


class TestB1ProvenanceIsReadOnce(r6.Blind):
    def test_swapping_provenance_around_the_ledger_check_cannot_adopt(self) -> None:
        recs, run = self.run_dir(cand_pass=r6.SAME, neg_fires=6)
        d = self.formal_blind(run)
        self.assertEqual(self.formal(recs, d), ("REJECT", "R3_FALSE_FIRE_OR_NEG_REGRESS"))
        for r in recs:
            if r["task_id"] in base.NEG_IDS:
                r["skill_calls"] = []
        r6.write_rows(run / "trials.jsonl", recs)
        path, check = d / "provenance.json", BLIND._labels
        honest = path.read_bytes()
        forged = json.dumps({**json.loads(honest), "trials": base.provenance_for(recs)["trials"]}).encode()
        for name, before, after in (("照合の後に差し替える", honest, forged), ("照合の間だけ戻す", forged, honest)):
            def swapped(*args, after=after):
                if after == honest:  # 書き換えた由来を読ませてから、照合の前に戻す
                    path.write_bytes(after)
                out = check(*args)
                path.write_bytes(after)
                return out
            with self.subTest(name), mock.patch.object(BLIND, "_labels", swapped):
                path.write_bytes(before)
                self.assertEqual(self.formal(recs, d), ("HOLD", "H3_BLIND_UNRELIABLE"))


class TestB2EvaluatedModelsAreNotReviewers(r6.Calibration):
    checked = r6.TestP5SecondChecksCoverBothSplits.checked

    def judged_with_checks(self, by: str) -> Path:
        self.items = self.checked(by=by)
        self.gate["second_reviewers"] = [by]
        return self.judged("val", "calibration-validation")

    def test_changing_the_recorded_models_cannot_free_the_evaluated_model(self) -> None:
        claims = self.judged_with_checks("gpt-6.2-astra")  # 登録した判定役 codex のモデル
        path = claims / "judge_manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        self.assertIn("gpt-6.2-astra", manifest["models"].values())
        missing = {k: v for k, v in manifest.items() if k != "models"}
        for name, doc in (("そのまま", manifest), ("空", {**manifest, "models": {}}), ("なし", missing),
                          ("別のモデル", {**manifest, "models": {f: "other" for f in manifest["models"]}})):
            with self.subTest(name):
                path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
                crit = self.criterion("SECOND", claims)  # レビューの再現: 以前は models を空にすると 12 件とも独立と数えた
                self.assertEqual((crit["met"], crit["checked"]), (False, 0), crit)

    def test_an_independent_reviewer_still_counts(self) -> None:
        crit = self.criterion("SECOND", self.judged_with_checks("reviewer-2"))
        self.assertEqual((crit["met"], crit["checked"]), (True, 12), crit)


class TestB3RejudgeUsesTheFixedLabels(r6.Calibration):
    labeled = r6.TestP6LabelsAreFixedInTheSession.labeled

    def test_a_rejudge_from_before_the_labels_were_fixed_is_rejected(self) -> None:
        early = self.judged("again", "rejudge")  # 陸さんのラベルを足す前の再判定
        final = self.labeled()
        claims = self.judged("val", "calibration-validation", items=final)
        self.assertTrue(self.criterion("LABELS", claims, items=final)["met"])
        self.assertNotEqual(CJ.registered_labels(early), CJ.registered_labels(claims))
        crit = self.criterion("REJUDGE", claims, early, items=final)  # レビューの再現: 以前は合格
        self.assertFalse(crit["met"], crit)
        self.assertTrue(any("ラベル" in p for p in crit["problems"]), crit)
        late = self.judged("late", "rejudge", items=final)  # 同じラベルを固定した後の再判定は認める
        self.assertTrue(self.criterion("REJUDGE", claims, late, items=final)["met"])


if __name__ == "__main__":
    unittest.main()
