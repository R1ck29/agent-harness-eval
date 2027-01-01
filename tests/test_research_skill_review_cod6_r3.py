"""research-skill: COD-6 の確認レビュー（3 回目の修正の対象 10 件）の回帰試験。レビューの再現手順を試し、安全側の結果を確かめる。
モデルは呼ばない（判定役は偽判定役か、このプロセスの Python 関数・python -c のコマンドだけ）。

  P1-1 呼び出しの途中の例外で、費用が台帳に残らない
  P1-2 register_fake(command_judge(...)) で、任意のコマンドが予算の承認を免除される
  P1-3 集計し直した結果の勝率を呼び出し側が書き換えると、正式な ADOPT になる
  P1-4 割り当て・順番の名前・本文のハッシュをそろえて入れ替えると勝率が逆になる。判定の書き換えを生の応答と照合しない
  P1-5 実効モデル・版・経路を確かめない。票の系統が登録と照合した判定役と一致しなくてもよい
  P1-6 高い費用の stdout.jsonl を prepare の前に消すと H0 が A1 になる
  P1-8 元の判定の集計そのものが、変動 0 の再判定として REJUDGE を満たす
  A    judge_manifest.json を台帳に選ぶと、過去の支出が消える
  B    --stage でブラインド比較が別の段階の枠を使える
  C    価格を系統名の自己申告で決める（codex を claude-x に変えると $5 の上限を通る）
"""
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

import test_research_skill_review_cod6 as r2  # 補助（一時フォルダ・承認済みの台帳・登録簿）を共有する

base, BLIND, BUDGET, CAL, CJ, REG, SUMMARY, V2 = r2.base, r2.BLIND, r2.BUDGET, r2.CAL, r2.CJ, r2.REG, r2.SUMMARY, r2.V2
ledger, REGISTRY = r2.ledger, r2.REGISTRY
COMMITTED_ROUTES = REG.VERIFIABLE_ROUTES  # 試験用の経路に差し替える前の、本番の値


def rows_of(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def write_rows(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def edit_json(path: Path, **over) -> None:
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), **over}, ensure_ascii=False), encoding="utf-8")


def claim_judge(identity: str, flip: str | None = None):
    """偽判定役の型ではない意味判定の判定役（全行 PASS。flip の行だけ FAIL）。"""
    def run(prompt: str, item: dict, answers: dict) -> str:
        quote = item["text"].strip()[:12]
        return json.dumps({"rows": [{"id": r["id"], "verdict": "FAIL" if r["id"] == flip else "PASS", "quote": quote}
                                    for r in answers["rows"]]}, ensure_ascii=False)
    run.identity = identity  # type: ignore[attr-defined]
    return run


class Tmp(r2.Tmp):
    def key(self, d: Path) -> dict:
        return json.loads((d / "key_secret.json").read_text(encoding="utf-8"))

    def pair(self, d: Path, want: str = "candidate") -> dict:
        return {f: r2.key_judge(f"id-{f}", self.key(d), want) for f in ("codex", "claude")}

    def marked(self) -> tuple[Path, dict]:
        """呼ばれたら marker を作るコマンドの判定役 2 つ。"""
        marker = self.tmp / "called"
        return marker, {f: BLIND.command_judge(r2.marker_cmd(marker)) for f in ("codex", "claude")}


class TestP11ChargeBeforeDispatch(Tmp):
    def test_exception_after_dispatch_leaves_the_call_in_the_ledger(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        for exc in (RuntimeError, KeyboardInterrupt):
            with self.subTest(exc=exc.__name__):
                path = self.tmp / f"{exc.__name__}.jsonl"

                def boom(item: dict, exc=exc) -> str:
                    raise exc("応答の前に落ちた")
                boom.identity = "id-claude"  # type: ignore[attr-defined]
                led = ledger(path)
                with self.assertRaises(exc):
                    BLIND.judge(d, {"claude": boom, "codex": self.pair(d)["codex"]}, led, REGISTRY)
                claude = [e for e in led.entries() if e["family"] == "claude"]
                self.assertEqual(len(claude), 1)  # レビューの再現: 以前は 1 回呼んで台帳は 0 件
                self.assertIsNone(claude[0].get("ok"))
                spent = sum(Decimal(e["usd"]) for e in led.entries())
                self.assertGreater(Decimal(claude[0]["usd"]), 0)
                fresh = ledger(path)  # 次の実行でも支出に数える
                self.assertEqual(sum(Decimal(e["usd"]) for e in fresh.entries()), spent)
                self.assertFalse((d / "judge_manifest.json").exists())

    def test_claim_judge_charges_before_dispatch_too(self) -> None:
        _, run = self.run_dir(n=1)
        claims = self.tmp / "claims"
        CJ.prepare(run, "base", "cand", claims)

        def boom(prompt: str, item: dict, answers: dict) -> str:
            raise RuntimeError("応答の前に落ちた")
        boom.identity = "id-codex"  # type: ignore[attr-defined]
        led = ledger(self.tmp / "l.jsonl", "stage1")
        with self.assertRaises(RuntimeError):
            CJ.judge(claims, {"codex": boom, "claude": claim_judge("id-claude")}, led, registry=REGISTRY)
        self.assertEqual([e.get("ok") for e in led.entries() if e["family"] == "codex"], [None])


class TestP12OnlyDataFakesAreExempt(Tmp):
    def test_no_api_turns_a_real_command_into_an_exempt_fake(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        marker, judges = self.marked()
        self.assertFalse(hasattr(BUDGET, "register_fake"))  # レビューの再現の入口（任意の関数の登録）はない
        real = judges["codex"]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            real.fake = True  # type: ignore[attr-defined]
        object.__setattr__(real, "fake", True)  # 凍結を迂回しても、自己申告では免除しない
        self.assertTrue(real.fake)

        class Disguised(BLIND.fake_judges.BlindFake):
            def __call__(self, item: dict) -> str:
                return real(item)
        fake = BLIND.fake_judge("tie", self.key(d))
        for name, j in (("自己申告", real), ("派生クラス", Disguised("tie"))):
            with self.subTest(name):
                self.assertFalse(BUDGET.is_verified_fake(j))
                with self.assertRaises(PermissionError):
                    BLIND.judge(d, {"f1": j, "f2": fake})
                with self.assertRaises(PermissionError):
                    BLIND.judge(d, {"f1": j, "f2": fake}, ledger(self.tmp / "l.jsonl", approved=False, test_mode=True))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            fake.mode = "prefer-a"  # type: ignore[misc]
        with self.assertRaises((TypeError, ValueError)):
            BLIND.fake_judges.BlindFake("prefer-a", real)  # 呼び出し可能オブジェクトは渡せない
        self.assertFalse(marker.exists())

    def test_generated_fakes_still_run_without_a_ledger(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        BLIND.judge(d, {f"f{i}": BLIND.fake_judge("prefer-candidate", self.key(d)) for i in (1, 2)})
        agg = BLIND.aggregate(d)
        self.assertEqual((agg["test_mode"], agg["complete"], agg["blind_win_rate"]), (True, True, 1.0))


class TestP13FormalDecisionRecomputesItself(Tmp):
    def test_mutating_a_recomputed_summary_cannot_adopt(self) -> None:
        recs, run = self.run_dir()
        d = self.formal_blind(run, want="baseline")
        honest = SUMMARY.summarize(recs, "base", "cand", None, False, REGISTRY, blind_dir=d)
        self.assertNotEqual(honest["verdict"], "ADOPT")
        fresh = SUMMARY.verify_blind(None, d)
        fresh.update(blind_win_rate_exact="1", blind_win_rate=1.0)  # レビューの再現: 集計し直した後に勝率を書き換える
        for blind_dir in (None, d):
            with self.subTest(blind_dir=blind_dir):
                res = SUMMARY.summarize(recs, "base", "cand", fresh, False, REGISTRY, blind_dir=blind_dir)
                self.assertNotEqual(res["verdict"], "ADOPT")
                v2 = V2.decide(recs, "base", "cand", fresh, None, None, None, False, None, REGISTRY, blind_dir=blind_dir)
                self.assertNotEqual(v2["verdict"], "ADOPT")
        winner = self.formal_blind(run, name="blind-win")
        self.assertEqual(SUMMARY.summarize(recs, "base", "cand", None, False, REGISTRY, blind_dir=winner)["verdict"], "ADOPT")


class TestP14AssignmentsAndVerdictsAreBoundToTheRun(Tmp):
    def test_fully_rehashed_swap_is_rejected(self) -> None:
        recs, run = self.run_dir()
        self.d = self.formal_blind(run, want="baseline")
        self.assertEqual(BLIND.aggregate(self.d)["blind_win_rate"], 0.0)
        key = self.key(self.d)
        for k in key["items"].values():  # レビューの再現: 割り当て・順番の名前・本文のハッシュを全部入れ替える
            k["a"], k["b"], k["order"] = k["b"], k["a"], {"AB": "BA", "BA": "AB"}[k["order"]]
        for p in key["pairs"]:
            t = p["text_sha256"]
            p["text_sha256"] = {"baseline": t["candidate"], "candidate": t["baseline"]}
        r2.TestP4AggregateVerifiesKeyBindings.write_key(self, key, rebind=True)  # 記録したハッシュもそろえる
        with self.assertRaisesRegex(ValueError, "各腕の report.md と一致しません"):
            BLIND.aggregate(self.d)
        res = SUMMARY.summarize(recs, "base", "cand", None, False, REGISTRY, blind_dir=self.d)
        self.assertEqual((res["verdict"], res["reason_code"]), ("HOLD", "H3_BLIND_UNRELIABLE"))
        r2.TestP4AggregateVerifiesKeyBindings.write_key(self, {**key, "run_dir": str(self.tmp / "none")}, rebind=True)
        with self.assertRaisesRegex(ValueError, "実行フォルダ"):  # 照合する実行がなければ集計しない
            BLIND.aggregate(self.d)

    def test_verdict_edits_are_checked_against_the_raw_response_and_the_ledger(self) -> None:
        _, run = self.run_dir()
        d = self.formal_blind(run, want="baseline")
        f = d / "judgments-codex.jsonl"
        good = rows_of(f)
        flip = {"A": "B", "B": "A"}
        write_rows(f, [{**r, "verdict": flip[r["verdict"]]} for r in good])  # レビューの再現: 判定だけの書き換え
        with self.assertRaisesRegex(ValueError, "生の応答"):
            BLIND.aggregate(d)
        write_rows(f, [{**r, "verdict": flip[r["verdict"]], "raw": f"WINNER: {flip[r['verdict']]}"} for r in good])
        with self.assertRaisesRegex(ValueError, "台帳"):  # 応答もそろえても、台帳に残した応答と合わない
            BLIND.aggregate(d)
        write_rows(f, good)
        self.assertEqual(BLIND.aggregate(d)["blind_win_rate"], 0.0)

    def test_fake_votes_cannot_be_relabelled_as_real(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        BLIND.judge(d, {f"f{i}": BLIND.fake_judge("prefer-candidate", self.key(d)) for i in (1, 2)})
        edit_json(d / "judge_manifest.json", test_mode=False)
        with self.assertRaisesRegex(ValueError, "台帳"):
            BLIND.aggregate(d)


class TestP15EffectiveIdentityIsRequired(Tmp):
    def test_unverifiable_route_is_refused_before_any_call(self) -> None:
        self.assertEqual(COMMITTED_ROUTES, frozenset({"codex-cli-session", "agy-stream-json"}))
        _, run = self.run_dir(n=1)
        d = self.blind_dir(run)
        claims = self.tmp / "claims"
        CJ.prepare(run, "base", "cand", claims)
        marker, judges = self.marked()  # 同じ実行ファイル・同じ引数を、別の提供元として登録・承認する
        reg = r2.registry_for(judges)
        with mock.patch.object(REG, "VERIFIABLE_ROUTES", COMMITTED_ROUTES):
            with self.assertRaisesRegex(PermissionError, "身元と価格を確かめられません"):
                BLIND.judge(d, judges, ledger(self.tmp / "l.jsonl"), reg)
            with self.assertRaisesRegex(PermissionError, "身元と価格を確かめられません"):
                CJ.judge(claims, judges, ledger(self.tmp / "l.jsonl", "stage1"), registry=reg)
            self.assertTrue(REG.verify({f: j.identity for f, j in judges.items()}, reg, ["codex", "claude"]))
        self.assertFalse(marker.exists())
        self.assertEqual(ledger(self.tmp / "l.jsonl").entries(), [])

    def test_vote_families_must_match_the_registered_identities(self) -> None:
        ids = {"codex": "id-codex", "claude": "id-claude"}
        self.assertEqual(REG.verify(ids, REGISTRY, ["claude", "codex"]), [])
        for families in (["x", "y"], ["codex"], ["codex", "claude", "x"]):
            with self.subTest(families=families):
                self.assertTrue(REG.verify(ids, REGISTRY, families))
        _, run = self.run_dir(n=1)
        d = self.formal_blind(run)
        for f in ("codex", "claude"):
            shutil.copy(d / f"judgments-{f}.jsonl", d / f"judgments-x-{f}.jsonl")
        edit_json(d / "judge_manifest.json", families=["x-claude", "x-codex"])  # 登録と照合した判定役とは別の票を集計させる
        with self.assertRaisesRegex(ValueError, "票の系統"):
            BLIND.aggregate(d)
        edit_json(d / "judge_manifest.json", families=["claude", "codex"])
        shutil.copy(d / "judgments-codex.jsonl", d / "judgments-claude.jsonl")  # 同じ判定役の票を 2 系統に見せる
        with self.assertRaises(ValueError):
            BLIND.aggregate(d)

    def test_claim_votes_must_match_the_registered_identities(self) -> None:
        _, run = self.run_dir(n=1)
        claims = self.tmp / "claims"
        CJ.prepare(run, "base", "cand", claims)
        CJ.judge(claims, {f: claim_judge(f"id-{f}") for f in ("codex", "claude")}, ledger(self.tmp / "l.jsonl", "stage1"),
                 registry=REGISTRY)
        honest = CJ.aggregate(claims, registry=REGISTRY)
        self.assertEqual(honest["usable_reasons"], [])
        for f in ("codex", "claude"):
            shutil.copy(claims / f"judgments-{f}.jsonl", claims / f"judgments-x-{f}.jsonl")
        edit_json(claims / "judge_manifest.json", families=["x-claude", "x-codex"])
        self.assertTrue(any("票の系統" in x for x in CJ.aggregate(claims, registry=REGISTRY)["usable_reasons"]))
        edit_json(claims / "judge_manifest.json", families=honest["families"])
        shutil.copy(claims / "judgments-codex.jsonl", claims / "judgments-claude.jsonl")
        self.assertTrue(any("票の判定役" in x for x in CJ.aggregate(claims, registry=REGISTRY)["usable_reasons"]))


class TestP16CostLogIsMandatory(Tmp):
    def test_removing_or_truncating_a_costlier_log_stays_h0(self) -> None:
        recs, run = self.run_dir()
        neg = [r for r in recs if r["task_id"] in base.NEG_IDS and r["profile_id"] == "cand"]
        self.assertTrue(neg)
        damages = (("deleted", lambda p: p.unlink()), ("stripped", lambda p: p.write_text("{}\n", encoding="utf-8")))
        for name, damage in damages:
            with self.subTest(name):
                for r in neg:  # サブエージェントなどを含む費用ログは、採点の時点の cost_usd（刻印）より高い
                    base.write_cost_log(Path(r["trial_dir"]), 0.4)
                before = SUMMARY.summarize(recs, "base", "cand", None, False, REGISTRY)
                self.assertEqual(before["reason_code"], "H0_INTEGRITY_OR_ERROR")
                for r in neg:
                    damage(Path(r["trial_dir"]) / "stdout.jsonl")
                d = self.formal_blind(run, name=f"blind-{name}")  # レビューの再現: ログを消してから prepare（以前は A1）
                res = SUMMARY.summarize(recs, "base", "cand", None, False, REGISTRY, blind_dir=d)
                self.assertEqual((res["verdict"], res["reason_code"]), ("HOLD", "H0_INTEGRITY_OR_ERROR"))
                self.assertEqual(len(res["metrics"]["integrity"]["cost_log_missing"]), len(neg))
                v2 = V2.decide(recs, "base", "cand", None, None, None, None, False, None, REGISTRY, blind_dir=d)
                self.assertEqual(v2["reason_code"], "H0_INTEGRITY_OR_ERROR")


class TestP18RejudgeIsAnIndependentExecution(Tmp):
    def setUp(self) -> None:
        super().setUp()
        self.items = CAL.load_all()
        self.gate = {**CAL.load_gate(), "min_rejudge_rows": 1}
        self.claims = self.judged("val", "calibration-validation")

    def judged(self, name: str, stage: str, flip: str | None = None) -> Path:
        d = self.tmp / name
        CAL.prepare(self.items, "validation", d)
        jm = CJ.judge(d, {f: claim_judge(f"id-{f}", flip) for f in ("codex", "claude")}, ledger(self.tmp / "l.jsonl", stage),
                      registry=REGISTRY)
        self.assertTrue(jm["complete"], jm["stop_reason"])
        return d

    def criterion(self, rejudge_dir: Path | None) -> dict:
        manifest = json.loads((self.claims / "manifest.json").read_text(encoding="utf-8"))
        res = CAL.evaluate(self.items, CJ.aggregate(self.claims), manifest, self.gate, self.claims, rejudge_dir)
        return next(c for c in res["criteria"] if c["id"] == "REJUDGE")

    def test_the_original_or_a_copy_is_not_a_rejudge(self) -> None:
        self.assertFalse(self.criterion(CJ.aggregate(self.claims))["met"])  # type: ignore[arg-type]  レビューの再現: 元の集計そのもの（以前は変動 0 で合格）
        same = CAL.load_rejudge(self.claims, self.claims)
        self.assertTrue(same.problems)
        self.assertFalse(self.criterion(self.claims)["met"])
        copy = self.tmp / "copy"
        shutil.copytree(self.claims, copy)
        edit_json(copy / "judge_manifest.json", stage="rejudge", ledger_session="another")  # 段階とセッションの名前だけ変えた写し
        for f in ("codex", "claude"):
            path = copy / f"judgments-{f}.jsonl"
            write_rows(path, [{**r, "call": f"made-up-{i}"} for i, r in enumerate(rows_of(path))])
        forged = CAL.load_rejudge(self.claims, copy)
        self.assertTrue(forged.problems)
        self.assertFalse(self.criterion(copy)["met"])

    def test_a_second_execution_is_measured_and_its_votes_are_bound(self) -> None:
        again = self.judged("again", "rejudge")
        ok = CAL.load_rejudge(self.claims, again)
        self.assertEqual(ok.problems, [])
        self.assertTrue(self.criterion(again)["met"])
        wrong = self.judged("wrong-stage", "calibration-validation")
        self.assertTrue(CAL.load_rejudge(self.claims, wrong).problems)
        flipped = self.judged("flipped", "rejudge", flip="F01")
        moved = CAL.load_rejudge(self.claims, flipped)
        self.assertEqual(moved.problems, [])
        self.assertFalse(self.criterion(flipped)["met"])
        for f in ("codex", "claude"):  # 再判定の票を書き換えて変動を隠す
            path = flipped / f"judgments-{f}.jsonl"
            shutil.copy(again / path.name, path)
        self.assertFalse(self.criterion(flipped)["met"])


class TestNewALedgerIsDedicated(Tmp):
    def test_judge_outputs_cannot_be_the_ledger(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        spent = ledger(self.tmp / "l.jsonl")
        for i in range(40):
            spent.charge("codex", f"item_{i}", 1, Decimal("0.5"))
        manifest = d / "judge_manifest.json"
        shutil.copy(self.tmp / "l.jsonl", manifest)  # レビューの再現: 判定が消すファイルに過去の支出がある
        before = manifest.read_bytes()
        link, hard, inside = self.tmp / "link.jsonl", self.tmp / "hard.jsonl", d / "own-ledger.jsonl"
        link.symlink_to(manifest)
        os.link(manifest, hard)
        for path in (manifest, link, hard, d / "judgments-codex.jsonl", self.tmp / "key_secret.json", self.tmp, Path(os.devnull)):
            with self.subTest(path=path.name), self.assertRaises(ValueError):
                BLIND.judge(d, self.pair(d), ledger(path), REGISTRY)
        with self.assertRaisesRegex(ValueError, "の外の専用のファイル"):  # 名前が違っても判定のフォルダの中は使わない
            BLIND.judge(d, self.pair(d), ledger(inside), REGISTRY)
        self.assertEqual(manifest.read_bytes(), before)  # 拒むのは出力を消す前
        other = self.tmp / "notes.jsonl"
        other.write_text('{"note": "台帳ではない"}\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "台帳ではない"):
            ledger(other)

    def test_real_judging_uses_only_the_registered_ledger(self) -> None:
        _, run = self.run_dir(n=1)
        d = self.blind_dir(run)
        marker, judges = self.marked()
        reg = r2.registry_for(judges)
        budget = {**r2.approved_budget(), "ledger": str(self.tmp / "l.jsonl")}
        for path, b in ((self.tmp / "fresh.jsonl", budget), (self.tmp / "l.jsonl", {**budget, "ledger": None})):
            with self.subTest(path=path.name), self.assertRaisesRegex(PermissionError, "登録した台帳"):
                # 新しい台帳を選んで支出を 0 に戻せない
                BLIND.judge(d, judges, BUDGET.Ledger(path, b, "blind", 80, Decimal(50)), reg)
        self.assertFalse(marker.exists())
        self.assertEqual(BUDGET.load_budget()["ledger"], "/home/box/coder-state/ahe-judge-ledger.jsonl")

    def test_previous_spending_counts_in_the_next_run(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        BLIND.judge(d, self.pair(d), ledger(self.tmp / "l.jsonl"), REGISTRY)
        self.assertEqual(len(BUDGET.read_calls(self.tmp / "l.jsonl")), 48)
        BLIND.judge(d, self.pair(d), ledger(self.tmp / "l.jsonl"), REGISTRY)  # 48 + 48 = 96 回は上限の 80 回を超える
        manifest = json.loads((d / "judge_manifest.json").read_text(encoding="utf-8"))
        self.assertIn("S2", manifest["stop_reason"])
        self.assertEqual(len(BUDGET.read_calls(self.tmp / "l.jsonl")), 48)


class TestNewBBlindStageOnly(Tmp):
    def test_blind_judging_cannot_use_another_stage(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        marker, judges = self.marked()
        with self.assertRaisesRegex(PermissionError, "段階 blind"):  # レビューの再現: calibration-tuning の枠で 48 回呼べた
            BLIND.judge(d, judges, ledger(self.tmp / "l.jsonl", "calibration-tuning"), r2.registry_for(judges))
        with self.assertRaises(SystemExit) as cm, mock.patch("sys.stderr"):  # CLI からも段階を選べない
            BLIND.main(["judge", "--blind-dir", str(d), "--fake-judge", "tie", "--stage", "calibration-tuning"])
        self.assertEqual(cm.exception.code, 2)
        self.assertFalse(marker.exists())
        self.assertEqual(ledger(self.tmp / "l.jsonl").entries(), [])


class TestNewCPricingComesFromTheRegisteredIdentity(Tmp):
    def test_renaming_a_judge_does_not_change_its_price_or_run_it(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        marker, judges = self.marked()
        reg = r2.registry_for(judges)
        renamed = {"claude-x": judges["codex"], "claude": judges["claude"]}
        with self.assertRaisesRegex(PermissionError, "身元と価格を確かめられません"):  # レビューの再現: codex を claude-x に変える
            BLIND.judge(d, renamed, ledger(self.tmp / "l.jsonl", usd="5"), reg)
        # 登録の系統名に claude を含めても、価格は登録のモデル（gpt）で決まり、$5 の上限を超えるので始めない
        reg = {"approved_by": "test", "judges": [base.registry_entry("claude-x", "openai", judges["codex"].identity),
                                                 base.registry_entry("claude", "anthropic", judges["claude"].identity)]}
        self.assertEqual(REG.pricing(renamed, reg)["claude-x"], ("codex", "gpt-6.2-astra"))
        BLIND.judge(d, renamed, ledger(self.tmp / "l.jsonl", usd="5"), reg)
        self.assertIn("S2", json.loads((d / "judge_manifest.json").read_text(encoding="utf-8"))["stop_reason"])
        self.assertFalse(marker.exists())
        self.assertEqual(ledger(self.tmp / "l.jsonl").entries(), [])

    def test_unknown_configurations_are_rejected(self) -> None:
        judges = {"codex": claim_judge("id-codex"), "claude": claim_judge("id-claude")}
        unknown = {"approved_by": "test", "judges": [{**e, "model": "unknown-model"} for e in REGISTRY["judges"]]}
        for reg, why in ((unknown, "価格表"), ({**REGISTRY, "approved_by": None}, "承認")):
            with self.subTest(why=why), self.assertRaisesRegex(PermissionError, why):
                REG.pricing(judges, reg)
        _, run = self.run_dir(n=1)
        claims = self.tmp / "claims"
        CJ.prepare(run, "base", "cand", claims)
        with self.assertRaisesRegex(ValueError, "--model"):  # 安いモデルの自己申告で見積もりを下げられない
            CJ.judge(claims, judges, ledger(self.tmp / "l.jsonl", "stage1"), {"codex": "claude-haiku-5-5"}, registry=REGISTRY)


if __name__ == "__main__":
    unittest.main()
