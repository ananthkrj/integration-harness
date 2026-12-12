# Rational adapter

Onboarding **Orrin Valley Foods** (fictional), a food manufacturer, by moving its November vendor bills from a legacy
ERP AP export plus AP-inbox captures into Rational's "invoice intake to approval" workflow. The AI accounting employee
prepares each bill. Posting and payment release stay behind a human gate, and exceptions go to a named reviewer in a
Microsoft Teams channel.

<!-- Terminal recording: add demo.gif here, e.g. ![run](demo.gif) -->

```
uv run python run.py --adapter rational --reset
```

## Edge cases
1. **Duplicate-safe intake keyed on vendor + invoice number.** The legacy row `BRIGHTWATER PACKAGING CO` /
   `bwp 55810` / `US$` / `5110.200`, whose routing number `91401171` lost its leading zero to Excel, normalizes
   to the same bill as the current-layout row and is skipped rather than paid twice. Bank account numbers are reduced
   to last 4 + fingerprint at ingest and never stored or sent. Rows with an ABA routing number that fails the
   3-7-1 checksum, a non-ISO 4217 currency or unknown GL account, or a `09/31/2026` invoice date are quarantined.
   → [`VendorInvoice`](schema_map.py)
2. **AP controls before the human gate.** The mock flags 3-way-match variances (billed for goods not yet received),
   remit-to bank changes (payment hold plus callback on the vendor-master phone, the classic BEC control), amounts
   over the requested approver's limit (re-routed to the controller), non-PO spend over $10k, and 1099 vendors with
   no W-9 (24% backup withholding). Each exception becomes a Teams Adaptive Card with no bank, phone or approver-email
   data. → [`platform_handler`](schema_map.py) · [`downstream.ts`](downstream.ts)

## Files
| File | Role |
|---|---|
| [`sample_dirty_input.json`](sample_dirty_input.json) | 16 synthetic vendor bills: two layouts, a cross-layout re-send, a corrected amount, 3 bad rows |
| [`schema_map.py`](schema_map.py) | Normalization model, AP intake mapping, mock AP controls, handoff |
| [`downstream.ts`](downstream.ts) | Teams incoming-webhook Adaptive Cards for `#ap-exceptions` |
| [`config.yaml`](config.yaml) | Business key (vendor + invoice number), rate limits, fault injection |

**Mocked:** Rational publishes no API or named ERP connectors, so `POST/PUT /v1/workflows/ap-invoice-intake/invoices`
is illustrative. Its vocabulary (named reviewer, human gates for posting/payment release, audit trail) comes from
Rational's site. Vendor master, POs, approval matrix and FX rates are synthetic constants. For `--live`, set
`SLACK_WEBHOOK_URL` to a Teams incoming-webhook URL; core posts to that variable for any webhook. Note that core's
dead-letter file stores quarantined rows raw, so the bad-routing row's (synthetic) account number appears there.
