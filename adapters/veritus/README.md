# Veritus adapter

Onboarding **Cobalt Bay Lending** (fictional), a consumer lender, moving its delinquent accounts from a legacy
loan-servicing export onto Veritus AI collections agents.

<!-- Terminal recording: add demo.gif here, e.g. ![run](demo.gif) -->

```
uv run python run.py --adapter veritus --reset
```

## Edge cases
1. **Idempotent sync without an idempotency key.** Veritus customer endpoints have no idempotency key or upsert (a
   duplicate create returns 409). A SHA-256 ledger over the normalized account decides `POST /customers` vs
   `PATCH /customers/ext-{externalId}`, so re-sent or corrected rows never duplicate a borrower.
   → [`to_platform`](schema_map.py)
2. **Compliance pre-flight before outreach.** Attorney representation, open disputes, bankruptcy stays, SMS opt-outs
   and phone/address time-zone mismatches are flagged and routed to Slack with initials + account last 4 only (no
   SSN, DOB or contact data). → [`readiness_flags`](schema_map.py) · [`downstream.ts`](downstream.ts)

Also: balances that don't foot, charge-off before first delinquency and invalid state codes are quarantined;
packed City/State/Zip columns are split, Excel-stripped ZIP zeros restored.

## Files
| File | Role |
|---|---|
| [`sample_dirty_input.json`](sample_dirty_input.json) | 16 synthetic accounts: two layouts, a re-send, a post-payment correction, 3 bad rows |
| [`schema_map.py`](schema_map.py) | Normalization model, Veritus Customer mapping, mock API, readiness flags |
| [`downstream.ts`](downstream.ts) | Slack Block Kit messages for `#collections-ops` |
| [`config.yaml`](config.yaml) | Business key, rate limits, fault injection |

**Mocked:** request/response shapes follow Veritus's public OpenAPI; the server is mocked. Readiness flags are
harness-side checks modeled on the compliance categories Veritus enforces at call time. All data is synthetic.
