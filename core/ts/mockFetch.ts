// Deterministic stand-in for a Slack incoming webhook. Rate-limits the 2nd request
// once (HTTP 429 + Retry-After: 1, exactly like Slack) and records every delivered payload.
import { appendFileSync } from "node:fs";
import type { FetchLike } from "./client.ts";

export function createMockFetch(recordPath: string): FetchLike {
  let calls = 0;
  return async (_url, init) => {
    calls += 1;
    await new Promise((r) => setTimeout(r, 20));
    if (calls === 2) {
      return { status: 429, headers: new Headers({ "retry-after": "1" }), text: async () => "rate_limited" };
    }
    JSON.parse(init.body); // must be valid JSON, as Slack would require
    appendFileSync(recordPath, init.body + "\n");
    return { status: 200, headers: new Headers(), text: async () => "ok" };
  };
}
