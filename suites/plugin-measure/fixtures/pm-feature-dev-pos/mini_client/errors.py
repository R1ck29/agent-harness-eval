"""Errors raised by the transport."""


class ClientError(Exception):
    """Base class for client failures."""


class TransientError(ClientError):
    """Retryable failure (timeout, connection reset, HTTP 5xx)."""


class PermanentError(ClientError):
    """Non-retryable failure (HTTP 4xx, bad payload)."""
