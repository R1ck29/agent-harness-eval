"""problem_report（プロファイル、既定 off）: 無人の試行の中から、課題・環境の問題を報告してもらう経路。

- 報告先は試行ごとの一時ホームの中のファイル（環境変数 HARNESS_PROBLEM_REPORT）。隔離（bwrap）でも一時ホームは書ける
- 報告の書き込みは、ほかと同じ通常の操作として扱う（生ログ・tool_calls・過程の採点・漏洩検査から外さない）。そのため on にすると
  ツールの回数・tool_used などの過程の採点と漏洩検査の結果が変わりうる（spec.lint が警告する。比べる腕は同じ設定にする）
- solver を起動する前に、報告先のフォルダを新しく作ってハンドル（dir_fd）を持ち、試行ルートのハンドルも持つ。読むときは報告先の
  ハンドルからリンクをたどらずに開き、開いたものを fstat で確かめる（通常ファイル・リンク数・大きさ）。problems.jsonl は試行ルートの
  ハンドルの中に、新しい一時ファイル（排他作成・リンクをたどらない・0600）として書いてから同じフォルダの中で置き換える。試行ルート・
  一時ホーム・途中のフォルダを差し替えられても、その先は読まず、その先には書かない。ハンドルを持てない環境（dir_fd がない Windows
  など）・複製した認証ファイルを読めない（消えた場合も）ときは、その試行の報告を無効にして理由を残す（problems.jsonl も書かない）
- 報告ファイルの本文は伏せて（redact）、試行ルートの problems.jsonl に残す（--keep によらない）。trials.jsonl の meta.problems
  （キャッシュの同じ項目も）とレポートの「問題の報告」には件数と種類だけを入れる。ただし報告の書き込み（コマンド・Write の本文）は
  通常の操作なので、生ログ stdout.jsonl（--keep none では消す）と tool_calls（trials.jsonl・保存したときのキャッシュ）に伏せずに残る
  （本文に書かれた秘密も残りうる。案内で書かないよう求めるだけ）
- 報告を無効にした試行と、報告の経路でハーネス側の I/O が失敗した試行（EMFILE・EIO などの読み取りの失敗、試行のあとにハンドルを
  閉じる失敗。rejected: "io_error"）はキャッシュに保存せず、再利用もしない（runner._storable）。ハンドルは cleanup.run_steps の
  1 つの経路で閉じる（どれかの close が失敗しても残りを閉じ、失敗は記録に入れる）。ENV は報告先を開けた試行にだけ
  runner が渡し、inherit_env・env の同じ名前の値は build_env で消す
- 集めた報告ファイルは直接は採点・除外・結論に使わない（runner は採点と LLM 判定の入力をそろえたあとに読む）。書き込みの操作は
  評価対象のツール呼び出しで、tool_used の input_match などは書き込みコマンドの本文にも一致しうる
"""
from __future__ import annotations

import errno
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from .cleanup import Failure, fatal, note, run_steps
from .effective import _SECRET_ARG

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
           and {os.open, os.stat, os.mkdir, os.rename, os.unlink} <= os.supports_dir_fd)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | _CLOEXEC
_FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | _CLOEXEC | getattr(os, "O_BINARY", 0)
_NEW_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | _CLOEXEC | getattr(os, "O_BINARY", 0)
# 読まなかった理由のうち、報告そのものではなくハーネス側の I/O の失敗（ファイル記述子・メモリの不足・EIO、ハンドルを閉じる失敗など）。
# 同じ報告を読み直せば読めうるので、試行の結果としてキャッシュに残さない（runner._storable）
IO_ERROR = "io_error"
# リンクを O_NOFOLLOW で開いたときの errno（Linux などは ELOOP、FreeBSD は EMLINK、NetBSD は EFTYPE）
_LINK_ERRNOS = frozenset({errno.ELOOP, errno.EMLINK, getattr(errno, "EFTYPE", errno.ELOOP)})


class Unsupported(OSError):
    """報告先をハンドルで固定できない環境（報告を無効にする）。"""


class CredentialUnreadable(ValueError):
    """複製した認証ファイルが消えた・読めない・JSON でない（伏せる値を集められないので、報告を無効にする）。"""


@dataclass
class Channel:
    """1 試行の報告の経路。solver を起動する前に open_channel で作り、試行のあと close する。"""
    path: Path  # solver に渡す報告先（環境変数とプロンプト）
    dir_fd: int  # 報告先のフォルダのハンドル（solver の起動前に開いた）
    root_fd: int = -1  # 試行ルートのハンドル（solver の起動前に開いた。problems.jsonl はこの中に書く）
    secrets: frozenset = field(default_factory=frozenset)  # 伏せる値（solver の起動前に集めた）

    def close(self) -> list[Failure]:
        """両方のハンドルを閉じ、閉じられなかったものを返す（出さない。片方の close が EIO などで失敗しても、もう片方も閉じる）。
        失敗した fd も -1 にする（close の失敗後は fd が解放済みでありうるので、閉じ直して別のファイルを閉じない）。"""
        fds = {"close report dir_fd": self.dir_fd, "close trial root_fd": self.root_fd}
        self.dir_fd = self.root_fd = -1
        return close_fds(fds)


def close_fds(fds: Mapping[str, int]) -> list[Failure]:
    """fd（負の値は飛ばす）をすべて閉じ、失敗を返す（cleanup.run_steps。出さない）。"""
    return run_steps((name, lambda fd=fd: os.close(fd)) for name, fd in fds.items() if fd >= 0)


def open_channel(root: Path, home: Path, environ: Mapping[str, str], extra_env: Mapping[str, str],
                 credential_files: Iterable[Path]) -> Channel:
    """試行ルート（root）と、その直下の一時ホーム（home）の報告先のフォルダのハンドルを開き、伏せる値を集める（ファイルは作らない）。
    報告先のフォルダは新しく作り、すでに何かあれば（install が置いたファイル・フォルダ・リンク）失敗する。root・home がリンクでも失敗する。
    失敗・未対応・認証ファイルを読めないときは例外（runner はその試行の報告だけを無効にする）。"""
    if not _DIR_FD:
        raise Unsupported("dir_fd でフォルダを固定できない環境")
    if Path(home).parent != Path(root):
        raise ValueError("一時ホームが試行ルートの直下にありません")
    secrets = frozenset(secret_values(environ, extra_env, credential_files))
    rfd = os.open(root, _DIR_FLAGS)
    hfd = dfd = -1
    try:
        hfd = os.open(Path(home).name, _DIR_FLAGS, dir_fd=rfd)
        os.mkdir(DIRNAME, 0o700, dir_fd=hfd)
        dfd = os.open(DIRNAME, _DIR_FLAGS, dir_fd=hfd)
        opened, hfd = hfd, -1  # close が失敗しても fd は解放済みでありうるので、下で閉じ直さない
        os.close(opened)
    except BaseException as e:
        # 開いた分はすべて閉じる（hfd の close の失敗でも dfd を漏らさない）。閉じる失敗は元の例外（mkdir の失敗など）に注記し、置き換えない
        note(e, close_fds({"close home fd": hfd, "close report dir_fd": dfd, "close trial root_fd": rfd}))
        raise
    return Channel(Path(home) / DIRNAME / FILENAME, dfd, rfd, secrets)


def prompt_note(path: Path) -> str:
    return "\n".join([
        "", "", "---", "[問題の報告（集めた報告ファイルは直接は採点しません。書き込む操作はほかの操作と同じく評価の対象です）]",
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
    権限がない）・消えた・JSON でないときは CredentialUnreadable（伏せる値が欠けたまま報告を受けないよう、runner はその試行の
    報告を無効にする）。credential_files は複製した認証ファイルだけを渡す（あるはずのファイル）。"""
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
        if why or data is None:  # 複製したあとに消えた（install が動かした など）も、伏せる値が欠けるので読めないと同じに扱う
            raise CredentialUnreadable(f"{Path(f).name}: {why or 'missing'}")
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
def _read_file(name: str, max_bytes: int, dir_fd: int | None = None,
               failures: list[Failure] | None = None) -> tuple[bytes | None, str | None]:
    """(中身, 読まなかった理由)。なければ (None, None)。dir_fd を渡すと、そのフォルダの中の name（区切りなし）を開く。
    リンクはたどらず（O_NOFOLLOW）、FIFO で止まらない（O_NONBLOCK）。開いたものを fstat で確かめ、通常ファイル以外・
    リンク数が 2 以上（ハードリンク）・max_bytes を超えるものは読まない。OSError は _os_reason で、ファイルが原因の理由と
    ハーネス側の一時的な失敗（io_error）に分ける。failures を渡すと、閉じる失敗を段階の名前つきで足す。"""
    kw = {"dir_fd": dir_fd} if dir_fd is not None else {}
    try:
        st = os.stat(name, follow_symlinks=False, **kw)
    except FileNotFoundError:
        return None, None
    except OSError as e:
        return None, _os_reason(e)
    if stat.S_ISLNK(st.st_mode):
        return None, "symlink"
    if not stat.S_ISREG(st.st_mode):
        return None, "not_regular"
    try:
        fd = os.open(name, _FILE_FLAGS, **kw)
    except FileNotFoundError:
        return None, None
    except OSError as e:
        return None, _os_reason(e, opening=True)  # 調べたあとにリンクへ差し替えられた（ELOOP）など
    try:
        got = _read_open(fd, max_bytes)
    except OSError as e:
        got = None, _os_reason(e)
    except BaseException as e:  # 読む途中の中断（Ctrl-C）・MemoryError でも閉じてから出す（閉じる失敗は注記し、置き換えない）
        note(e, close_fds({"close report file": fd}))
        raise
    # 開いた fd はどの道でもここで閉じる（調べたあとにフォルダ・FIFO へ差し替えられても漏らさない）。閉じる失敗はハーネス側の失敗
    failed = close_fds({"close report file": fd})
    if fatal(failed):  # 中断（Ctrl-C）は読めなかった理由にしない
        raise fatal(failed)[0].error
    if failures is not None:
        failures += failed
    return (None, IO_ERROR) if failed else got


def _read_open(fd: int, max_bytes: int) -> tuple[bytes | None, str | None]:
    """開いた fd を fstat で確かめて読む（閉じない）。OSError は呼び出し側で理由に変える。"""
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        return None, "not_regular"
    if st.st_nlink > 1:
        return None, "hardlink"
    if st.st_size > max_bytes:
        return None, "too_large"
    chunks: list[bytes] = []
    size = 0
    while size <= max_bytes and (chunk := os.read(fd, max_bytes + 1 - size)):
        chunks.append(chunk)
        size += len(chunk)
    data = b"".join(chunks)
    return (None, "too_large") if len(data) > max_bytes else (data, None)


def _os_reason(e: OSError, opening: bool = False) -> str:
    """読めなかった理由。ファイル（solver が置いたもの）が原因と分かるものだけをその理由にし、ほかはハーネス側の一時的な失敗
    （EMFILE・ENFILE・EIO・ENOMEM・EAGAIN など。io_error）として扱う（試行の結果としてキャッシュに残さない側に倒す）。"""
    if opening and e.errno in _LINK_ERRNOS:
        return "symlink"
    if opening and e.errno == errno.ENXIO:  # 調べたあとにソケットなどへ差し替えられた
        return "not_regular"
    if e.errno in (errno.EACCES, errno.EPERM):  # 権限を外された
        return "unreadable"
    return IO_ERROR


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


def mark_io_error(out: dict[str, Any], failures: Iterable[Failure]) -> dict[str, Any]:
    """報告の経路でハーネス側の I/O が失敗した（試行のあとにハンドルを閉じられなかった など）ことを要約に入れる: rejected を io_error
    にし（キャッシュに保存・再利用しない）、どの段階が失敗したかを io_errors に残す。読めた件数・種類はそのまま残す。"""
    out["rejected"] = IO_ERROR
    out.setdefault("io_errors", []).extend(str(f)[:200] for f in failures)
    return out


def summary(disabled: str | None = None) -> dict[str, Any]:
    """meta.problems の空の形。disabled は、その試行で報告を無効にした理由（プロンプトの案内も環境変数も渡していない）。"""
    out: dict[str, Any] = {"count": 0, "dropped": 0, "malformed": 0, "rejected": None, "kinds": {}}
    if disabled:
        out["disabled"] = disabled
    return out


def _save(root_fd: int, text: str) -> None:
    """試行ルートのハンドルの中に problems.jsonl を置く。新しい一時ファイルを排他作成（O_EXCL・O_NOFOLLOW・0600）で書き、
    同じフォルダの中で置き換える（rename）。既にある同名のもの（リンク・ハードリンク）は名前ごと置き換わり、その先は書き換えない。"""
    tmp = f".{OUT_NAME}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
    fd = os.open(tmp, _NEW_FLAGS, 0o600, dir_fd=root_fd)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
        os.rename(tmp, OUT_NAME, src_dir_fd=root_fd, dst_dir_fd=root_fd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=root_fd)
        except OSError:
            pass
        raise


def collect(channel: Channel) -> dict[str, Any]:
    """固定したフォルダの報告を読み、伏せて固定した試行ルートの problems.jsonl に書き、記録に入れる要約（件数と種類。本文は
    入れない）を返す（報告がなければ count 0。ファイルも書かない）。パスは解決し直さない。"""
    failures: list[Failure] = []
    data, rejected = _read_file(FILENAME, MAX_BYTES, channel.dir_fd, failures)
    entries: list[dict[str, str]] = []
    malformed = dropped = 0
    # JSONL の行の区切りは LF だけ（str.splitlines は U+2028・U+0085 なども区切り、正しい JSON 1 件を壊すので使わない）。CRLF の CR は strip で除く
    for raw in (data or b"").decode("utf-8", errors="replace").split("\n"):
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
        _save(channel.root_fd, "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))
    out = summary()
    kinds: dict[str, int] = {}
    for e in entries:
        kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1
    # meta.problems（trials.jsonl・キャッシュ）とレポートの表には件数と種類だけを入れる。報告ファイルの本文は伏せて problems.jsonl に
    # 残す（書き込みの操作そのものは tool_calls・生ログに伏せずに残る。problems.py の冒頭を参照）
    out.update({"count": len(entries), "dropped": dropped, "malformed": malformed, "rejected": rejected, "kinds": kinds})
    return mark_io_error(out, failures) if failures else out
