"""In-process mock of the target platform's API (httpx.MockTransport).

We never have a prospect's credentials, so the harness runs against a faithful
mock that behaves like a real enterprise API under load:

  * 429 with Retry-After        -> exercises rate-limit handling
  * 503                         -> exercises backoff + jitter
  * commit-then-504             -> the nasty one: the server *did* the write but
                                   the client saw a timeout. A naive retry double-
                                   creates; with an Idempotency-Key the server
                                   replays the original response instead.

Faults are deterministic for a given seed so the demo is reproducible.
Business behavior (what the platform returns) comes from the adapter.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx


@dataclass
class FaultPlan:
    rate_limit: float = 0.0  # P(429) per attempt
    unavailable: float = 0.0  # P(503) per attempt
    commit_then_timeout: float = 0.0  # P(write succeeds, client gets 504)
    retry_after_s: float = 0.4
    max_faulty_attempts: int = 2  # attempts beyond this always succeed
    latency_s: float = 0.03

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "FaultPlan":
        return cls(**(d or {}))


@dataclass
class MockPlatform:
    handler: Callable[[str, str, Any], tuple[int, Any]]  # (method, path, body) -> (status, json)
    faults: FaultPlan = field(default_factory=FaultPlan)
    seed: int = 7
    attempts: dict[str, int] = field(default_factory=dict)
    committed: dict[str, tuple[int, Any]] = field(default_factory=dict)
    writes: int = 0  # how many times business logic actually executed

    def _roll(self, key: str, attempt: int) -> float:
        h = hashlib.sha256(f"{self.seed}:{key}:{attempt}".encode()).digest()
        return int.from_bytes(h[:8], "big") / 2**64

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(self.faults.latency_s)
        key = request.headers.get("Idempotency-Key", "")
        body = json.loads(request.content) if request.content else None

        if key and key in self.committed:
            status, payload = self.committed[key]
            return httpx.Response(status, json=payload, headers={"Idempotent-Replayed": "true"})

        n = self.attempts[key] = self.attempts.get(key, 0) + 1
        if n <= self.faults.max_faulty_attempts:
            r = self._roll(key, n)
            f = self.faults
            if r < f.rate_limit:
                return httpx.Response(429, json={"detail": "rate limit exceeded"},
                                      headers={"Retry-After": str(f.retry_after_s)})
            r -= f.rate_limit
            if r < f.unavailable:
                return httpx.Response(503, json={"detail": "upstream unavailable"})
            r -= f.unavailable
            if r < f.commit_then_timeout:
                self._commit(key, request, body)
                return httpx.Response(504, json={"detail": "gateway timeout"})

        status, payload = self._commit(key, request, body)
        return httpx.Response(status, json=payload)

    def _commit(self, key: str, request: httpx.Request, body: Any) -> tuple[int, Any]:
        self.writes += 1
        result = self.handler(request.method, request.url.path, body)
        if key and 200 <= result[0] < 300:
            self.committed[key] = result
        return result

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)
