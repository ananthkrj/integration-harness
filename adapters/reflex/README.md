# Reflex adapter

Onboarding **Corvane Industrial Supply** (fictional), an industrial distributor, by moving wave 1 of its legacy internal
tools (Streamlit, Dash, Flask, Retool, Excel/VBA, Shiny) from a CMDB export onto Reflex Cloud. Each cutover that
needs a human becomes a ServiceNow change request for the migration CAB.

<!-- Terminal recording: add demo.gif here, e.g. ![run](demo.gif) -->

```
uv run python run.py --adapter reflex --reset
```

## Edge cases
1. **Messy CMDB → valid Reflex deploy config.** Free-text hosting fields become documented `cloud.yml` values:
   `US East (Virginia) x2` → `regions: {iad: 2}`, `2 vCPU / 4 GB` → `vmtype: c2m4`, a full URL → a DNS-safe
   `hostname`, `Blue/Green` → `bluegreen`. A row carrying GCP vocabulary (`us-central1`, `n2-standard-4`) is
   quarantined with both reasons, as are an asset tag that fails its Luhn check digit and a `02/29/2027` cutover.
   Where the legacy export leaked `KEY=value` secrets, only the names are kept and the values are discarded before
   hashing or mapping. → [`InternalApp`](schema_map.py)
2. **Deploy pre-flight checks routed to the CAB.** The mock flags bundled SQLite (`include_db`, not persisted on
   Reflex Cloud), `--min/--max-instances` on a non-GCP app, secrets that appeared in the export (rotate before
   cutover), EU-resident data deployed outside EU/UK regions, and confidential/restricted data without SSO. Each
   flagged app becomes a ServiceNow `change_request` with owner initials only. → [`platform_handler`](schema_map.py) ·
   [`downstream.ts`](downstream.ts)

## Files
| File | Role |
|---|---|
| [`sample_dirty_input.json`](sample_dirty_input.json) | 16 synthetic apps: two layouts, a cross-layout re-send, a resized re-send, 3 bad rows |
| [`schema_map.py`](schema_map.py) | Normalization model, cloud.yml mapping, mock deploy checks, handoff |
| [`downstream.ts`](downstream.ts) | ServiceNow Table API `change_request` bodies |
| [`config.yaml`](config.yaml) | Business key, rate limits, fault injection |

**Mocked:** Reflex has no public hosting REST API, since deploys go through `reflex deploy` and `cloud.yml`. The
`POST /v1/apps` and `PUT /v1/apps/{name}` endpoints are illustrative, but their bodies use the documented `cloud.yml`
keys, the 18 documented region codes and the VM type ids named in Reflex's docs. Downstream is mock-only: core's live
client posts to a webhook URL, and ServiceNow needs instance credentials. The asset-tag Luhn check digit is the
fictional customer's CMDB convention. All companies, people, hosts (`corvane.example`) and secret placeholders are
synthetic.
