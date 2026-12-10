// Downstream delivery step. Reads the Python handoff (typed by the adapter's generated
// types.ts), renders messages via adapters/<name>/downstream.ts, and delivers each exactly
// once using a durable ledger (outbox pattern), emitting JSON-line events for the CLI.
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { parseArgs } from "node:util";
import { WebhookClient, DeliveryError, type FetchLike } from "./client.ts";
import { createMockFetch } from "./mockFetch.ts";
import { emit, type DownstreamModule } from "./types.ts";

const { values } = parseArgs({
  options: { adapter: { type: "string" }, out: { type: "string" }, live: { type: "boolean", default: false } },
});
if (!values.adapter || !values.out) throw new Error("usage: sync.ts --adapter <name> --out <dir> [--live]");

const root = resolve(import.meta.dirname, "..", "..");
const outDir = values.out;
const handoff: unknown = JSON.parse(readFileSync(join(outDir, "handoff.json"), "utf8"));
const mod = (await import(pathToFileURL(join(root, "adapters", values.adapter, "downstream.ts")).href)) as
  DownstreamModule<unknown>;

const ledgerPath = join(outDir, "downstream_ledger.json");
const delivered = new Set<string>(existsSync(ledgerPath) ? JSON.parse(readFileSync(ledgerPath, "utf8")) : []);
const messages = mod.render(handoff);
const pending = messages.filter((m) => !delivered.has(m.id));
const already = messages.length - pending.length;

if (already) emit({ event: "skip", count: already });
if (!pending.length) {
  emit({ event: "info", message: "outbox empty: nothing new to deliver" });
  process.exit(0);
}

const live = values.live;
const url = live ? process.env.SLACK_WEBHOOK_URL ?? "" : "https://hooks.slack.invalid/mock";
const fetchImpl: FetchLike = live ? (fetch as unknown as FetchLike) : createMockFetch(join(outDir, "slack_mock.jsonl"));
const client = new WebhookClient<unknown>({ url, fetch: fetchImpl, ratePerSec: live ? 1 : 8 });

const firstPreview = pending.find((m) => m.preview && m.id.startsWith("item:")) ?? pending.find((m) => m.preview);
if (firstPreview?.preview) emit({ event: "preview", title: `preview · ${firstPreview.label}`, text: firstPreview.preview });

let failures = 0;
for (const m of pending) {
  try {
    const { status, attempts } = await client.post(m.payload, (reason, delay) =>
      emit({ event: "retry", label: m.label, reason, delay: delay / 1000 }),
    );
    delivered.add(m.id);
    writeFileSync(ledgerPath, JSON.stringify([...delivered], null, 2)); // durable after every delivery
    emit({ event: "post", label: m.label, status, attempt: attempts });
  } catch (err) {
    failures += 1;
    const msg = err instanceof DeliveryError ? err.message : String(err);
    emit({ event: "error", message: `${m.label}: ${msg} (left in outbox, will retry next run)` });
  }
}
process.exit(failures ? 1 : 0);
