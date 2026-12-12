from decimal import Decimal

import pytest

from core.adapter import load_adapter
from core.idempotency import Action, IdempotencyStore, dedupe
from core.ingest import validate_all
from adapters.rational.schema_map import VendorInvoice, aba_ok, parse_amount, resolve_vendor

ADAPTER = load_adapter("rational")
RAW = ADAPTER.load_raw()
KEY = ["vendor_id", "invoice_number"]


def test_aba_checksum_and_parsers():
    assert aba_ok("091402280") and not aba_ok("091402208")  # last two digits transposed
    assert parse_amount("CAD 6.250,00") == (Decimal("6250.00"), "CAD")
    assert parse_amount("$18,400.00") == (Decimal("18400.00"), "USD")
    assert resolve_vendor("KEEL AND CABLE FREIGHT") == resolve_vendor("Keel & Cable Freight, LLC") == "V-10241"


def test_sample_quarantines_exactly_the_bad_rows():
    ok, bad = validate_all(ADAPTER, RAW)
    assert len(ok) == 13
    reasons = {q.label: q.reasons for q in bad}
    assert set(reasons) == {"KCF20261195", "TCS10ADJ", "BWP55640"}
    assert any("3-7-1 checksum" in r for r in reasons["KCF20261195"])
    assert len(reasons["TCS10ADJ"]) == 2  # bad ISO 4217 code *and* unknown GL account: report all
    assert any("September has 30 days" in r for r in reasons["BWP55640"])


def test_two_layouts_of_same_invoice_normalize_identically():
    a = VendorInvoice.model_validate(RAW[0]).model_dump(mode="json")
    b = VendorInvoice.model_validate(RAW[5]).model_dump(mode="json")
    assert a == b
    assert a["remit_routing"] == "091401171"  # Excel-stripped leading zero restored in the legacy row


def test_full_account_number_is_never_retained():
    inv = VendorInvoice.model_validate(RAW[0])
    _, _, body = ADAPTER.to_platform(inv, "create")
    assert "4410028817" not in str(inv.model_dump()) and "4410028817" not in str(body)
    assert inv.remit_account_last4 == "8817"


def test_update_path_uses_put(tmp_path):
    store = IdempotencyStore(tmp_path / "s.db")
    dump = lambda r: r.model_dump(mode="json")
    first = VendorInvoice.model_validate(RAW[3])
    r1 = dedupe([first], dump=dump, key_fields=KEY, namespace="rational", store=store)
    store.mark_synced(r1.to_sync[0].key, r1.to_sync[0].content, "TCS112026", None)

    corrected = VendorInvoice.model_validate(RAW[7])
    r2 = dedupe([corrected], dump=dump, key_fields=KEY, namespace="rational", store=store)
    assert r2.to_sync[0].action is Action.UPDATE
    method, path, _ = ADAPTER.to_platform(corrected, "update")
    assert method == "PUT" and path.endswith("/V-10258:TCS112026")


@pytest.mark.parametrize("idx,code", [(1, "THREE_WAY_MATCH_VARIANCE"), (2, "BANK_DETAILS_CHANGED"),
                                      (4, "APPROVAL_LIMIT_EXCEEDED"), (4, "NON_PO_OVER_THRESHOLD"),
                                      (6, "W9_MISSING_BACKUP_WITHHOLDING"), (11, "NON_PO_OVER_THRESHOLD")])
def test_ap_controls(idx, code):
    inv = VendorInvoice.model_validate(RAW[idx])
    status, resp = ADAPTER.platform_handler(*ADAPTER.to_platform(inv, "create"))
    _, _, exceptions, _ = ADAPTER._outcome(resp)
    assert status == 201 and code in {e["code"] for e in exceptions}


@pytest.mark.parametrize("idx", [0, 12, 13, 14, 15])
def test_clean_invoices_ready_for_approval(idx):
    inv = VendorInvoice.model_validate(RAW[idx])
    _, resp = ADAPTER.platform_handler(*ADAPTER.to_platform(inv, "create"))
    assert resp["status"] == "ready_for_approval" and not resp["payment_hold"]


def test_bank_change_holds_payment_and_routes_over_limit_to_controller():
    _, bank = ADAPTER.platform_handler(*ADAPTER.to_platform(VendorInvoice.model_validate(RAW[2]), "create"))
    assert bank["payment_hold"] is True
    _, big = ADAPTER.platform_handler(*ADAPTER.to_platform(VendorInvoice.model_validate(RAW[4]), "create"))
    limit = next(e for e in big["exceptions"] if e["code"] == "APPROVAL_LIMIT_EXCEEDED")
    assert limit["named_reviewer"] == "controller"


def test_handoff_has_minimum_necessary_data():
    synced = []
    for idx in (1, 2, 4, 6, 11):
        inv = VendorInvoice.model_validate(RAW[idx])
        synced.append((inv, "create", ADAPTER.platform_handler(*ADAPTER.to_platform(inv, "create"))[1]))
    stats = dict(run_id="t", synced=5, created=5, updated=0, quarantined=0, skipped=0, retries=0)
    handoff = ADAPTER.build_handoff(synced, stats).model_dump_json()
    for secret in ("8812004417", "091406639", "+16515550199", "orrinvalley.example"):
        assert secret not in handoff
    assert '"remit_account_last4":"4417"' in handoff  # only for the bank-change item
