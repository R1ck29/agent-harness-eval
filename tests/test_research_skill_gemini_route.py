"""agy の応答と会話 DB をローカルで再現する。"""
import json
import sqlite3
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

import test_research_skill_review_cod6 as checks

REG, CJ = checks.REG, checks.CJ
MODEL = "gemini-4-neon-high"
CMD = f"agy --print='' --input-format stream-json --output-format stream-json --model {MODEL} --sandbox --disable-slash-commands"
INIT = {"event": "init", "conversation_id": "abc", "init": {"model": MODEL}}
RESULT = {"event": "result", "result": {"conversation_id": "abc", "status": "SUCCESS", "response": "ok"}}


def gemini_entry(reg: dict) -> dict:
    entry, = (judge for judge in reg["judges"] if judge["family"] == "gemini")
    return entry


def registry(cmd: str = CMD) -> dict:
    reg = REG.load()
    gemini_entry(reg)["identity"] = CJ.command_judge(cmd).identity
    return reg


@pytest.mark.parametrize("bad", ["", "model", "missing", "failed", "no_result", "db_model", "list_only",
                                 "duplicate", "conversation", "version", "link", "blank"])
def test_vote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("GOOGLE_GENAI_API_KEY", "secret")
    path = tmp_path / ".gemini/antigravity-cli/conversations/abc.db"
    path.parent.mkdir(parents=True)
    if bad != "missing":
        name = b"Gemini Neon (High)"
        payload = b"\x12\x12" + name
        if bad != "list_only":
            payload += b"\xaa\x01\x12" + (b"Gemini Neon (Slow)" if bad == "db_model" else name)
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE gen_metadata(idx INTEGER PRIMARY KEY, data BLOB)")
            db.execute("INSERT INTO gen_metadata VALUES(0, ?)", (b"\x0a" + bytes([len(payload)]) + payload,))
        db.close()
        if bad == "link":
            path.symlink_to(path.rename(path.with_suffix(".real")))
    events = [INIT, RESULT]
    if bad == "model":
        events[0] = dict(INIT, init={"model": "other"})
    if bad == "duplicate":
        events.insert(0, INIT)
    if bad == "no_result":
        events.pop()
    for case, field, value in [("failed", "status", "FAILED"), ("conversation", "conversation_id", "xyz"),
                               ("blank", "response", " ")]:
        if bad == case:
            events[1] = dict(RESULT, result={**RESULT["result"], field: value})
    judges, prices = REG.resolve_judges({"gemini": CJ.command_judge(CMD)}, registry())
    assert checks.BUDGET.call_usd(prices["gemini"][0], 100, MODEL) > 0
    with patch("subprocess.run", side_effect=[
        subprocess.CompletedProcess([], 0, "1.6.8" if bad == "version" else "1.6.7\n"),
        subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events))),
    ]) as run:
        answer = judges["gemini"]("private\nprompt", {}, {})
        if bad:
            assert answer.startswith("ERROR ")
        else:
            assert answer == "ok"
            assert run.call_args.args[0] == CJ.command_judge(CMD).argv
            assert run.call_args.kwargs["input"].splitlines() == [
                json.dumps({"event": "user", "message": {"content": "private\nprompt"}})]
            assert all("GOOGLE_GENAI_API_KEY" not in c.kwargs["env"] for c in run.call_args_list)


@pytest.mark.parametrize("part", ["agy", "--model gemini-4-neon-high", "--input-format stream-json",
                                  "--output-format stream-json", "identity"])
def test_reject_before_call(part: str) -> None:
    cmd = CMD.replace(part, "other" if part == "agy" else "")
    reg = registry(cmd)
    if part == "identity":
        gemini_entry(reg)["identity"] = "unknown"
    with patch("subprocess.run") as run, pytest.raises(PermissionError):
        REG.pricing({"gemini": CJ.command_judge(cmd)}, reg)
    run.assert_not_called()


def test_pilot_registration_and_caps() -> None:
    reg = REG.load()
    gemini = gemini_entry(reg)
    codex, = (judge for judge in reg["judges"] if judge["family"] == "codex")
    assert gemini == {"family": "gemini", "vendor": "google", "model": MODEL, "model_version": "agy 1.6.7",
                      "route": "agy-stream-json", "identity": "86d3fed94ca7e811"}
    ids = {entry["family"]: entry["identity"] for entry in (codex, gemini)}
    reasons = REG.verify(ids, families=list(ids))
    assert len(reasons) == 1 and "提供元" in reasons[0]
    plan = checks.BUDGET.plan()
    budget = checks.BUDGET.load_budget()
    assert plan["total_cap_usd"] == budget["total_cap_usd"]
    for stage, limits in plan["stages"].items():
        assert limits["cap_usd"] == budget["stages"][stage]["cap_usd"]
