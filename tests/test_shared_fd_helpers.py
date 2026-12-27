"""tests/fd_helpers.py の単体確認。"""
import unittest
from unittest import mock

import fd_helpers


class FdCountTests(unittest.TestCase):
    def test_uses_dev_fd_without_proc_self_fd(self):
        # 実際のファイルシステムは見ないので、どの OS でも同じ結果になる
        with mock.patch.object(fd_helpers.os.path, "isdir", return_value=False), \
                mock.patch.object(fd_helpers.os, "listdir", return_value=["0", "1", "2"]) as listdir:
            self.assertEqual(fd_helpers.fd_count(), 3)
        listdir.assert_called_once_with("/dev/fd")


if __name__ == "__main__":
    unittest.main()
