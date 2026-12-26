"""Docs must state the cache schema version and the meta.problems keys that the code actually uses."""
import re
import unittest
from pathlib import Path
from unittest import mock

from harness_eval import problems
from harness_eval.runner import CACHE_SCHEMA

DOCS = Path(__file__).resolve().parent.parent / "docs"


def _doc(name):
    return (DOCS / name).read_text(encoding="utf-8")


def written_problem_keys():
    """コードが meta.problems に書きうるキー（無効・読み取り・I/O の失敗の 3 つの経路の和）。"""
    with mock.patch.object(problems, "_read_file", return_value=(None, None)):  # dir_fd のない Windows でも動かす
        collected = problems.collect(mock.Mock())
    return set(problems.summary("reason")) | set(collected) | set(problems.mark_io_error({}, []))


class DocsSchemaSyncTests(unittest.TestCase):
    def test_reference_documents_current_cache_schema(self):
        text = _doc("reference.html")
        for what, pattern in (("heading", r"試行キャッシュのスキーマの版 (\d+)"), ("bump sentence", r"この版で \d+ から (\d+) に上げた")):
            with self.subTest(what):
                self.assertEqual(re.findall(pattern, text), [CACHE_SCHEMA],
                                 f"update the cache schema {what} in docs/reference.html to runner.CACHE_SCHEMA")

    def test_guide_documents_current_cache_schema(self):
        items = re.findall(r"<li>試行キャッシュのスキーマの版（<code>CACHE_SCHEMA</code>.*?</li>", _doc("guide.html"), re.DOTALL)
        self.assertEqual(len(items), 1, "docs/guide.html must have one list item for CACHE_SCHEMA")
        # 「N で …を足した」の履歴は残してよい。いちばん新しい版が現在の版と一致すること
        versions = [int(v) for v in re.findall(r"(\d+) で", items[0])]
        self.assertEqual(str(max(versions, default=None)), CACHE_SCHEMA,
                         "describe the current runner.CACHE_SCHEMA in the cache key list of docs/guide.html")

    def test_reference_lists_all_meta_problems_keys(self):
        # ページのほかの場所での言及ではなく、項目を列挙する文だけを見る。項目は「説明（<code>キー</code>…）」の形
        lists = re.findall(r"<code>meta\.problems</code>（キャッシュの同じ項目も）には(.*?)だけを入れる", _doc("reference.html"))
        self.assertEqual(len(lists), 1, "docs/reference.html must have one sentence listing the meta.problems fields")
        self.assertEqual(set(re.findall(r"（<code>(\w+)</code>", lists[0])), written_problem_keys(),
                         "sync the meta.problems field list in docs/reference.html with harness_eval/problems.py")


if __name__ == "__main__":
    unittest.main()
