# Syntra adapter

Onboarding **Larkspur Eye Associates** (fictional), a multi-site ophthalmology group, by moving unbilled encounters
from a legacy EHR charge export into Syntra's AI pre-bill chart and claim review. Green encounters are ready to submit.
Suggested and Red encounters go to the billing and coding team in Slack.

<!-- Terminal recording: add demo.gif here, e.g. ![run](demo.gif) -->

```
uv run python run.py --adapter syntra --reset
```

## Edge cases
1. **Flattened legacy charges → clean claim lines.** The legacy export's `CPT1/MOD1/UNITS1/CHG1…` and `DX1…` columns,
   `LAST, FIRST` names, `OD/OS/OU` eyes and dot-less ICD-10 codes normalize to the same encounter as the current
   nested layout, so a re-send in the old layout is skipped. Packed codes like `92134-RT` are split. A rendering NPI
   that fails the CMS Luhn check, an invalid modifier (`RL`) plus eye code (`OX`), and a `06/31/2026` date of service
   are quarantined with every reason. → [`Encounter`](schema_map.py)
2. **Ophthalmology-specific pre-bill review.** The mock flags an `LT` modifier on a chart and ICD-10 code that both say
   right eye, an E/M visit on day 35 of a cataract surgery's 90-day global, a 67028 intravitreal injection whose
   documented Eylea 2 mg was never billed (`J0178 × 2`, +$1,850 at the practice's chargemaster), OCT 92134 billed per
   eye, and a visual field (92083) with only refractive diagnoses. Each goes to Slack with initials + MRN last 4 only.
   → [`platform_handler`](schema_map.py) · [`downstream.ts`](downstream.ts)

## Files
| File | Role |
|---|---|
| [`sample_dirty_input.json`](sample_dirty_input.json) | 16 synthetic encounters: two layouts, a cross-layout re-send, a corrected re-send, 3 bad rows |
| [`schema_map.py`](schema_map.py) | Normalization model, review-request mapping, mock Green/Suggested/Red rule engine, handoff |
| [`downstream.ts`](downstream.ts) | Slack Block Kit messages for `#prebill-review` |
| [`config.yaml`](config.yaml) | Business key, rate limits, fault injection |

**Mocked:** Syntra publishes no API. It connects to the practice's EHR (athenahealth, ModMed, Nextech, etc.) and returns
findings to billers, so `POST/PUT /v1/prebill/encounters` is illustrative. Its Green/Suggested/Red outcomes and its
missed-revenue, compliance and denial-risk framing come from Syntra's site. All patients, providers, NPIs and the
chargemaster are synthetic.
