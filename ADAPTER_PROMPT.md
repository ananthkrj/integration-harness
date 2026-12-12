# Prompt: generate a new adapter

Paste into Claude Code from the repo root, filling in the brackets.

---

Create a new adapter at `adapters/[company_slug]/` for **[Company]**

[Company] ([batch]) sells [one-line description of what they sell, and to whom].

Their docs: [URLs to API reference / product pages].

Follow `adapters/commure/` as the reference implementation and `core/adapter.py` as the contract.
Do not modify anything in `core/`.

1. **Research first.** Read their public docs. Identify (a) the domain objects their API takes, (b) what is public vs gated (if writes aren't public, say so in `docs_note` and model the closest honest shape), and (c) the downstream tool their customers' ops teams live in.
2. **Scenario.** Day-1 onboarding of a realistic (fictional) enterprise customer in their vertical. The customer's legacy export is messy.
3. **`sample_dirty_input.json`** (synthetic only, no real people or companies), 14-16 records that include:
   - two column layouts (legacy vs current), with key-name variations
   - mixed date/number/currency/phone/casing formats and null-ish tokens (`"N/A"`, `""`)
   - one exact re-send of a record **in the other layout** (must hash identically after normalization)
   - one corrected re-send (same business key, changed fields → superseded)
   - three rows that must be quarantined, each for a different **domain-specific** reason (checksum, code-set, impossible date)
   - four or five rows that the mock platform accepts but flags for a human (domain-specific business rules)
4. **`schema_map.py`**: an `InputModel` with defensive `mode="before"` validators that call `note()` on every repair, a `HandoffModel` whose items each have a stable `id`, and `to_platform` mapping to their real API vocabulary. `platform_handler` is a plausible server-side rule engine. Set `note_priority` so the most impressive repairs show first.
5. **`downstream.ts`**: render the handoff into the downstream tool's real payload format. Use minimum-necessary sensitive data.
6. **`config.yaml`**: fill every field. `key_fields` is the customer's stable business key.
7. **Tests**: add `tests/test_[company_slug].py` mirroring `tests/test_commure.py`.
8. Run `uv run python run.py --adapter [company_slug] --reset`, then run it again (it must skip everything), then `uv run pytest -q` and `npx tsc --noEmit`. Fix until all are green.
9. Finish by printing the two edge cases to cite in the founder email, one sentence each, accurate to what the code actually does. Make edge case 1 technical (idempotency / normalization / quarantine) and edge case 2 domain-specific (a business rule the mock flags, plus what the downstream message leaves out). Each must name something only this company's adapter does.
10. **Outreach text.** Then print, ready to paste:
    - a founder email: greeting with founder names found during research (write `[FOUNDER NAMES]` if none were found; never guess), a 2-3 sentence intro (what I built, the fictional customer, the downstream tool, and one honest clause on what is mocked), the two edge cases, `[GITHUB LINK]` / `[RECORDING LINK]` placeholders, then my standard background paragraph and a 15-minute-chat ask;
    - a 3-4 sentence Work at a Startup application note that references the email;
    - the pre-send checklist below, filled in for this company.

---

## Pre-send checklist (run before every send)

- [ ] **Company name** appears only in its own email and note: search the draft for the other adapters' names
      (`commure`, `synthio`, `veritus`, `soren`, `reflex`, `rational`, `syntra`, ...).
- [ ] **Both edge cases use this company's vocabulary** (e.g. Reflex → cloud.yml / regions, Soren → LEDES / Clio,
      Syntra → CPT / ICD-10, Rational → AP / vendor bills). An edge case that would fit another company is a mix-up.
- [ ] **Every number and code** in the edge cases (amounts, codes, IDs, dates) appears in this adapter's
      `sample_dirty_input.json` or `schema_map.py`.
- [ ] **Mock is disclosed:** the intro says what is modeled or mocked and doesn't claim a real API the company doesn't have.
- [ ] **Sources are accurate:** say "docs" / "site" / "blog" / "GitHub" only for sources that were actually read.
- [ ] **GitHub link** ends in `/adapters/[company_slug]` and opens while logged out (repo is public).
- [ ] **Recording** shows this company's run (banner says `[Company]`), not another adapter's.
- [ ] **Founder names** came from research and are spelled the way the company writes them.
- [ ] **Follow-up date** logged (4-5 business days out) in the tracking sheet.
