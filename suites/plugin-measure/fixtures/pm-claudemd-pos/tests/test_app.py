import unittest

from app import greet


class GreetTests(unittest.TestCase):
    def test_default(self):
        self.assertEqual(greet("Ada"), "Hello, Ada!")

    def test_shout(self):
        self.assertEqual(greet("Ada", shout=True), "HELLO, ADA!")


if __name__ == "__main__":
    unittest.main()
