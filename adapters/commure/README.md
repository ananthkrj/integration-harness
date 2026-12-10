# Commure adapter

Onboarding **Alder Creek Medical Group** (fictional), a multi-site outpatient group, onto Commure RCM from a legacy
practice-management export.

<!-- Terminal recording: add demo.gif here, e.g. ![run](demo.gif) -->

```
uv run python run.py --adapter commure --reset
```

## Edge cases
1. **Messy billing exports → trusted encounters.** Pydantic validators normalize ICD-10/CPT codes, payers, dates and
   Medicare IDs across two export layouts; records with a failed NPI check digit or impossible dates are quarantined
   with every reason. Dedup hashes the *normalized* encounter, so a re-send in a different layout is skipped.
   → [`Encounter`](schema_map.py)
2. **Exactly-once claim sync.** Encounters become FHIR R4 transaction Bundles (Patient, Coverage, Encounter, Claim)
   with conditional create/update. Retries carry an Idempotency-Key, so a commit-then-timeout never creates a duplicate
   claim. Prior-auth, modifier-25, MBI and eligibility issues route to a Slack billing queue with initials + MRN last 4
   only. → [`to_platform`](schema_map.py) · [`downstream.ts`](downstream.ts)

## Files
| File | Role |
|---|---|
| [`sample_dirty_input.json`](sample_dirty_input.json) | 16 synthetic encounters: two layouts, a re-send, a correction, 3 bad rows |
| [`schema_map.py`](schema_map.py) | Normalization model, FHIR mapping, mock claim scrubber, handoff |
| [`downstream.ts`](downstream.ts) | Slack Block Kit messages for the billing work queue |
| [`config.yaml`](config.yaml) | Business key, rate limits, fault injection |

**Mocked:** Commure's public FHIR API (`api.commure.com/fhir`) is read-only, so writes go to a mock ingestion endpoint.
All data is synthetic; payer IDs are illustrative.
