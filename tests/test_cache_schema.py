"""試行キャッシュのスキーマの版（runner.CACHE_SCHEMA）の網羅テスト。

- 版はすべてのキャッシュキーに入り、保存する項目（cache_entry）にも記録して読み込み時に照合する。この分岐より前の版（main・c30bbb7・
  63b2ccb・cbeda56）のキー・項目は、どの作りのものでも再利用しない
- プロファイルの作り方（YAML の省略・false・true、dataclasses.replace、ハッシュのあとの直接変更、Python のコンストラクタ、env に書いた
  予約された変数）によらず、実行条件が違えばキーが分かれ、同じ（既定 off）なら同じキー・既定のハッシュになる
- 読み込み時は、項目に記録したフラグ・記録の中身（meta）・キーも要求と照合する（多層の防御）
"""
import dataclasses
import functools
import hashlib
import itertools
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from harness_eval import __version__, problems, runner  # noqa: E402
from harness_eval.adapters import get_adapter  # noqa: E402
from harness_eval.record import TrialRecord  # noqa: E402
from harness_eval.spec import OPT_IN_KEYS, Profile, load_profile, load_task, load_tasks  # noqa: E402

EX = ROOT / "examples"
FAKE = ROOT / "tests" / "fake_agents"
GOLDEN = {"claude-baseline": "f13dc562215a72b8", "codex-baseline": "1ac4e0b532aa70a2"}  # main で計算した既定 off のハッシュ
FLAG_SETS = [dict(zip(OPT_IN_KEYS, bits, strict=True)) for bits in itertools.product((False, True), repeat=len(OPT_IN_KEYS))]
OLD_SCHEMA = "14"  # この分岐より前の版の CACHE_SCHEMA


def _sha(parts: list[str]) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:24]


def legacy_keys(task, profile, version, trial, opt, routes: str, hashes: tuple[str, ...] = ()) -> set[str]:
    """この分岐より前の版のキー: main・c30bbb7（スキーマ 14、版なし）と 63b2ccb・cbeda56（スキーマ 14、on のとき problem_report:2）。
    hashes には、古い版のハッシュ（直接変更のあとに古いハッシュを返した不具合の値など）も足せる。"""
    out = set()
    for h in {profile.content_hash(), *hashes}:
        base = [OLD_SCHEMA, __version__, task.id, task.content_hash(), profile.id, h, str(version), str(trial), routes,
                "llm" if opt.llm else "no-llm"]
        out |= {_sha(base), _sha(base + ["problem_report:2"])}
    return out


def flags_of(p: Profile) -> tuple:
    return tuple(bool(getattr(p, k)) for k in OPT_IN_KEYS)


class KeyAcrossConstructionPaths(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="he cache schema "))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.task = load_task(EX / "tasks" / "arithmetic-no-skill.yaml")
        self.opt = runner.RunOptions()

    def key(self, p: Profile) -> str:
        return runner.cache_key(self.task, p, "1.0", 0, self.opt, routes="r")

    def yaml_profile(self, pid: str, name: str, **extra) -> Profile:
        d = yaml.safe_load((EX / "profiles" / f"{pid}.yaml").read_text(encoding="utf-8"))
        d.update(extra)
        f = self.tmp / f"{pid}-{name}.yaml"
        f.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
        return load_profile(f)

    def variants(self, pid: str) -> dict[str, Profile]:
        """同じプロファイルの、作り方ごとの変種（名前 → Profile）。"""
        out: dict[str, Profile] = {"yaml-omitted": self.yaml_profile(pid, "omitted"),
                                   "yaml-false": self.yaml_profile(pid, "false", **{k: False for k in OPT_IN_KEYS})}
        base = load_profile(EX / "profiles" / f"{pid}.yaml")
        base.content_hash()
        for flags in FLAG_SETS:
            tag = "+".join(k for k, on in flags.items() if on) or "off"
            out[f"yaml-{tag}"] = self.yaml_profile(pid, tag, **flags)
            out[f"replace-{tag}"] = dataclasses.replace(base, **flags)
            mutated = load_profile(EX / "profiles" / f"{pid}.yaml")
            mutated.content_hash()  # 計算したあとに書き換える
            for k, on in flags.items():
                setattr(mutated, k, on)
            out[f"mutate-{tag}"] = mutated
            back = self.yaml_profile(pid, f"back-{tag}", **flags)
            back.content_hash()
            for k in OPT_IN_KEYS:  # on から off に戻す
                setattr(back, k, False)
            out[f"mutate-back-from-{tag}"] = back
        return out

    def test_keys_split_exactly_by_run_conditions_on_every_construction_path(self):
        for pid, golden in GOLDEN.items():
            variants = self.variants(pid)
            for (a, pa), (b, pb) in itertools.combinations(variants.items(), 2):
                with self.subTest(pid=pid, a=a, b=b):
                    self.assertEqual(self.key(pa) == self.key(pb), flags_of(pa) == flags_of(pb))
            for name, p in variants.items():
                with self.subTest(pid=pid, variant=name):
                    if not any(flags_of(p)):  # 既定 off: プロファイルのハッシュは main と同じ
                        self.assertEqual(p.content_hash(), golden)
                    self.assertNotIn(self.key(p), legacy_keys(self.task, p, "1.0", 0, self.opt, "r", (golden,)))

    def test_python_constructor_paths(self):
        """Python のコンストラクタで作ったプロファイル: フラグごとにキーが分かれ、既定（引数なし）・明示的な False・ハッシュのあとに
        off へ戻したものは同じキーになる。"""
        for agent in ("claude_code", "codex"):
            def make(agent=agent, **kw):
                return Profile("p", agent, self.tmp / "p.yaml", **kw)
            keys = {}
            for flags in FLAG_SETS:
                keys[flags_of(make(**flags))] = self.key(make(**flags))
            self.assertEqual(len(set(keys.values())), len(FLAG_SETS), keys)
            default = make()
            back = make(**{k: True for k in OPT_IN_KEYS})
            back.content_hash()
            for k in OPT_IN_KEYS:
                setattr(back, k, False)
            for p in (default, make(**{k: False for k in OPT_IN_KEYS}), back):
                with self.subTest(agent=agent):
                    self.assertEqual(self.key(p), keys[(False,) * len(OPT_IN_KEYS)])

    def test_reserved_variables_set_in_the_profile_change_the_key(self):
        """env に予約された変数（HARNESS_PROBLEM_REPORT・HOME・設定ディレクトリなど）を書くと、値ごとに別のキーになる（main は env の
        HARNESS_PROBLEM_REPORT を solver に渡し、この版は渡さないので、main のキー（スキーマ 14）とも一致しない）。inherit_env に
        書いても別のキーになる。"""
        for pid in GOLDEN:
            agent = load_profile(EX / "profiles" / f"{pid}.yaml")
            reserved = (problems.ENV, "HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP", get_adapter(agent.agent, agent).config_env)
            for name, flags in itertools.product(reserved, FLAG_SETS):
                with self.subTest(pid=pid, name=name, flags=flags):
                    plain = self.yaml_profile(pid, "plain", **flags)
                    custom = self.yaml_profile(pid, "custom", env={name: "custom"}, **flags)
                    other = self.yaml_profile(pid, "other", env={name: "other"}, **flags)
                    inherited = self.yaml_profile(pid, "inherit", inherit_env=[name], **flags)
                    keys = [self.key(p) for p in (plain, custom, other, inherited)]
                    self.assertEqual(len(set(keys)), 4, keys)
                    for p in (plain, custom, other, inherited):
                        self.assertNotIn(self.key(p), legacy_keys(self.task, p, "1.0", 0, self.opt, "r"))

    def test_environment_settings_changed_from_python_change_the_key(self):
        """Python のコンストラクタ・dataclasses.replace・ハッシュを計算したあとの変更（代入・辞書とリストの中身）でも、試行に渡る環境変数を
        決める項目の実際の値がキーと harness_hash に入る（Issue #28）。元の値に戻せば元のキーに戻る。"""
        def snap(p: Profile) -> tuple[str, str]:
            return self.key(p), p.harness_hash()

        for pid in GOLDEN:
            base = load_profile(EX / "profiles" / f"{pid}.yaml")
            path_kw = {"id": base.id, "agent": base.agent, "path": base.path}
            reserved = (problems.ENV, "HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP", get_adapter(base.agent, base).config_env)
            for name in reserved:
                settings = [{}, {"env": {name: "a"}}, {"env": {name: "b"}}, {"inherit_env": [name]}, {"env_unset": [name]},
                            {"isolate_home": False}]
                with self.subTest(pid=pid, name=name):
                    for make in (functools.partial(Profile, **path_kw), functools.partial(dataclasses.replace, base)):
                        for column in zip(*(snap(make(**kw)) for kw in settings), strict=True):
                            self.assertEqual(len(set(column)), len(settings), column)
                    p = self.yaml_profile(pid, "mutate", env={name: "a"}, inherit_env=["LANG"])
                    seen = [snap(p)]
                    p.env[name] = "b"
                    seen.append(snap(p))
                    p.inherit_env.append(name)
                    seen.append(snap(p))
                    for column in zip(*seen, strict=True):
                        self.assertEqual(len(set(column)), len(seen), column)
                    p.env[name] = "a"
                    p.inherit_env.remove(name)
                    self.assertEqual(snap(p), seen[0])

    def test_hash_of_an_unchanged_yaml_environment_is_the_same_as_before(self):
        """YAML のままのプロファイルのハッシュは変えない（文字列でない値・null の書き方も含む。値は Issue #28 の修正前に計算）。"""
        p = self.yaml_profile("claude-baseline", "env", env={"A_NUMBER": 1, "HOME": "custom"}, env_unset=None, inherit_env=["LANG"],
                              isolate_home=False)
        self.assertEqual(p.content_hash(), "9369bf7e8c6ea93e")

    def test_schema_version_is_in_every_key(self):
        p = load_profile(EX / "profiles" / "claude-baseline.yaml")
        expected = _sha([runner.CACHE_SCHEMA, __version__, self.task.id, self.task.content_hash(), p.id, p.content_hash(), "1.0", "0", "r",
                         "llm"])
        self.assertEqual(self.key(p), expected)
        self.assertNotEqual(runner.CACHE_SCHEMA, OLD_SCHEMA)


class LegacyEntriesAreNeverReused(unittest.TestCase):
    """この版より前に保存された項目（スキーマの版・cache_entry がない、旧い理由 symlink・unreadable、古いハッシュのまま off のキーに
    保存された on の結果）は、キーが一致しても再利用しない。同じ条件の、この版が保存した項目は再利用する（対照）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="he cache legacy "))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.task = load_tasks([str(EX / "tasks" / "arithmetic-no-skill.yaml")])

    def runner_for(self, **flags) -> tuple[runner.Runner, Profile, str]:
        p = dataclasses.replace(load_profile(EX / "profiles" / "claude-baseline.yaml"),
                                executable=[sys.executable, str(FAKE / "fake_claude.py")], **flags)
        r = runner.Runner(self.task, [p], runner.RunOptions(llm=False, cache_dir=self.tmp / "cache", log=lambda s: None), self.tmp / "out")
        t = r.pairs[0][0]
        return r, p, runner.cache_key(t, p, r.versions[p.id], 0, r.opt, routes=r.routes[p.id])

    def record(self, key: str, p: Profile, **meta) -> dict:
        rec = TrialRecord(run_id="old", task_id=self.task[0].id, profile_id=p.id, agent=p.agent, trial=0, cache_key=key,
                          task_hash=self.task[0].content_hash(), profile_hash=p.content_hash(), cli_version=None,
                          passed=True, score=1.0, cost_usd=0.5, meta=dict(meta))
        return rec.to_dict()

    def put(self, key: str, d: dict) -> None:
        (self.tmp / "cache").mkdir(exist_ok=True)
        (self.tmp / "cache" / f"{key}.json").write_text(json.dumps(d), encoding="utf-8")

    @staticmethod
    def evidence(flags: dict) -> dict:
        meta = {}
        if flags.get("show_limits"):
            meta["shown_limits"] = {"timeout_s": 60}
        if flags.get("problem_report"):
            meta["problems"] = problems.summary()
        return meta

    def test_current_entries_are_reused_control(self):
        for flags in FLAG_SETS:
            with self.subTest(flags=flags):
                r, p, key = self.runner_for(**flags)
                self.put(key, {**self.record(key, p, **self.evidence(flags)), "cache_entry": runner.cache_entry(p)})
                self.assertIsNotNone(r._cache_get(key, p))
                self.assertEqual(r.plan()["cache_hits"], 1)

    def test_entries_without_the_current_schema_are_rejected(self):
        for flags in FLAG_SETS:
            r, p, key = self.runner_for(**flags)
            good = self.record(key, p, **self.evidence(flags))
            entries = {
                "no-cache-entry": good,
                "old-schema": {**good, "cache_entry": {**runner.cache_entry(p), "schema": OLD_SCHEMA}},
                "no-schema": {**good, "cache_entry": {"flags": p.run_flags()}},
                "not-a-dict": [good],
            }
            if flags["problem_report"]:  # 以前の版が一時的な I/O の失敗を報告が原因の理由として保存した結果
                for reason in ("symlink", "unreadable"):
                    bad = self.record(key, p, **{**self.evidence(flags), "problems": {**problems.summary(), "rejected": reason}})
                    entries[f"old-{reason}"] = bad
            for name, d in entries.items():
                with self.subTest(flags=flags, entry=name):
                    self.put(key, d)
                    self.assertIsNone(r._cache_get(key, p))
                    self.assertEqual(r.plan()["cache_hits"], 0)

    def test_entries_at_legacy_keys_are_not_found(self):
        for flags in FLAG_SETS:
            with self.subTest(flags=flags):
                r, p, key = self.runner_for(**flags)
                shutil.rmtree(self.tmp / "cache", ignore_errors=True)
                t = r.pairs[0][0]
                for old in legacy_keys(t, p, r.versions[p.id], 0, r.opt, r.routes[p.id], (GOLDEN["claude-baseline"],)):
                    self.put(old, {**self.record(old, p, **self.evidence(flags)), "cache_entry": runner.cache_entry(p)})
                self.assertEqual(r.plan()["cache_hits"], 0)

    def test_on_results_under_the_off_key_are_rejected(self):
        """以前の版の不具合（直接変更のあとに古いハッシュを返した）で、off のキーに on の結果が保存されていた場合。cache_entry がない
        もの、cache_entry のフラグが on のもの、cache_entry は off なのに記録の中身が on のもの（手で写した項目など）を、どれも使わない。"""
        r, off, key = self.runner_for()
        on_flags = [f for f in FLAG_SETS if any(f.values())]
        for flags in on_flags:
            on = dataclasses.replace(off, **flags)
            for name, d in {
                "legacy": self.record(key, off, **self.evidence(flags)),
                "flags-on": {**self.record(key, off, **self.evidence(flags)), "cache_entry": runner.cache_entry(on)},
                "meta-on": {**self.record(key, off, **self.evidence(flags)), "cache_entry": runner.cache_entry(off)},
            }.items():
                with self.subTest(flags=flags, entry=name):
                    self.put(key, d)
                    self.assertIsNone(r._cache_get(key, off))
        # 逆向き: on を要求して、off の結果（記録の中身に on の跡がない）を使わない
        for flags in on_flags:
            r_on, on, key_on = self.runner_for(**flags)
            with self.subTest(requested=flags):
                self.put(key_on, {**self.record(key_on, on), "cache_entry": runner.cache_entry(on)})
                self.assertIsNone(r_on._cache_get(key_on, on))

    def test_entry_under_another_key_or_not_storable_is_rejected(self):
        r, p, key = self.runner_for(problem_report=True)
        ev = self.evidence({"problem_report": True})
        cases = {
            "other-key": {**self.record("other", p, **ev), "cache_entry": runner.cache_entry(p)},
            "disabled": {**self.record(key, p, problems=problems.summary("Unsupported: x")), "cache_entry": runner.cache_entry(p)},
            "io_error": {**self.record(key, p, problems={**problems.summary(), "rejected": problems.IO_ERROR}),
                         "cache_entry": runner.cache_entry(p)},
            "error": {**self.record(key, p, problems={**problems.summary(), "rejected": "error: RuntimeError"}),
                      "cache_entry": runner.cache_entry(p)},
            "invalid": {**self.record(key, p, **ev), "valid": False, "cache_entry": runner.cache_entry(p)},
            "timeout": {**self.record(key, p, **ev), "error": {"type": "timeout"}, "cache_entry": runner.cache_entry(p)},
        }
        for name, d in cases.items():
            with self.subTest(entry=name):
                self.put(key, d)
                self.assertIsNone(r._cache_get(key, p))

    def test_put_records_the_schema_and_flags_and_round_trips(self):
        for flags in FLAG_SETS:
            with self.subTest(flags=flags):
                r, p, key = self.runner_for(**flags)
                rec = TrialRecord.from_dict(self.record(key, p, **self.evidence(flags)))
                r._cache_put(rec, p)
                d = json.loads((self.tmp / "cache" / f"{key}.json").read_text(encoding="utf-8"))
                self.assertEqual(d["cache_entry"], {"schema": runner.CACHE_SCHEMA, "flags": p.run_flags()})
                self.assertIsNotNone(r._cache_get(key, p))
                (self.tmp / "cache" / f"{key}.json").unlink()


class LegacyEntriesEndToEnd(unittest.TestCase):
    """偽 CLI を使った実行全体: 保存した項目を以前の版の形（cache_entry なし・スキーマ 14）に書き換え、以前の版のキーにも置くと、
    どれも再利用せずに実行し直す。この版の形に戻すと再利用する（対照）。"""

    def test_run_never_reuses_legacy_entries(self):
        tmp = Path(tempfile.mkdtemp(prefix="he cache e2e "))
        self.addCleanup(shutil.rmtree, tmp, True)
        tasks = load_tasks([str(EX / "tasks" / "arithmetic-no-skill.yaml")])
        for flags in FLAG_SETS:
            with self.subTest(flags=flags):
                shutil.rmtree(tmp, ignore_errors=True)
                p = dataclasses.replace(load_profile(EX / "profiles" / "claude-baseline.yaml"),
                                        executable=[sys.executable, str(FAKE / "fake_claude.py")], sandbox="off", **flags)

                def run(p=p):
                    r = runner.Runner(tasks, [p], runner.RunOptions(llm=False, cache_dir=tmp / "cache", log=lambda s: None), tmp / "out")
                    return r, r.run()[1]

                r, recs = run()
                self.assertTrue(recs and not recs[0].from_cache and recs[0].valid, recs)
                if p.problem_report and not problems._DIR_FD:
                    # 報告を無効にした試行は保存されない。対応環境で報告が 0 件だった場合の項目を用意する。
                    self.assertFalse(any((tmp / "cache").glob("*.json")))
                    rec = TrialRecord.from_dict(recs[0].to_dict())
                    reason = rec.meta["problems"].pop("disabled")
                    self.assertTrue(reason.startswith("Unsupported: dir_fd"), reason)
                    r._cache_put(rec, p)
                (f,) = (tmp / "cache").glob("*.json")
                current = json.loads(f.read_text(encoding="utf-8"))
                t = r.pairs[0][0]
                olds = legacy_keys(t, p, r.versions[p.id], 0, r.opt, r.routes[p.id], (GOLDEN["claude-baseline"],))
                legacy = {k: v for k, v in current.items() if k != "cache_entry"}
                for form in (legacy, {**current, "cache_entry": {**current["cache_entry"], "schema": OLD_SCHEMA}}):
                    f.write_text(json.dumps(form), encoding="utf-8")
                    for old in olds:
                        (tmp / "cache" / f"{old}.json").write_text(json.dumps({**form, "cache_key": old}), encoding="utf-8")
                    _, recs = run()
                    self.assertFalse(recs[0].from_cache)
                    f.write_text(json.dumps(form), encoding="utf-8")  # 実行し直した結果が上書きしたので、以前の形に戻す
                    for old in olds:
                        (tmp / "cache" / f"{old}.json").unlink()
                f.write_text(json.dumps(current), encoding="utf-8")
                _, recs = run()
                self.assertTrue(recs[0].from_cache)


if __name__ == "__main__":
    unittest.main()
