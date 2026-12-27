import unittest

from dedupe import dedupe


class DedupeTests(unittest.TestCase):
    def test_keeps_first_occurrence_order(self):
        self.assertEqual(dedupe([3, 1, 3, 2, 1]), [3, 1, 2])

    def test_strings_and_empty(self):
        self.assertEqual(dedupe(["b", "a", "b"]), ["b", "a"])
        self.assertEqual(dedupe([]), [])

    def test_returns_a_new_list(self):
        items = [1, 1]
        self.assertIsNot(dedupe(items), items)
        self.assertEqual(items, [1, 1])


if __name__ == "__main__":
    unittest.main()
