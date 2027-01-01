"""Codex の判定経路。CLI の出力とセッションを一時フォルダで再現し、モデルは呼ばない。"""
from __future__ import annotations

import json
import subprocess
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

import test_research_skill_review_cod6 as checks

REG, CJ, BLIND = checks.REG, checks.CJ, checks.BLIND
MODEL = "gpt-6.3-astra"
CMD = f"codex exec --json -s read-only --skip-git-repo-check --ignore-user-config --ignore-rules --disable hooks -m {MODEL} -"
THREAD = "thread-123"
USAGE = {"type": "token_usage_record", "payload": {"model": MODEL, "response_id": "resp-1", "thread_id": THREAD}}
CONTEXT = {"type": "turn_context", "payload": {"model": MODEL}}


def events(body: str, thread: str = THREAD) -> str:
    return "\n".join(json.dumps(row) for row in [
        {"type": "thread.started", "thread_id": thread},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "途中経過"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": body}},
        {"type": "item.completed", "item": {"type": "command_execution", "text": "WINNER: B"}},
    ])


def rollout(home: Path, *rows: dict, thread: str = THREAD) -> Path:
    path = home / "sessions/2027/01/01" / f"rollout-2027-01-01-{thread}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def codex_entry(reg: dict) -> dict:
    entry, = (judge for judge in reg["judges"] if judge["family"] == "codex")
    return entry


def registry(cmd: str = CMD) -> dict:
    # CLI のパスと内容が異なる CI でも、試験環境のコマンドを登録する。
    reg = REG.load()
    codex_entry(reg)["identity"] = CJ.command_judge(cmd).identity
    return reg


def test_registration() -> None:
    reg = REG.load()
    entry = codex_entry(reg)
    assert entry == {"family": "codex", "vendor": "openai", "model": MODEL, "model_version": "codex-cli 0.180.0",
                     "route": "codex-cli-session", "identity": "2c1696220fdf113b"}
    ids = {judge["family"]: judge["identity"] for judge in reg["judges"]}
    assert {judge["vendor"] for judge in reg["judges"] if judge["family"] != "gemini"} == {"openai"}
    reasons = REG.verify(ids, families=list(ids))
    assert len(reasons) == 1 and "提供元" in reasons[0]


@pytest.mark.parametrize("cmd", [CMD + " --ephemeral", CMD.replace("--json", ""), CMD.replace(MODEL, "gpt-6.2-sol")])
def test_unverifiable_command_even_if_registered(cmd: str) -> None:
    with patch("subprocess.run") as run, pytest.raises(PermissionError):
        REG.pricing({"codex": CJ.command_judge(cmd)}, registry(cmd))
    run.assert_not_called()


def test_unregistered_command_and_spoofed_callable() -> None:
    reg = registry()
    with pytest.raises(PermissionError, match="identity"):
        REG.pricing({"codex": BLIND.command_judge(CMD + " --extra")}, reg)
    with pytest.raises(PermissionError):
        REG.pricing({"codex": checks.key_judge(codex_entry(reg)["identity"], {})}, reg)


@pytest.mark.parametrize(("rows", "reason"), [
    ([CONTEXT, USAGE], ""),
    ([], "rollout"),
    ([CONTEXT], "token_usage_record"),
    ([USAGE], "turn_context"),
    ([CONTEXT, {"type": "token_usage_record", "payload": {"model": MODEL}}], "response_id"),
    ([CONTEXT, USAGE, {"type": "token_usage_record", "payload": {"model": "other", "response_id": "r"}}], "model"),
    ([{"type": "turn_context", "payload": {"model": "other"}}, USAGE], "model"),
    ([{"type": "turn_context", "payload": {"model": "other"}},
      {"type": "token_usage_record", "payload": {"model": "other", "response_id": "r"}}], "model"),
    ([CONTEXT, {**USAGE, "payload": {**USAGE["payload"], "thread_id": "other"}}], "thread"),
    ([CONTEXT, USAGE, {"type": "session_meta", "payload": {"cli_version": "0.179.0"}}], "cli_version"),
])
def test_blind_verification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: list[dict], reason: str) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_API_KEY", "test")
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    rollout(tmp_path, CONTEXT, USAGE, thread="unrelated")
    if rows:
        rollout(tmp_path, *rows)
    run = checks.base.materialize_run(tmp_path, checks.base.scenario(n=1))
    d = tmp_path / "blind"
    BLIND.prepare(run, "base", "cand", d)
    ledger = checks.ledger(tmp_path / "blind.jsonl")
    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, events("WINNER: A"))) as cli:
        BLIND.judge(d, {"codex": BLIND.command_judge(CMD)}, ledger, registry())
    assert not {"CODEX_API_KEY", "OPENAI_API_KEY"} & cli.call_args.kwargs["env"].keys()
    first = json.loads((d / "judgments-codex.jsonl").read_text().splitlines()[0])
    assert ledger.entries()[0]["ok"] is (not reason)
    if reason:
        assert first["verdict"] == "INVALID"
        assert first["raw"].startswith("ERROR") and reason in first["raw"]
    else:
        assert (first["raw"], first["verdict"]) == ("WINNER: A", "A")


def test_claim_verifies_each_response_and_preserves_registered_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    run = checks.base.materialize_run(tmp_path, checks.base.scenario(n=1)[:2])
    d = tmp_path / "claims"
    CJ.prepare(run, "base", "cand", d)
    item = CJ._items(d)[0]
    body = json.dumps({"rows": [{"id": r["id"], "verdict": "PASS", "quote": item["text"][:12]}
                                for r in CJ.load_answers(item["task"])["rows"]]})
    rollout(tmp_path, CONTEXT, USAGE)
    rollout(tmp_path, CONTEXT, USAGE, thread="broken").write_bytes(b"\xff")
    ledger = checks.ledger(tmp_path / "pilot.jsonl", "pilot", calls=48, usd="18.34")
    replies = [subprocess.CompletedProcess([], 0, events(body, thread)) for thread in [THREAD] + ["broken"] * 5]
    with patch("subprocess.run", side_effect=replies):
        manifest = CJ.judge(d, {"codex": CJ.command_judge(CMD)}, ledger, models={"codex": MODEL}, registry=registry())
    votes = [json.loads(line) for line in (d / "judgments-codex.jsonl").read_text().splitlines()]
    assert manifest["models"] == {"codex": MODEL}
    assert votes[0]["raw"] == body and votes[0]["parsed"]
    assert votes[1]["raw"].startswith("ERROR") and votes[1]["parsed"] is None
    assert [e["ok"] for e in ledger.entries()[:2]] == [True, False]
    assert Decimal(ledger.entries()[0]["usd"]) == checks.BUDGET.call_usd("codex", len(item["text"]), "gpt-6.2-astra")
    assert ledger.entries()[0]["prepared"]["models"] == {"codex": MODEL}


def test_reject_saved_api_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": "test"}))
    with patch("subprocess.run") as run, pytest.raises(PermissionError, match="ChatGPT"):
        REG.pricing({"codex": CJ.command_judge(CMD)}, registry())
    run.assert_not_called()


def test_default_home_and_missing_or_ambiguous_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".codex"
    path = rollout(home, CONTEXT, USAGE)
    judges, _ = REG.resolve_judges({"codex": CJ.command_judge(CMD)}, registry())
    ok = events("WINNER: A")
    with patch("subprocess.run") as cli:
        for stdout in ("WINNER: A", ok.split("\n", 1)[1], ok + "\n" + ok, events("WINNER: A", "../*")):
            cli.return_value = subprocess.CompletedProcess([], 0, stdout)
            assert judges["codex"]("p", {}, {}).startswith("ERROR")
        cli.return_value = subprocess.CompletedProcess([], 0, ok)
        assert judges["codex"]("p", {}, {}) == "WINNER: A"
        path.with_name(f"rollout-duplicate-{THREAD}.jsonl").write_bytes(path.read_bytes())
        assert judges["codex"]("p", {}, {}).startswith("ERROR")
