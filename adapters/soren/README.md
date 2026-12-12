# Soren adapter

Onboarding **Brackwater & Lune LLP** (fictional), a litigation firm, by moving its November unbilled time and expense
entries from a legacy time-and-billing export into a Soren-built pre-bill review workflow. The workflow checks each line
against the client's outside counsel guidelines (OCGs), approved rates and UTBMS codes. Lines that need a human become
Clio Manage tasks for the billing team.

<!-- Terminal recording: add demo.gif here, e.g. ![run](demo.gif) -->

```
uv run python run.py --adapter soren --reset
```

## Edge cases
1. **LEDES arithmetic as a checksum.** Every line must satisfy `LINE_ITEM_TOTAL = units × unit cost + adjustment`.
   A legacy row billed at `$1,530.00` for 3.0 h × $450 (a digit transposition of $1,350) is quarantined, because the
   harness won't guess which field is wrong. Before that check runs, `1:30` / `90 min` / `.5` hours, `(42.50)`
   adjustments and packed `l230/a109` UTBMS columns are normalized. Codes outside the UTBMS Litigation set
   (`L615`, `A120`) and impossible dates (`11/31/2026`) are quarantined too, and every reason is reported.
   → [`PrebillEntry`](schema_map.py)
2. **OCG review routed to Clio without leaking privilege.** The mock review engine flags partner time above the client's
   approved rate (and computes the exact write-down, e.g. −$112.50), block-billed narratives, non-0.1 h increments,
   clerical paralegal time, non-reimbursable meals and matters not yet opened in Clio. Each flag becomes a Clio task on
   the matter, carrying timekeeper initials, UTBMS codes and amounts. The privileged narrative and vendor contact data
   are never included. → [`platform_handler`](schema_map.py) · [`downstream.ts`](downstream.ts)

## Files
| File | Role |
|---|---|
| [`sample_dirty_input.json`](sample_dirty_input.json) | 16 synthetic entries: two layouts, a cross-layout re-send, a corrected re-send, 3 bad rows |
| [`schema_map.py`](schema_map.py) | Normalization model, LEDES 1998B mapping, mock OCG review engine, handoff |
| [`downstream.ts`](downstream.ts) | Clio Manage API v4 task bodies for the billing-review queue |
| [`config.yaml`](config.yaml) | Business key, rate limits, fault injection |

**Mocked:** Soren publishes no API; its builds run inside each customer's environment. The review endpoint
(`POST /v1/prebill-lines`, `PUT /v1/prebill-lines/{entry_id}`) is illustrative. The line fields use real LEDES 1998B names
and the ABA UTBMS Litigation code set. Downstream is mock-only: core's live client posts to a webhook URL, and Clio
needs an OAuth bearer token, so `--live` is not wired for this adapter. All firms, clients, people, matters, vendors and
IDs are synthetic.
