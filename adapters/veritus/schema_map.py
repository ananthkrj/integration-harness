"""Veritus adapter: a consumer lender's legacy loan-servicing delinquency extract -> Veritus Customers
(POST /customers, PATCH /customers/ext-{externalId}) -> Slack #collections-ops readiness queue.

Request/response shapes mirror Veritus's public OpenAPI (docs.veritus.com): CreateCustomerRequest,
UpdateCustomerRequest, `{requestId, success, data}` envelopes and ApiErrorResponse. All data is synthetic.

Why outreach-readiness flags live here: Veritus runs its compliance ruleset (respectful hours, frequency caps,
consent) when a call is placed, failing with 422. Catching attorney representation, disputes, bankruptcy stays,
SMS opt-outs and time-zone ambiguity at onboarding means ops fixes them before the first campaign, not after a
wave of rejected calls.
"""

from __future__ import annotations

import re
import uuid
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from core.adapter import Adapter
from core.idempotency import sha256_of
from core.normalize import (
    clean_str, is_nullish, normalize_us_phone, note, parse_date, parse_money, remap_keys, split_person_name,
    title_name,
)

# --------------------------------------------------------------------------- reference data

KEY_ALIASES = {
    "account_number": "external_id", "acct": "external_id", "account_no": "external_id", "loan_number": "external_id",
    "borrower": "borrower_name", "name": "borrower_name",
    "e_mail": "email", "email_addr": "email",
    "mobile_phone": "primary_phone", "cell_ph": "primary_phone", "cell": "primary_phone", "phone": "primary_phone",
    "alt_phone": "secondary_phone", "home_ph": "secondary_phone",
    "address1": "line1", "street": "line1", "address2": "line2",
    "ssn4": "ssn_last4", "ssn_last_4": "ssn_last4",
    "birth_date": "dob", "date_of_birth": "dob",
    "total_due": "total_balance", "balance": "total_balance", "current_balance": "total_balance",
    "principal": "principal_balance", "principal_bal": "principal_balance",
    "interest": "interest_balance", "int_bal": "interest_balance",
    "fees": "fees_balance", "fee_bal": "fees_balance",
    "orig_creditor": "original_creditor",
    "product": "product_type", "prod_code": "product_type",
    "chargeoff_dt": "charge_off_date", "co_date": "charge_off_date",
    "first_delinq_dt": "first_delinquency_date", "fdd": "first_delinquency_date",
    "atty_rep": "attorney_represented", "atty": "attorney_represented",
    "dispute": "dispute_open",
    "bk_chapter": "bankruptcy_chapter", "bk": "bankruptcy_chapter",
}

STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky",
    "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire",
    "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota",
    "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island",
    "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
STATE_LOOKUP = {**{k.lower(): k for k in STATES}, **{v.lower(): k for k, v in STATES.items()},
                "calif": "CA", "mass": "MA", "penn": "PA", "wash": "WA", "tex": "TX", "fla": "FL", "ill": "IL"}

# Majority time zone per state (several states are split; good enough to detect a cross-zone mismatch).
_TZ_STATES = {
    "Eastern": "CT DE DC FL GA IN KY ME MD MA MI NH NJ NY NC OH PA RI SC VT VA WV",
    "Central": "AL AR IL IA KS LA MN MS MO NE ND OK SD TN TX WI",
    "Mountain": "AZ CO ID MT NM UT WY",
    "Pacific": "CA NV OR WA",
    "Alaska": "AK",
    "Hawaii": "HI",
}
STATE_TZ = {s: tz for tz, states in _TZ_STATES.items() for s in states.split()}
# Small area-code -> state table covering this extract; unknown area codes never raise a flag.
AREA_CODE_STATE = {
    "206": "WA", "212": "NY", "303": "CO", "305": "FL", "312": "IL", "404": "GA", "415": "CA", "510": "CA",
    "512": "TX", "602": "AZ", "617": "MA", "619": "CA", "650": "CA", "713": "TX", "718": "NY",
}

PRODUCTS = {
    **dict.fromkeys(["pl", "personal loan", "personal", "inst", "installment", "installment loan"], "Personal Loan"),
    **dict.fromkeys(["cc", "card", "credit card", "visa sig", "visa signature", "mc"], "Credit Card"),
    **dict.fromkeys(["auto", "auto loan", "vehicle"], "Auto Loan"),
    **dict.fromkeys(["pos", "bnpl", "point of sale", "point-of-sale loan"], "Point-of-Sale Loan"),
}
CORP_TOKENS = {"llc", "inc", "na", "n.a.", "fsb", "usa", "lp", "llp"}

TRUE_TOKENS = {"y", "yes", "true", "1", "x", "open", "active"}
FALSE_TOKENS = {"n", "no", "false", "0", "closed", "resolved", "none"}

EMAIL = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$")
CSZ = re.compile(r"^(?P<city>.+?),\s*(?P<state>[A-Za-z .]+?)\s+(?P<zip>\d{4,5}(?:-\d{4})?)$")


def _flag_bool(v: Any) -> bool:
    if is_nullish(v):
        return False
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in TRUE_TOKENS:
        return True
    if s in FALSE_TOKENS:
        return False
    raise ValueError(f"unrecognized yes/no value {v!r}")


def _money(v: Any) -> Decimal | None:
    return None if is_nullish(v) else parse_money(v)


# --------------------------------------------------------------------------- normalized model

class Account(BaseModel):
    """One delinquent consumer account, normalized from either extract layout."""

    model_config = ConfigDict(extra="ignore")

    external_id: str = Field(pattern=r"^ACC-\d{8}$")
    first_name: str
    middle_name: str | None = None
    last_name: str
    email: str
    primary_phone: str
    secondary_phone: str | None = None
    line1: str
    line2: str | None = None
    city: str
    state: str
    zip: str = Field(pattern=r"^\d{5}(-\d{4})?$")
    ssn_last4: str
    dob: date
    total_balance: Decimal = Field(ge=0)
    principal_balance: Decimal | None = Field(default=None, ge=0)
    interest_balance: Decimal | None = Field(default=None, ge=0)
    fees_balance: Decimal | None = Field(default=None, ge=0)
    original_creditor: str
    product_type: str
    charge_off_date: date | None = None
    first_delinquency_date: date | None = None
    sms_opt_out: bool = False
    attorney_represented: bool = False
    dispute_open: bool = False
    bankruptcy_chapter: Literal["7", "11", "13"] | None = None

    # -- shape ------------------------------------------------------------------------
    @model_validator(mode="before")
    @classmethod
    def _shape(cls, raw: Any, info: ValidationInfo) -> Any:
        if not isinstance(raw, dict):
            raise ValueError("record must be an object")
        data = remap_keys(raw, KEY_ALIASES)
        if "borrower_name" in data:
            src = data.pop("borrower_name")
            first, last = split_person_name(src)
            first, _, middle = first.partition(" ")
            data["first_name"], data["last_name"] = first, last
            data["middle_name"] = middle or None
            note(info, "name", src, f"given={first}" + (f" middle={middle}" if middle else "") + f" family={last}")
        if "city_state_zip" in data:  # legacy layout packs "Austin, Texas 78701-1234" into one column
            src = clean_str(data.pop("city_state_zip")) or ""
            m = CSZ.match(src)
            if not m:
                raise ValueError(f"unparseable City/State/Zip {src!r}")
            data["city"], data["state"], data["zip"] = m["city"], m["state"], m["zip"]
            note(info, "city_state_zip", src, f"city={m['city']} state={m['state']} zip={m['zip']}")
        # Veritus requires a primary phone; promote a valid secondary if the primary is garbage.
        try:
            normalize_us_phone(data.get("primary_phone"))
            primary_ok = not is_nullish(data.get("primary_phone"))
        except ValueError:
            primary_ok = False
        if not primary_ok and not is_nullish(data.get("secondary_phone")):
            note(info, "primary_phone", data.get("primary_phone"),
                 f"invalid → promoted secondary {data['secondary_phone']!r}")
            data["primary_phone"], data["secondary_phone"] = data["secondary_phone"], None
        return data

    # -- identity -----------------------------------------------------------------------
    @field_validator("external_id", mode="before")
    @classmethod
    def _external_id(cls, v: Any, info: ValidationInfo) -> str:
        digits = re.sub(r"\D", "", str(v or ""))
        if not 1 <= len(digits) <= 8:
            raise ValueError(f"unrecognized account number {v!r}")
        out = f"ACC-{digits.zfill(8)}"
        note(info, "external_id", v, out)
        return out

    @field_validator("first_name", "last_name", "middle_name", "line1", "line2", mode="before")
    @classmethod
    def _text(cls, v: Any) -> str | None:
        return clean_str(v)

    @field_validator("city", mode="before")
    @classmethod
    def _city(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("city is missing")
        out = title_name(s) if (s.islower() or s.isupper()) else s
        note(info, "city", v, out)
        return out

    @field_validator("state", mode="before")
    @classmethod
    def _state(cls, v: Any, info: ValidationInfo) -> str:
        s = (clean_str(v) or "").lower().rstrip(".")
        code = STATE_LOOKUP.get(s)
        if code is None:
            raise ValueError(f"{v!r} is not a valid USPS state code")
        note(info, "state", v, code)
        return code

    @field_validator("zip", mode="before")
    @classmethod
    def _zip(cls, v: Any, info: ValidationInfo) -> str:
        s = re.sub(r"[^\d-]", "", str(v or ""))
        base, _, plus4 = s.partition("-")
        if len(base) == 4:  # spreadsheet tools strip the leading zero of New England / NJ ZIPs
            base = "0" + base
            note(info, "zip", v, f"{base}{'-' + plus4 if plus4 else ''} (restored leading zero)")
        if len(base) == 9 and not plus4:
            base, plus4 = base[:5], base[5:]
        return f"{base}-{plus4}" if plus4 else base

    @field_validator("email", mode="before")
    @classmethod
    def _email(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("email is missing (Veritus requires email on create)")
        out = s.lower().removeprefix("mailto:")
        if not EMAIL.match(out):
            raise ValueError(f"invalid email {v!r}")
        note(info, "email", v, out)
        return out

    @field_validator("primary_phone", "secondary_phone", mode="before")
    @classmethod
    def _phones(cls, v: Any, info: ValidationInfo) -> str | None:
        if info.field_name == "secondary_phone":
            try:
                out = normalize_us_phone(v)
            except ValueError:
                note(info, "secondary_phone", v, "dropped (invalid, non-blocking)")
                return None
        else:
            out = normalize_us_phone(v)
            if out is None:
                raise ValueError("primary phone is missing (Veritus requires primaryPhone)")
        note(info, info.field_name, v, out)
        return out

    # -- identity verification -----------------------------------------------------------
    @field_validator("ssn_last4", mode="before")
    @classmethod
    def _ssn4(cls, v: Any, info: ValidationInfo) -> str:
        digits = re.sub(r"\D", "", str(v or ""))
        if len(digits) != 4:
            raise ValueError("ssnLastFour must be exactly 4 digits (required for collections customers)")
        note(info, "ssn_last4", v, "••••" if v != digits else digits)
        return digits

    @field_validator("dob", "charge_off_date", "first_delinquency_date", mode="before")
    @classmethod
    def _dates(cls, v: Any, info: ValidationInfo) -> date | None:
        if info.field_name != "dob" and is_nullish(v):
            return None
        d = parse_date(v)
        note(info, info.field_name, v, d.isoformat())
        return d

    # -- balances --------------------------------------------------------------------------
    @field_validator("total_balance", mode="before")
    @classmethod
    def _total(cls, v: Any, info: ValidationInfo) -> Decimal:
        d = parse_money(v)
        if str(v).strip() != str(d):  # don't log 4812.55 -> 4812.55 for already-numeric input
            note(info, "total_balance", v, f"{d}")
        return d

    @field_validator("principal_balance", "interest_balance", "fees_balance", mode="before")
    @classmethod
    def _components(cls, v: Any, info: ValidationInfo) -> Decimal | None:
        d = _money(v)
        if d is None and not (v is None or v == ""):
            note(info, info.field_name, v, "null (not reported)")
        return d

    @field_validator("original_creditor", mode="before")
    @classmethod
    def _creditor(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("original creditor is missing")
        if s.isupper() or s.islower():
            s = " ".join(w.upper() if w.lower() in CORP_TOKENS else w.capitalize() for w in s.split(" "))
        note(info, "original_creditor", v, s)
        return s

    @field_validator("product_type", mode="before")
    @classmethod
    def _product(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("product type is missing")
        out = PRODUCTS.get(s.lower(), s)
        note(info, "product_type", v, out)
        return out

    # -- compliance indicators ---------------------------------------------------------------
    @field_validator("sms_opt_out", "attorney_represented", "dispute_open", mode="before")
    @classmethod
    def _flags(cls, v: Any, info: ValidationInfo) -> bool:
        out = _flag_bool(v)
        if out:
            note(info, info.field_name, v, True)
        return out

    @field_validator("bankruptcy_chapter", mode="before")
    @classmethod
    def _bk(cls, v: Any, info: ValidationInfo) -> str | None:
        if is_nullish(v) or str(v).strip().lower() in FALSE_TOKENS:
            return None
        digits = re.sub(r"\D", "", str(v))
        if digits not in {"7", "11", "13"}:
            raise ValueError(f"unrecognized bankruptcy chapter {v!r}")
        note(info, "bankruptcy_chapter", v, f"Chapter {digits}")
        return digits

    # -- cross-field rules ---------------------------------------------------------------------
    @model_validator(mode="after")
    def _rules(self) -> "Account":
        parts = (self.principal_balance, self.interest_balance, self.fees_balance)
        if all(p is not None for p in parts):
            expected = sum(parts, Decimal("0.00"))  # type: ignore[arg-type]
            if expected != self.total_balance:
                raise ValueError(f"balance doesn't foot: principal + interest + fees = ${expected} "
                                 f"but total = ${self.total_balance} (off by ${abs(expected - self.total_balance)})")
        if self.charge_off_date and self.first_delinquency_date and self.charge_off_date < self.first_delinquency_date:
            raise ValueError(f"charge-off date {self.charge_off_date} is before first delinquency "
                             f"{self.first_delinquency_date}")
        for label, d in (("charge-off date", self.charge_off_date), ("first delinquency", self.first_delinquency_date)):
            if d and d > date.today():
                raise ValueError(f"{label} {d} is in the future")
        if not date(1900, 1, 1) < self.dob < date.today():
            raise ValueError(f"implausible dob {self.dob}")
        return self


# --------------------------------------------------------------------------- downstream handoff contract

FlagCode = Literal["ATTORNEY_REPRESENTED", "DISPUTE_OPEN", "BANKRUPTCY_STAY", "SMS_OPT_OUT", "CALL_WINDOW_AMBIGUOUS"]
Queue = Literal["compliance", "consent", "dialer_config"]


class Flag(BaseModel):
    code: FlagCode
    severity: Literal["warning", "error"]
    queue: Queue
    message: str


class WorkItem(BaseModel):
    """An account created in Veritus that needs a human decision before any AI outreach."""
    id: str
    account: str = Field(description="Minimum-necessary: account number last 4 only")
    action: Literal["create", "update"]
    borrower: str = Field(description="Initials only; no SSN, DOB, phone or email in Slack")
    state: str
    product_type: str
    total_balance_usd: str
    veritus_customer_id: str | None
    outreach: Literal["hold", "restricted"]
    flags: list[Flag]


class Digest(BaseModel):
    run_id: str
    customer: str
    synced: int
    created: int
    updated: int
    outreach_ready: int
    on_hold: int
    restricted: int
    quarantined: int
    skipped: int
    retries: int
    total_balance_usd: str


class VeritusHandoff(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    adapter: Literal["veritus"] = "veritus"
    channel: str
    digest: Digest | None
    items: list[WorkItem]


# --------------------------------------------------------------------------- adapter

def readiness_flags(rec: Account) -> list[Flag]:
    """Pre-outreach checks mirroring the compliance categories Veritus enforces at call time."""
    flags: list[Flag] = []
    if rec.attorney_represented:
        flags.append(Flag(code="ATTORNEY_REPRESENTED", severity="error", queue="compliance",
                          message="borrower is represented by counsel; FDCPA requires contacting the attorney, "
                                  "exclude from AI outreach"))
    if rec.dispute_open:
        flags.append(Flag(code="DISPUTE_OPEN", severity="error", queue="compliance",
                          message="open dispute; pause collection until validation/verification is sent"))
    if rec.bankruptcy_chapter:
        flags.append(Flag(code="BANKRUPTCY_STAY", severity="error", queue="compliance",
                          message=f"Chapter {rec.bankruptcy_chapter} bankruptcy on file; automatic stay, "
                                  "no collection contact"))
    if rec.sms_opt_out:
        flags.append(Flag(code="SMS_OPT_OUT", severity="warning", queue="consent",
                          message="legacy SMS opt-out; record via PUT /customers/{id}/consents/sms "
                                  "(opted-out) before any SMS campaign"))
    area_state = AREA_CODE_STATE.get(rec.primary_phone[2:5])
    if area_state and STATE_TZ.get(area_state) != STATE_TZ.get(rec.state):
        flags.append(Flag(code="CALL_WINDOW_AMBIGUOUS", severity="warning", queue="dialer_config",
                          message=f"phone area code is {area_state} ({STATE_TZ[area_state]}) but address is "
                                  f"{rec.state} ({STATE_TZ.get(rec.state, '?')}); confirm time zone so calls "
                                  "stay inside respectful hours in both"))
    return flags


def _outreach(flags: list[Flag]) -> Literal["ready", "hold", "restricted"]:
    if any(f.queue == "compliance" for f in flags):
        return "hold"
    return "restricted" if flags else "ready"


class VeritusAdapter(Adapter):
    InputModel = Account
    HandoffModel = VeritusHandoff
    note_priority = ["city_state_zip", "total_balance", "primary_phone", "zip", "state", "bankruptcy_chapter",
                     "dispute_open", "attorney_represented", "product_type", "external_id", "ssn_last4",
                     "first_delinquency_date", "charge_off_date", "dob", "email", "original_creditor", "name"]

    def __init__(self, name, root):
        super().__init__(name, root)
        self._customers: dict[str, dict[str, Any]] = {}  # mock server state: externalId -> Customer

    def raw_label(self, raw: dict[str, Any], index: int) -> str:
        for k in ("account_number", "Acct #", "external_id"):
            if raw.get(k):
                return str(raw[k]).strip()
        return f"row {index + 1}"

    def record_id(self, rec: Account) -> str:
        return rec.external_id

    def describe(self, rec: Account) -> str:
        return f"{rec.first_name} {rec.last_name} · {rec.product_type} · {rec.state} · ${rec.total_balance:,.2f}"

    # ---- map: Account -> Veritus CreateCustomerRequest / UpdateCustomerRequest -----------------
    def _customer_body(self, rec: Account) -> dict[str, Any]:
        address = {"line1": rec.line1, "city": rec.city, "state": rec.state, "zip": rec.zip}
        if rec.line2:
            address["line2"] = rec.line2
        collections: dict[str, Any] = {
            "totalBalance": float(rec.total_balance),
            "originalCreditor": rec.original_creditor,
            "productType": rec.product_type,
        }
        if rec.principal_balance is not None:
            collections["principalBalance"] = float(rec.principal_balance)
        if rec.interest_balance is not None:
            collections["accruedInterestAmount"] = float(rec.interest_balance)
        if rec.charge_off_date:
            collections["chargeOffDate"] = rec.charge_off_date.isoformat()
        if rec.first_delinquency_date:
            collections["firstDelinquencyDate"] = rec.first_delinquency_date.isoformat()
        if rec.fees_balance is not None:
            # No first-class "fees" field in the public schema; carried in extensions (configuration-dependent).
            collections["extensions"] = {"legacyFeesBalance": float(rec.fees_balance)}
        body: dict[str, Any] = {
            "firstName": rec.first_name,
            "lastName": rec.last_name,
            "email": rec.email,
            "primaryPhone": rec.primary_phone,
            "address": address,
            "ssnLastFour": rec.ssn_last4,
            "dateOfBirth": rec.dob.isoformat(),
            "collections": collections,
        }
        if rec.middle_name:
            body["middleName"] = rec.middle_name
        if rec.secondary_phone:
            body["secondaryPhone"] = rec.secondary_phone
        return body

    def to_platform(self, rec: Account, action: str) -> tuple[str, str, Any]:
        body = self._customer_body(rec)
        if action == "create":
            return "POST", "/v1/customers", {"externalId": rec.external_id, **body}
        # UpdateCustomerRequest has no externalId; the path addresses the customer by ext-{externalId}.
        return "PATCH", f"/v1/customers/ext-{quote(rec.external_id, safe='')}", body

    # ---- mock of Veritus's server-side behavior -----------------------------------------------
    @staticmethod
    def _error(status: int, message: str, code: str, body: Any) -> tuple[int, Any]:
        return status, {"requestId": str(uuid.uuid5(uuid.NAMESPACE_URL, f"err:{sha256_of(body)}")),
                        "success": False, "publicFacingMessage": message, "internalErrorCode": code, "context": {}}

    def platform_handler(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        request_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"req:{method}:{path}:{sha256_of(body)}"))
        if method == "POST" and path == "/v1/customers":
            missing = [f for f in ("externalId", "firstName", "lastName", "email", "primaryPhone") if not body.get(f)]
            if not body.get("address", {}).get("zip"):
                missing.append("address.zip")
            if body.get("collections") and not (body.get("ssnLastFour") and body.get("dateOfBirth")):
                missing.append("ssnLastFour/dateOfBirth (required with collections)")
            if missing:
                return self._error(422, f"Validation error: missing {', '.join(missing)}", "validation-error", body)
            ext = body["externalId"]
            if ext in self._customers:
                return self._error(409, f"A customer with external ID '{ext}' already exists.",
                                   "customer-already-exists", body)
            customer = {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"veritus:{ext}")), **body, "active": True,
                        "address": {**body["address"], "country": "US"}, "createdAt": "2026-12-10T09:00:00Z"}
            self._customers[ext] = customer
            return 200, {"requestId": request_id, "success": True, "data": customer}
        if method == "PATCH" and path.startswith("/v1/customers/ext-"):
            ext = path.removeprefix("/v1/customers/ext-")
            # Mock state lives for one run; the ledger only sends PATCH for customers created on an earlier run,
            # so treat unknown ids as existing here (the real API would 404 with `customer-not-found`).
            existing = self._customers.get(ext) or {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"veritus:{ext}")),
                                                    "externalId": ext, "active": True,
                                                    "createdAt": "2026-12-10T09:00:00Z"}
            customer = {**existing, **body, "address": {**body["address"], "country": "US"}}
            self._customers[ext] = customer
            return 200, {"requestId": request_id, "success": True, "data": customer}
        return self._error(404, "Not found", "route-not-found", body)

    # ---- response handling ------------------------------------------------------------------------
    def summarize_response(self, rec: Account, response: Any) -> str:
        cid = response["data"]["id"][:8]
        flags = readiness_flags(rec)
        state = _outreach(flags)
        head = f"customer {cid}… (ext-{rec.external_id})"
        if not flags:
            return f"{head} [green]OUTREACH_READY[/]"
        color = "red" if state == "hold" else "yellow"
        return f"{head} [{color}]⚑ {', '.join(f.code for f in flags)} → {state}[/]"

    def build_handoff(self, synced: list[tuple[Account, str, Any]], stats: dict[str, Any]) -> VeritusHandoff:
        items: list[WorkItem] = []
        ready = hold = restricted = 0
        total = Decimal("0.00")
        for rec, action, response in synced:
            total += rec.total_balance
            flags = readiness_flags(rec)
            state = _outreach(flags)
            if state == "ready":
                ready += 1
                continue
            hold += state == "hold"
            restricted += state == "restricted"
            items.append(WorkItem(
                id=f"item:{rec.external_id}:{sha256_of(rec.model_dump(mode='json'))[:10]}",
                account=f"…{rec.external_id[-4:]}",
                action=action,  # type: ignore[arg-type]
                borrower=f"{rec.first_name[0]}.{rec.last_name[0]}.",
                state=rec.state,
                product_type=rec.product_type,
                total_balance_usd=f"{rec.total_balance:.2f}",
                veritus_customer_id=response.get("data", {}).get("id"),
                outreach=state,  # type: ignore[arg-type]
                flags=flags,
            ))
        digest = Digest(
            run_id=stats["run_id"], customer=self.config.customer, synced=stats["synced"],
            created=stats["created"], updated=stats["updated"], outreach_ready=ready, on_hold=hold,
            restricted=restricted, quarantined=stats["quarantined"], skipped=stats["skipped"],
            retries=stats["retries"], total_balance_usd=f"{total:.2f}",
        ) if synced else None
        return VeritusHandoff(channel=self.config.downstream.target, digest=digest, items=items)


ADAPTER = VeritusAdapter
