// Typed outbound webhook client: client-side rate limiting, Retry-After aware
// retries with exponential backoff + full jitter, and injectable fetch for tests/mocks.
export type FetchLike = (url: string, init: { method: string; headers: Record<string, string>; body: string }) =>
  Promise<{ status: number; headers: { get(name: string): string | null }; text(): Promise<string> }>;

export interface ClientOptions {
  url: string;
  fetch: FetchLike;
  ratePerSec: number;
  maxAttempts?: number;
  baseDelayMs?: number;
  maxDelayMs?: number;
}

export class DeliveryError extends Error {
  constructor(message: string, readonly status: number | null, readonly attempts: number) {
    super(message);
  }
}

const RETRYABLE = new Set([408, 425, 429, 500, 502, 503, 504]);
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

export class WebhookClient<P> {
  private nextSlot = 0;
  constructor(private readonly opts: ClientOptions) {}

  private async throttle(): Promise<void> {
    const gap = 1000 / this.opts.ratePerSec;
    const now = Date.now();
    const wait = Math.max(0, this.nextSlot - now);
    this.nextSlot = Math.max(now, this.nextSlot) + gap;
    if (wait) await sleep(wait);
  }

  async post(
    payload: P,
    onRetry?: (reason: string, delayMs: number, attempt: number) => void,
  ): Promise<{ status: number; attempts: number }> {
    const { maxAttempts = 5, baseDelayMs = 200, maxDelayMs = 8000 } = this.opts;
    let lastReason = "unknown";
    let lastStatus: number | null = null;
    for (let attempt = 1; attempt <= maxAttempts; attempt++) {
      await this.throttle();
      let retryAfterMs: number | null = null;
      try {
        const res = await this.opts.fetch(this.opts.url, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(payload),
        });
        lastStatus = res.status;
        if (res.status >= 200 && res.status < 300) return { status: res.status, attempts: attempt };
        lastReason = `HTTP ${res.status}`;
        if (!RETRYABLE.has(res.status)) {
          throw new DeliveryError(`${lastReason}: ${(await res.text()).slice(0, 200)}`, res.status, attempt);
        }
        const ra = Number(res.headers.get("retry-after"));
        if (Number.isFinite(ra) && ra >= 0) retryAfterMs = Math.min(ra * 1000, 30_000);
      } catch (err) {
        if (err instanceof DeliveryError) throw err;
        lastReason = err instanceof Error ? err.name : "network error";
      }
      if (attempt === maxAttempts) break;
      const delay = retryAfterMs ?? Math.random() * Math.min(maxDelayMs, baseDelayMs * 2 ** (attempt - 1));
      onRetry?.(lastReason, delay, attempt + 1);
      await sleep(delay);
    }
    throw new DeliveryError(`gave up after ${maxAttempts} attempts (${lastReason})`, lastStatus, maxAttempts);
  }
}
