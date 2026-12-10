"""problem_report（プロファイル、既定 off）: 無人の試行の中から、課題・環境の問題を報告してもらう経路。

- 報告先は試行ごとの一時ホームの中のファイル（環境変数 HARNESS_PROBLEM_REPORT）。隔離（bwrap）でも一時ホームは書ける
- 一時ホームを消す前に読み、上限（件数・1 件の文字数・ファイルの大きさ）を掛け、リンク・通常ファイル以外・大きすぎるファイルは
  読まない。読めない行は捨てずに本文として数える。秘密（環境変数・複製した認証の値、トークンの形の文字列、key= の値）は伏せる
- 伏せたものを試行ルートの problems.jsonl と、記録（trials.jsonl）の meta.problems に残す
- 採点・除外・結論には使わない（runner は決定的な採点と LLM 判定の入力をそろえたあとに読み、採点・判定には渡さない）
"""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Iterable, Mapping

from .effective import _SECRET_ARG
from .isolation import replace_text

ENV = "HARNESS_PROBLEM_REPORT"
DIRNAME = ".problem-report"  # 一時ホームの下。Codex の workspace-write にはこのフォルダだけを書ける場所として足す
FILENAME = "report.jsonl"
OUT_NAME = "problems.jsonl"  # 試行ルート（solver から見えない・書けない）に残す、伏せたあとの報告
MAX_ENTRIES = 20
MAX_ENTRY_CHARS = 500
MAX_BYTES = 64 * 1024
SUMMARY_ITEMS = 5  # trials.jsonl に入れる件数と文字数（全文は problems.jsonl）
SUMMARY_CHARS = 200
KINDS = ("missing_file", "auth", "tool_failure", "impossible_instruction", "other")
_SECRET_ENV_NAME = re.compile(r"(?i)key|token|secret|password|passwd|auth|header|credential|cookie")
_TOKEN = re.compile(r"sk-[A-Za-z0-9_-]{8,}|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}|(?i:bearer)\s+[\w.~+/=-]{8,}"
                    r"|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}")
MIN_SECRET_LEN = 8
MAX_CREDENTIAL_BYTES = 1024 * 1024
_DIR_FD = hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd


def prepare(home: Path) -> Path:
    """報告先のフォルダを一時ホームに作り、ファイルのパスを返す（ファイルは作らない）。"""
    d = Path(home) / DIRNAME
    d.mkdir(exist_ok=True)
    return d / FILENAME


def prompt_note(path: Path) -> str:
    return "\n".join([
        "", "", "---", "[問題の報告（採点・合否には使いません）]",
        f"課題や環境に問題があれば（必要なファイルがない・認証に失敗する・ツールが黙って失敗する・指示どおりにはできない など）、"
        f"環境変数 {ENV} が指すファイル（{path}）に 1 件 1 行の JSON で追記してください。",
        '例: {"kind": "missing_file", "message": "data.csv がありません"}',
        f"kind は {' / '.join(KINDS)} のどれか。秘密（キー・トークン）は書かないでください。"
        f"記録するのは最初の {MAX_ENTRIES} 件、1 件 {MAX_ENTRY_CHARS} 文字までです。",
    ])


def secret_values(environ: Mapping[str, str], extra_env: Mapping[str, str], credential_files: Iterable[Path]) -> set[str]:
    """伏せる値: 名前が秘密らしい環境変数の値と、複製した認証ファイル（JSON）の文字列の値。
    runner は solver を起動する前に呼ぶ（solver が置き換えた認証ファイル・FIFO・巨大なファイルは読まない）。"""
    out = {v for env in (environ, extra_env) for k, v in env.items()
           if _SECRET_ENV_NAME.search(k) and isinstance(v, str) and len(v) >= MIN_SECRET_LEN}

    def leaves(x: Any) -> Iterable[str]:
        if isinstance(x, dict):
            for v in x.values():
                yield from leaves(v)
        elif isinstance(x, list):
            for v in x:
                yield from leaves(v)
        elif isinstance(x, str) and len(x) >= 16:
            yield x

    for f in credential_files:
        data, _ = _read_regular(Path(f), MAX_CREDENTIAL_BYTES)
        try:
            out.update(leaves(json.loads(data or b"null")))
        except ValueError:
            continue
    return out


def redact(text: str, secrets: Iterable[str]) -> str:
    for s in sorted(secrets, key=len, reverse=True):
        text = text.replace(s, "***")
    text = _TOKEN.sub("***", text)
    return _SECRET_ARG.sub(r"\1***", text)


def _read_regular(path: Path, max_bytes: int, dir_fd: int | None = None) -> tuple[bytes | None, str | None]:
    """(中身, 読まなかった理由)。なければ (None, None)。リンク・通常ファイル以外（FIFO など）・max_bytes を超えるものは読まない。
    dir_fd を渡すと、そのフォルダの中の path.name を開く（途中のフォルダをリンクに差し替えられても、その先をたどらない）。"""
    target, kw = (path.name, {"dir_fd": dir_fd}) if dir_fd is not None else (str(path), {})
    try:
        st = os.stat(target, follow_symlinks=False, **kw)
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, "unreadable"
    if stat.S_ISLNK(st.st_mode):
        return None, "symlink"
    if not stat.S_ISREG(st.st_mode):
        return None, "not_regular"
    if st.st_size > max_bytes:
        return None, "too_large"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(target, flags, **kw)
    except OSError:
        return None, "unreadable"
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            return None, "not_regular"
        data = fh.read(max_bytes + 1)
    return (None, "too_large") if len(data) > max_bytes else (data, None)


def _read(home: Path) -> tuple[bytes | None, str | None]:
    """一時ホームの報告を読む。フォルダがリンク・フォルダ以外なら読まない（リンクの先のホストのファイルは見ない）。"""
    d = Path(home) / DIRNAME
    try:
        dst = os.lstat(d)
    except FileNotFoundError:
        return None, None
    if not stat.S_ISDIR(dst.st_mode):
        return None, "symlink" if stat.S_ISLNK(dst.st_mode) else "not_regular"
    if not _DIR_FD:  # Windows など: パスで開く（ファイル自身のリンクは上の検査と O_NOFOLLOW で止める）
        return _read_regular(d / FILENAME, MAX_BYTES)
    try:
        dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None, "symlink"  # 調べたあとにリンクへ差し替えられた
    try:
        return _read_regular(d / FILENAME, MAX_BYTES, dfd)
    finally:
        os.close(dfd)


def _entry(line: str) -> tuple[dict[str, str], bool]:
    """1 行を {kind, message} にする。JSON のオブジェクトで message が文字列でなければ、行そのものを本文にする（malformed）。"""
    try:
        obj = json.loads(line)
    except ValueError:
        obj = None
    if isinstance(obj, dict) and isinstance(obj.get("message"), str) and obj["message"].strip():
        kind = obj.get("kind")
        return {"kind": kind if isinstance(kind, str) and kind in KINDS else "other", "message": obj["message"]}, False
    return {"kind": "unparsed", "message": line}, True


def collect(home: Path, trial_root: Path, secrets: Iterable[str]) -> dict[str, Any]:
    """一時ホームの報告を読み、伏せて試行ルートの problems.jsonl に書き、記録に入れる要約を返す（報告がなければ count 0）。"""
    secrets = set(secrets)
    data, rejected = _read(home)
    entries: list[dict[str, str]] = []
    malformed = dropped = 0
    for raw in (data or b"").decode("utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        if len(entries) >= MAX_ENTRIES:
            dropped += 1
            continue
        e, bad = _entry(line)
        malformed += bad
        entries.append({"kind": e["kind"], "message": redact(e["message"], secrets)[:MAX_ENTRY_CHARS]})
    if entries:
        replace_text(Path(trial_root) / OUT_NAME, "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))
    return {"count": len(entries), "dropped": dropped, "malformed": malformed, "rejected": rejected,
            "items": [{"kind": e["kind"], "message": e["message"][:SUMMARY_CHARS]} for e in entries[:SUMMARY_ITEMS]]}
