"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",
    "max_attempts": 2,
    "request_timeout_s": 10.0,
    "max_inflight": 14,              # Little: ≤ 16 request phía trước vẫn kịp 800 ms, chừa biên (C)
    "tenant_rate_per_s": 10.0,   # > 8 req/s của baseline; 5 + 10 = 15 < capacity ~16 (C)
    "tenant_burst": 12,          # 12 + 10 = 22 token/giây đầu > phân vị 99,99% của Poisson(8) (C)             # Phần C
    "breaker_failure_threshold": 5,
    "breaker_reset_s": 2.0,
}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt, retry_after_s, rng):
    base, cap = 0.05, 0.25
    if retry_after_s is not None:
        return retry_after_s          # tôn trọng đúng hợp đồng của provider
    return rng.uniform(0.0, min(cap, base * (2 ** attempt)))

def is_retryable(status):
    return status in (502, 503, 504)


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    def __init__(self, failure_threshold, reset_s):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.probe_in_flight = False
        self.lock = threading.Lock()

    def allow(self):
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self.opened_at >= self.reset_s:
                    self.state = "half-open"
                    self.probe_in_flight = True
                    return True
                return False
            if not self.probe_in_flight:   # half-open: chỉ một probe
                self.probe_in_flight = True
                return True
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if self.state == "open":
                return  # bỏ qua kết quả muộn của request gửi trước khi breaker mở
            if success:
                self.state, self.failures, self.probe_in_flight = "closed", 0, False
                return
            if self.state == "half-open":
                self.state, self.opened_at, self.probe_in_flight = "open", now(), False
                return
            self.failures += 1
            if self.failures >= self.failure_threshold:
                self.state, self.opened_at = "open", now()


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant. The starter allows everything.
    TODO: refill `rate_per_s` tokens per second up to `burst`; take one per
    request; must be thread-safe (the gateway is multi-threaded)."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.lock = threading.Lock()
        self.tokens = float(burst)   # khởi tạo đầy: tenant mới không bị 429 ngay
        self.last = now()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            self.tokens = min(self.burst, self.tokens + (t - self.last) * self.rate_per_s)
            self.last = t
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    return inflight >= CONFIG["max_inflight"]


def now() -> float:
    return time.monotonic()
