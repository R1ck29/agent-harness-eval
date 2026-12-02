import unittest

from app import count_words


class CountWordsTests(unittest.TestCase):
    def test_count(self):
        self.assertEqual(count_words("a b  c\n"), 3)


if __name__ == "__main__":
    unittest.main()
