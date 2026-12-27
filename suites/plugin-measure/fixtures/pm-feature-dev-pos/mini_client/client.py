"""HttpClient: calls an injected transport and retries transient failures immediately."""
from . import config
from .errors import TransientError


class HttpClient:
    def __init__(self, transport, timeout=config.DEFAULT_TIMEOUT, max_retries=config.MAX_RETRIES):
        self.transport = transport
        self.timeout = timeout
        self.max_retries = max_retries

    def fetch(self, path):
        attempts = 0
        while True:
            try:
                return self.transport(config.BASE_URL + path, timeout=self.timeout)
            except TransientError:
                attempts += 1
                if attempts > self.max_retries:
                    raise
