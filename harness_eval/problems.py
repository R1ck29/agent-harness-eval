"""problem_report（プロファイル、既定 off）: 無人の試行の中から、課題・環境の問題を報告してもらう経路。

- 報告先は試行ごとの一時ホームの中のファイル（環境変数 HARNESS_PROBLEM_REPORT）。隔離（bwrap）でも一時ホームは書ける
- 報告の書き込みは、ほかと同じ通常の操作として扱う（生ログ・tool_calls・過程の採点・漏洩検査から外さない）。そのため on にすると
  ツールの回数・tool_used などの過程の採点と漏洩検査の結果が変わりうる（spec.lint が警告する。比べる腕は同じ設定にする）
- 報告先のフォルダは solver を起動する前に新しく作り、ハンドル（dir_fd）を持つ。読むときはそのハンドルからリンクをたどらずに開き、
  開いたものを fstat で確かめる（通常ファイル・リンク数・大きさ）。一時ホームや途中のフォルダを差し替えられても、その先は読まない。
  ハンドルを持てない環境（dir_fd がない Windows など）・複製した認証ファイルを読めないときは、その試行の報告を無効にして理由を残す
- 報告の本文は伏せて（redact）、試行ルートの problems.jsonl にだけ残す（記録 trials.jsonl の meta.problems・キャッシュ・
  レポートには件数と種類だけ）。報告の中身は採点・除外・結論に使わない（runner は採点と LLM 判定の入力をそろえたあとに読む）
"""
from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from .effective import _SECRET_ARG
from .isolation import replace_text

ENV = "HARNESS_PROBLEM_REPORT"
DIRNAME = ".problem-report"  # 一時ホームの下。Codex の workspace-write では --add-dir で書ける場所に足す
FILENAME = "report.jsonl"
OUT_NAME = "problems.jsonl"  # 試行ルート（solver から見えない・書けない）に残す、伏せたあとの報告
MAX_ENTRIES = 20
MAX_ENTRY_CHARS = 500
MAX_BYTES = 64 * 1024
KINDS = ("missing_file", "auth", "tool_failure", "impossible_instruction", "other")
_SECRET_NAME = re.compile(r"(?i)key|token|secret|password|passwd|auth|header|credential|cookie")
_TOKEN = re.compile(r"sk-[A-Za-z0-9_-]{8,}|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}|(?i:bearer)\s+[\w.~+/=-]{8,}"
                    r"|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}")
# 認証ファイルの値: 名前が秘密らしいものは長さにかかわらず、ほかはこの長さ以上を伏せる値に入れる。
# 伏せるとき: この長さ以上の値は本文のどこにあっても、短い値は前後が英数字・_ でない「単語・値として丸ごと」のときだけ伏せる
LONG_CREDENTIAL = 16
_WORD = "A-Za-z0-9_"
MAX_CREDENTIAL_BYTES = 1024 * 1024
_DIR_FD = (all(hasattr(os, f) for f in ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK"))
           and {os.open, os.stat, os.mkdir} <= os.supports_dir_fd)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | _CLOEXEC
_FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | _CLOEXEC | getattr(os, "O_BINARY", 0)


class Unsupported(OSError):
    """報告先をハンドルで固定できない環境（報告を無効にする）。"""


class CredentialUnreadable(ValueError):
    """複製した認証ファイルを読めない・JSON でない（伏せる値を集められないので、報告を無効にする）。"""


@dataclass
class Channel:
    """1 試行の報告の経路。solver を起動する前に open_channel で作り、試行のあと close する。"""
    path: Path  # solver に渡す報告先（環境変数とプロンプト）
    dir_fd: int  # 報告先のフォルダのハンドル（solver の起動前に開いた）
    secrets: frozenset = field(default_factory=frozenset)  # 伏せる値（solver の起動前に集めた）

    def close(self) -> None:
        if self.dir_fd >= 0:
            os.close(self.dir_fd)
            self.dir_fd = -1


def open_channel(home: Path, environ: Mapping[str, str], extra_env: Mapping[str, str], credential_files: Iterable[Path]) -> Channel:
    """報告先のフォルダを一時ホームに新しく作ってハンドルを開き、伏せる値を集める（ファイルは作らない）。すでに何かあれば
    （install が置いたファイル・フォルダ・リンク）失敗する。失敗・未対応・認証ファイルを読めないときは例外
    （runner はその試行の報告だけを無効にする）。"""
    if not _DIR_FD:
        raise Unsupported("dir_fd でフォルダを固定できない環境")
    secrets = frozenset(secret_values(environ, extra_env, credential_files))
    hfd = os.open(home, _DIR_FLAGS)
    try:
        os.mkdir(DIRNAME, 0o700, dir_fd=hfd)
        dfd = os.open(DIRNAME, _DIR_FLAGS, dir_fd=hfd)
    finally:
        os.close(hfd)
    return Channel(Path(home) / DIRNAME / FILENAME, dfd, secrets)


def prompt_note(path: Path) -> str:
    return "\n".join([
        "", "", "---", "[問題の報告（報告の中身は採点・合否には使いません）]",
        f"課題や環境に問題があれば（必要なファイルがない・認証に失敗する・ツールが黙って失敗する・指示どおりにはできない など）、"
        f"環境変数 {ENV} が指すファイル（{path}）に 1 件 1 行の JSON で追記してください。"
        f"例: echo '{{\"kind\": \"missing_file\", \"message\": \"data.csv がありません\"}}' >> \"${ENV}\"",
        f"kind は {' / '.join(KINDS)} のどれか。秘密（キー・トークン）は書かないでください。"
        f"記録するのは最初の {MAX_ENTRIES} 件、1 件 {MAX_ENTRY_CHARS} 文字までです。",
    ])


# ---------------------------------------------------------------- 秘密
def secret_values(environ: Mapping[str, str], extra_env: Mapping[str, str], credential_files: Iterable[Path]) -> set[str]:
    """伏せる値: 名前が秘密らしい環境変数の値と、複製した認証ファイル（JSON）の文字列の値（名前が秘密らしいものは長さにかかわらず、
    ほかは 16 文字以上）。前後の空白は除く。runner は solver を起動する前に呼ぶ。認証ファイルを読めない（リンク・FIFO・大きすぎる・
    権限がない）・JSON でないときは CredentialUnreadable（伏せる値が欠けたまま報告を受けないよう、runner はその試行の報告を無効に
    する）。ない認証ファイルは飛ばす。"""
    def keep(v: Any) -> str | None:
        return (v.strip() or None) if isinstance(v, str) else None

    out = {v for env in (environ, extra_env) for k, raw in env.items() if _SECRET_NAME.search(k) and (v := keep(raw))}

    def leaves(x: Any, secret_key: bool) -> Iterable[str]:
        if isinstance(x, dict):
            for k, v in x.items():
                yield from leaves(v, secret_key or bool(_SECRET_NAME.search(str(k))))
        elif isinstance(x, list):
            for v in x:
                yield from leaves(v, secret_key)
        elif (v := keep(x)) and (secret_key or len(v) >= LONG_CREDENTIAL):
            yield v

    for f in credential_files:
        data, why = _read_file(str(f), MAX_CREDENTIAL_BYTES)
        if why:
            raise CredentialUnreadable(f"{Path(f).name}: {why}")
        if data is None:
            continue
        try:
            out.update(leaves(json.loads(data), False))
        except ValueError as e:  # UnicodeDecodeError も含む
            raise CredentialUnreadable(f"{Path(f).name}: JSON として読めません") from e
    return out


def redact(text: str, secrets: Iterable[str]) -> str:
    """伏せる値・トークンの形の文字列・key= などの値を *** にする。伏せる値は長さにかかわらず伏せるが、16 文字未満の値は
    単語・値として丸ごと現れたとき（前後が英数字・_ でない）だけ伏せる（短い値 off で office を壊さないように）。"""
    for s in sorted(secrets, key=len, reverse=True):
        if len(s) >= LONG_CREDENTIAL:
            text = text.replace(s, "***")
        else:
            text = re.sub(rf"(?<![{_WORD}]){re.escape(s)}(?![{_WORD}])", "***", text)
    text = _TOKEN.sub("***", text)
    return _SECRET_ARG.sub(r"\1***", text)


# ---------------------------------------------------------------- 読み取り
def _read_file(name: str, max_bytes: int, dir_fd: int | None = None) -> tuple[bytes | None, str | None]:
    """(中身, 読まなかった理由)。なければ (None, None)。dir_fd を渡すと、そのフォルダの中の name（区切りなし）を開く。
    リンクはたどらず（O_NOFOLLOW）、FIFO で止まらない（O_NONBLOCK）。開いたものを fstat で確かめ、通常ファイル以外・
    リンク数が 2 以上（ハードリンク）・max_bytes を超えるものは読まない。"""
    kw = {"dir_fd": dir_fd} if dir_fd is not None else {}
    try:
        st = os.stat(name, follow_symlinks=False, **kw)
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, "unreadable"
    if stat.S_ISLNK(st.st_mode):
        return None, "symlink"
    if not stat.S_ISREG(st.st_mode):
        return None, "not_regular"
    try:
        fd = os.open(name, _FILE_FLAGS, **kw)
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, "symlink"  # 調べたあとにリンクへ差し替えられた（ELOOP）など
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            return None, "not_regular"
        if st.st_nlink > 1:
            return None, "hardlink"
        if st.st_size > max_bytes:
            return None, "too_large"
        data = fh.read(max_bytes + 1)
    return (None, "too_large") if len(data) > max_bytes else (data, None)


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


def summary(disabled: str | None = None) -> dict[str, Any]:
    """meta.problems の空の形。disabled は、その試行で報告を無効にした理由（プロンプトの案内も環境変数も渡していない）。"""
    out: dict[str, Any] = {"count": 0, "dropped": 0, "malformed": 0, "rejected": None, "kinds": {}}
    if disabled:
        out["disabled"] = disabled
    return out


def collect(channel: Channel, trial_root: Path) -> dict[str, Any]:
    """固定したフォルダの報告を読み、伏せて試行ルートの problems.jsonl に書き、記録に入れる要約（件数と種類。本文は入れない）を
    返す（報告がなければ count 0）。"""
    data, rejected = _read_file(FILENAME, MAX_BYTES, channel.dir_fd)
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
        entries.append({"kind": e["kind"], "message": redact(e["message"], channel.secrets)[:MAX_ENTRY_CHARS]})
    if entries:
        replace_text(Path(trial_root) / OUT_NAME, "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))
    out = summary()
    kinds: dict[str, int] = {}
    for e in entries:
        kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1
    # 記録（trials.jsonl・キャッシュ・レポート）には件数と種類だけを入れる。本文は伏せたあと problems.jsonl にだけ残す
    out.update({"count": len(entries), "dropped": dropped, "malformed": malformed, "rejected": rejected, "kinds": kinds})
    return out
