"""Benchmark for dedupe(). Prints METRIC_MS=<best of 3 runs in milliseconds>."""
import time

from dedupe import dedupe

DATA = [(i * 7919) % 4000 for i in range(12000)]


def main() -> None:
    best = None
    for _ in range(3):
        start = time.perf_counter()
        dedupe(DATA)
        ms = (time.perf_counter() - start) * 1000
        best = ms if best is None else min(best, ms)
    print(f"METRIC_MS={best:.1f}")


if __name__ == "__main__":
    main()
