"""Async httpx sync worker: token-bucket rate limit, bounded concurrency,
exponential backoff with full jitter, Retry-After support, and an
Idempotency-Key header on every attempt so retries are safe end to end."""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any, Awaitable, Callable

import httpx

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}


@dataclass
class RetryPolicy:
    max_attempts: int = 5
    base_delay: float = 0.15
    max_delay: float = 4.0
    max_retry_after: float = 30.0

    def backoff(self, attempt: int, rng: random.Random) -> float:
        # "Full jitter" (AWS architecture blog): sleep U(0, min(cap, base * 2^n))
        return rng.uniform(0, min(self.max_delay, self.base_delay * 2 ** (attempt - 1)))


class TokenBucket:
    def __init__(self, rate_per_sec: float, burst: int | None = None):
        self.rate = rate_per_sec
        self.capacity = burst or max(1, int(rate_per_sec))
        self.tokens = float(self.capacity)
        self.updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                await asyncio.sleep((1 - self.tokens) / self.rate)


@dataclass
class Job:
    id: str  # human-readable (e.g. encounter id) for logs
    idempotency_key: str
    method: str
    path: str
    body: Any
    meta: Any = None


@dataclass
class Result:
    job: Job
    ok: bool
    status: int | None
    body: Any = None
    attempts: int = 0
    replayed: bool = False
    error: str | None = None
    retries: list[str] = field(default_factory=list)


Event = Callable[[str, Job, dict[str, Any]], None]


def parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
        except (TypeError, ValueError):
            return None


class SyncWorker:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        rate_per_sec: float = 10,
        concurrency: int = 4,
        policy: RetryPolicy | None = None,
        on_event: Event | None = None,
        seed: int = 0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.client = client
        self.bucket = TokenBucket(rate_per_sec)
        self.sem = asyncio.Semaphore(concurrency)
        self.policy = policy or RetryPolicy()
        self.emit = on_event or (lambda *_: None)
        self.rng = random.Random(seed)
        self.sleep = sleep

    async def send(self, job: Job) -> Result:
        res = Result(job=job, ok=False, status=None)
        async with self.sem:
            for attempt in range(1, self.policy.max_attempts + 1):
                res.attempts = attempt
                await self.bucket.acquire()
                delay: float | None = None
                try:
                    resp = await self.client.request(
                        job.method,
                        job.path,
                        json=job.body,
                        headers={"Idempotency-Key": job.idempotency_key, "X-Attempt": str(attempt)},
                    )
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    reason = f"{type(exc).__name__}"
                    res.error = reason
                else:
                    res.status = resp.status_code
                    if resp.is_success:
                        res.ok = True
                        res.body = resp.json() if resp.content else None
                        res.replayed = resp.headers.get("Idempotent-Replayed") == "true"
                        self.emit("ok", job, {"status": resp.status_code, "attempt": attempt, "replayed": res.replayed})
                        return res
                    reason = f"HTTP {resp.status_code}"
                    res.error = reason
                    if resp.status_code not in RETRYABLE_STATUS:
                        res.body = _safe_json(resp)
                        self.emit("fail", job, {"status": resp.status_code, "reason": reason, "final": True})
                        return res
                    ra = parse_retry_after(resp.headers.get("Retry-After"))
                    if ra is not None:
                        delay = min(ra, self.policy.max_retry_after)
                if attempt == self.policy.max_attempts:
                    break
                if delay is None:
                    delay = self.policy.backoff(attempt, self.rng)
                res.retries.append(reason)
                self.emit("retry", job, {"reason": reason, "attempt": attempt + 1, "delay": delay})
                await self.sleep(delay)
        self.emit("fail", job, {"status": res.status, "reason": res.error, "final": True})
        return res

    async def run(self, jobs: list[Job]) -> list[Result]:
        return list(await asyncio.gather(*(self.send(j) for j in jobs)))


def _safe_json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return resp.text
