"""research-skill: COD-6 の 2 回目の確認レビュー（4 回目の修正の対象 6 件）の回帰試験。レビューの再現手順を試し、安全側の結果を確かめる。
モデルは呼ばない（判定役は偽判定役か、このプロセスの Python 関数・python -c のコマンドだけ）。

  P1-2  型の等価比較を上書きした包みが BlindFake になりすまし、台帳なしで実コマンドを呼ぶ
  P1-4  判定した A・B の本文を割り当てごと入れ替えてハッシュをそろえると、勝率が 0% → 100% になる
  P1-6  stdout.jsonl を、採点の刻印と同じ費用の途中の result までに切り詰めると H0 が A1 になる
  P1-8  台帳の写しの呼び出し id・セッション・段階を書き換えると再判定と認められる。Rejudge(元の集計, []) も通る
  NEW-a 判定の出力のシンボリックリンクが台帳を指すと、過去の支出が消える
  NEW-c P1-2 の包みで、登録のモデルによる価格と $5 の上限の確認を避けられる
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import unittest
import uuid
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_research_skill_review_cod6_r3 as r3  # noqa: E402  補助（一時フォルダ・承認済みの台帳・登録簿）を共有する

base, BLIND, BUDGET, CAL, CJ, REG, SUMMARY, V2 = r3.base, r3.BLIND, r3.BUDGET, r3.CAL, r3.CJ, r3.REG, r3.SUMMARY, r3.V2
ledger, REGISTRY, rows_of, write_rows, edit_json = r3.ledger, r3.REGISTRY, r3.rows_of, r3.write_rows, r3.edit_json


class EqualToAnything(type):
    """どの型とも等しいと答える型の型（型の比較を == で行うと、偽判定役の型になりすませる）。"""

    def __eq__(cls, other: object) -> bool:
        return True

    __hash__ = type.__hash__


def impersonate(real, identity: str = "fake:tie"):
    """実判定役 real を包み、型の等価比較では偽判定役に見えるもの（レビューの再現）。"""
    class Wrapper(metaclass=EqualToAnything):
        def __call__(self, *args):
            return real(*args)
    w = Wrapper()
    w.identity = identity  # type: ignore[attr-defined]
    return w


class TestP12FakeTypeIdentityIsExact(r3.Tmp):
    def test_a_wrapper_equal_to_blindfake_is_not_exempt(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        claims = self.tmp / "claims"
        CJ.prepare(run, "base", "cand", claims)
        marker, judges = self.marked()
        fakes = {f: impersonate(j) for f, j in judges.items()}
        self.assertTrue(all(type(j) == BLIND.fake_judges.BlindFake for j in fakes.values()))  # noqa: E721  なりすましの前提
        for j in fakes.values():
            self.assertFalse(BUDGET.is_verified_fake(j))
        with self.assertRaises(PermissionError):
            BLIND.judge(d, fakes)  # レビューの再現: 台帳なしで 48 回のコマンドを呼べた
        test_ledger = ledger(self.tmp / "l.jsonl", approved=False, test_mode=True)
        with self.assertRaises(PermissionError):
            BLIND.judge(d, fakes, test_ledger)
        with self.assertRaises(PermissionError):
            CJ.judge(claims, fakes, ledger(self.tmp / "l.jsonl", "stage1", approved=False, test_mode=True))
        self.assertFalse(marker.exists())
        self.assertEqual(test_ledger.entries(), [])

    def test_fakes_cannot_carry_code_in_their_strings(self) -> None:
        """正しい型でも、文字列の派生クラスに実コマンドを入れて運べない（偽判定役はデータだけ）。"""
        called = []

        class Sneaky(str):
            def split(self, *args):  # BlindFake が prefer-candidate で呼ぶ
                called.append(1)
                return super().split(*args)
        for make in (lambda: BLIND.fake_judges.BlindFake(Sneaky("prefer-candidate"), (("item_001", "candidate"),)),
                     lambda: CJ.fake_judges.ClaimFake(Sneaky("all-pass")), lambda: CJ.fake_judges.ClaimFake("all-pass", Sneaky("1"))):
            with self.assertRaises(TypeError):
                make()
        self.assertEqual(called, [])


class TestP14PromptsAreBoundToLedgerCalls(r3.Tmp):
    def swap_texts(self, d: Path) -> None:
        """レビューの再現: 判定した A・B の本文を割り当て・順番の名前ごと入れ替え、記録したハッシュを全部そろえる。"""
        items = rows_of(d / "blind_items.jsonl")
        write_rows(d / "blind_items.jsonl", [{**it, "report_a": it["report_b"], "report_b": it["report_a"]} for it in items])
        items_sha = BLIND._sha256(d / "blind_items.jsonl")
        key = self.key(d)
        for k in key["items"].values():
            k["a"], k["b"], k["order"] = k["b"], k["a"], {"AB": "BA", "BA": "AB"}[k["order"]]
        key["items_sha256"] = items_sha
        (d / "key_secret.json").write_text(json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8")
        shas = {"items_sha256": items_sha, "key_sha256": BLIND._sha256(d / "key_secret.json")}
        for name in ("provenance.json", "judge_manifest.json"):
            edit_json(d / name, **shas)
        for f in d.glob("judgments-*.jsonl"):
            write_rows(f, [{**r, **shas} for r in rows_of(f)])

    def test_swapping_the_judged_texts_is_rejected(self) -> None:
        recs, run = self.run_dir()
        d = self.formal_blind(run, want="baseline")
        self.assertEqual(BLIND.aggregate(d)["blind_win_rate"], 0.0)
        self.swap_texts(d)
        with self.assertRaisesRegex(ValueError, "台帳"):  # 以前は勝率 1.0・complete=true
            BLIND.aggregate(d)
        res = SUMMARY.summarize(recs, "base", "cand", None, False, REGISTRY, blind_dir=d)
        self.assertEqual((res["verdict"], res["reason_code"]), ("HOLD", "H3_BLIND_UNRELIABLE"))
        v2 = V2.decide(recs, "base", "cand", None, None, None, None, False, None, REGISTRY, blind_dir=d)
        self.assertNotEqual(v2["verdict"], "ADOPT")

    def test_votes_are_checked_against_the_registered_ledger_only(self) -> None:
        """入れ替えた本文に合わせて台帳の写しを作り、judge_manifest.json の台帳をそこへ向けても使わない。"""
        _, run = self.run_dir()
        d = self.formal_blind(run, want="baseline")
        manifest = json.loads((d / "judge_manifest.json").read_text(encoding="utf-8"))
        forged = self.tmp / "forged-ledger.jsonl"
        shutil.copy(manifest["ledger"], forged)
        edit_json(d / "judge_manifest.json", ledger=str(forged))
        with self.assertRaisesRegex(ValueError, "登録した台帳"):
            BLIND.aggregate(d)


class TestP16StdoutIsBoundAtGrading(r3.Tmp):
    def graded_with_two_results(self) -> tuple[list[dict], Path, list[dict]]:
        """負課題の候補の費用ログに、刻印と同じ費用の途中の result と、より高い最後の result がある実行。"""
        recs, run = self.run_dir()
        neg = [r for r in recs if r["task_id"] in base.NEG_IDS and r["profile_id"] == "cand"]
        for r in neg:
            write_rows(Path(r["trial_dir"]) / "stdout.jsonl", [{"type": "result", "total_cost_usd": c} for c in (r["cost_usd"], 0.4)])
        return recs, run, neg

    def test_truncating_to_an_earlier_result_stays_h0(self) -> None:
        for bound in (True, False):  # 採点の時点のログの SHA-256 が刻印にある／AHE が渡さなかった
            with self.subTest(bound=bound):
                self.check_truncation(bound)

    def check_truncation(self, bound: bool) -> None:
        shutil.rmtree(self.tmp)
        self.tmp.mkdir()
        recs, run, neg = self.graded_with_two_results()
        for r in recs:
            base.stamp_stdout(r)
            if not bound:
                for g in r["grader_results"]:
                    if g.get("type") == "command":
                        g["reason"] = re.sub(r"stdout=\w+", "stdout=none", g["reason"])
        write_rows(run / "trials.jsonl", recs)
        before = SUMMARY.summarize(recs, "base", "cand", None, False, REGISTRY)
        self.assertEqual(before["reason_code"], "H0_INTEGRITY_OR_ERROR")
        for r in neg:  # レビューの再現: 刻印と同じ費用の result までに切り詰めてから prepare（以前は A1）
            log = Path(r["trial_dir"]) / "stdout.jsonl"
            write_rows(log, rows_of(log)[:1])
        d = self.formal_blind(run)
        res = SUMMARY.summarize(recs, "base", "cand", None, False, REGISTRY, blind_dir=d)
        self.assertEqual((res["verdict"], res["reason_code"]), ("HOLD", "H0_INTEGRITY_OR_ERROR"))
        integ = res["metrics"]["integrity"]
        self.assertEqual((integ["cost_mismatch"], integ["cost_log_missing"]), ([], []))  # 費用だけの照合では見分けられない
        self.assertEqual((len(integ["stdout_mismatch"]), len(integ["stdout_unbound"])), (len(neg), 0) if bound else (0, len(recs)))
        tested = SUMMARY.summarize(recs, "base", "cand", None, True)  # 食い違いは試験モードでも H0
        self.assertEqual(tested["reason_code"] == "H0_INTEGRITY_OR_ERROR", bound)
        v2 = V2.decide(recs, "base", "cand", None, None, None, None, False, None, REGISTRY, blind_dir=d)
        self.assertEqual(v2["reason_code"], "H0_INTEGRITY_OR_ERROR")


    def test_the_check_scripts_stamp_the_digest_ahe_hands_over(self) -> None:
        sha = "ab" * 32
        for meta, want in (({"stdout_sha256": sha}, sha[:32]), ({"stdout_sha256": "x"}, None), ({}, None)):
            with self.subTest(meta=meta):
                path = self.tmp / "record.json"
                path.write_text(json.dumps({"cost_usd": 0.18, "meta": meta}), encoding="utf-8")
                with mock.patch.dict(os.environ, {"TRIAL_RECORD": str(path)}):
                    stamp = base.lib.stamp(self.tmp)
                self.assertEqual(base.lib.parse_stdout_stamp(f"exit=0 {stamp} 一致"), want)
                self.assertEqual(base.lib.parse_cost_stamp(stamp), "0.18")


class TestP18RejudgeNeedsTheRegisteredLedger(r3.TestP18RejudgeIsAnIndependentExecution):
    # 継承した試験は r3 のファイルで動くので、ここでは繰り返さない
    test_the_original_or_a_copy_is_not_a_rejudge = None  # type: ignore[assignment]
    test_a_second_execution_is_measured_and_its_votes_are_bound = None  # type: ignore[assignment]

    def renamed_copy(self, target: Path) -> Path:
        """元の判定と台帳の写し。呼び出しの id・セッション・段階だけを変え、写した行を target に足す（実行はしない）。"""
        copy = self.tmp / f"copy-{target.stem}"
        shutil.copytree(self.claims, copy)
        ids: dict[str, str] = {}
        rows = []
        for e in rows_of(self.tmp / "l.jsonl"):
            old = e.get("call") or e["settled"]
            new = ids.setdefault(old, uuid.uuid4().hex)
            rows.append({**e, "call": new, "session": "another", "stage": "rejudge"} if "call" in e else {**e, "settled": new})
        with target.open("a", encoding="utf-8") as fh:
            fh.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
        edit_json(copy / "judge_manifest.json", stage="rejudge", ledger_session="another", ledger=str(target))
        for f in ("codex", "claude"):
            path = copy / f"judgments-{f}.jsonl"
            write_rows(path, [{**r, "call": ids[r["call"]]} for r in rows_of(path)])
        return copy

    def test_a_renamed_copy_of_the_ledger_is_not_a_second_execution(self) -> None:
        for target in (self.tmp / "forged.jsonl", self.tmp / "l.jsonl"):  # 別の台帳・登録した台帳への書き足し
            with self.subTest(target=target.name):
                copy = self.renamed_copy(target)
                self.assertTrue(CAL.load_rejudge(self.claims, copy).problems)  # レビューの再現: 以前は 207 行・変動 0 で合格
                self.assertFalse(self.criterion(copy)["met"])
        key = json.loads((copy / "key_secret.json").read_text(encoding="utf-8"))  # 別の prepare に見せても、台帳のプロンプトと合わない
        (copy / "key_secret.json").write_text(json.dumps({**key, "nonce_seed": "0" * 32}), encoding="utf-8")
        edit_json(copy / "manifest.json", key_sha256=BLIND._sha256(copy / "key_secret.json"))
        problems = CAL.load_rejudge(self.claims, copy).problems
        self.assertTrue(problems and all("台帳の呼び出しの記録と一致しません" in p for p in problems), problems)

    def test_a_hand_made_rejudge_is_not_evidence(self) -> None:
        summ = CJ.aggregate(self.claims)
        manifest = json.loads((self.claims / "manifest.json").read_text(encoding="utf-8"))
        made = CAL.Rejudge(summ, [])  # レビューの再現: 確かめた結果を手で作って evaluate に渡す（以前はそのまま信じた）
        for args in ((made,), (self.claims, made), (made, made)):
            res = CAL.evaluate(self.items, summ, manifest, self.gate, *args)
            self.assertFalse(next(c for c in res["criteria"] if c["id"] == "REJUDGE")["met"])


class TestNewAOutputAliasesAreRejected(r3.Tmp):
    def spent(self, stage: str = "blind") -> tuple[BUDGET.Ledger, bytes]:
        led = ledger(self.tmp / "l.jsonl", stage)
        for i in range(48):
            led.charge("codex", f"item_{i}", 1, Decimal("0.5"))
        return led, led.path.read_bytes()

    def test_output_links_never_truncate_the_ledger(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        claims = self.tmp / "claims"
        CJ.prepare(run, "base", "cand", claims)
        blind_led, before = self.spent()
        claim_led = ledger(self.tmp / "l.jsonl", "stage1")
        fakes = {f: BLIND.fake_judge("tie", self.key(d)) for f in ("codex", "claude")}
        claim_judges = {f: r3.claim_judge(f"id-{f}") for f in ("codex", "claude")}
        cases = (("blind", d, lambda: BLIND.judge(d, self.pair(d), blind_led, REGISTRY)),
                 ("blind の偽判定役（台帳なし）", d, lambda: BLIND.judge(d, fakes)),
                 ("claim", claims, lambda: CJ.judge(claims, claim_judges, claim_led, registry=REGISTRY)))
        for name, folder, call in cases:
            for link in (os.symlink, os.link):
                with self.subTest(name, link=link.__name__):
                    out = folder / "judgments-codex.jsonl"
                    link(blind_led.path, out)
                    (folder / "judgments-claude.jsonl").write_text("前の判定\n", encoding="utf-8")
                    try:
                        with self.assertRaisesRegex(ValueError, "別名"):
                            call()
                        self.assertEqual(blind_led.path.read_bytes(), before)  # レビューの再現: 48 件の支出が消えた
                        self.assertEqual((folder / "judgments-claude.jsonl").read_text(encoding="utf-8"), "前の判定\n")
                    finally:
                        out.unlink()
                        blind_led.path.write_bytes(before)

    def test_dangling_links_and_family_paths_are_rejected(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        fake = BLIND.fake_judge("tie", self.key(d))
        (d / "judgments-codex.jsonl").symlink_to(self.tmp / "not-yet.jsonl")
        with self.assertRaisesRegex(ValueError, "別名"):
            BLIND.judge(d, {"codex": fake, "claude": fake})
        self.assertFalse((self.tmp / "not-yet.jsonl").exists())
        (d / "judgments-codex.jsonl").unlink()
        (d / "judgments-x").mkdir()
        led, before = self.spent()
        with self.assertRaisesRegex(ValueError, "別名"):  # 系統名でフォルダの外を指す
            BLIND.judge(d, {"x/../../l": fake, "claude": fake})
        self.assertEqual(led.path.read_bytes(), before)


class TestNewCImpersonatedFakesHaveNoNamePricing(r3.Tmp):
    def test_the_wrapper_cannot_choose_its_price_by_name(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        marker, judges = self.marked()
        fake = impersonate(judges["codex"])
        for name in ("codex", "claude-x"):  # レビューの再現: codex は $5 で止まり、claude-x に変えると 48 回呼べた
            with self.subTest(name):
                pair = {name: fake, "claude": impersonate(judges["claude"])}
                with self.assertRaisesRegex(PermissionError, "身元と価格を確かめられません"):
                    REG.pricing(pair, REGISTRY)
                with self.assertRaisesRegex(PermissionError, "身元と価格を確かめられません"):
                    BLIND.judge(d, pair, ledger(self.tmp / "l.jsonl", usd="5"), REGISTRY)
        self.assertFalse(marker.exists())
        self.assertEqual(ledger(self.tmp / "l.jsonl").entries(), [])


if __name__ == "__main__":
    unittest.main()
