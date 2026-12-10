# Prompt: generate a new adapter

Paste into Claude Code from the repo root, filling in the brackets.

---

Create a new adapter at `adapters/[company_slug]/` for **[Company]** ([one-line description of what they sell, and to whom]).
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
9. Finish by printing the two edge cases to cite in the founder email, one sentence each, accurate to what the code actually does.


Create a new adapter at `adapters/[company_slug]/` for **Synthio Labs**. 

Synthio Labs sells clinical-grade, compliance-bound voice and multimodal AI agents to pharmaceutical and life sciences companies to automate field rep workflows, healthcare professional (HCP) engagement, and patient support.

Their docs: [URLs to API reference / product pages].
https://synthiolabs.com/
https://synthiolabs.com/commercial
https://synthiolabs.com/customers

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
9. Finish by printing the two edge cases to cite in the founder email, one sentence each, accurate to what the code actually does.
