"""判定コマンドの実行と Codex CLI のセッション記録による応答ごとの照合。"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from harness_eval import credentials
from harness_eval.judging import judge_identity
from harness_eval.spec import ROUTE_VARS

CODEX_ROUTE = "codex-cli-session"


def _records(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    for line in lines:
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("JSONL のレコードが不正です")
        yield row


def _response(stdout: str) -> tuple[str, str]:
    thread: str | None = None
    text = None
    for event in _records(stdout.split("\n")):
        if event.get("type") == "thread.started":
            value = event.get("thread_id")
            if thread is not None or not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", value):
                raise ValueError("thread_id が不正または重複しています")
            thread = value
        elif event.get("type") == "turn.failed":
            raise ValueError("turn.failed")
        elif event.get("type") == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                if not thread:
                    raise ValueError("agent_message の前に thread.started がありません")
                text = item.get("text")  # 途中経過ではなく最後の応答
    if not thread or not isinstance(text, str) or not text.strip():
        raise ValueError("thread.started または agent_message がありません")
    return thread, text


def _verify_rollout(home: Path, thread: str, model: str, version: str) -> None:
    sessions = home / "sessions"
    paths = [p for p in sessions.rglob(f"rollout-*{thread}.jsonl") if p.stem.endswith(f"-{thread}")]
    if len(paths) != 1 or not paths[0].is_file() or paths[0].is_symlink():
        raise ValueError("thread_id に対応する rollout が一意に見つかりません")
    required = {"token_usage_record", "turn_context"}
    with paths[0].open(encoding="utf-8") as stream:
        for row in _records(stream):
            kind = row.get("type")
            if kind not in ("token_usage_record", "turn_context", "session_meta"):
                continue
            data = row.get("payload")
            if not isinstance(data, dict):
                raise ValueError(f"{kind} の payload が不正です")
            if data.get("thread_id", thread) != thread:
                raise ValueError(f"{kind} の thread_id が一致しません")
            if kind == "session_meta":
                if data.get("id", thread) != thread:
                    raise ValueError("session_meta と thread_id が一致しません")
                if "cli_version" in data and f"codex-cli {data['cli_version']}" != version:
                    raise ValueError("session_meta の cli_version が登録と一致しません")
                continue
            if kind == "token_usage_record":
                response = data.get("response_id")
                if not isinstance(response, str) or not response.strip():
                    raise ValueError("token_usage_record の response_id がありません")
            if data.get("model") != model:
                raise ValueError(f"{kind} の model が登録と一致しません")
            required.discard(kind)
    if required:
        raise ValueError(f"rollout に {', '.join(sorted(required))} がありません")


@dataclass(frozen=True)
class CommandJudge:
    argv: tuple[str, ...]
    timeout_s: int
    prompt_for_item: Callable[[dict[str, Any]], str] | None = None
    model: str | None = None
    version: str = ""
    fake = False

    def __post_init__(self) -> None:
        if not self.argv:
            raise ValueError("判定役のコマンドが空です")

    @property
    def identity(self) -> str:
        return judge_identity(list(self.argv), None, None)

    def for_codex(self, entry: dict[str, str]) -> CommandJudge:
        """登録したコマンドに限って、各応答で照合する値を固定する。"""
        args = self.argv
        if (Path(args[0]).stem != "codex" or args[1:2] != ("exec",)
                or "--json" not in args or "--ephemeral" in args):
            raise PermissionError("codex-cli-session には codex exec --json が必要です（--ephemeral は不可）")
        for i, arg in enumerate(args):
            flag, sep, value = arg.partition("=")
            if flag not in ("-m", "--model"):
                continue
            if not sep:
                value = args[i + 1] if i + 1 < len(args) else ""
            if value != entry["model"]:
                raise PermissionError("要求したモデルが判定役の登録と一致しません")
        auth = credentials.source_path("codex")
        if auth and auth.exists() and credentials.inspect("codex", auth)["kind"] != "oauth":
            raise PermissionError("Codex の ChatGPT ログインを確認できません")
        return replace(self, model=entry["model"], version=entry["model_version"])

    def __call__(self, first: Any, *rest: Any) -> str:
        prompt = self.prompt_for_item(first) if self.prompt_for_item else first
        env = os.environ.copy()
        try:
            if self.model:
                for key in ROUTE_VARS["codex"]:
                    env.pop(key, None)
                env["CODEX_HOME"] = str(Path(env.get("CODEX_HOME") or Path.home() / ".codex").absolute())
            with tempfile.TemporaryDirectory(prefix="rs-judge-") as cwd:
                result = subprocess.run(self.argv, input=prompt, capture_output=True, text=True, encoding="utf-8",
                                        timeout=self.timeout_s, cwd=cwd, env=env)
            if result.returncode:
                return f"ERROR exit={result.returncode}"
            if not self.model:
                return result.stdout
            thread, text = _response(result.stdout)
            _verify_rollout(Path(env["CODEX_HOME"]), thread, self.model, self.version)
            return text
        except (OSError, subprocess.TimeoutExpired, UnicodeError, RecursionError) as exc:
            return f"ERROR {type(exc).__name__}"
        except ValueError as exc:
            return f"ERROR {exc}"
