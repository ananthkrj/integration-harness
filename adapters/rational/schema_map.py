"""Rational adapter: an enterprise's legacy AP export + inbox-captured invoices -> Rational's AP "invoice intake to
approval" workflow (AI accounting employee prepares, humans gate posting and payment release) -> Microsoft Teams
exception cards for named reviewers.

Rational publishes no API, SDK or named ERP integrations. Its site describes AI employees that work from
"inboxes, documents, exports, and available APIs", prepare AP/AR and close work, route exceptions to a "named
reviewer", keep an audit trail, and leave "posting, payment release, payroll changes, and policy exceptions ...
behind the agreed human gate". The endpoint below is therefore illustrative, and its body uses that vocabulary
plus standard AP vendor-bill fields. Controls modeled: ABA routing checksum, ISO 4217 currency, chart of
accounts, 3-way match, vendor bank-change (BEC) hold, approval matrix, non-PO threshold, and W-9/backup
withholding for 1099 vendors.

All data is synthetic: the company, vendors, people, phone numbers and bank details are invented. FX rates are
illustrative constants.
"""

from __future__ import annotations

import calendar
import hashlib
import re
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from core.adapter import Adapter
from core.idempotency import sha256_of
from core.normalize import clean_str, is_nullish, normalize_us_phone, note, parse_date, remap_keys

# --------------------------------------------------------------------------- reference data

KEY_ALIASES = {
    **dict.fromkeys(["vendor_no", "vendor_number", "supplier_id", "vendor_code"], "vendor_id"),
    **dict.fromkeys(["vendor", "supplier", "payee", "supplier_name"], "vendor_name"),
    **dict.fromkeys(["inv", "inv_no", "invoice", "invoice_no", "invoice_num", "inv_number"], "invoice_number"),
    **dict.fromkeys(["inv_date", "doc_date", "bill_date"], "invoice_date"),
    **dict.fromkeys(["due", "due_dt", "net_due"], "due_date"),
    **dict.fromkeys(["terms", "pay_terms"], "payment_terms"),
    **dict.fromkeys(["amt", "amount", "total", "invoice_total", "gross_amount"], "total_amount"),
    **dict.fromkeys(["curr", "ccy", "currency_code"], "currency"),
    **dict.fromkeys(["po", "po_no", "purchase_order"], "po_number"),
    **dict.fromkeys(["gl", "gl_code", "account", "expense_account"], "gl_account"),
    **dict.fromkeys(["approver", "approver_email", "requested_approver"], "approver"),
    **dict.fromkeys(["remit_aba", "aba", "routing", "routing_number", "remit_routing_number"], "remit_routing"),
    **dict.fromkeys(["remit_acct", "account_number", "bank_account", "remit_account_number"], "remit_account"),
    **dict.fromkeys(["vendor_phone_number", "remit_phone", "vendor_tel", "phone"], "vendor_phone"),
    **dict.fromkeys(["memo", "desc", "line_description"], "description"),
}

# A pragmatic subset of active ISO 4217 codes; anything else is a code-set violation.
ISO_4217 = {"USD", "CAD", "EUR", "GBP", "MXN", "JPY", "CHF", "AUD", "CNY", "INR", "SEK", "NOK", "DKK", "BRL"}
CURRENCY_ALIASES = {"US$": "USD", "$": "USD", "USDOLLAR": "USD", "C$": "CAD", "CDN": "CAD", "€": "EUR"}
FX_TO_USD = {"USD": Decimal("1"), "CAD": Decimal("0.72"), "EUR": Decimal("1.08")}  # illustrative

CHART_OF_ACCOUNTS = {
    "5110-200": "Packaging materials",
    "5120-200": "Raw ingredients",
    "6210-100": "Freight-in",
    "6310-300": "Warehousing & cold storage",
    "6420-300": "Repairs & maintenance",
    "6440-300": "Facilities contractors",
}


def _fp(account: str) -> str:
    """Fingerprint of a bank account number; the full number is never retained."""
    return hashlib.sha256(f"acct:{account}".encode()).hexdigest()[:16]


class Vendor(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    name: str
    aliases: tuple[str, ...]
    routing: str | None
    account_fp: str | None
    account_last4: str | None
    phone: str
    is_1099: bool
    w9_on_file: bool


def _vendor(id: str, name: str, aliases: tuple[str, ...], routing: str | None, account: str | None, phone: str,
            is_1099: bool = False, w9: bool = True) -> Vendor:
    return Vendor(id=id, name=name, aliases=aliases, routing=routing, account_fp=_fp(account) if account else None,
                  account_last4=account[-4:] if account else None, phone=phone, is_1099=is_1099, w9_on_file=w9)


VENDOR_MASTER = {v.id: v for v in [
    _vendor("V-10233", "Brightwater Packaging Co.", ("brightwater", "brightwaterpackaging"),
            "091401171", "4410028817", "+16125550141"),
    _vendor("V-10241", "Keel & Cable Freight LLC", ("keelcable", "keelandcable", "keelcablefreight"),
            "091402280", "7700193342", "+16515550178"),
    _vendor("V-10258", "Tamsin Cold Storage LLC", ("tamsin", "tamsincoldstorage"),
            "091403399", "2093318460", "+19525550116"),
    _vendor("V-10266", "Ridgeline Ingredients Ltd.", ("ridgeline", "ridgelineingredients"),
            None, None, "+12045550190"),  # Canadian supplier, paid by wire on file
    _vendor("V-10274", "Halvard Maintenance Services LLC", ("halvard", "halvardmaintenance"),
            "091404411", "5521087734", "+17635550124", is_1099=True, w9=False),
    _vendor("V-10282", "Northgate Electrical Contractors", ("northgate", "northgateelectrical"),
            "091405520", "6630415529", "+16125550163", is_1099=True, w9=True),
]}

# Open POs and goods receipts in the customer's ERP (for 3-way match on the platform side).
PURCHASE_ORDERS = {
    "PO-77120": {"vendor": "V-10233", "ordered": Decimal("18400.00"), "received": Decimal("18400.00")},
    "PO-77135": {"vendor": "V-10233", "ordered": Decimal("9600.00"), "received": Decimal("7200.00")},
    "PO-77141": {"vendor": "V-10266", "ordered": Decimal("6250.00"), "received": Decimal("6250.00")},
    "PO-77150": {"vendor": "V-10241", "ordered": Decimal("4180.00"), "received": Decimal("4180.00")},
    "PO-77152": {"vendor": "V-10241", "ordered": Decimal("2090.00"), "received": Decimal("2090.00")},
    "PO-77160": {"vendor": "V-10233", "ordered": Decimal("1240.50"), "received": Decimal("1240.50")},
}

Role = Literal["ap_manager", "controller", "cfo"]


class Approver(BaseModel):
    model_config = ConfigDict(frozen=True)
    email: str
    first: str
    last: str
    role: Role
    limit_usd: Decimal | None  # None = unlimited


APPROVERS = [
    Approver(email="marisol.ferrante@orrinvalley.example", first="Marisol", last="Ferrante", role="ap_manager",
             limit_usd=Decimal("25000")),
    Approver(email="devin.achterberg@orrinvalley.example", first="Devin", last="Achterberg", role="controller",
             limit_usd=Decimal("100000")),
    Approver(email="ruth.calloway@orrinvalley.example", first="Ruth", last="Calloway", role="cfo", limit_usd=None),
]
APPROVER_BY_EMAIL = {a.email: a for a in APPROVERS}
NON_PO_THRESHOLD_USD = Decimal("10000")
MATCH_TOLERANCE = (Decimal("0.02"), Decimal("250"))  # 2% or $250, whichever is smaller

TERMS_DAYS = {"NET15": 15, "NET30": 30, "NET45": 45, "NET60": 60, "2/10NET30": 30, "DUEONRECEIPT": 0}


def aba_ok(routing: str) -> bool:
    """ABA routing number checksum: 3·(d1+d4+d7) + 7·(d2+d5+d8) + (d3+d6+d9) ≡ 0 (mod 10)."""
    d = [int(c) for c in routing]
    return (3 * (d[0] + d[3] + d[6]) + 7 * (d[1] + d[4] + d[7]) + (d[2] + d[5] + d[8])) % 10 == 0


def resolve_vendor(v: Any) -> str:
    s = clean_str(v)
    if s is None:
        raise ValueError("vendor is missing")
    if m := re.fullmatch(r"(?i)v[\s\-]?0*(\d{5})", s):
        vid = f"V-{m.group(1)}"
        if vid in VENDOR_MASTER:
            return vid
    key = re.sub(r"[^a-z]", "", re.sub(r"(?i)\b(inc|llc|ltd|co|corp|company)\b\.?", "", s.lower().replace("&", "and")))
    for vendor in VENDOR_MASTER.values():
        names = {re.sub(r"[^a-z]", "", vendor.name.lower().replace("&", "and")), *vendor.aliases}
        if key in names or any(key.startswith(a) for a in vendor.aliases):
            return vendor.id
    raise ValueError(f"vendor {s!r} is not in the vendor master (onboard via vendor setup, not AP)")


def resolve_approver(v: Any) -> str:
    s = clean_str(v)
    if s is None:
        raise ValueError("requested approver is missing")
    low = s.lower()
    if low in APPROVER_BY_EMAIL:
        return low
    tokens = set(re.findall(r"[a-z]+", low))
    for a in APPROVERS:
        if a.last.lower() in tokens or low.replace(" ", "") in {f"{a.first[0]}{a.last}".lower()}:
            return a.email
    raise ValueError(f"approver {s!r} is not in the approval matrix")


def parse_amount(v: Any) -> tuple[Decimal, str | None]:
    """'$12,480.00' / 'CAD 6.250,00' / '6 250,00 €' / 1240.5 -> (Decimal, currency hint)."""
    if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        return Decimal(str(v)).quantize(Decimal("0.01")), None
    s = clean_str(v)
    if s is None:
        raise ValueError("invoice amount is missing")
    hint = None
    if m := re.search(r"(?i)\b([A-Z]{3})\b|(US\$|C\$|\$|€)", s):
        tok = (m.group(1) or m.group(2)).upper()
        hint = CURRENCY_ALIASES.get(tok, tok)
    negative = s.startswith("(") and s.endswith(")")
    num = re.sub(r"[^0-9.,\s]", "", s).strip()
    if re.fullmatch(r"\d{1,3}([.\s]\d{3})*,\d{2}", num):  # European: 6.250,00 / 6 250,00
        num = re.sub(r"[.\s]", "", num).replace(",", ".")
    else:
        num = re.sub(r"[,\s]", "", num)
    try:
        out = Decimal(num).quantize(Decimal("0.01"))
    except Exception as exc:
        raise ValueError(f"unparseable amount {v!r}") from exc
    return (-out if negative else out), hint


def parse_strict_date(v: Any) -> date:
    try:
        return parse_date(v)
    except ValueError:
        s = clean_str(v) or ""
        m = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", s)
        iso = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
        y, mo, d = ((int(m[3]), int(m[1]), int(m[2])) if m else
                    (int(iso[1]), int(iso[2]), int(iso[3])) if iso else (0, 0, 0))
        if 1 <= mo <= 12 and d > calendar.monthrange(y, mo)[1]:
            raise ValueError(f"{s!r} is not a calendar date ({calendar.month_name[mo]} has "
                             f"{calendar.monthrange(y, mo)[1]} days)") from None
        raise


# --------------------------------------------------------------------------- normalized model

class VendorInvoice(BaseModel):
    """One vendor bill entering AP, normalized from the legacy AP export or the current inbox capture."""

    model_config = ConfigDict(extra="ignore")

    vendor_id: str
    invoice_number: str
    invoice_date: date
    payment_terms: str
    due_date: date | None = None
    currency: str
    total_amount: Decimal = Field(gt=0)
    po_number: str | None = None
    gl_account: str
    approver: str
    remit_routing: str | None = None
    remit_account_last4: str | None = None
    remit_account_fp: str | None = None
    vendor_phone: str | None = None
    description: str | None = None

    @property
    def vendor(self) -> Vendor:
        return VENDOR_MASTER[self.vendor_id]

    @property
    def amount_usd(self) -> Decimal:
        return (self.total_amount * FX_TO_USD.get(self.currency, Decimal("1"))).quantize(Decimal("0.01"))

    @property
    def key(self) -> str:
        return f"{self.vendor_id}:{self.invoice_number}"

    # -- shape ----------------------------------------------------------------
    @model_validator(mode="before")
    @classmethod
    def _shape(cls, raw: Any, info: ValidationInfo) -> Any:
        if not isinstance(raw, dict):
            raise ValueError("record must be an object")
        data = remap_keys(raw, KEY_ALIASES)
        # legacy export has vendor name only -> resolve against the vendor master
        name = data.pop("vendor_name", None)
        if is_nullish(data.get("vendor_id")):
            data["vendor_id"] = name
        # currency hint embedded in the amount ('CAD 6.250,00') fills a blank currency column
        if not isinstance(data.get("total_amount"), (int, float)) and is_nullish(data.get("currency")):
            try:
                _, hint = parse_amount(data.get("total_amount"))
            except ValueError:
                hint = None
            if hint:
                data["currency"] = hint
        # full bank account number -> last 4 + fingerprint; never kept beyond this point
        acct = data.pop("remit_account", None)
        if not is_nullish(acct):
            digits = re.sub(r"\D", "", str(acct))
            if not 4 <= len(digits) <= 17:
                raise ValueError(f"remit account has {len(digits)} digits (expected 4-17)")
            data["remit_account_last4"], data["remit_account_fp"] = digits[-4:], _fp(digits)
            note(info, "remit_account", "•" * (len(digits) - 4) + digits[-4:],
                 f"last4 {digits[-4:]} + fingerprint (full number discarded)")
        return data

    # -- identifiers ------------------------------------------------------------
    @field_validator("vendor_id", mode="before")
    @classmethod
    def _vendor(cls, v: Any, info: ValidationInfo) -> str:
        out = resolve_vendor(v)
        if clean_str(v) != out:
            note(info, "vendor_id", v, f"{out} ({VENDOR_MASTER[out].name})")
        return out

    @field_validator("invoice_number", mode="before")
    @classmethod
    def _inv(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("invoice number is missing")
        out = re.sub(r"[^A-Z0-9]", "", s.upper().removeprefix("INV#").removeprefix("#"))
        note(info, "invoice_number", v, out)
        return out

    @field_validator("po_number", mode="before")
    @classmethod
    def _po(cls, v: Any, info: ValidationInfo) -> str | None:
        s = clean_str(v)
        if s is None or s.lower() in {"non-po", "nonpo", "no po"}:
            return None
        digits = re.sub(r"\D", "", s)
        if len(digits) != 5:
            raise ValueError(f"PO number {s!r} is not PO-#####")
        out = f"PO-{digits}"
        note(info, "po_number", v, out)
        return out

    @field_validator("gl_account", mode="before")
    @classmethod
    def _gl(cls, v: Any, info: ValidationInfo) -> str:
        digits = re.sub(r"\D", "", str(v or ""))
        out = f"{digits[:4]}-{digits[4:]}" if len(digits) == 7 else str(v)
        if out not in CHART_OF_ACCOUNTS:
            raise ValueError(f"GL account {v!r} is not in the chart of accounts")
        if str(v) != out:
            note(info, "gl_account", v, f"{out} ({CHART_OF_ACCOUNTS[out]})")
        return out

    @field_validator("approver", mode="before")
    @classmethod
    def _approver(cls, v: Any, info: ValidationInfo) -> str:
        out = resolve_approver(v)
        if (clean_str(v) or "").lower() != out:
            note(info, "approver", v, f"{out} ({APPROVER_BY_EMAIL[out].role})")
        return out

    # -- dates / terms --------------------------------------------------------------
    @field_validator("invoice_date", "due_date", mode="before")
    @classmethod
    def _dates(cls, v: Any, info: ValidationInfo) -> date | None:
        if info.field_name == "due_date" and is_nullish(v):
            return None
        d = parse_strict_date(v)
        note(info, info.field_name, v, d.isoformat())
        return d

    @field_validator("payment_terms", mode="before")
    @classmethod
    def _terms(cls, v: Any, info: ValidationInfo) -> str:
        s = re.sub(r"(?i)\s*days?$", "", clean_str(v) or "NET30")
        key = re.sub(r"[^A-Z0-9/]", "", s.upper())
        if key not in TERMS_DAYS:
            raise ValueError(f"payment terms {v!r} not recognized ({', '.join(TERMS_DAYS)})")
        note(info, "payment_terms", v, key)
        return key

    # -- money ------------------------------------------------------------------------
    @field_validator("currency", mode="before")
    @classmethod
    def _ccy(cls, v: Any, info: ValidationInfo) -> str:
        s = (clean_str(v) or "USD").upper()
        out = CURRENCY_ALIASES.get(s.replace(" ", ""), s)
        if out not in ISO_4217:
            raise ValueError(f"currency {v!r} is not an ISO 4217 code")
        note(info, "currency", v, out)
        return out

    @field_validator("total_amount", mode="before")
    @classmethod
    def _amount(cls, v: Any, info: ValidationInfo) -> Decimal:
        out, _ = parse_amount(v)
        if isinstance(v, str) and not re.fullmatch(r"\d+(\.\d{1,2})?", v.strip()):
            note(info, "total_amount", v, f"{out}")
        return out

    # -- remittance ---------------------------------------------------------------------
    @field_validator("remit_routing", mode="before")
    @classmethod
    def _aba(cls, v: Any, info: ValidationInfo) -> str | None:
        if is_nullish(v):
            return None
        digits = re.sub(r"\D", "", str(v))
        restored = len(digits) == 8  # Excel stripped the leading zero
        digits = "0" + digits if restored else digits
        if len(digits) != 9:
            raise ValueError(f"ABA routing number must be 9 digits, got {v!r}")
        if not aba_ok(digits):
            raise ValueError(f"ABA routing number {digits} fails the 3-7-1 checksum (likely a transposed digit)")
        note(info, "remit_routing", v, f"{digits} (restored leading zero)" if restored else digits)
        return digits

    @field_validator("vendor_phone", mode="before")
    @classmethod
    def _phone(cls, v: Any, info: ValidationInfo) -> str | None:
        if is_nullish(v):
            return None
        try:
            out = normalize_us_phone(v)
        except ValueError:
            note(info, "vendor_phone", v, "dropped (invalid, non-blocking)")
            return None
        note(info, "vendor_phone", v, out)
        return out

    @field_validator("description", mode="before")
    @classmethod
    def _desc(cls, v: Any) -> str | None:
        return clean_str(v)

    # -- cross-field rules ----------------------------------------------------------------
    @model_validator(mode="after")
    def _rules(self, info: ValidationInfo) -> "VendorInvoice":
        if self.due_date is None:
            self.due_date = self.invoice_date + timedelta(days=TERMS_DAYS[self.payment_terms])
            note(info, "due_date", None, f"{self.due_date} (invoice date + {self.payment_terms})")
        if self.due_date < self.invoice_date:
            raise ValueError(f"due date {self.due_date} is before invoice date {self.invoice_date}")
        if (self.remit_routing is None) != (self.remit_account_fp is None):
            raise ValueError("remittance needs both routing and account number (or neither to use vendor master)")
        if self.po_number and PURCHASE_ORDERS.get(self.po_number, {}).get("vendor") not in (None, self.vendor_id):
            raise ValueError(f"{self.po_number} belongs to a different vendor")
        return self


# --------------------------------------------------------------------------- downstream handoff contract

FlagCode = Literal["THREE_WAY_MATCH_VARIANCE", "BANK_DETAILS_CHANGED", "APPROVAL_LIMIT_EXCEEDED",
                   "NON_PO_OVER_THRESHOLD", "W9_MISSING_BACKUP_WITHHOLDING", "PO_NOT_FOUND"]
Reviewer = Literal["ap_manager", "controller", "cfo", "treasury", "tax"]


class Flag(BaseModel):
    code: FlagCode
    severity: Literal["warning", "error"]
    reviewer: Reviewer
    message: str


class WorkItem(BaseModel):
    """An invoice Rational prepared but that is held at a human gate with an exception."""
    id: str
    invoice: str
    action: Literal["create", "update"]
    vendor: str
    invoice_number: str
    amount: str
    currency: str
    amount_usd: str
    due_date: date
    po_number: str | None
    gl_account: str
    named_reviewer: Reviewer
    payment_hold: bool
    remit_account_last4: str | None = Field(description="Minimum-necessary: last 4 only, and only for bank changes")
    rational_ref: str
    flags: list[Flag]


class Digest(BaseModel):
    run_id: str
    customer: str
    synced: int
    created: int
    updated: int
    ready_for_approval: int
    exceptions: int
    payment_holds: int
    quarantined: int
    skipped: int
    retries: int
    total_usd: str
    held_usd: str


class RationalHandoff(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    adapter: Literal["rational"] = "rational"
    channel: str
    digest: Digest | None
    items: list[WorkItem]


# --------------------------------------------------------------------------- adapter

ENDPOINT = "/v1/workflows/ap-invoice-intake/invoices"
REVIEWER_RANK = ["cfo", "controller", "treasury", "tax", "ap_manager"]  # most senior blocking owner first


class RationalAdapter(Adapter):
    InputModel = VendorInvoice
    HandoffModel = RationalHandoff
    note_priority = ["remit_account", "remit_routing", "total_amount", "vendor_id", "due_date", "approver",
                     "currency", "gl_account", "payment_terms", "invoice_date", "po_number", "vendor_phone",
                     "invoice_number"]

    def raw_label(self, raw: dict[str, Any], index: int) -> str:
        d = remap_keys(raw, KEY_ALIASES)
        inv = re.sub(r"[^A-Z0-9]", "", str(d.get("invoice_number") or "").upper())
        return inv or super().raw_label(raw, index)

    def record_id(self, rec: VendorInvoice) -> str:
        return rec.invoice_number

    def describe(self, rec: VendorInvoice) -> str:
        po = rec.po_number or "non-PO"
        return f"{rec.vendor.name} · {rec.currency} {rec.total_amount:,.2f} · {po} · due {rec.due_date}"

    # ---- map: VendorInvoice -> Rational AP intake item ---------------------------------------
    def to_platform(self, rec: VendorInvoice, action: str) -> tuple[str, str, Any]:
        body = {
            "workflow": "ap_invoice_intake",
            "source": "legacy_ap_export",
            "vendor_bill": {
                "vendor_id": rec.vendor_id,
                "vendor_name": rec.vendor.name,
                "invoice_number": rec.invoice_number,
                "invoice_date": rec.invoice_date.isoformat(),
                "due_date": rec.due_date.isoformat() if rec.due_date else None,
                "payment_terms": rec.payment_terms,
                "currency": rec.currency,
                "total_amount": str(rec.total_amount),
                "memo": rec.description,
                "lines": [{"gl_account": rec.gl_account, "amount": str(rec.total_amount),
                           **({"po_number": rec.po_number} if rec.po_number else {})}],
            },
            "remittance": ({"method": "ach", "routing_number": rec.remit_routing,
                            "account_last4": rec.remit_account_last4, "account_fingerprint": rec.remit_account_fp}
                           if rec.remit_routing else {"method": "vendor_master"}),
            "approval": {"requested_approver": rec.approver},
            # Rational: posting and payment release stay behind the agreed human gate
            "human_gates": ["posting", "payment_release"],
        }
        if action == "create":
            return "POST", ENDPOINT, body
        return "PUT", f"{ENDPOINT}/{rec.vendor_id}:{rec.invoice_number}", body

    # ---- mock of the AI accounting employee's AP controls --------------------------------------
    def platform_handler(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        if not ((method == "POST" and path == ENDPOINT) or
                (method == "PUT" and re.fullmatch(rf"{re.escape(ENDPOINT)}/V-\d{{5}}:[A-Z0-9]+", path))):
            return 404, {"error": "not_found"}
        bill = body["vendor_bill"]
        vendor = VENDOR_MASTER.get(bill["vendor_id"])
        if vendor is None:
            return 422, {"error": "unknown_vendor"}
        amount = Decimal(bill["total_amount"])
        usd = (amount * FX_TO_USD.get(bill["currency"], Decimal("1"))).quantize(Decimal("0.01"))
        po_no = bill["lines"][0].get("po_number")
        exceptions: list[dict[str, Any]] = []
        trail = ["captured vendor bill", "matched vendor master"]

        def exc(code: str, severity: str, reviewer: str, msg: str) -> None:
            exceptions.append({"code": code, "severity": severity, "named_reviewer": reviewer, "message": msg})

        # 3-way match: PO / goods receipt / invoice
        if po_no:
            po = PURCHASE_ORDERS.get(po_no)
            if po is None:
                exc("PO_NOT_FOUND", "error", "ap_manager", f"{po_no} not found in open POs")
            else:
                trail.append(f"3-way match vs {po_no}")
                tol = min(po["received"] * MATCH_TOLERANCE[0], MATCH_TOLERANCE[1])
                if amount - po["received"] > tol:
                    exc("THREE_WAY_MATCH_VARIANCE", "error", "ap_manager",
                        f"billed {amount:,.2f} vs {po['received']:,.2f} received on {po_no} "
                        f"(ordered {po['ordered']:,.2f}); {amount - po['received']:,.2f} billed for goods not "
                        "yet received")
        elif usd > NON_PO_THRESHOLD_USD:
            exc("NON_PO_OVER_THRESHOLD", "warning", "controller",
                f"non-PO spend ${usd:,.2f} exceeds ${NON_PO_THRESHOLD_USD:,.0f} policy; needs budget-owner "
                "confirmation")

        # vendor bank-change (business email compromise) control
        rem = body.get("remittance", {})
        if rem.get("method") == "ach" and (rem.get("account_fingerprint") != vendor.account_fp or
                                           rem.get("routing_number") != vendor.routing):
            exc("BANK_DETAILS_CHANGED", "error", "treasury",
                f"remit-to account ••{rem.get('account_last4')} differs from vendor master "
                f"••{vendor.account_last4}; payment release blocked until callback verification on the "
                "vendor-master phone number (not the one on this invoice)")
        else:
            trail.append("remittance matches vendor master")

        # approval matrix
        approver = APPROVER_BY_EMAIL.get(body["approval"]["requested_approver"])
        if approver and approver.limit_usd is not None and usd > approver.limit_usd:
            nxt = next(a for a in APPROVERS if a.limit_usd is None or usd <= a.limit_usd)
            exc("APPROVAL_LIMIT_EXCEEDED", "error", nxt.role,
                f"${usd:,.2f} exceeds {approver.role} limit ${approver.limit_usd:,.0f}; route to {nxt.role}")

        # 1099 / backup withholding
        if vendor.is_1099 and not vendor.w9_on_file:
            exc("W9_MISSING_BACKUP_WITHHOLDING", "error", "tax",
                "1099-NEC vendor with no W-9 on file: request W-9 or withhold 24% backup withholding "
                f"(${(amount * Decimal('0.24')).quantize(Decimal('0.01')):,.2f}) at payment")

        trail.append("held at human gate: posting, payment_release")
        hold = any(e["code"] in {"BANK_DETAILS_CHANGED", "W9_MISSING_BACKUP_WITHHOLDING"} for e in exceptions)
        status = "exception" if exceptions else "ready_for_approval"
        update = method == "PUT"
        return (200 if update else 201), {
            "id": f"apinv_{sha256_of({'k': [bill['vendor_id'], bill['invoice_number']]})[:12]}",
            "status": status,
            "payment_hold": hold,
            "amount_usd": str(usd),
            "exceptions": exceptions,
            "audit_trail": [{"step": i + 1, "actor": "rational-ai-employee", "action": a}
                            for i, a in enumerate(trail)],
            "revision": 2 if update else 1,
        }

    # ---- response handling ----------------------------------------------------------------
    @staticmethod
    def _outcome(response: Any) -> tuple[str | None, str, list[dict[str, Any]], bool]:
        r = response or {}
        return r.get("id"), r.get("status", "unknown"), r.get("exceptions", []), bool(r.get("payment_hold"))

    def summarize_response(self, rec: VendorInvoice, response: Any) -> str:
        ref, status, exceptions, hold = self._outcome(response)
        if exceptions:
            codes = ", ".join(e["code"] for e in exceptions)
            return f"{ref} [yellow]⚑ {codes}[/]" + (" [red]PAYMENT HOLD[/]" if hold else "")
        return f"{ref} [green]READY_FOR_APPROVAL[/] [dim]({len(response.get('audit_trail', []))} audit steps)[/]"

    def build_handoff(self, synced: list[tuple[VendorInvoice, str, Any]], stats: dict[str, Any]) -> RationalHandoff:
        items: list[WorkItem] = []
        ready = holds = 0
        total = held = Decimal("0.00")
        for rec, action, response in synced:
            ref, status, exceptions, hold = self._outcome(response)
            total += rec.amount_usd
            ready += status == "ready_for_approval"
            if hold:
                holds += 1
                held += rec.amount_usd
            if not exceptions:
                continue
            errors = [e for e in exceptions if e["severity"] == "error"] or exceptions
            reviewer = min((e["named_reviewer"] for e in errors), key=REVIEWER_RANK.index)
            bank_change = any(e["code"] == "BANK_DETAILS_CHANGED" for e in exceptions)
            items.append(WorkItem(
                id=f"item:{rec.key}:{sha256_of(rec.model_dump(mode='json'))[:10]}",
                invoice=rec.key,
                action=action,  # type: ignore[arg-type]
                vendor=rec.vendor.name,
                invoice_number=rec.invoice_number,
                amount=f"{rec.total_amount:.2f}",
                currency=rec.currency,
                amount_usd=f"{rec.amount_usd:.2f}",
                due_date=rec.due_date,  # type: ignore[arg-type]
                po_number=rec.po_number,
                gl_account=rec.gl_account,
                named_reviewer=reviewer,  # type: ignore[arg-type]
                payment_hold=hold,
                remit_account_last4=rec.remit_account_last4 if bank_change else None,
                rational_ref=ref or "n/a",
                flags=[Flag(code=e["code"], severity=e["severity"], reviewer=e["named_reviewer"],
                            message=e["message"]) for e in exceptions],
            ))
        digest = Digest(
            run_id=stats["run_id"], customer=self.config.customer, synced=stats["synced"],
            created=stats["created"], updated=stats["updated"], ready_for_approval=ready,
            exceptions=len(items), payment_holds=holds, quarantined=stats["quarantined"],
            skipped=stats["skipped"], retries=stats["retries"], total_usd=f"{total:.2f}", held_usd=f"{held:.2f}",
        ) if synced else None
        return RationalHandoff(channel=self.config.downstream.target, digest=digest, items=items)


ADAPTER = RationalAdapter
