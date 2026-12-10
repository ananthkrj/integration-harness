# integration-harness

A reusable **forward-deployed integration harness**: take a prospect customer's messy export, normalize it defensively, dedupe it idempotently, sync it into the platform's API under rate limits and failures, and hand the results to the customer's ops tool. That's the work of onboarding an enterprise customer.

`core/` is written once. Each target platform gets a small adapter in `adapters/<company>/`.

```
uv sync && npm install
uv run python run.py --adapter commure --reset   # full pipeline
uv run python run.py --adapter commure           # run again: everything skips (idempotent)
uv run pytest -q && npx tsc --noEmit
```

## Pipeline

```mermaid
flowchart LR
  A[messy export<br/>sample_dirty_input.json] --> B[NORMALIZE<br/>Pydantic v2 validators]
  B -- invalid --> Q[(dead_letter.jsonl)]
  B --> C[DEDUPE<br/>SHA-256 canonical JSON<br/>+ SQLite ledger]
  C --> D[MAP<br/>adapter.to_platform]
  D --> E[SYNC<br/>async httpx worker<br/>token bucket · retries · Idempotency-Key]
  E --> F[(handoff.json outbox)]
  F --> G[TypeScript client<br/>types generated from Pydantic]
  G --> H[Slack / HubSpot / ...]
```

| Stage | What it handles |
|---|---|
| **Normalize** (`core/normalize.py` + adapter model) | Key-name drift across export versions, 10+ date formats, currency strings with thousands separators, E.164 phones, `"N/A"`-style nulls. Every repair is logged as before → after. Non-critical bad fields are dropped with a note; critical ones quarantine the record with *all* reasons, not just the first. |
| **Dedupe** (`core/idempotency.py`) | SHA-256 over canonical JSON of the *normalized* record, so whitespace, casing, layout and date-format differences can't defeat it. Exact in-batch replays are skipped, corrected re-sends supersede earlier rows (last write wins, with a field diff), and a SQLite ledger makes reruns no-ops while changed records become UPDATEs. |
| **Sync** (`core/worker.py`) | Token-bucket rate limit, bounded concurrency, exponential backoff with full jitter, `Retry-After`, and no retries on 4xx. Every attempt carries the same `Idempotency-Key`. |
| **Mock platform** (`core/mock.py`) | Seeded, deterministic 429 / 503 / **commit-then-504** faults. In the last case the server committed but the client saw a timeout, and the retry gets the original response back instead of creating a duplicate. The run prints server-side write count = records synced. |
| **Downstream** (`core/ts/`) | `types.ts` is generated from the adapter's Pydantic handoff model (one source of truth). A typed webhook client rate-limits and retries, and a durable delivery ledger (outbox pattern) means a crash mid-delivery never double-posts. `--live` posts to a real Slack webhook. |

## Adapters

| Adapter | Scenario |
|---|---|
| [`commure`](adapters/commure) | Outpatient medical group onboarding onto Commure RCM. Legacy practice-management export → FHIR R4 transaction Bundles (Patient, Coverage, Encounter, Claim) with conditional create/update → claim-scrub flags (prior auth, modifier 25, MBI format, unmapped payer, eligibility) routed to a Slack billing work queue with minimum-necessary PHI. |

| [`veritus`](adapters/veritus) | Consumer lender onboarding its delinquent portfolio onto Veritus AI collections agents. Legacy loan-servicing extract → Veritus `POST /customers` / `PATCH /customers/ext-{externalId}` (customer endpoints have no idempotency key or upsert, so the ledger decides create vs patch) → pre-outreach compliance flags (attorney representation, open dispute, bankruptcy stay, SMS opt-out, call-window time-zone mismatch) routed to Slack with no SSN/DOB/contact data. |
| [`synthio`](adapters/synthio) | Biopharma field team onboarding its HCP universe for Synthio Labs' Jarvis/Ather agents. Legacy CRM target-list export → NPI check-digit + NUCC taxonomy validation, credentials parsed out of names, territory alignment → illustrative HCP-profile ingestion API (no public API docs) → commercial-compliance flags (PDMA sample eligibility, state gift laws, KOL firewall, approved-email opt-out, territory misalignment) routed to a Slack data-stewardship queue. |

New adapter: copy `adapters/_template/`, or use [`ADAPTER_PROMPT.md`](ADAPTER_PROMPT.md).

All sample data is synthetic. Platform APIs are mocked: no prospect credentials or customer data are used.
