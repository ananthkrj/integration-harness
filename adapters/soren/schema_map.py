"""Soren adapter: a law firm's legacy time-and-billing export -> LEDES 1998B pre-bill lines for a Soren-built
pre-bill review workflow (OCG / approved-rate / UTBMS checks) -> Clio Manage tasks for the billing team.

Soren is a services firm and publishes no API. Their public write-ups describe a billing-review agent that checks
pre-bills against outside counsel guidelines (OCGs), approved rates and UTBMS codes and "works inside Clio", so the
platform here is an illustrative in-tenant review endpoint whose request body uses real LEDES 1998B field names and
the ABA UTBMS Litigation code set. The downstream payloads follow Clio Manage API v4 `POST /api/v4/tasks.json`.

All data is synthetic: the firm, its clients, timekeepers, matters, vendors and IDs are invented.
"""

from __future__ import annotations

import calendar
import re
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationInfo, field_validator, model_validator

from core.adapter import Adapter
from core.idempotency import sha256_of
from core.normalize import (
    clean_str, is_nullish, normalize_us_phone, note, parse_date, parse_money, remap_keys,
)

# --------------------------------------------------------------------------- reference data

KEY_ALIASES = {
    **dict.fromkeys(["entry", "entry_no", "entry_number", "time_entry_id", "time_entry"], "entry_id"),
    **dict.fromkeys(["matter", "matter_no", "matter_number", "client_matter_no", "matter_id"], "client_matter"),
    **dict.fromkeys(["date", "date_worked", "entry_date", "service_date"], "work_date"),
    **dict.fromkeys(["tkpr", "tk", "timekeeper", "tk_id", "attorney"], "timekeeper_id"),
    **dict.fromkeys(["hrs", "hours", "qty", "quantity"], "units"),
    **dict.fromkeys(["rate", "unit_price", "hourly_rate"], "unit_cost"),
    **dict.fromkeys(["amount", "amt", "total", "extended_amount"], "line_total"),
    **dict.fromkeys(["adj", "discount"], "adjustment"),
    **dict.fromkeys(["narrative", "desc", "memo"], "description"),
    **dict.fromkeys(["type", "fee_exp", "kind"], "entry_type"),
    **dict.fromkeys(["task"], "task_code"),
    **dict.fromkeys(["activity"], "activity_code"),
    **dict.fromkeys(["expense", "exp_code"], "expense_code"),
    **dict.fromkeys(["vendor_name", "payee"], "vendor"),
    **dict.fromkeys(["vendor_tel", "payee_phone"], "vendor_phone"),
}

# ABA UTBMS Litigation Code Set: task (phase) codes, activity codes, expense codes.
UTBMS_TASK = {
    "L110", "L120", "L130", "L140", "L150", "L160", "L190",
    "L210", "L220", "L230", "L240", "L250", "L260", "L290",
    "L310", "L320", "L330", "L340", "L350", "L390",
    "L410", "L420", "L430", "L440", "L450", "L460", "L470",
    "L510", "L520", "L530",
}
UTBMS_ACTIVITY = {f"A{n}" for n in range(101, 112)}
UTBMS_EXPENSE = {f"E{n}" for n in range(101, 125)}

LAW_FIRM_ID = "SYNTH-BLL-0001"  # LEDES LAW_FIRM_ID is usually the firm's tax ID; synthetic here
PREBILL_START, PREBILL_END = date(2026, 11, 1), date(2026, 11, 30)
REVIEW_DUE = date(2026, 12, 18)  # pre-bills must be approved before the December invoice run

# LEDES TIMEKEEPER_CLASSIFICATION: PT partner, AS associate, OC of counsel, LA legal assistant/paralegal.
Classification = Literal["PT", "AS", "OC", "LA", "OT"]


class Timekeeper(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    first: str
    middle: str
    last: str
    classification: Classification

    @property
    def initials(self) -> str:
        return f"{self.first[0]}{self.middle[:1]}{self.last[0]}"

    @property
    def ledes_name(self) -> str:
        return f"{self.last}, {self.first}" + (f" {self.middle}." if self.middle else "")


ROSTER = {tk.id: tk for tk in [
    Timekeeper(id="TK-0107", first="Dana", middle="R", last="Whitlock", classification="PT"),
    Timekeeper(id="TK-0214", first="Priya", middle="N", last="Vance", classification="AS"),
    Timekeeper(id="TK-0388", first="Tomas", middle="P", last="Ekberg", classification="AS"),
    Timekeeper(id="TK-0452", first="Lena", middle="M", last="Ostrowski", classification="LA"),
]}
_BY_INITIALS = {tk.initials: tk.id for tk in ROSTER.values()}

# Client OCG profiles (what Soren's review agent reads out of each client's guidelines).
OCG: dict[str, dict[str, Any]] = {
    "10482": {"client": "Granite Harbor Casualty Co.",
              "rates": {"PT": Decimal("650"), "AS": Decimal("425"), "LA": Decimal("195")},
              "nonreimbursable": {"E111": "OCG §6.2: meals and entertainment are not reimbursable"}},
    "10517": {"client": "Pellucid Freight Lines, Inc.",
              "rates": {"PT": Decimal("750"), "AS": Decimal("475"), "LA": Decimal("225")},
              "nonreimbursable": {}},
    "10533": {"client": "Marrowfield Health Partners",
              "rates": {"PT": Decimal("700"), "AS": Decimal("450"), "LA": Decimal("210")},
              "nonreimbursable": {}},
}

# Matters already migrated into Clio Manage on day 1 (firm matter number -> Clio matter id).
CLIO_MATTERS = {
    "10482-0007": 1402857731,
    "10482-0011": 1402857745,
    "10517-0002": 1402861120,
    "10533-0004": 1402863398,
}

CLERICAL = re.compile(r"(?i)\b(organi[sz]e|scan(?:ned|ning)?|calendar(?:ed|ing)?|photocop\w*|bates|file[- ]stamp)\b")
SMART = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-"})
PLAIN_NUMBER = re.compile(r"^\d+(\.\d+)?$")


def _code(v: Any) -> str | None:
    s = clean_str(v)
    return re.sub(r"[^A-Z0-9]", "", s.upper()) if s else None


def resolve_timekeeper(v: Any) -> str:
    """'TK-0214' / 'tk 214' / 'PNV' / 'Vance, Priya' / 'Priya Vance' -> 'TK-0214'."""
    s = clean_str(v)
    if s is None:
        raise ValueError("timekeeper is missing")
    up = s.upper()
    if m := re.fullmatch(r"TK[\s\-]?0*(\d{1,4})", up):
        tk_id = f"TK-{int(m.group(1)):04d}"
        if tk_id in ROSTER:
            return tk_id
        raise ValueError(f"timekeeper {s!r} is not on the firm roster")
    if up in _BY_INITIALS:
        return _BY_INITIALS[up]
    tokens = set(re.findall(r"[A-Z]+", up))
    for tk in ROSTER.values():
        if {tk.first.upper(), tk.last.upper()} <= tokens:
            return tk.id
    raise ValueError(f"timekeeper {s!r} is not on the firm roster")


def parse_hours(v: Any) -> Decimal:
    """'1:30' -> 1.5, '90 min' -> 1.5, '.5' -> 0.5, 2.3 -> 2.3 (Decimal, 2 dp)."""
    if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        return Decimal(str(v)).quantize(Decimal("0.01"))
    s = clean_str(v)
    if s is None:
        raise ValueError("units are missing")
    s = s.lower()
    if m := re.fullmatch(r"(\d+):([0-5]\d)", s):
        out = Decimal(m.group(1)) + Decimal(m.group(2)) / 60
    elif m := re.fullmatch(r"(\d+)\s*(?:m|min|mins|minutes)", s):
        out = Decimal(m.group(1)) / 60
    elif m := re.fullmatch(r"(\d*\.?\d+)\s*(?:h|hr|hrs|hours)?", s):
        out = Decimal(m.group(1))
    else:
        raise ValueError(f"unparseable units {v!r}")
    return out.quantize(Decimal("0.01"))


def parse_work_date(v: Any) -> date:
    try:
        return parse_date(v)
    except ValueError:
        s = clean_str(v) or ""
        m = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", s) or None
        iso = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
        y, mo, d = ((int(m[3]), int(m[1]), int(m[2])) if m else
                    (int(iso[1]), int(iso[2]), int(iso[3])) if iso else (0, 0, 0))
        if 1 <= mo <= 12 and d > calendar.monthrange(y, mo)[1]:
            raise ValueError(f"{s!r} is not a calendar date ({calendar.month_name[mo]} has "
                             f"{calendar.monthrange(y, mo)[1]} days)") from None
        raise


# --------------------------------------------------------------------------- normalized model

class PrebillEntry(BaseModel):
    """One unbilled time or expense entry, normalized from any export layout."""

    model_config = ConfigDict(extra="ignore")

    entry_id: str
    client_matter: str
    work_date: date
    entry_type: Literal["fee", "expense"]
    timekeeper_id: str
    units: Decimal
    unit_cost: Decimal
    adjustment: Decimal = Decimal("0.00")
    line_total: Decimal | None = None
    task_code: str | None = None
    activity_code: str | None = None
    expense_code: str | None = None
    description: str
    vendor: str | None = None
    vendor_phone: str | None = None

    @property
    def client_id(self) -> str:
        return self.client_matter.split("-")[0]

    @property
    def timekeeper(self) -> Timekeeper:
        return ROSTER[self.timekeeper_id]

    @property
    def utbms(self) -> str:
        return "/".join(c for c in (self.task_code, self.activity_code, self.expense_code) if c)

    @property
    def total(self) -> Decimal:
        assert self.line_total is not None
        return self.line_total

    # -- shape ----------------------------------------------------------------
    @model_validator(mode="before")
    @classmethod
    def _shape(cls, raw: Any, info: ValidationInfo) -> Any:
        if not isinstance(raw, dict):
            raise ValueError("record must be an object")
        data = remap_keys(raw, KEY_ALIASES)
        if "utbms" in data:  # legacy layout packs task/activity (or expense) codes into one column
            packed = data.pop("utbms")
            tokens = [t for t in re.split(r"[\s/,;|]+", str(packed or "")) if t and not is_nullish(t)]
            slots = {"L": "task_code", "A": "activity_code", "E": "expense_code"}
            for t in tokens:
                slot = slots.get(t.strip()[:1].upper(), "task_code")
                if slot in data and not is_nullish(data[slot]):
                    raise ValueError(f"UTBMS column {packed!r} has two {slot.replace('_', ' ')}s")
                data[slot] = _code(t)
            note(info, "utbms", packed, " · ".join(f"{k.split('_')[0]}={_code(data[k])}"
                                                   for k in ("task_code", "activity_code", "expense_code")
                                                   if k in data))
        if is_nullish(data.get("entry_type")):
            data["entry_type"] = "expense" if not is_nullish(data.get("expense_code")) else "fee"
        return data

    # -- identifiers ------------------------------------------------------------
    @field_validator("entry_id", mode="before")
    @classmethod
    def _entry(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("entry id is missing")
        digits = re.sub(r"\D", "", s)
        if len(digits) != 5:
            raise ValueError(f"entry id {s!r} is not TE-#####")
        out = f"TE-{digits}"
        note(info, "entry_id", v, out)
        return out

    @field_validator("client_matter", mode="before")
    @classmethod
    def _matter(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v)
        m = re.fullmatch(r"(\d{5})\s*[-./:]\s*(\d{1,4})", s or "")
        if not m:
            raise ValueError(f"matter number {v!r} is not client-matter (#####-####)")
        out = f"{m[1]}-{int(m[2]):04d}"
        if m[1] not in OCG:
            raise ValueError(f"client {m[1]} has no engagement / OCG profile on file")
        note(info, "client_matter", v, out)
        return out

    @field_validator("timekeeper_id", mode="before")
    @classmethod
    def _tk(cls, v: Any, info: ValidationInfo) -> str:
        out = resolve_timekeeper(v)
        tk = ROSTER[out]
        if str(v).strip() != out:
            note(info, "timekeeper_id", v, f"{out} ({tk.ledes_name} · {tk.classification})")
        return out

    # -- dates / type -------------------------------------------------------------
    @field_validator("work_date", mode="before")
    @classmethod
    def _date(cls, v: Any, info: ValidationInfo) -> date:
        d = parse_work_date(v)
        note(info, "work_date", v, d.isoformat())
        return d

    @field_validator("entry_type", mode="before")
    @classmethod
    def _type(cls, v: Any, info: ValidationInfo) -> str:
        s = (clean_str(v) or "").lower()
        out = {"f": "fee", "fee": "fee", "t": "fee", "time": "fee", "fees": "fee",
               "e": "expense", "exp": "expense", "expense": "expense", "cost": "expense",
               "disbursement": "expense"}.get(s)
        if out is None:
            raise ValueError(f"entry type {v!r} is neither fee nor expense")
        if s != out:
            note(info, "entry_type", v, out)
        return out

    # -- amounts ------------------------------------------------------------------
    @field_validator("units", mode="before")
    @classmethod
    def _units(cls, v: Any, info: ValidationInfo) -> Decimal:
        out = parse_hours(v)
        if isinstance(v, str) and not PLAIN_NUMBER.match(v.strip()):
            note(info, "units", v, f"{out} h")
        return out

    @field_validator("unit_cost", "line_total", "adjustment", mode="before")
    @classmethod
    def _money(cls, v: Any, info: ValidationInfo) -> Decimal | None:
        if is_nullish(v):
            if info.field_name == "unit_cost":
                raise ValueError("rate is missing")
            return Decimal("0.00") if info.field_name == "adjustment" else None
        out = parse_money(v)
        if isinstance(v, str) and not PLAIN_NUMBER.match(v.strip()):
            note(info, info.field_name, v, f"{out}")
        return out

    # -- UTBMS codes --------------------------------------------------------------
    @field_validator("task_code", "activity_code", "expense_code", mode="before")
    @classmethod
    def _utbms(cls, v: Any, info: ValidationInfo) -> str | None:
        c = _code(v)
        if c is None:
            return None
        valid, label = {"task_code": (UTBMS_TASK, "Litigation task code set (L110–L530)"),
                        "activity_code": (UTBMS_ACTIVITY, "activity code set (A101–A111)"),
                        "expense_code": (UTBMS_EXPENSE, "expense code set (E101–E124)")}[info.field_name]
        if c not in valid:
            raise ValueError(f"{c} is not in the UTBMS {label}")
        note(info, info.field_name, v, c)
        return c

    # -- text ----------------------------------------------------------------------
    @field_validator("description", mode="before")
    @classmethod
    def _desc(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("narrative is missing (OCGs reject undescribed time)")
        out = s.translate(SMART)
        note(info, "description", v, out)
        return out

    @field_validator("vendor", mode="before")
    @classmethod
    def _vendor(cls, v: Any) -> str | None:
        return clean_str(v)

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

    # -- cross-field rules ----------------------------------------------------------
    @model_validator(mode="after")
    def _rules(self, info: ValidationInfo) -> "PrebillEntry":
        if not PREBILL_START <= self.work_date <= PREBILL_END:
            raise ValueError(f"work date {self.work_date} is outside the pre-bill period "
                             f"{PREBILL_START}..{PREBILL_END}")
        if self.entry_type == "fee":
            if not (self.task_code and self.activity_code):
                raise ValueError("fee entries need a UTBMS task code and activity code")
            if self.expense_code:
                raise ValueError("fee entry carries an expense code")
            if not Decimal("0") < self.units <= Decimal("24"):
                raise ValueError(f"{self.units} h is not a possible day's work")
        elif not self.expense_code:
            raise ValueError("expense entries need a UTBMS expense code")
        # LEDES 1998B arithmetic: LINE_ITEM_TOTAL = NUMBER_OF_UNITS x UNIT_COST + ADJUSTMENT_AMOUNT
        expected = (self.units * self.unit_cost + self.adjustment).quantize(Decimal("0.01"))
        if self.line_total is None:
            self.line_total = expected
            note(info, "line_total", None, f"{expected} (computed)")
        elif abs(self.line_total - expected) > Decimal("0.01"):
            raise ValueError(
                f"LEDES line total ${self.line_total:,.2f} ≠ {self.units.normalize()} × ${self.unit_cost:,.2f}"
                f" + ${self.adjustment:,.2f} = ${expected:,.2f}; refusing to guess which field is wrong")
        return self


# --------------------------------------------------------------------------- downstream handoff contract

FlagCode = Literal["RATE_ABOVE_APPROVED", "BLOCK_BILLING", "BILLING_INCREMENT", "CLERICAL_TASK",
                   "EXPENSE_NOT_REIMBURSABLE", "MATTER_NOT_IN_CLIO", "NO_OCG_ON_FILE"]
Queue = Literal["rate_review", "narrative_edit", "timekeeper_followup", "write_off", "matter_setup"]


class Flag(BaseModel):
    code: FlagCode
    severity: Literal["warning", "error"]
    queue: Queue
    message: str


class WorkItem(BaseModel):
    """A pre-bill line Soren's review accepted but a billing reviewer must resolve before invoicing."""
    id: str
    entry_id: str
    action: Literal["create", "update"]
    matter: str
    clio_matter_id: int | None
    client: str
    timekeeper: str
    work_date: date
    utbms: str
    line_total_usd: str
    suggested_adjustment_usd: str
    review_ref: str
    due_date: date
    flags: list[Flag]


class Digest(BaseModel):
    run_id: str
    customer: str
    period: str
    synced: int
    created: int
    updated: int
    clean: int
    needs_review: int
    quarantined: int
    skipped: int
    retries: int
    total_billed_usd: str
    suggested_adjustments_usd: str


class SorenHandoff(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    adapter: Literal["soren"] = "soren"
    channel: str
    billing_user_id: int
    digest: Digest | None
    items: list[WorkItem]


# --------------------------------------------------------------------------- adapter

CLIO_BILLING_USER_ID = 3459120  # synthetic Clio user id of the firm's billing coordinator
ENDPOINT = "/v1/prebill-lines"


class SorenAdapter(Adapter):
    InputModel = PrebillEntry
    HandoffModel = SorenHandoff
    note_priority = ["units", "utbms", "timekeeper_id", "adjustment", "client_matter", "description",
                     "work_date", "vendor_phone", "expense_code", "line_total", "unit_cost", "task_code",
                     "activity_code", "entry_type", "entry_id"]

    def raw_label(self, raw: dict[str, Any], index: int) -> str:
        v = remap_keys(raw, KEY_ALIASES).get("entry_id")
        digits = re.sub(r"\D", "", str(v or ""))
        return f"TE-{digits}" if len(digits) == 5 else super().raw_label(raw, index)

    def record_id(self, rec: PrebillEntry) -> str:
        return rec.entry_id

    def describe(self, rec: PrebillEntry) -> str:
        qty = f"{rec.units.normalize()} h" if rec.entry_type == "fee" else "expense"
        return (f"{rec.client_matter} · {rec.timekeeper.initials} ({rec.timekeeper.classification}) · "
                f"{rec.utbms} · {qty} ${rec.total:,.2f}")

    # ---- map: PrebillEntry -> LEDES 1998B line for the pre-bill review endpoint ------------------
    def to_platform(self, rec: PrebillEntry, action: str) -> tuple[str, str, Any]:
        tk = rec.timekeeper
        line = {
            "LAW_FIRM_ID": LAW_FIRM_ID,
            "CLIENT_ID": rec.client_id,
            "LAW_FIRM_MATTER_ID": rec.client_matter,
            "LINE_ITEM_NUMBER": rec.entry_id,
            "EXP/FEE/INV_ADJ_TYPE": "F" if rec.entry_type == "fee" else "E",
            "LINE_ITEM_NUMBER_OF_UNITS": str(rec.units),
            "LINE_ITEM_ADJUSTMENT_AMOUNT": str(rec.adjustment),
            "LINE_ITEM_TOTAL": str(rec.total),
            "LINE_ITEM_DATE": rec.work_date.strftime("%Y%m%d"),
            "LINE_ITEM_TASK_CODE": rec.task_code or "",
            "LINE_ITEM_EXPENSE_CODE": rec.expense_code or "",
            "LINE_ITEM_ACTIVITY_CODE": rec.activity_code or "",
            "TIMEKEEPER_ID": tk.id,
            "LINE_ITEM_DESCRIPTION": rec.description,
            "LINE_ITEM_UNIT_COST": str(rec.unit_cost),
            "TIMEKEEPER_NAME": tk.ledes_name,
            "TIMEKEEPER_CLASSIFICATION": tk.classification,
        }
        body = {
            "format": "LEDES1998B",
            "billing_period": {"start": PREBILL_START.isoformat(), "end": PREBILL_END.isoformat()},
            "clio_matter_id": CLIO_MATTERS.get(rec.client_matter),
            "line": line,
            **({"vendor": {"name": rec.vendor, "phone": rec.vendor_phone}} if rec.vendor else {}),
        }
        if action == "create":
            return "POST", ENDPOINT, body
        return "PUT", f"{ENDPOINT}/{rec.entry_id}", body

    # ---- mock of the Soren-built pre-bill review agent (OCG rule engine) ---------------------------
    def platform_handler(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        if not ((method == "POST" and path == ENDPOINT) or
                (method == "PUT" and re.fullmatch(rf"{ENDPOINT}/TE-\d{{5}}", path))):
            return 404, {"error": {"type": "not_found", "message": f"no route {method} {path}"}}
        line = (body or {}).get("line") or {}
        required = ["LAW_FIRM_ID", "CLIENT_ID", "LAW_FIRM_MATTER_ID", "LINE_ITEM_NUMBER", "EXP/FEE/INV_ADJ_TYPE",
                    "LINE_ITEM_NUMBER_OF_UNITS", "LINE_ITEM_TOTAL", "LINE_ITEM_DATE", "TIMEKEEPER_ID",
                    "LINE_ITEM_UNIT_COST", "TIMEKEEPER_CLASSIFICATION"]
        missing = [f for f in required if line.get(f) in (None, "")]
        if missing:
            return 422, {"error": {"type": "invalid_ledes", "message": f"missing {', '.join(missing)}"}}

        findings: list[dict[str, Any]] = []
        adj = Decimal("0.00")
        units, cost = Decimal(line["LINE_ITEM_NUMBER_OF_UNITS"]), Decimal(line["LINE_ITEM_UNIT_COST"])
        total = Decimal(line["LINE_ITEM_TOTAL"])
        is_fee = line["EXP/FEE/INV_ADJ_TYPE"] == "F"
        cls_, desc = line["TIMEKEEPER_CLASSIFICATION"], line.get("LINE_ITEM_DESCRIPTION", "")
        ocg = OCG.get(line["CLIENT_ID"])

        def find(code: str, severity: str, queue: str, msg: str, amount: Decimal = Decimal("0.00")) -> None:
            nonlocal adj
            adj += amount
            findings.append({"rule": code, "severity": severity, "queue": queue, "message": msg,
                             "suggested_adjustment": str(amount)})

        if body.get("clio_matter_id") is None:
            find("MATTER_NOT_IN_CLIO", "error", "matter_setup",
                 f"matter {line['LAW_FIRM_MATTER_ID']} has no Clio matter; open it (conflicts cleared) before "
                 "time can post")
        if ocg is None:
            find("NO_OCG_ON_FILE", "warning", "rate_review", f"no OCG profile for client {line['CLIENT_ID']}")
        elif is_fee:
            approved = ocg["rates"].get(cls_)
            if approved is not None and cost > approved:
                find("RATE_ABOVE_APPROVED", "error", "rate_review",
                     f"{cls_} billed at ${cost:,.2f}/h; {ocg['client']} approved ${approved:,.2f}/h "
                     f"→ write down ${(cost - approved) * units:,.2f}", -(cost - approved) * units)
        if is_fee and (n_tasks := len([c for c in desc.split(";") if c.strip()])) >= 3:
            find("BLOCK_BILLING", "warning", "narrative_edit",
                 f"{n_tasks} tasks under one {units.normalize()} h entry; OCG requires per-task "
                 "time, split before invoicing")
        if is_fee and (units * 10) % 1:
            find("BILLING_INCREMENT", "warning", "timekeeper_followup",
                 f"{units.normalize()} h is not in 0.1 h increments; confirm actual time with timekeeper")
        if is_fee and cls_ == "LA" and (m := CLERICAL.search(desc)):
            find("CLERICAL_TASK", "error", "write_off",
                 f"paralegal time for clerical work ('{m.group(0).lower()}') is non-billable overhead under OCG",
                 -total)
        if not is_fee and ocg and (why := ocg["nonreimbursable"].get(line.get("LINE_ITEM_EXPENSE_CODE"))):
            find("EXPENSE_NOT_REIMBURSABLE", "error", "write_off",
                 f"{line['LINE_ITEM_EXPENSE_CODE']}: {why}", -total)

        adj = max(adj, -total).quantize(Decimal("0.01"))  # never suggest writing off more than the line
        update = method == "PUT"
        return (200 if update else 201), {
            "id": f"pbl_{sha256_of({'line': line['LINE_ITEM_NUMBER']})[:12]}",
            "line_item_number": line["LINE_ITEM_NUMBER"],
            "version": 2 if update else 1,
            "review": {"status": "needs_review" if findings else "clean", "findings": findings,
                       "suggested_adjustment_total": str(adj)},
        }

    # ---- response handling ----------------------------------------------------------------
    @staticmethod
    def _review(response: Any) -> tuple[str | None, str, list[dict[str, Any]], Decimal]:
        r = (response or {}).get("review") or {}
        return (response or {}).get("id"), r.get("status", "unknown"), r.get("findings", []), \
            Decimal(r.get("suggested_adjustment_total", "0"))

    def summarize_response(self, rec: PrebillEntry, response: Any) -> str:
        ref, status, findings, adj = self._review(response)
        if findings:
            codes = ", ".join(f["rule"] for f in findings)
            money = f" [dim](suggest {'-' if adj < 0 else ''}${abs(adj):,.2f})[/]" if adj else ""
            return f"{ref} [yellow]⚑ {codes}[/]{money}"
        return f"{ref} [green]CLEAN[/]"

    def build_handoff(self, synced: list[tuple[PrebillEntry, str, Any]], stats: dict[str, Any]) -> SorenHandoff:
        items: list[WorkItem] = []
        clean = 0
        total = adjustments = Decimal("0.00")
        for rec, action, response in synced:
            total += rec.total
            ref, status, findings, adj = self._review(response)
            clean += status == "clean"
            adjustments += adj
            if not findings:
                continue
            tk = rec.timekeeper
            items.append(WorkItem(
                id=f"item:{rec.entry_id}:{sha256_of(rec.model_dump(mode='json'))[:10]}",
                entry_id=rec.entry_id,
                action=action,  # type: ignore[arg-type]
                matter=rec.client_matter,
                clio_matter_id=CLIO_MATTERS.get(rec.client_matter),
                client=OCG[rec.client_id]["client"],
                timekeeper=f"{tk.initials} ({tk.classification})",
                work_date=rec.work_date,
                utbms=rec.utbms,
                line_total_usd=f"{rec.total:.2f}",
                suggested_adjustment_usd=f"{adj:.2f}",
                review_ref=ref or "n/a",
                due_date=REVIEW_DUE,
                flags=[Flag(code=f["rule"], severity=f["severity"], queue=f["queue"], message=f["message"])
                       for f in findings],
            ))
        digest = Digest(
            run_id=stats["run_id"], customer=self.config.customer,
            period=f"{PREBILL_START:%b %Y}", synced=stats["synced"], created=stats["created"],
            updated=stats["updated"], clean=clean, needs_review=len(items), quarantined=stats["quarantined"],
            skipped=stats["skipped"], retries=stats["retries"], total_billed_usd=f"{total:.2f}",
            suggested_adjustments_usd=f"{adjustments:.2f}",
        ) if synced else None
        return SorenHandoff(channel=self.config.downstream.target, billing_user_id=CLIO_BILLING_USER_ID,
                            digest=digest, items=items)


ADAPTER = SorenAdapter
