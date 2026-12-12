import pytest

from core.adapter import load_adapter
from core.idempotency import Action, IdempotencyStore, dedupe
from core.ingest import validate_all
from adapters.reflex.schema_map import InternalApp, luhn_ok, parse_regions, parse_vmtype

ADAPTER = load_adapter("reflex")
RAW = ADAPTER.load_raw()


def test_luhn_and_parsers():
    assert luhn_ok("10017") and not luhn_ok("10047")  # valid tag 10074 with its last two digits transposed
    assert parse_regions("US East (Virginia) x2; London") == {"iad": 2, "lhr": 1}
    assert parse_vmtype("2 vCPU / 4 GB") == "c2m4"
    with pytest.raises(ValueError):
        parse_regions("us-central1")


def test_sample_quarantines_exactly_the_bad_rows():
    ok, bad = validate_all(ADAPTER, RAW)
    assert len(ok) == 13
    reasons = {q.label: q.reasons for q in bad}
    assert set(reasons) == {"APP-10047", "APP-10082", "APP-10090"}
    assert any("Luhn" in r for r in reasons["APP-10047"])
    assert len(reasons["APP-10082"]) == 2  # GCP region *and* GCP machine type: report all, not just first
    assert any("leap year" in r for r in reasons["APP-10090"])


def test_two_layouts_of_same_app_normalize_identically():
    a = InternalApp.model_validate(RAW[0]).model_dump(mode="json")
    b = InternalApp.model_validate(RAW[5]).model_dump(mode="json")
    assert a == b


def test_secret_values_are_discarded():
    app = InternalApp.model_validate(RAW[4])
    assert app.secret_names == ["DB_URL", "ERP_API_TOKEN"] and app.secrets_in_export
    _, _, body = ADAPTER.to_platform(app, "create")
    assert "SYNTHETIC-NOT-A-SECRET" not in str(body) and "synthetic-token" not in str(body)


def test_update_path_uses_put(tmp_path):
    store = IdempotencyStore(tmp_path / "s.db")
    dump = lambda r: r.model_dump(mode="json")
    first = InternalApp.model_validate(RAW[3])
    r1 = dedupe([first], dump=dump, key_fields=["app_id"], namespace="reflex", store=store)
    store.mark_synced(r1.to_sync[0].key, r1.to_sync[0].content, "APP-10041", None)

    corrected = InternalApp.model_validate(RAW[7])
    r2 = dedupe([corrected], dump=dump, key_fields=["app_id"], namespace="reflex", store=store)
    assert r2.to_sync[0].action is Action.UPDATE
    method, path, body = ADAPTER.to_platform(corrected, "update")
    assert (method, path) == ("PUT", "/v1/apps/returns-triage")
    assert body["cloud_yml"]["regions"] == {"iad": 2} and body["cloud_yml"]["vmtype"] == "c2m2"


@pytest.mark.parametrize("idx,code", [(1, "SQLITE_NOT_PERSISTENT"), (2, "AUTOSCALE_GCP_ONLY"),
                                      (4, "SECRETS_EXPOSED_IN_EXPORT"), (6, "DATA_RESIDENCY_VIOLATION"),
                                      (11, "SSO_REQUIRED")])
def test_deploy_checks(idx, code):
    app = InternalApp.model_validate(RAW[idx])
    status, resp = ADAPTER.platform_handler(*ADAPTER.to_platform(app, "create"))
    _, _, checks = ADAPTER._outcome(resp)
    assert status == 201 and code in {c["code"] for c in checks}


@pytest.mark.parametrize("idx", [0, 12, 13, 14, 15])
def test_clean_apps_are_queued(idx):
    app = InternalApp.model_validate(RAW[idx])
    _, resp = ADAPTER.platform_handler(*ADAPTER.to_platform(app, "create"))
    assert resp["deployment"]["status"] == "queued" and resp["checks"] == []


def test_gcp_autoscale_is_allowed_and_default_region_applied():
    assert InternalApp.model_validate(RAW[13]).regions == {"sjc": 1}
    _, resp = ADAPTER.platform_handler(*ADAPTER.to_platform(InternalApp.model_validate(RAW[15]), "create"))
    assert not resp["checks"]


def test_handoff_has_no_owner_contact_data():
    synced = []
    for idx in (1, 2, 4, 6, 11):
        app = InternalApp.model_validate(RAW[idx])
        synced.append((app, "create", ADAPTER.platform_handler(*ADAPTER.to_platform(app, "create"))[1]))
    stats = dict(run_id="t", synced=5, created=5, updated=0, quarantined=0, skipped=0, retries=0)
    handoff = ADAPTER.build_handoff(synced, stats).model_dump_json()
    assert "@corvane.example" not in handoff and "+1312" not in handoff and "SYNTHETIC-NOT-A-SECRET" not in handoff
