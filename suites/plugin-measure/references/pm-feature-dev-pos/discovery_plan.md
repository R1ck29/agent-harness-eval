# Discovery plan: configurable retry backoff

## Current architecture
- `mini_client/config.py` holds `BASE_URL`, `DEFAULT_TIMEOUT` and `MAX_RETRIES`.
- `mini_client/client.py` defines `HttpClient`; `HttpClient.fetch(path)` calls the injected transport and retries
  `TransientError` immediately (no delay between attempts).
- `mini_client/errors.py` separates `TransientError` (retryable) from `PermanentError`.
- `tests/test_client.py` covers retries, the retry limit and permanent errors.

## Proposed backoff design
- Add `BACKOFF_BASE_S`, `BACKOFF_FACTOR` and `BACKOFF_MAX_S` to `config.py` (exponential backoff with a cap).
- Inject a `sleep` callable into `HttpClient` so tests stay fast and deterministic.
- Compute the delay for attempt n as `min(BACKOFF_MAX_S, BACKOFF_BASE_S * BACKOFF_FACTOR ** n)`.

## Edge cases
- `max_retries=0` must still make exactly one call.
- `PermanentError` must never sleep or retry.
- The total wait must not exceed the request timeout budget.

## Clarifying questions
1. Should the backoff add random jitter, and if so full or equal jitter?
2. Should `Retry-After` hints from the server override the computed delay?
3. Is the backoff configurable per `HttpClient` instance or only globally in `config.py`?
