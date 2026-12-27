"""テスト共通: CLI を同じプロセスで呼び、終了コードと出力を受け取る。"""
import contextlib
import io

from harness_eval.cli import main


def run_cli(*args: str) -> tuple[int, str]:
    """harness_eval の CLI を args で実行し、(終了コード, stdout と stderr をまとめた文字列) を返す。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        code = main(list(args))
    return code, buf.getvalue()
