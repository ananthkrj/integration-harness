import json

import pytest

from core.adapter import load_adapter
from core.idempotency import Action, IdempotencyStore, dedupe
from core.ingest import validate_all
from adapters.veritus.schema_map import Account, readiness_flags

ADAPTER = load_adapter("veritus")
RAW = ADAPTER.load_raw()
dump = lambda r: r.model_dump(mode="json")  # noqa: E731


def test_sample_quarantines_exactly_the_bad_rows():
    ok, bad = validate_all(ADAPTER, RAW)
    assert len(ok) == 13
    reasons = {q.label: " ".join(q.reasons) for q in bad}
    assert set(reasons) == {"ACC-00012302", "12347", "ACC-00012390"}
    assert "doesn't foot" in reasons["ACC-00012302"]          # balance checksum
    assert "before first delinquency" in reasons["12347"]      # impossible date sequence
    assert "USPS state code" in reasons["ACC-00012390"]        # code-set


def test_two_layouts_of_same_account_normalize_identically():
    assert dump(Account.model_validate(RAW[0])) == dump(Account.model_validate(RAW[1]))


def test_legacy_city_state_zip_is_split():
    acct = Account.model_validate(RAW[3])
    assert (acct.city, acct.state, acct.zip) == ("Austin", "TX", "78701-1234")


def test_zip_leading_zero_restored_and_state_name_mapped():
    acct = Account.model_validate(RAW[11])
    assert (acct.zip, acct.state, acct.product_type) == ("02134", "MA", "Credit Card")


def test_invalid_primary_phone_promotes_secondary():
    acct = Account.model_validate(RAW[12])
    assert acct.primary_phone == "+12065550177" and acct.secondary_phone is None


def test_update_path_patches_by_external_id(tmp_path):
    store = IdempotencyStore(tmp_path / "s.db")
    r1 = dedupe([Account.model_validate(RAW[10])], dump=dump, key_fields=["external_id"], namespace="veritus", store=store)
    store.mark_synced(r1.to_sync[0].key, r1.to_sync[0].content, "ACC-00012411", None)

    corrected = Account.model_validate(RAW[13])  # payment posted: lower principal + total
    r2 = dedupe([corrected], dump=dump, key_fields=["external_id"], namespace="veritus", store=store)
    assert r2.to_sync[0].action is Action.UPDATE
    method, path, body = ADAPTER.to_platform(corrected, "update")
    assert (method, path) == ("PATCH", "/v1/customers/ext-ACC-00012411")
    assert "externalId" not in body  # not part of UpdateCustomerRequest


def test_mock_rejects_duplicate_create_with_409():
    adapter = load_adapter("veritus")  # fresh mock state
    _, path, body = adapter.to_platform(Account.model_validate(RAW[0]), "create")
    assert adapter.platform_handler("POST", path, body)[0] == 200
    status, err = adapter.platform_handler("POST", path, body)
    assert status == 409 and err["success"] is False
    assert err["publicFacingMessage"] == "A customer with external ID 'ACC-00012034' already exists."


def test_mock_requires_ssn_and_dob_with_collections():
    adapter = load_adapter("veritus")
    _, path, body = adapter.to_platform(Account.model_validate(RAW[0]), "create")
    body.pop("ssnLastFour")
    status, err = adapter.platform_handler("POST", path, body)
    assert status == 422 and "ssnLastFour" in err["publicFacingMessage"]


@pytest.mark.parametrize("idx,code", [(2, "ATTORNEY_REPRESENTED"), (3, "DISPUTE_OPEN"), (4, "BANKRUPTCY_STAY"),
                                      (5, "SMS_OPT_OUT"), (6, "CALL_WINDOW_AMBIGUOUS")])
def test_readiness_flags(idx, code):
    assert code in {f.code for f in readiness_flags(Account.model_validate(RAW[idx]))}


def test_clean_account_has_no_flags():
    assert readiness_flags(Account.model_validate(RAW[0])) == []


def test_handoff_carries_minimum_necessary_data():
    adapter = load_adapter("veritus")
    synced = []
    for idx in (0, 2, 5):
        rec = Account.model_validate(RAW[idx])
        method, path, body = adapter.to_platform(rec, "create")
        synced.append((rec, "create", adapter.platform_handler(method, path, body)[1]))
    stats = {"run_id": "t", "synced": 3, "created": 3, "updated": 0, "quarantined": 0, "skipped": 0, "retries": 0}
    handoff = adapter.build_handoff(synced, stats)
    assert [i.account for i in handoff.items] == ["…2101", "…2233"]
    blob = json.dumps(handoff.model_dump(mode="json"))
    for sensitive in ("3307", "2290", "1990-11-02", "1995-08-21", "example.", "+1602", "+1305"):
        assert sensitive not in blob  # no SSN last 4, DOB, email or phone leaves for Slack
