from decimal import Decimal

import pytest

from core.adapter import load_adapter
from core.idempotency import Action, IdempotencyStore, dedupe
from core.ingest import validate_all
from adapters.syntra.schema_map import Encounter, npi_luhn_ok, parse_eye

ADAPTER = load_adapter("syntra")
RAW = ADAPTER.load_raw()


def test_npi_luhn_and_eye_parsing():
    assert npi_luhn_ok("1468201359") and not npi_luhn_ok("1468201395")  # last two digits transposed
    assert [parse_eye(v) for v in ("OD", "os", "OU", "Right")] == ["right", "left", "both", "right"]


def test_sample_quarantines_exactly_the_bad_rows():
    ok, bad = validate_all(ADAPTER, RAW)
    assert len(ok) == 13
    reasons = {q.label: q.reasons for q in bad}
    assert set(reasons) == {"E-40107", "E-40108", "E-40109"}
    assert any("Luhn" in r for r in reasons["E-40107"])
    assert len(reasons["E-40108"]) == 2  # invalid modifier *and* invalid eye code: report all, not just first
    assert any("June has 30 days" in r for r in reasons["E-40109"])


def test_flattened_legacy_layout_normalizes_identically():
    a = Encounter.model_validate(RAW[0]).model_dump(mode="json")
    b = Encounter.model_validate(RAW[5]).model_dump(mode="json")
    assert a == b


def test_packed_modifiers_split():
    enc = Encounter.model_validate(RAW[6])
    assert [(c.cpt, c.modifiers) for c in enc.charges] == [("92134", ["RT"]), ("92134", ["LT"])]


def test_update_path_uses_put(tmp_path):
    store = IdempotencyStore(tmp_path / "s.db")
    dump = lambda r: r.model_dump(mode="json")
    first = Encounter.model_validate(RAW[3])
    r1 = dedupe([first], dump=dump, key_fields=["encounter_id"], namespace="syntra", store=store)
    store.mark_synced(r1.to_sync[0].key, r1.to_sync[0].content, "E-40104", None)

    corrected = Encounter.model_validate(RAW[7])
    r2 = dedupe([corrected], dump=dump, key_fields=["encounter_id"], namespace="syntra", store=store)
    assert r2.to_sync[0].action is Action.UPDATE
    method, path, _ = ADAPTER.to_platform(corrected, "update")
    assert (method, path) == ("PUT", "/v1/prebill/encounters/E-40104")


@pytest.mark.parametrize("idx,code", [(1, "LATERALITY_MISMATCH"), (2, "GLOBAL_PERIOD_BUNDLED"),
                                      (4, "MISSED_DRUG_CHARGE"), (6, "OCT_BILLED_PER_EYE"),
                                      (11, "LCD_DX_NOT_SUPPORTED")])
def test_review_findings(idx, code):
    enc = Encounter.model_validate(RAW[idx])
    status, resp = ADAPTER.platform_handler(*ADAPTER.to_platform(enc, "create"))
    _, _, findings = ADAPTER._review(resp)
    assert status == 201 and code in {f["rule"] for f in findings}


def test_missed_drug_charge_is_quantified():
    enc = Encounter.model_validate(RAW[4])  # 67028 + Eylea 2 mg documented, no J0178 line
    _, resp = ADAPTER.platform_handler(*ADAPTER.to_platform(enc, "create"))
    f = resp["findings"][0]
    assert resp["review_status"] == "suggested"
    assert f["suggested_edit"].startswith("add J0178 × 2 units") and Decimal(f["est_revenue_usd"]) == Decimal("1850.00")


@pytest.mark.parametrize("idx", [0, 3, 12, 13, 14, 15])
def test_green_encounters(idx):
    enc = Encounter.model_validate(RAW[idx])
    _, resp = ADAPTER.platform_handler(*ADAPTER.to_platform(enc, "create"))
    assert resp["review_status"] == "green" and resp["ready_to_submit"]


def test_handoff_minimum_necessary_phi():
    synced = []
    for idx in (1, 2, 4, 6, 11):
        enc = Encounter.model_validate(RAW[idx])
        synced.append((enc, "create", ADAPTER.platform_handler(*ADAPTER.to_platform(enc, "create"))[1]))
    stats = dict(run_id="t", synced=5, created=5, updated=0, quarantined=0, skipped=0, retries=0)
    handoff = ADAPTER.build_handoff(synced, stats).model_dump_json()
    for phi in ("Brandt", "Whitcombe", "1948-07-22", "+1516"):
        assert phi not in handoff
