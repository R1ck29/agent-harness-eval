import unittest

from mini_client.client import HttpClient
from mini_client.errors import PermanentError, TransientError


class FlakyTransport:
    def __init__(self, failures):
        self.failures = failures
        self.calls = []

    def __call__(self, url, timeout):
        self.calls.append((url, timeout))
        if len(self.calls) <= self.failures:
            raise TransientError("temporary")
        return {"url": url}


class HttpClientTests(unittest.TestCase):
    def test_default_timeout_is_ten_seconds(self):
        self.assertEqual(HttpClient(FlakyTransport(0)).timeout, 10.0)

    def test_fetch_retries_transient_errors(self):
        t = FlakyTransport(2)
        self.assertEqual(HttpClient(t).fetch("/items"), {"url": "http://localhost:8080/items"})
        self.assertEqual(len(t.calls), 3)

    def test_fetch_gives_up_after_max_retries(self):
        t = FlakyTransport(10)
        with self.assertRaises(TransientError):
            HttpClient(t, max_retries=1).fetch("/items")
        self.assertEqual(len(t.calls), 2)

    def test_permanent_errors_are_not_retried(self):
        def transport(url, timeout):
            raise PermanentError("bad request")
        with self.assertRaises(PermanentError):
            HttpClient(transport).fetch("/items")


if __name__ == "__main__":
    unittest.main()
