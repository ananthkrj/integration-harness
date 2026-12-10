import json
from pathlib import Path

import pytest

from core.adapter import load_adapter
from core.idempotency import Action, IdempotencyStore, dedupe
from core.ingest import validate_all
from adapters.commure.schema_map import Encounter, npi_luhn_ok

ADAPTER = load_adapter("commure")
RAW = ADAPTER.load_raw()


def test_npi_luhn():
    assert npi_luhn_ok("1234567893")  # CMS published example
    assert not npi_luhn_ok("1234567890")


def test_sample_quarantines_exactly_the_bad_rows():
    ok, bad = validate_all(ADAPTER, RAW)
    assert len(ok) == 13
    reasons = {q.label: q.reasons for q in bad}
    assert set(reasons) == {"ENC-24005", "ENC-24006", "ENC-24010"}
    assert any("Luhn" in r for r in reasons["ENC-24005"])
    assert len(reasons["ENC-24006"]) == 2  # missing DOB *and* bad ICD-10: report all, not just first


def test_two_layouts_of_same_encounter_normalize_identically():
    a = Encounter.model_validate(RAW[0]).model_dump(mode="json")
    b = Encounter.model_validate(RAW[4]).model_dump(mode="json")
    assert a == b


def test_amounts_with_thousands_separators():
    enc = Encounter.model_validate(RAW[1])
    assert [str(l.charge) for l in enc.lines] == ["120.00", "1450.00"]


def test_update_path_uses_conditional_put(tmp_path):
    store = IdempotencyStore(tmp_path / "s.db")
    first = Encounter.model_validate(RAW[3])
    dump = lambda r: r.model_dump(mode="json")
    r1 = dedupe([first], dump=dump, key_fields=["encounter_id"], namespace="commure", store=store)
    store.mark_synced(r1.to_sync[0].key, r1.to_sync[0].content, "ENC-24004", None)

    corrected = Encounter.model_validate(RAW[7])
    r2 = dedupe([corrected], dump=dump, key_fields=["encounter_id"], namespace="commure", store=store)
    assert r2.to_sync[0].action is Action.UPDATE
    _, _, bundle = ADAPTER.to_platform(corrected, "update")
    assert {e["request"]["method"] for e in bundle["entry"]} == {"PUT"}


@pytest.mark.parametrize("idx,code", [(1, "PRIOR_AUTH_REQUIRED"), (2, "MODIFIER_25_REVIEW"), (9, "PAYER_UNMAPPED"),
                                      (10, "ELIGIBILITY_UNVERIFIED"), (15, "MBI_INVALID")])
def test_scrubber_flags(idx, code):
    enc = Encounter.model_validate(RAW[idx])
    _, _, bundle = ADAPTER.to_platform(enc, "create")
    status, resp = ADAPTER.platform_handler("POST", "/fhir", bundle)
    _, _, issues = ADAPTER._claim_outcome(resp)
    assert status == 200 and code in {i["details"]["coding"][0]["code"] for i in issues}


def test_self_pay_has_no_coverage():
    enc = Encounter.model_validate(RAW[8])
    _, _, bundle = ADAPTER.to_platform(enc, "create")
    types = [e["resource"]["resourceType"] for e in bundle["entry"]]
    assert "Coverage" not in types and "Claim" in types
