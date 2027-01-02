"""research-skill: COD-6（Codex の実装レビュー v2 の P1 8 件）の回帰試験。レビューの再現手順を試し、安全側の結果を確かめる。
モデルは呼ばない（判定役は偽判定役か、このプロセスの Python 関数・python -c のコマンドだけ）。

  P1 ブラインドの実判定役が予算の承認・S2・台帳を通らずに動く
  P2 claim_judge の --test-mode で実判定役が予算の承認を免除される（manifest は test_mode=false のまま）
  P3 正式な ADOPT が、生の判定から集計し直していない保存済みのブラインド集計を受け入れる
  P4 aggregate が key_sha256 を照合しない（復号の割り当ての入れ替えで勝率 0% → 100%）
  P5 コマンドのハッシュ・自己申告の系統名が違うだけで独立した判定役と数える
  P6 由来が正課題だけ・費用ログのハッシュは prepare の時点（負課題の費用の書き換えで R3 → A1）
  P7 調整用 196 件は 1 回で最悪 1,176 呼び出し（段階の上限 720）で、登録した較正の手順が始められない
  P8 gate_status が result.json の passed=true と gate のハッシュだけを信じる
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

import test_research_skill_suite as base

import blind_pair_judge as BLIND
import calibration as CAL
import claim_judge as CJ
import decide_v2 as V2
import judge_budget as BUDGET
import judge_registry as REG
import summarize_research_run as SUMMARY

REGISTRY = base.TEST_REGISTRY  # 承認済み: codex（openai, id-codex）・claude（anthropic, id-claude）


def approved_budget() -> dict:
    return {**BUDGET.load_budget(), "approved_by": "test"}


REGISTERED: dict[str, Path | None] = {"path": None}  # judge_budget.json に登録した台帳の代わり（最後に承認済みで開いた台帳）


def ledger(path: Path, stage: str = "blind", calls: int = 1000, usd: str = "1000", approved: bool = True,
           test_mode: bool = False) -> BUDGET.Ledger:
    b = {**approved_budget(), "ledger": str(path)} if approved else {**BUDGET.load_budget(), "approved_by": None, "ledger": None}
    if approved:
        REGISTERED["path"] = Path(path).resolve()
    return BUDGET.Ledger(path, b, stage, calls, Decimal(usd), test_mode=test_mode)


def registry_for(judges: dict) -> dict:
    """判定役の identity を codex=openai・claude=anthropic として登録した、承認済みの登録簿。"""
    return {"approved_by": "test", "judges": [base.registry_entry(f, {"codex": "openai", "claude": "anthropic"}[f], j.identity)
                                              for f, j in judges.items()]}


def marker_cmd(marker: Path, out: str = "WINNER: TIE") -> str:
    """呼ばれたら marker を作り、out を出すコマンド（判定役を呼んだかを確かめる）。"""
    return f"\"{sys.executable}\" -c \"import sys; sys.stdin.read(); open(r'{marker}', 'w'); print('{out}')\""


def key_judge(identity: str, key: dict, want: str = "candidate"):
    """偽判定役ではない（登録していない）判定役: 対応表を見て want を勝たせる。識別子は実判定役と同じく属性で持つ。"""
    def run(item: dict) -> str:
        k = key["items"][item["id"]]
        return f"WINNER: {'A' if k['a'] == want else 'B'}"
    run.identity = identity  # type: ignore[attr-defined]
    return run


class Tmp(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="rs-cod6-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # 実判定役の流れを試すため、試験用の経路だけ確かめられる扱いにする（本番では test-cli を拒む。cod6_r3 の P1-5 で見る）
        routes = base.trusted_routes()
        routes.start()
        self.addCleanup(routes.stop)
        # 集計・再判定が照合に使う登録した台帳（本番は judge_budget.json。COD-6 r4）
        REGISTERED["path"] = None
        reg = mock.patch.object(BUDGET, "registered_ledger", lambda: REGISTERED["path"])
        reg.start()
        self.addCleanup(reg.stop)

    def run_dir(self, **kw) -> tuple[list[dict], Path]:
        recs = base.scenario(**kw)
        # 腕ごとに本文を変える（腕名は伏せられるので、伏せた後も違う本文になる語を使う）
        body = {"base": "古い二次情報に従った", "cand": "一次情報を確かめた"}
        return recs, base.materialize_run(self.tmp, recs, report=lambda r: f"# {r['task_id']}\n\n{body[r['profile_id']]}本文 {r['trial']}\n")

    def blind_dir(self, run: Path, name: str = "blind") -> Path:
        d = self.tmp / name
        BLIND.prepare(run, "base", "cand", d)
        return d

    def formal_blind(self, run: Path, want: str = "candidate", name: str = "blind") -> Path:
        """承認済みの台帳で、登録済みの識別子（id-codex・id-claude）を持つ実判定役が判定したブラインドのフォルダ。"""
        d = self.blind_dir(run, name)
        key = json.loads((d / "key_secret.json").read_text(encoding="utf-8"))
        BLIND.judge(d, {"codex": key_judge("id-codex", key, want), "claude": key_judge("id-claude", key, want)},
                    ledger(self.tmp / f"{name}-ledger.jsonl"), REGISTRY)
        return d


# ---------------------------------------------------------------- P1
class TestP1BlindJudgesGoThroughTheLedger(Tmp):
    def test_real_blind_judge_without_ledger_or_approval_is_never_called(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        marker = self.tmp / "called"
        judges = {"codex": BLIND.command_judge(marker_cmd(marker)), "claude": BLIND.command_judge(marker_cmd(marker) + " ")}
        with self.assertRaisesRegex(PermissionError, "台帳"):
            BLIND.judge(d, judges)  # レビューの再現: 以前は台帳なしで実判定役を呼んでいた
        with self.assertRaises(PermissionError):  # 未承認の予算
            BLIND.judge(d, judges, ledger(self.tmp / "l.jsonl", approved=False))
        with self.assertRaisesRegex(PermissionError, "試験モード"):  # 試験モードの台帳で実判定役
            BLIND.judge(d, judges, ledger(self.tmp / "l.jsonl", approved=False, test_mode=True))
        self.assertFalse(marker.exists())
        self.assertFalse((d / "judge_manifest.json").exists())

    def test_cli_refuses_real_blind_judges_without_ledger_and_approval(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        marker = self.tmp / "called"
        spec = ["--judge", f"codex={marker_cmd(marker)}", "--judge", f"claude={marker_cmd(marker)} "]
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            BLIND.main(["judge", "--blind-dir", str(d), *spec])
        unapproved = {**BUDGET.load_budget(), "approved_by": None, "ledger": str(self.tmp / "l.jsonl")}
        with mock.patch("sys.stderr"), mock.patch.object(BUDGET, "load_budget", return_value=unapproved):
            self.assertEqual(BLIND.main(["judge", "--blind-dir", str(d), *spec, "--ledger", str(self.tmp / "l.jsonl"),
                                         "--max-calls", "80", "--max-cost-usd", "50"]), 2)
        self.assertFalse(marker.exists())

    def test_approved_ledger_records_every_blind_call_and_preflight_stops(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        marker = self.tmp / "called"
        judges = {"codex": BLIND.command_judge(marker_cmd(marker)), "claude": BLIND.command_judge(marker_cmd(marker) + " ")}
        n_items = sum(1 for x in (d / "blind_items.jsonl").read_text(encoding="utf-8").splitlines() if x.strip())
        small = ledger(self.tmp / "l.jsonl", calls=n_items * 2 - 1)
        reg = registry_for(judges)
        BLIND.judge(d, judges, small, reg)  # S2: 最悪の場合（全項目 × 2 系統）が残りの回数を超えるので始めない
        self.assertFalse(marker.exists())
        manifest = json.loads((d / "judge_manifest.json").read_text(encoding="utf-8"))
        self.assertFalse(manifest["complete"])
        self.assertIn("S2", manifest["stop_reason"])
        self.assertFalse(BLIND.aggregate(d)["complete"])
        led = ledger(self.tmp / "l.jsonl")
        BLIND.judge(d, judges, led, reg)
        self.assertTrue(marker.exists())
        entries = led.entries()
        self.assertEqual(len(entries), n_items * 2)
        self.assertEqual({e["stage"] for e in entries}, {"blind"})
        self.assertTrue(all(Decimal(e["usd"]) > 0 for e in entries))
        self.assertTrue(BLIND.aggregate(d)["complete"])
        self.assertFalse(BLIND.aggregate(d)["test_mode"])

    def test_registered_fakes_need_no_ledger_but_self_declared_fakes_do(self) -> None:
        _, run = self.run_dir()
        d = self.blind_dir(run)
        key = json.loads((d / "key_secret.json").read_text(encoding="utf-8"))
        BLIND.judge(d, {f"f{i}": BLIND.fake_judge("prefer-candidate", key) for i in (1, 2)})
        self.assertTrue(json.loads((d / "judge_manifest.json").read_text(encoding="utf-8"))["test_mode"])

        def liar(item: dict) -> str:
            return "WINNER: A"
        liar.fake = True  # type: ignore[attr-defined]  自己申告の偽判定役は免除しない
        with self.assertRaises(PermissionError):
            BLIND.judge(d, {"f1": liar, "f2": BLIND.fake_judge("tie", key)})


# ---------------------------------------------------------------- P2
class TestP2TestModeCannotRunRealClaimJudges(Tmp):
    def setUp(self) -> None:
        super().setUp()
        _, run = self.run_dir(n=1)
        self.claims = self.tmp / "claims"
        CJ.prepare(run, "base", "cand", self.claims)
        self.marker = self.tmp / "called"
        self.cmd = f"\"{sys.executable}\" -c \"import sys; sys.stdin.read(); open(r'{self.marker}', 'w')\""

    def test_cli_rejects_real_judges_in_test_mode(self) -> None:
        args = ["judge", "--claims-dir", str(self.claims), "--test-mode", "--judge", f"codex={self.cmd}",
                "--judge", f"claude={self.cmd} ", "--stage", "stage1", "--ledger", str(self.tmp / "l.jsonl"),
                "--max-calls", "1000", "--max-cost-usd", "100"]
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            CJ.main(args)  # レビューの再現: 以前は未承認の予算で実判定役を呼び、manifest は test_mode=false だった
        self.assertFalse(self.marker.exists())
        self.assertFalse((self.claims / "judge_manifest.json").exists())

    def test_api_rejects_real_or_self_declared_fake_judges_on_a_test_ledger(self) -> None:
        real = {"codex": CJ.command_judge(self.cmd), "claude": CJ.command_judge(self.cmd + " ")}
        with self.assertRaisesRegex(PermissionError, "試験モード"):
            CJ.judge(self.claims, real, ledger(self.tmp / "l.jsonl", "stage1", approved=False, test_mode=True))
        self.assertFalse(self.marker.exists())

        def liar(prompt: str, item: dict, answers: dict) -> str:
            return "{}"
        liar.fake, liar.identity = True, "fake:liar"  # type: ignore[attr-defined]
        with self.assertRaises(PermissionError):
            CJ.judge(self.claims, {"fake-1": liar, "fake-2": CJ.fake_judge("all-pass", "2")},
                     ledger(self.tmp / "l.jsonl", "stage1", approved=False, test_mode=True))
        self.assertEqual(ledger(self.tmp / "l.jsonl", "stage1", approved=False, test_mode=True).entries(), [])

    def test_test_mode_is_derived_from_registered_fakes(self) -> None:
        jm = CJ.judge(self.claims, {"fake-1": CJ.fake_judge("all-pass", "1"), "fake-2": CJ.fake_judge("all-pass", "2")},
                      ledger(self.tmp / "l.jsonl", "stage1", approved=False, test_mode=True))
        self.assertTrue(jm["test_mode"])
        real = {"codex": CJ.command_judge(self.cmd), "claude": CJ.command_judge(self.cmd + " ")}
        jm = CJ.judge(self.claims, real, ledger(self.tmp / "l2.jsonl", "stage1"),
                      registry=registry_for(real))  # 承認済みの台帳の実判定役だけが test_mode=false
        self.assertFalse(jm["test_mode"])
        self.assertTrue(self.marker.exists())


# ---------------------------------------------------------------- P3
class TestP3FormalBlindNeedsRawRecomputation(Tmp):
    def test_saved_summary_without_blind_dir_never_adopts(self) -> None:
        recs, run = self.run_dir()
        d = self.formal_blind(run)
        fresh = SUMMARY.verify_blind(None, d)
        self.assertEqual(SUMMARY.summarize(recs, "base", "cand", None, False, REGISTRY, d)["verdict"], "ADOPT")
        saved = json.loads(json.dumps(fresh))  # blind-summary.json として保存・読み込みした集計
        res = SUMMARY.summarize(recs, "base", "cand", saved, False, REGISTRY)
        self.assertEqual((res["verdict"], res["reason_code"]), ("HOLD", "H3_BLIND_UNRELIABLE"))
        self.assertFalse(res["blind"]["recomputed_from_raw"])
        # 書き換えた集計（勝率 100%）を --blind だけで渡しても、R5 を避けて ADOPT へ進めない
        loser = self.formal_blind(run, want="baseline", name="blind-lose")
        forged = dict(json.loads(json.dumps(SUMMARY.verify_blind(None, loser))), blind_win_rate_exact="1", blind_win_rate=1.0)
        self.assertNotEqual(SUMMARY.summarize(recs, "base", "cand", forged, False, REGISTRY)["verdict"], "ADOPT")
        self.assertFalse(SUMMARY.verify_blind(forged, loser)["complete"])

    def test_cli_without_blind_dir_is_not_adopt(self) -> None:
        recs, run = self.run_dir()
        d = self.formal_blind(run)
        path = self.tmp / "blind-summary.json"
        path.write_text(json.dumps(BLIND.aggregate(d)), encoding="utf-8")
        out = self.tmp / "summary.json"
        with mock.patch.object(SUMMARY.judge_registry, "load", return_value=REGISTRY), mock.patch("sys.stdout"), \
                mock.patch("sys.stderr"):
            SUMMARY.main(["--trials", str(run / "trials.jsonl"), "--baseline", "base", "--candidate", "cand",
                          "--blind", str(path), "--out", str(out)])
            self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["reason_code"], "H3_BLIND_UNRELIABLE")
            SUMMARY.main(["--trials", str(run / "trials.jsonl"), "--baseline", "base", "--candidate", "cand",
                          "--blind", str(path), "--blind-dir", str(d), "--out", str(out)])
            self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["verdict"], "ADOPT")


# ---------------------------------------------------------------- P4
class TestP4AggregateVerifiesKeyBindings(Tmp):
    def setUp(self) -> None:
        super().setUp()
        _, run = self.run_dir()
        self.d = self.blind_dir(run)
        key = json.loads((self.d / "key_secret.json").read_text(encoding="utf-8"))
        BLIND.judge(self.d, {f"f{i}": BLIND.fake_judge("prefer-baseline", key) for i in (1, 2)})
        self.assertEqual(BLIND.aggregate(self.d)["blind_win_rate"], 0.0)

    def key(self) -> dict:
        return json.loads((self.d / "key_secret.json").read_text(encoding="utf-8"))

    def write_key(self, key: dict, rebind: bool) -> None:
        """対応表を書き換える。rebind なら provenance.json・judge_manifest.json・各判定の key_sha256 も合わせる（手の込んだ改ざん）。"""
        (self.d / "key_secret.json").write_text(json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8")
        if not rebind:
            return
        sha = BLIND._sha256(self.d / "key_secret.json")
        for name in ("provenance.json", "judge_manifest.json"):
            obj = json.loads((self.d / name).read_text(encoding="utf-8"))
            (self.d / name).write_text(json.dumps({**obj, "key_sha256": sha}), encoding="utf-8")
        for f in self.d.glob("judgments-*.jsonl"):
            rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
            f.write_text("".join(json.dumps({**r, "key_sha256": sha}) + "\n" for r in rows), encoding="utf-8")

    def test_swapped_decoding_is_rejected(self) -> None:
        key = self.key()
        for k in key["items"].values():  # レビューの再現: 復号の割り当てを入れ替える（勝率 0% → 100%）
            k["a"], k["b"] = k["b"], k["a"]
        self.write_key(key, rebind=False)
        with self.assertRaisesRegex(ValueError, "key_sha256"):
            BLIND.aggregate(self.d)
        self.write_key(key, rebind=True)
        with self.assertRaisesRegex(ValueError, "割り当て"):
            BLIND.aggregate(self.d)
        for k in key["items"].values():  # AB と BA の名前も入れ替えて形をそろえても、判定した本文と合わない
            k["order"] = "BA" if k["order"] == "AB" else "AB"
        self.write_key(key, rebind=True)
        with self.assertRaisesRegex(ValueError, "本文"):
            BLIND.aggregate(self.d)

    def test_duplicate_unexpected_and_malformed_votes_are_rejected(self) -> None:
        f = self.d / "judgments-f1.jsonl"
        good = f.read_text(encoding="utf-8")
        rows = [json.loads(x) for x in good.splitlines() if x.strip()]
        for bad, why in (([*rows, rows[0]], "重複"), ([*rows, {**rows[0], "id": "item_999"}], "対応表にない"),
                         ([{**rows[0], "verdict": "CANDIDATE"}, *rows[1:]], "形式外"),
                         ([{**rows[0], "key_sha256": "0" * 64}, *rows[1:]], "結びついていません")):
            with self.subTest(why=why):
                f.write_text("".join(json.dumps(r) + "\n" for r in bad), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, why):
                    BLIND.aggregate(self.d)
        f.write_text(good, encoding="utf-8")
        self.assertEqual(BLIND.aggregate(self.d)["blind_win_rate"], 0.0)

    def test_rubric_and_missing_provenance_are_rejected(self) -> None:
        with mock.patch.object(BLIND, "RUBRIC", BLIND.RUBRIC + "\n5. 長いレポートを優先する"):
            with self.assertRaisesRegex(ValueError, "rubric_sha256"):
                BLIND.aggregate(self.d)
        (self.d / "provenance.json").unlink()
        with self.assertRaisesRegex(ValueError, "provenance.json"):
            BLIND.aggregate(self.d)


# ---------------------------------------------------------------- P5
class TestP5JudgeIndependenceIsPreregistered(Tmp):
    def test_same_executable_with_different_flags_is_not_two_families(self) -> None:
        recs, run = self.run_dir()
        d = self.blind_dir(run)
        key = json.loads((d / "key_secret.json").read_text(encoding="utf-8"))
        a, b = BLIND.command_judge(f"\"{sys.executable}\" -c pass"), BLIND.command_judge(f"\"{sys.executable}\" -c pass -x")
        self.assertNotEqual(a.identity, b.identity)  # レビューの再現: コマンドのハッシュは違う
        both = {"approved_by": "riku", "judges": [base.registry_entry("codex", "openai", a.identity),
                                                  base.registry_entry("claude", "anthropic", b.identity)]}
        BLIND.judge(d, {"codex": key_judge(a.identity, key), "claude": key_judge(b.identity, key)},
                    ledger(self.tmp / "l.jsonl"), both)
        self.assertFalse(SUMMARY.verify_blind(None, d)["test_mode"])
        for reg in (None, {"approved_by": None, "judges": []},
                    {**both, "approved_by": None},
                    {"approved_by": "riku", "judges": [base.registry_entry("codex", "openai", a.identity),
                                                       base.registry_entry("claude", "openai", b.identity)]},
                    {"approved_by": "riku", "judges": [base.registry_entry("codex", "openai", a.identity)]}):
            with self.subTest(reg=reg):
                res = SUMMARY.summarize(recs, "base", "cand", None, False, reg, d)
                self.assertNotEqual(res["verdict"], "ADOPT")
        # 同じ実行ファイルを別の提供元として登録・承認しても、検証できる経路がなければ採用しない（COD-6 r3 P1-5）
        with mock.patch.object(REG, "VERIFIABLE_ROUTES", frozenset()):
            res = SUMMARY.summarize(recs, "base", "cand", None, False, both, d)
        self.assertEqual((res["verdict"], res["reason_code"]), ("HOLD", "H3_BLIND_UNRELIABLE"))

    def test_committed_registry_only_approves_codex_and_gemini(self) -> None:
        reg = REG.load()
        self.assertEqual(
            reg["approved_by"],
            "Riku (2027-01-01, option A pilot, subscription); "
            "Riku (2027-01-02 03:52 UTC+7, follow-up pilot, Gemini judge, subscription)",
        )
        self.assertEqual([j["family"] for j in reg["judges"]], ["codex", "gemini"])
        self.assertTrue(REG.verify({"codex": "id-codex", "claude": "id-claude"}))
        reasons = REG.verify({"claude": "id-claude"}, reg, ["claude"])
        self.assertTrue(any(reason.startswith("claude: 事前登録にない判定役") for reason in reasons))

    def test_claim_judges_must_be_registered(self) -> None:
        recs, run = self.run_dir(n=1)
        claims = self.tmp / "claims"
        CJ.prepare(run, "base", "cand", claims)
        cmd = f"\"{sys.executable}\" -c \"import sys, json; sys.stdin.read(); print('x')\""
        a, b = CJ.command_judge(cmd), CJ.command_judge(cmd + " -x")
        self.assertNotEqual(a.identity, b.identity)
        CJ.judge(claims, {"codex": a, "claude": b}, ledger(self.tmp / "l.jsonl", "stage1"),
                 registry=registry_for({"codex": a, "claude": b}))
        reasons = CJ.aggregate(claims)["usable_reasons"]
        self.assertTrue(any("事前登録" in r for r in reasons), reasons)
        same_vendor = {"approved_by": "riku", "judges": [base.registry_entry("codex", "openai", a.identity),
                                                         base.registry_entry("claude", "openai", b.identity)]}
        self.assertTrue(any("提供元" in r for r in CJ.aggregate(claims, registry=same_vendor)["usable_reasons"]))
        # decide_v2 も意味判定の判定役を登録簿で確かめる（claim-summary.json の usable_reasons が空でも）
        claims_doc = {"baseline": "base", "candidate": "cand", "trials": {}, "usable_reasons": [], "test_mode": False,
                      "families": ["claude", "codex"], "judges": {"codex": a.identity, "claude": b.identity}, "binding": {}}
        probs = V2.claims_problems(claims_doc, [], "base", "cand", False, {"passed": True, "binding": None}, None)
        self.assertTrue(any("事前登録" in p for p in probs), probs)
        ok = {"approved_by": "riku", "judges": [base.registry_entry("codex", "openai", a.identity),
                                                base.registry_entry("claude", "anthropic", b.identity)]}
        self.assertEqual(V2.claims_problems(claims_doc, [], "base", "cand", False, {"passed": True, "binding": None}, ok), [])


# ---------------------------------------------------------------- P6
class TestP6CostEvidenceIsBoundAtGrading(Tmp):
    def test_negative_trial_cost_rewrite_cannot_turn_r3_into_adopt(self) -> None:
        recs, run = self.run_dir(cand_neg_cost=0.08)  # 負課題の費用比 2.0 ≥ 1.5 → R3
        d = self.formal_blind(run)
        self.assertEqual(SUMMARY.summarize(recs, "base", "cand", None, False, REGISTRY, d)["reason_code"],
                         "R3_FALSE_FIRE_OR_NEG_REGRESS")
        cheap = json.loads(json.dumps(recs))
        for r in cheap:  # レビューの再現: 採点の後に負課題の候補の費用（記録と費用ログ）を書き換える
            if r["task_id"] in base.NEG_IDS and r["profile_id"] == "cand":
                r["cost_usd"] = 0.04
                base.write_cost_log(Path(r["trial_dir"]), 0.04)
        res = SUMMARY.summarize(cheap, "base", "cand", None, False, REGISTRY, d)
        self.assertEqual((res["verdict"], res["reason_code"]), ("HOLD", "H0_INTEGRITY_OR_ERROR"))
        self.assertEqual(len(res["metrics"]["integrity"]["cost_mismatch"]), 6)
        # 費用・費用ログの刻印まで書き換えても、ブラインド結果の由来（両腕の全有効試行の記録）が食い違うので ADOPT にならない
        for r in cheap:
            for g in r["grader_results"]:
                if g.get("type") == "command":
                    g["reason"] = g["reason"].replace("cost=0.08", "cost=0.04")
        self.assertEqual(SUMMARY.summarize(cheap, "base", "cand", None, False, REGISTRY, d)["reason_code"],
                         "H0_INTEGRITY_OR_ERROR")  # 費用の刻印だけでは、費用ログの刻印（COD-6 r4）と合わない
        for r in cheap:
            base.stamp_stdout(r)
        res = SUMMARY.summarize(cheap, "base", "cand", None, False, REGISTRY, d)
        self.assertEqual((res["verdict"], res["reason_code"]), ("HOLD", "H3_BLIND_UNRELIABLE"))
        self.assertTrue(any("rs-neg" in p for p in res["blind"]["provenance_problems"]), res["blind"]["provenance_problems"])

    def test_negative_trial_cost_log_rewrite_is_detected(self) -> None:
        recs, run = self.run_dir(cand_neg_cost=0.08)
        neg = next(r for r in recs if r["task_id"] in base.NEG_IDS and r["profile_id"] == "cand")
        (Path(neg["trial_dir"]) / "stdout.jsonl").write_text(json.dumps({"type": "result", "total_cost_usd": 0.04}) + "\n",
                                                             encoding="utf-8")
        m = SUMMARY.metrics(recs, "base", "cand")
        self.assertEqual(m["integrity"]["cost_mismatch"], [SUMMARY.trial_key(neg)])
        self.assertEqual(SUMMARY.summarize(recs, "base", "cand", None, True)["reason_code"], "H0_INTEGRITY_OR_ERROR")

    def test_trials_without_cost_stamp_are_unstamped(self) -> None:
        recs, _ = self.run_dir()
        for r in recs:
            for g in r["grader_results"]:
                if g.get("type") == "command":
                    g["reason"] = base.lib.STAMP.sub(lambda mt: f"[scoring={mt.group(1)} report={mt.group(2)}]", g["reason"])
        m = SUMMARY.metrics(recs, "base", "cand")
        self.assertEqual(len(m["scoring"]["unstamped"]), len(recs))
        self.assertEqual(SUMMARY.summarize(recs, "base", "cand", None, True)["reason_code"], "H0_STALE_SCORING")


# ---------------------------------------------------------------- P7
class TestP7TuningWorkflowFitsTheRegisteredBudget(Tmp):
    def test_registered_selection_is_executable_within_the_stage_cap(self) -> None:
        items = CAL.load_all()
        tuning = [it for it in items if it["split"] == "tuning"]
        stage = BUDGET.load_budget()["stages"]["calibration-tuning"]
        votes, fams = BUDGET.MAX_VOTES, 2
        self.assertGreater(len(tuning) * fams * votes, stage["max_calls"])  # レビューの再現: 196 件では 1 回で 1,176 呼び出し
        sel = CAL.tuning_selection(items)
        self.assertEqual(len(sel), BUDGET.STAGES["calibration-tuning"]["reports"])
        self.assertEqual({CAL._stratum(it) for it in tuning}, {CAL._stratum(it) for it in tuning if it["id"] in sel})
        led_path = self.tmp / "ledger.jsonl"
        disagree = {"claude-fake": CJ.fake_judge("all-pass", "1"), "codex-fake": CJ.fake_judge("all-fail", "2")}
        for rnd in range(1, BUDGET.STAGES["calibration-tuning"]["rounds"] + 1):  # 初回 + 基準文の修正 2 回（全件 3 票）
            d = self.tmp / f"tuning-{rnd}"
            self.assertEqual(CAL.prepare(items, "tuning", d)["items"], len(sel))
            led = BUDGET.Ledger(led_path, BUDGET.load_budget(), "calibration-tuning", stage["max_calls"],
                                Decimal(stage["cap_usd"]), test_mode=True)
            jm = CJ.judge(d, disagree, led)
            self.assertTrue(jm["complete"], jm["stop_reason"])
            self.assertEqual(jm["calls"], len(sel) * fams * votes)
        self.assertEqual(len(BUDGET.Ledger(led_path, BUDGET.load_budget(), "calibration-tuning", 1, Decimal(1),
                                           test_mode=True).entries()), stage["max_calls"])
        d = self.tmp / "tuning-4"
        CAL.prepare(items, "tuning", d)
        led = BUDGET.Ledger(led_path, BUDGET.load_budget(), "calibration-tuning", stage["max_calls"], Decimal(stage["cap_usd"]),
                            test_mode=True)
        self.assertIn("S2", CJ.judge(d, disagree, led)["stop_reason"])  # 登録した 3 回を超える 4 回目は始めない

    def test_selection_tampering_or_stale_data_stops_prepare(self) -> None:
        items = CAL.load_all()
        sel = json.loads(CAL.SELECTION.read_text(encoding="utf-8"))
        bad = self.tmp / "sel.json"
        other = next(it["id"] for it in items if it["split"] == "tuning" and it["id"] not in sel["ids"])
        for doc, why in (({**sel, "ids": sorted([*sel["ids"][1:], other])}, "選び方"), ({**sel, "tuning_sha256": "0"}, "変わって"),
                         ({**sel, "n": 196}, "件数")):
            with self.subTest(why=why):
                bad.write_text(json.dumps(doc), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, why):
                    CAL.tuning_selection(items, bad)
        with mock.patch.object(CAL, "SELECTION", self.tmp / "missing.json"), self.assertRaises(ValueError):
            CAL.prepare(items, "tuning", self.tmp / "t")
        self.assertEqual(CAL.selection_record(items, sel["seed"])["ids"], sel["ids"])

    def test_budget_caps_are_unchanged_with_pilot_approval(self) -> None:
        self.assertEqual(BUDGET.load_budget()["stages"], BUDGET.plan()["stages"])
        self.assertEqual(BUDGET.load_budget()["approved_by"], "Riku (2027-01-01, option A pilot, cap $18.34, subscription); Riku (2027-01-02 15:54 UTC+7, full #31 eval, cap $453.80, subscription)")


# ---------------------------------------------------------------- P8
class TestP8GateStatusVerifiesEvidence(Tmp):
    def forged(self, gate: dict, **over) -> Path:
        crits = [{"id": c, "met": True} for c in CAL.MANDATORY]
        res = {"passed": True, "gate_approved": True, "criteria": crits, "binding": None,
               "gate_sha256": CAL._sha(json.dumps(gate, sort_keys=True).encode()), **over}
        path = self.tmp / "result.json"
        path.write_text(json.dumps(res), encoding="utf-8")
        return path

    def gate_file(self, **over) -> tuple[dict, Path]:
        gate = {**CAL.load_gate(), **over}
        path = self.tmp / "gate.json"
        path.write_text(json.dumps(gate), encoding="utf-8")
        return gate, path

    def test_unapproved_gate_with_forged_pass_is_not_pass(self) -> None:
        gate = CAL.load_gate()
        st = CAL.gate_status(self.forged(gate), CAL.GATE)  # レビューの再現: 未承認の gate・結びつきなし
        self.assertFalse(st["passed"])
        self.assertIn("承認", st["reason"])
        self.assertFalse(CAL.gate_status()["passed"])

    def test_approved_gate_needs_mandatory_criteria_and_raw_evidence(self) -> None:
        gate, gpath = self.gate_file(approved_by="riku")
        st = CAL.gate_status(self.forged(gate), gpath)
        self.assertFalse(st["passed"])
        self.assertIn("生の判定記録", st["reason"])
        crits = [{"id": c, "met": True} for c in CAL.MANDATORY if c != "SECOND"]
        self.assertIn("必須条件", CAL.gate_status(self.forged(gate, criteria=crits), gpath)["reason"])
        self.assertFalse(CAL.gate_status(self.forged(gate, gate_approved=False), gpath)["passed"])
        # 生の判定記録（偽判定役の最終検証用）を指しても、集計し直すと passed にならない
        items = CAL.load_all()
        claims = self.tmp / "val"
        CAL.prepare(items, "validation", claims)
        CJ.judge(claims, {"fake-1": CJ.fake_judge("all-pass", "1"), "fake-2": CJ.fake_judge("all-pass", "2")},
                 BUDGET.Ledger(self.tmp / "l.jsonl", BUDGET.load_budget(), "calibration-validation", 10000, Decimal("1000"),
                               test_mode=True))
        rejudge = self.tmp / "rejudge"
        shutil.copytree(claims, rejudge)
        ev = CAL.evidence(claims, rejudge)
        st = CAL.gate_status(self.forged(gate, evidence=ev), gpath)
        self.assertFalse(st["passed"])
        self.assertIn("一致しません", st["reason"])
        (rejudge / "judge_manifest.json").write_text("{}", encoding="utf-8")  # 評価の後に再判定の結果を差し替えた
        self.assertIn("再判定", CAL.gate_status(self.forged(gate, evidence=ev), gpath)["reason"])

    def test_pass_only_when_independent_recomputation_agrees(self) -> None:
        gate, gpath = self.gate_file(approved_by="riku")
        claims = self.tmp / "val"
        claims.mkdir()
        (claims / "manifest.json").write_text("{}", encoding="utf-8")
        rejudge = self.tmp / "rejudge"
        rejudge.mkdir()
        (rejudge / "judge_manifest.json").write_text("{}", encoding="utf-8")
        path = self.forged(gate, evidence=CAL.evidence(claims, rejudge))
        with mock.patch.object(CAL, "verify", return_value=[]) as v:
            self.assertTrue(CAL.gate_status(path, gpath)["passed"])
            self.assertEqual(v.call_args.args[1], claims.resolve())
        with mock.patch.object(CAL, "verify", return_value=["passed が生の判定記録からの集計と一致しません"]):
            self.assertFalse(CAL.gate_status(path, gpath)["passed"])


if __name__ == "__main__":
    unittest.main()
