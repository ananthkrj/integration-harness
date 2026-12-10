import pytest

from core.adapter import load_adapter
from core.idempotency import Action, IdempotencyStore, dedupe
from core.ingest import validate_all
from adapters.synthio.schema_map import HCP, npi_luhn_ok, readiness_flags

ADAPTER = load_adapter("synthio")
RAW = ADAPTER.load_raw()
dump = lambda r: r.model_dump(mode="json")  # noqa: E731


def test_npi_luhn():
    assert npi_luhn_ok("1234567893")  # CMS published example
    assert not npi_luhn_ok("1234567890")


def test_sample_quarantines_exactly_the_bad_rows():
    ok, bad = validate_all(ADAPTER, RAW)
    assert len(ok) == 13
    reasons = {q.label: " ".join(q.reasons) for q in bad}
    assert set(reasons) == {"NPI 1234567890", "NPI 1184959314", "NPI 1034131643"}
    assert "Luhn" in reasons["NPI 1234567890"]                       # checksum
    assert "NUCC taxonomy" in reasons["NPI 1184959314"]               # code-set
    assert "in the future" in reasons["NPI 1034131643"]               # impossible date


def test_two_layouts_of_same_hcp_normalize_identically():
    assert dump(HCP.model_validate(RAW[0])) == dump(HCP.model_validate(RAW[1]))


def test_credentials_peeled_off_names():
    patel = HCP.model_validate(RAW[1])        # "Anjali Patel, M.D."
    garcia = HCP.model_validate(RAW[11])      # "Maria Garcia, PA-C"
    washington = HCP.model_validate(RAW[3])   # "WASHINGTON, DENISE M MD"
    assert (patel.first_name, patel.last_name, patel.credentials) == ("Anjali", "Patel", "MD")
    assert (garcia.last_name, garcia.credentials, garcia.specialty.taxonomy_code) == ("Garcia", "PA-C", "363A00000X")
    assert (washington.first_name, washington.middle_name, washington.last_name) == ("Denise", "M", "Washington")


def test_zip_leading_zero_and_state_name():
    hcp = HCP.model_validate(RAW[2])
    assert (hcp.zip, hcp.state, hcp.specialty.display) == ("05401", "VT", "Family Medicine")


def test_non_blocking_fields_dropped_not_quarantined():
    hcp = HCP.model_validate(RAW[11])
    assert hcp.phone is None and hcp.email is None and hcp.last_call_date is None


def test_update_path_patches_by_npi(tmp_path):
    store = IdempotencyStore(tmp_path / "s.db")
    r1 = dedupe([HCP.model_validate(RAW[10])], dump=dump, key_fields=["npi"], namespace="synthio", store=store)
    store.mark_synced(r1.to_sync[0].key, r1.to_sync[0].content, "NPI 1752553416", None)

    moved = HCP.model_validate(RAW[13])  # HCP moved practices: new address, zip, phone
    r2 = dedupe([moved], dump=dump, key_fields=["npi"], namespace="synthio", store=store)
    assert r2.to_sync[0].action is Action.UPDATE
    method, path, body = ADAPTER.to_platform(moved, "update")
    assert (method, path) == ("PATCH", "/v1/hcp-profiles/1752553416") and "npi" not in body


def test_in_batch_correction_supersedes(tmp_path):
    recs = [HCP.model_validate(RAW[10]), HCP.model_validate(RAW[13])]
    r = dedupe(recs, dump=dump, key_fields=["npi"], namespace="synthio", store=IdempotencyStore(tmp_path / "s.db"))
    assert len(r.to_sync) == 1 and r.superseded[0][1].changed == ["line1", "phone", "zip"]


@pytest.mark.parametrize("idx,code", [(2, "STATE_GIFT_LAW"), (3, "MEDICAL_ONLY_KOL"), (4, "SAMPLE_ELIGIBILITY_BLOCKED"),
                                      (5, "EMAIL_CONSENT_OPT_OUT"), (6, "TERRITORY_MISALIGNED")])
def test_readiness_flags(idx, code):
    assert {f.code for f in readiness_flags(HCP.model_validate(RAW[idx]))} == {code}


def test_clean_hcp_has_no_flags():
    assert readiness_flags(HCP.model_validate(RAW[0])) == []


def test_mock_platform_channels_and_conflict():
    adapter = load_adapter("synthio")  # fresh mock state
    no_see_opted_out = HCP.model_validate(RAW[5]).model_copy(update={"access_status": "no_see"})
    _, path, body = adapter.to_platform(no_see_opted_out, "create")
    status, resp = adapter.platform_handler("POST", path, body)
    assert status == 201 and resp["allowedChannels"] == ["phone", "virtual"]  # no in-person, no email
    assert adapter.platform_handler("POST", path, body)[0] == 409
