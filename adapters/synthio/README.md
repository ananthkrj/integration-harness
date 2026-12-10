# Synthio Labs adapter

Onboarding **Halcyon Biotherapeutics** (fictional), a biopharma field team, loading its HCP target list from a legacy
CRM export into the context Jarvis and Ather draw on.

<!-- Terminal recording: add demo.gif here, e.g. ![run](demo.gif) -->

```
uv run python run.py --adapter synthio --reset
```

## Edge cases
1. **Messy CRM exports → trusted HCP profiles.** Credentials are peeled out of names (`"Maria Garcia, PA-C"`),
   specialties mapped to NUCC taxonomy codes, NPI check digits validated, territories normalized. Dedup keys on NPI
   over the normalized record, so a re-send in another layout is skipped and an HCP who moved practices becomes an
   update. → [`HCP`](schema_map.py)
2. **Commercial-compliance checks before the agents act.** PDMA sample eligibility (state license), Vermont/Minnesota
   gift laws, KOLs behind the commercial-medical firewall, approved-email opt-outs and territory misalignment are
   routed to a Slack data-stewardship queue. → [`readiness_flags`](schema_map.py) · [`downstream.ts`](downstream.ts)

## Files
| File | Role |
|---|---|
| [`sample_dirty_input.json`](sample_dirty_input.json) | 16 synthetic HCPs: two layouts, a re-send, a practice move, 3 bad rows |
| [`schema_map.py`](schema_map.py) | Normalization model, HCP-profile mapping, mock API, readiness flags |
| [`downstream.ts`](downstream.ts) | Slack Block Kit messages for `#hcp-data-stewardship` |
| [`config.yaml`](config.yaml) | Business key (NPI), rate limits, fault injection |

**Mocked:** Synthio Labs publishes no API docs, so `POST/PATCH /v1/hcp-profiles` is an illustrative shape based on the
CRM context their site describes. Compliance rules are general industry practice plus one customer-policy rule (KOL
firewall). All data is synthetic.
