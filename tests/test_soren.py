from decimal import Decimal

import pytest

from core.adapter import load_adapter
from core.idempotency import Action, IdempotencyStore, dedupe
from core.ingest import validate_all
from adapters.soren.schema_map import PrebillEntry, parse_hours, resolve_timekeeper

ADAPTER = load_adapter("soren")
RAW = ADAPTER.load_raw()


def test_hours_and_timekeeper_parsing():
    assert parse_hours("1:30") == Decimal("1.50")
    assert parse_hours("90 min") == Decimal("1.50")
    assert parse_hours(".5") == Decimal("0.50")
    assert {resolve_timekeeper(v) for v in ("TK-0214", "tk 214", "pnv", "Vance, Priya", "Priya Vance")} == {"TK-0214"}


def test_sample_quarantines_exactly_the_bad_rows():
    ok, bad = validate_all(ADAPTER, RAW)
    assert len(ok) == 13
    reasons = {q.label: q.reasons for q in bad}
    assert set(reasons) == {"TE-30417", "TE-30418", "TE-30419"}
    assert any("LEDES line total" in r for r in reasons["TE-30417"])
    assert len(reasons["TE-30418"]) == 2  # bad task code *and* bad activity code: report all, not just first
    assert any("November has 30 days" in r for r in reasons["TE-30419"])


def test_two_layouts_of_same_entry_normalize_identically():
    a = PrebillEntry.model_validate(RAW[0]).model_dump(mode="json")
    b = PrebillEntry.model_validate(RAW[5]).model_dump(mode="json")
    assert a == b


def test_adjustment_in_parentheses_and_packed_utbms():
    e = PrebillEntry.model_validate(RAW[14])
    assert (e.units, e.adjustment, e.line_total) == (Decimal("1.50"), Decimal("-42.50"), Decimal("595.00"))
    assert (e.task_code, e.activity_code) == ("L240", "A103")


def test_update_path_uses_put(tmp_path):
    store = IdempotencyStore(tmp_path / "s.db")
    dump = lambda r: r.model_dump(mode="json")
    first = PrebillEntry.model_validate(RAW[3])
    r1 = dedupe([first], dump=dump, key_fields=["entry_id"], namespace="soren", store=store)
    store.mark_synced(r1.to_sync[0].key, r1.to_sync[0].content, "TE-30414", None)

    corrected = PrebillEntry.model_validate(RAW[7])
    r2 = dedupe([corrected], dump=dump, key_fields=["entry_id"], namespace="soren", store=store)
    assert r2.to_sync[0].action is Action.UPDATE
    method, path, _ = ADAPTER.to_platform(corrected, "update")
    assert (method, path) == ("PUT", "/v1/prebill-lines/TE-30414")


@pytest.mark.parametrize("idx,code", [(1, "RATE_ABOVE_APPROVED"), (2, "BLOCK_BILLING"), (4, "CLERICAL_TASK"),
                                      (4, "BILLING_INCREMENT"), (6, "EXPENSE_NOT_REIMBURSABLE"),
                                      (11, "MATTER_NOT_IN_CLIO")])
def test_review_flags(idx, code):
    e = PrebillEntry.model_validate(RAW[idx])
    method, path, body = ADAPTER.to_platform(e, "create")
    status, resp = ADAPTER.platform_handler(method, path, body)
    _, _, findings, _ = ADAPTER._review(resp)
    assert status == 201 and code in {f["rule"] for f in findings}


def test_rate_overage_suggests_exact_write_down():
    e = PrebillEntry.model_validate(RAW[1])  # partner 1:30 at $725 vs $650 approved
    _, resp = ADAPTER.platform_handler(*ADAPTER.to_platform(e, "create"))
    assert ADAPTER._review(resp)[3] == Decimal("-112.50")


@pytest.mark.parametrize("idx", [0, 12, 13, 14, 15])
def test_clean_lines_have_no_findings(idx):
    e = PrebillEntry.model_validate(RAW[idx])
    _, resp = ADAPTER.platform_handler(*ADAPTER.to_platform(e, "create"))
    assert resp["review"]["status"] == "clean"


def test_handoff_withholds_privileged_narrative():
    synced = []
    for idx in (1, 2, 4, 6, 11):
        e = PrebillEntry.model_validate(RAW[idx])
        synced.append((e, "create", ADAPTER.platform_handler(*ADAPTER.to_platform(e, "create"))[1]))
    stats = dict(run_id="t", synced=5, created=5, updated=0, quarantined=0, skipped=0, retries=0)
    handoff = ADAPTER.build_handoff(synced, stats).model_dump_json()
    assert "spoliation" not in handoff and "mediator" not in handoff and "Quayside" not in handoff
