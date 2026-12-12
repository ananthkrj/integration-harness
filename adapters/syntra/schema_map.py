"""Syntra adapter: a multi-site ophthalmology group's legacy EHR charge export -> Syntra pre-bill chart + claim review
(Green / Suggested / Red) -> Slack work queue for the billing & coding team.

Syntra publishes no API, SDK or data formats. Its site describes an AI that "reads the chart and the claim together",
checks "CPT, ICD-10, and modifiers", "payer-specific rules, laterality, global periods, and encounter history",
finds missed revenue, marks clean encounters "ready to submit" and sends Suggested/Red ones to the billing/coding team.
The review endpoint below is therefore illustrative, built on that vocabulary. The rules use real ophthalmology
coding conventions (ICD-10-CM laterality characters, RT/LT modifiers, CMS global periods, J-code billing units).

All data is synthetic: the practice, patients, providers (Luhn-valid but invented NPIs) and phone numbers are made
up. Chargemaster amounts are the fictional practice's own and illustrative.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from core.adapter import Adapter
from core.idempotency import sha256_of
from core.normalize import (
    clean_str, is_nullish, normalize_us_phone, note, parse_date, parse_money, remap_keys, split_list,
    split_person_name,
)

# --------------------------------------------------------------------------- reference data

KEY_ALIASES = {
    **dict.fromkeys(["enc", "enc_id", "enc_no", "encounter", "visit_id", "visit_no"], "encounter_id"),
    **dict.fromkeys(["chart", "chart_no", "chart_number", "patient_id", "acct"], "mrn"),
    **dict.fromkeys(["patient", "pt_name", "name"], "patient_name"),
    **dict.fromkeys(["birth_date", "date_of_birth", "birthdate"], "dob"),
    **dict.fromkeys(["phone_number", "home_phone", "cell", "pt_phone"], "phone"),
    **dict.fromkeys(["ins", "ins_plan", "insurance", "primary_ins", "payer_name"], "payer"),
    **dict.fromkeys(["dos", "service_date", "visit_date"], "date_of_service"),
    **dict.fromkeys(["pos", "place", "place_of_svc"], "place_of_service"),
    **dict.fromkeys(["npi", "provider_npi", "rendering", "surgeon_npi"], "rendering_npi"),
    **dict.fromkeys(["eye", "eye_s", "laterality_documented", "chart_eye"], "laterality"),
    **dict.fromkeys(["icd10", "dx", "dx_codes", "diagnosis_codes"], "diagnoses"),
    **dict.fromkeys(["claim_lines", "lines", "procedures"], "charges"),
    **dict.fromkeys(["injectable", "drug", "drug_given", "drug_administered"], "drug_documented"),
    **dict.fromkeys(["last_surg", "last_surgery", "prior_surgery_in_global"], "prior_surgery"),
}

Eye = Literal["right", "left", "both", "none"]
EYE_WORDS = {"od": "right", "r": "right", "rt": "right", "right": "right", "re": "right",
             "os": "left", "l": "left", "lt": "left", "left": "left", "le": "left",
             "ou": "both", "b": "both", "both": "both", "bilateral": "both", "bil": "both",
             "": "none", "none": "none", "na": "none"}

# ICD-10-CM laterality for the ophthalmology codes this practice uses (the laterality character).
ICD_EYE: dict[str, Eye] = {
    "H25.11": "right", "H25.12": "left", "H25.13": "both",
    "H40.1111": "right", "H40.1121": "left", "H40.1131": "both",
    "H35.3211": "right", "H35.3221": "left", "H35.3231": "both",
    "E11.3511": "right", "E11.3512": "left", "E11.3513": "both",
    "H52.11": "right", "H52.12": "left", "H52.13": "both",
}
ICD10 = re.compile(r"^[A-TV-Z][0-9][0-9A-Z](\.[0-9A-Z]{1,4})?$")
CPT_HCPCS = re.compile(r"^(\d{4}[0-9FT]|[A-V]\d{4})$")

# CPT/HCPCS modifiers this practice may legitimately bill (a code-set: anything else is a data error).
MODIFIERS = {"RT", "LT", "50", "24", "25", "57", "59", "79", "XS", "XU", "E1", "E2", "E3", "E4", "GA", "GY",
             "GZ", "JW", "JZ", "KX", "TC", "26", "52", "55", "56"}
# CMS place-of-service codes relevant to an eye practice.
POS = {"11": "Office", "19": "Off-campus outpatient hospital", "22": "On-campus outpatient hospital",
       "24": "Ambulatory surgical center", "31": "Skilled nursing facility", "32": "Nursing facility"}

GLOBAL_DAYS = {"66984": 90, "66982": 90, "66821": 90, "65855": 10, "67028": 0}
EVAL_CODES = re.compile(r"^(992[01][1-5]|9200[2-4]|9201[2-4])$")  # E/M + ophthalmic eye-exam codes
DRUGS = {  # drug -> (HCPCS, mg per billing unit, chargemaster $ per unit)
    "aflibercept": ("J0178", Decimal("1"), Decimal("925.00")),
    "bevacizumab": ("J9035", Decimal("10"), Decimal("72.00")),
    "ranibizumab": ("J2778", Decimal("0.1"), Decimal("178.00")),
}
DRUG_ALIASES = {"eylea": "aflibercept", "avastin": "bevacizumab", "lucentis": "ranibizumab"}


PAYERS = {
    **dict.fromkeys(["medicare", "medicarepartb", "mcr", "medicareb"], ("Medicare Part B", "medicare")),
    **dict.fromkeys(["aetna", "aetnappo", "aetnamedicare"], ("Aetna", "commercial")),
    **dict.fromkeys(["uhc", "unitedhealthcare", "united"], ("UnitedHealthcare", "commercial")),
    **dict.fromkeys(["bcbs", "bluecross", "bcbsppo", "bluecrossblueshield"], ("Blue Cross Blue Shield", "commercial")),
    **dict.fromkeys(["medicaid", "mcd", "statemedicaid"], ("Medicaid", "medicaid")),
    **dict.fromkeys(["selfpay", "self", "cash"], ("Self-pay", "self_pay")),
}


def npi_luhn_ok(npi: str) -> bool:
    """NPI check digit: Luhn over '80840' + first 9 digits (CMS NPI standard)."""
    total = 0
    for i, ch in enumerate(reversed("80840" + npi)):
        d = int(ch)
        if i % 2 == 1:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def parse_eye(v: Any) -> Eye:
    s = re.sub(r"[^a-z]", "", (clean_str(v) or "").lower())
    if s not in EYE_WORDS:
        raise ValueError(f"laterality {v!r} is not OD/OS/OU")
    return EYE_WORDS[s]  # type: ignore[return-value]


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


def _icd(code: str) -> str:
    c = re.sub(r"[\s.]", "", code).upper()
    return c if len(c) <= 3 else f"{c[:3]}.{c[3:]}"


# --------------------------------------------------------------------------- normalized model

class Payer(BaseModel):
    model_config = ConfigDict(frozen=True)
    name: str
    kind: Literal["medicare", "commercial", "medicaid", "self_pay"]


class ChargeLine(BaseModel):
    model_config = ConfigDict(frozen=True)
    cpt: str = Field(pattern=CPT_HCPCS.pattern)
    modifiers: list[str] = Field(default_factory=list)
    units: int = Field(ge=1, le=99)
    charge: Decimal = Field(gt=0)


class Drug(BaseModel):
    model_config = ConfigDict(frozen=True)
    name: str
    dose_mg: Decimal


class PriorSurgery(BaseModel):
    model_config = ConfigDict(frozen=True)
    cpt: str
    eye: Eye
    date: date


class Encounter(BaseModel):
    """One ophthalmology encounter awaiting pre-bill review, normalized from either export layout."""

    model_config = ConfigDict(extra="ignore")

    encounter_id: str
    mrn: str = Field(pattern=r"^[0-9]{8}$")
    first_name: str
    last_name: str
    dob: date
    phone: str | None = None
    payer: Payer
    date_of_service: date
    place_of_service: str
    rendering_npi: str
    laterality: Eye
    diagnoses: list[str] = Field(min_length=1)
    charges: list[ChargeLine] = Field(min_length=1)
    drug_documented: Drug | None = None
    prior_surgery: PriorSurgery | None = None

    @property
    def total(self) -> Decimal:
        return sum((c.charge * c.units for c in self.charges), Decimal("0.00"))

    @property
    def initials(self) -> str:
        return f"{self.first_name[0]}.{self.last_name[0]}."

    # -- shape ----------------------------------------------------------------
    @model_validator(mode="before")
    @classmethod
    def _shape(cls, raw: Any, info: ValidationInfo) -> Any:
        if not isinstance(raw, dict):
            raise ValueError("record must be an object")
        data = remap_keys(raw, KEY_ALIASES)
        if "patient_name" in data and not ("first_name" in data and "last_name" in data):
            first, last = split_person_name(data.pop("patient_name"))
            data["first_name"], data["last_name"] = first, last
        # legacy export flattens charges into CPT1/MOD1/UNITS1/CHG1 ... CPT4 columns
        if "charges" not in data and "cpt1" in data:
            lines = []
            for i in range(1, 7):
                cpt = data.pop(f"cpt{i}", None)
                mod, units, chg = data.pop(f"mod{i}", None), data.pop(f"units{i}", None), data.pop(f"chg{i}", None)
                if is_nullish(cpt):
                    continue
                lines.append({"cpt": cpt, "modifiers": mod, "units": units, "charge": chg})
            data["charges"] = lines
            note(info, "charges", f"{len(lines)} flattened CPT/MOD/UNITS/CHG column groups", f"{len(lines)} claim line{'s' * (len(lines) != 1)}")
        # legacy DX1..DX4 columns
        if "diagnoses" not in data and "dx1" in data:
            data["diagnoses"] = [data.pop(f"dx{i}") for i in range(1, 9) if not is_nullish(data.get(f"dx{i}"))]
            for i in range(1, 9):
                data.pop(f"dx{i}", None)
        return data

    # -- identifiers ------------------------------------------------------------
    @field_validator("encounter_id", mode="before")
    @classmethod
    def _enc(cls, v: Any, info: ValidationInfo) -> str:
        digits = re.sub(r"\D", "", str(v or ""))
        if len(digits) != 5:
            raise ValueError(f"encounter id {v!r} is not E-#####")
        out = f"E-{digits}"
        note(info, "encounter_id", v, out)
        return out

    @field_validator("mrn", mode="before")
    @classmethod
    def _mrn(cls, v: Any, info: ValidationInfo) -> str:
        digits = re.sub(r"\D", "", str(v or ""))
        if not digits:
            raise ValueError("MRN is missing")
        out = digits.zfill(8)
        note(info, "mrn", v, out)
        return out

    @field_validator("rendering_npi", mode="before")
    @classmethod
    def _npi(cls, v: Any) -> str:
        s = re.sub(r"\D", "", str(v or ""))
        if len(s) != 10:
            raise ValueError(f"NPI must be 10 digits, got {v!r}")
        if not npi_luhn_ok(s):
            raise ValueError(f"NPI {s} fails the CMS Luhn check digit")
        return s

    # -- demographics -------------------------------------------------------------
    @field_validator("first_name", "last_name", mode="before")
    @classmethod
    def _names(cls, v: Any) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("patient name is missing")
        return s

    @field_validator("dob", "date_of_service", mode="before")
    @classmethod
    def _dates(cls, v: Any, info: ValidationInfo) -> date:
        d = parse_strict_date(v)
        note(info, info.field_name, v, d.isoformat())
        return d

    @field_validator("phone", mode="before")
    @classmethod
    def _phone(cls, v: Any, info: ValidationInfo) -> str | None:
        if is_nullish(v):
            return None
        try:
            out = normalize_us_phone(v)
        except ValueError:
            note(info, "phone", v, "dropped (invalid, non-blocking)")
            return None
        note(info, "phone", v, out)
        return out

    # -- billing ------------------------------------------------------------------
    @field_validator("payer", mode="before")
    @classmethod
    def _payer(cls, v: Any, info: ValidationInfo) -> Any:
        if isinstance(v, (dict, Payer)):
            return v
        s = clean_str(v)
        if s is None:
            raise ValueError("payer is missing (use SELF PAY explicitly)")
        hit = PAYERS.get(re.sub(r"[^a-z]", "", s.lower()))
        if hit is None:
            raise ValueError(f"payer {s!r} is not in the practice's payer list")
        if s != hit[0]:
            note(info, "payer", v, f"{hit[0]} ({hit[1]})")
        return Payer(name=hit[0], kind=hit[1])

    @field_validator("place_of_service", mode="before")
    @classmethod
    def _pos(cls, v: Any, info: ValidationInfo) -> str:
        digits = re.sub(r"\D", "", str(v or ""))
        out = digits.zfill(2)
        if out not in POS:
            raise ValueError(f"place of service {v!r} is not a CMS POS code used by this practice")
        if str(v).strip() != out:
            note(info, "place_of_service", v, f"{out} ({POS[out]})")
        return out

    @field_validator("laterality", mode="before")
    @classmethod
    def _eye(cls, v: Any, info: ValidationInfo) -> str:
        out = parse_eye(v)
        note(info, "laterality", v, out)
        return out

    @field_validator("diagnoses", mode="before")
    @classmethod
    def _dx(cls, v: Any, info: ValidationInfo) -> list[str]:
        out = []
        for code in split_list(v):
            c = _icd(code)
            if not ICD10.match(c):
                raise ValueError(f"invalid ICD-10-CM code {code!r}")
            out.append(c)
        out = list(dict.fromkeys(out))
        if v != out:
            eyes = "/".join(ICD_EYE[c] for c in out if c in ICD_EYE)
            note(info, "diagnoses", v, ", ".join(out) + (f" (laterality: {eyes})" if eyes else ""))
        return out

    @field_validator("charges", mode="before")
    @classmethod
    def _charges(cls, v: Any, info: ValidationInfo) -> list[dict[str, Any]]:
        out = []
        for item in v or []:
            item = remap_keys(item, {"code": "cpt", "proc": "cpt", "mods": "modifiers", "qty": "units",
                                     "amount": "charge", "fee": "charge"})
            code = str(item.get("cpt") or "").strip().upper()
            mods = item.get("modifiers")
            if m := re.fullmatch(r"([A-Z0-9]{5})[- ]([A-Z0-9 \-]+)", code):  # '66984-RT' packed
                code, mods = m.group(1), m.group(2)
            mod_list = [x.upper() for x in (mods if isinstance(mods, list) else re.split(r"[\s,;/\-]+", str(mods or "")))
                        if x and not is_nullish(x)]
            bad = [x for x in mod_list if x not in MODIFIERS]
            if bad:
                raise ValueError(f"modifier {', '.join(bad)} on {code} is not a valid CPT/HCPCS modifier")
            units = 1 if is_nullish(item.get("units")) else int(Decimal(str(item["units"]).strip()))
            if units < 1:
                raise ValueError(f"{code} billed with {units} units")
            out.append({"cpt": code, "modifiers": mod_list, "units": units, "charge": parse_money(item.get("charge"))})
        if any(isinstance(i, dict) and isinstance(i.get("cpt"), str) and "-" in i["cpt"] for i in (v or [])):
            note(info, "charges", "packed CPT-MOD codes", "; ".join(
                f"{c['cpt']}{'-' + '-'.join(c['modifiers']) if c['modifiers'] else ''}" for c in out))
        return out

    # -- chart facts ------------------------------------------------------------------
    @field_validator("drug_documented", mode="before")
    @classmethod
    def _drug(cls, v: Any, info: ValidationInfo) -> Any:
        if is_nullish(v) or isinstance(v, (dict, Drug)):
            return None if is_nullish(v) else v
        s = (clean_str(v) or "").lower()
        m = re.match(r"([a-z]+)\D*?([\d.]+)\s*mg", s)
        if not m:
            raise ValueError(f"cannot read drug and dose from {v!r}")
        name = DRUG_ALIASES.get(m.group(1), m.group(1))
        if name not in DRUGS:
            raise ValueError(f"drug {m.group(1)!r} is not on the practice formulary")
        out = Drug(name=name, dose_mg=Decimal(m.group(2)))
        note(info, "drug_documented", v, f"{name} {out.dose_mg} mg")
        return out

    @field_validator("prior_surgery", mode="before")
    @classmethod
    def _prior(cls, v: Any, info: ValidationInfo) -> Any:
        if is_nullish(v) or isinstance(v, (dict, PriorSurgery)):
            return None if is_nullish(v) else v
        s = clean_str(v) or ""
        m = re.fullmatch(r"(?i)(\d{5})\s+(OD|OS|OU)\s+(.+)", s)
        if not m:
            raise ValueError(f"cannot read prior surgery from {v!r} (expected 'CPT EYE DATE')")
        out = PriorSurgery(cpt=m.group(1), eye=parse_eye(m.group(2)), date=parse_strict_date(m.group(3)))
        note(info, "prior_surgery", v, f"{out.cpt} {out.eye} eye on {out.date}")
        return out

    # -- cross-field rules ----------------------------------------------------------
    @model_validator(mode="after")
    def _rules(self) -> "Encounter":
        if self.dob > self.date_of_service:
            raise ValueError("dob is after date_of_service")
        if self.dob.year < 1900:
            raise ValueError(f"implausible dob {self.dob}")
        if self.prior_surgery and self.prior_surgery.date > self.date_of_service:
            raise ValueError("prior surgery is dated after this encounter")
        return self


# --------------------------------------------------------------------------- downstream handoff contract

FlagCode = Literal["LATERALITY_MISMATCH", "GLOBAL_PERIOD_BUNDLED", "MISSED_DRUG_CHARGE",
                   "OCT_BILLED_PER_EYE", "LCD_DX_NOT_SUPPORTED"]
Category = Literal["missed_revenue", "compliance", "denial_risk"]


class Flag(BaseModel):
    code: FlagCode
    severity: Literal["suggested", "red"]
    category: Category
    message: str
    suggested_edit: str


class WorkItem(BaseModel):
    """An encounter Syntra reviewed as Suggested or Red: a coder must act before submission."""
    id: str
    encounter_id: str
    action: Literal["create", "update"]
    review_status: Literal["suggested", "red"]
    patient: str = Field(description="Minimum-necessary PHI: initials + MRN last 4")
    payer: str
    date_of_service: date
    codes: str
    total_charge_usd: str
    est_revenue_usd: str
    flags: list[Flag]


class Digest(BaseModel):
    run_id: str
    customer: str
    synced: int
    created: int
    updated: int
    green: int
    suggested: int
    red: int
    quarantined: int
    skipped: int
    retries: int
    total_charges_usd: str
    est_recovered_usd: str


class SyntraHandoff(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    adapter: Literal["syntra"] = "syntra"
    channel: str
    digest: Digest | None
    items: list[WorkItem]


# --------------------------------------------------------------------------- adapter

ENDPOINT = "/v1/prebill/encounters"


def _line(c: ChargeLine) -> str:
    return c.cpt + ("-" + "-".join(c.modifiers) if c.modifiers else "")


class SyntraAdapter(Adapter):
    InputModel = Encounter
    HandoffModel = SyntraHandoff
    note_priority = ["charges", "diagnoses", "drug_documented", "prior_surgery", "laterality", "payer",
                     "place_of_service", "date_of_service", "dob", "mrn", "phone", "encounter_id"]

    def raw_label(self, raw: dict[str, Any], index: int) -> str:
        digits = re.sub(r"\D", "", str(remap_keys(raw, KEY_ALIASES).get("encounter_id") or ""))
        return f"E-{digits}" if len(digits) == 5 else super().raw_label(raw, index)

    def record_id(self, rec: Encounter) -> str:
        return rec.encounter_id

    def describe(self, rec: Encounter) -> str:
        eye = {"right": "OD", "left": "OS", "both": "OU", "none": "-"}[rec.laterality]
        return f"{rec.initials} · {rec.payer.name} · {eye} · {' '.join(_line(c) for c in rec.charges)} · ${rec.total:,.2f}"

    # ---- map: Encounter -> Syntra-style pre-bill review request ---------------------------------
    def to_platform(self, rec: Encounter, action: str) -> tuple[str, str, Any]:
        body = {
            "specialty": "ophthalmology",
            "encounter": {"id": rec.encounter_id, "date_of_service": rec.date_of_service.isoformat(),
                          "place_of_service": rec.place_of_service, "rendering_npi": rec.rendering_npi},
            "patient": {"mrn": rec.mrn, "dob": rec.dob.isoformat()},
            "coverage": {"payer": rec.payer.name, "payer_type": rec.payer.kind},
            "claim": {
                "diagnoses": [{"pointer": chr(65 + i), "icd10": c} for i, c in enumerate(rec.diagnoses)],
                "lines": [{"line": i, "cpt": c.cpt, "modifiers": c.modifiers, "units": c.units,
                           "charge": str(c.charge), "dx_pointers": [chr(65 + j) for j in range(min(4, len(rec.diagnoses)))]}
                          for i, c in enumerate(rec.charges, 1)],
            },
            "chart": {
                "laterality_documented": rec.laterality,
                "drug_administered": ({"name": rec.drug_documented.name, "dose_mg": str(rec.drug_documented.dose_mg)}
                                      if rec.drug_documented else None),
                "encounter_history": ([{"cpt": rec.prior_surgery.cpt, "eye": rec.prior_surgery.eye,
                                        "date": rec.prior_surgery.date.isoformat()}] if rec.prior_surgery else []),
            },
        }
        if action == "create":
            return "POST", ENDPOINT, body
        return "PUT", f"{ENDPOINT}/{rec.encounter_id}", body

    # ---- mock of Syntra's pre-bill chart + claim review -------------------------------------------
    def platform_handler(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        if not ((method == "POST" and path == ENDPOINT) or
                (method == "PUT" and re.fullmatch(rf"{ENDPOINT}/E-\d{{5}}", path))):
            return 404, {"error": "not_found"}
        enc, claim, chart = body["encounter"], body["claim"], body["chart"]
        lines, dx = claim["lines"], [d["icd10"] for d in claim["diagnoses"]]
        dos = date.fromisoformat(enc["date_of_service"])
        findings: list[dict[str, Any]] = []

        def find(code: str, severity: str, category: str, msg: str, edit: str, est: Decimal = Decimal("0")) -> None:
            findings.append({"rule": code, "severity": severity, "category": category, "message": msg,
                             "suggested_edit": edit, "est_revenue_usd": str(est.quantize(Decimal("0.01")))})

        # laterality: RT/LT modifier vs documented eye and dx laterality character
        dx_eyes = {ICD_EYE[c] for c in dx if c in ICD_EYE}
        for ln in lines:
            mod_eye = "right" if "RT" in ln["modifiers"] else "left" if "LT" in ln["modifiers"] else None
            if mod_eye is None:
                continue
            documented = chart["laterality_documented"]
            conflicts = [src for src, eye in (("chart", documented), *(("dx", e) for e in dx_eyes))
                         if eye not in (mod_eye, "both", "none")]
            if conflicts:
                other = "RT" if mod_eye == "left" else "LT"
                find("LATERALITY_MISMATCH", "red", "compliance",
                     f"{ln['cpt']}-{'RT' if mod_eye == 'right' else 'LT'} billed, but chart documents "
                     f"{documented} eye and dx {', '.join(c for c in dx if c in ICD_EYE)}",
                     f"confirm operative eye; likely {ln['cpt']}-{other}")
                break

        # global period: E/M or eye exam inside a surgical global, without -24/-25/-57
        for hist in chart.get("encounter_history", []):
            days = GLOBAL_DAYS.get(hist["cpt"], 0)
            end = date.fromisoformat(hist["date"]) + timedelta(days=days)
            if days and dos <= end:
                for ln in lines:
                    if EVAL_CODES.match(ln["cpt"]) and not {"24", "25", "57"} & set(ln["modifiers"]):
                        find("GLOBAL_PERIOD_BUNDLED", "red", "denial_risk",
                             f"{ln['cpt']} falls on day {(dos - date.fromisoformat(hist['date'])).days} of the "
                             f"{days}-day global for {hist['cpt']} ({hist['eye']} eye, through {end}); post-op care is "
                             "bundled and will deny",
                             f"bill 99024 (post-op, $0) or append -24 if unrelated to the surgery")
                        break

        # missed revenue: intravitreal injection without the drug line
        drug = chart.get("drug_administered")
        if drug and any(ln["cpt"] == "67028" for ln in lines):
            hcpcs, mg_per_unit, price = DRUGS[drug["name"]]
            if not any(ln["cpt"] == hcpcs for ln in lines):
                units = max(1, int((Decimal(drug["dose_mg"]) / mg_per_unit).to_integral_value()))
                find("MISSED_DRUG_CHARGE", "suggested", "missed_revenue",
                     f"67028 billed and chart documents {drug['name']} {drug['dose_mg']} mg, but no {hcpcs} line",
                     f"add {hcpcs} × {units} units" + (" with -JZ (no wastage)" if body["coverage"]["payer_type"] ==
                                                       "medicare" else ""), price * units)

        # OCT (92134) is 'unilateral or bilateral': one unit per session
        oct_lines = [ln for ln in lines if ln["cpt"] == "92134"]
        if len(oct_lines) > 1 or any(ln["units"] > 1 or "50" in ln["modifiers"] for ln in oct_lines):
            find("OCT_BILLED_PER_EYE", "red", "compliance",
                 "92134 is defined as unilateral or bilateral; billing it per eye (RT + LT, -50 or 2 units) overbills",
                 "bill one 92134 line, 1 unit, no laterality modifier")

        # LCD medical necessity: visual field (92083) needs a supporting dx, not refractive/screening only
        if any(ln["cpt"] == "92083" for ln in lines) and all(c.startswith(("H52", "Z01.0")) for c in dx):
            find("LCD_DX_NOT_SUPPORTED", "red", "denial_risk",
                 f"92083 visual field with only {', '.join(dx)} (refractive / routine exam) does not meet the "
                 "visual-field LCD covered-diagnosis list",
                 "link a supporting dx documented in the chart (e.g. glaucoma suspect) or obtain an ABN (-GA)")

        status = "red" if any(f["severity"] == "red" for f in findings) else "suggested" if findings else "green"
        update = method == "PUT"
        return (200 if update else 201), {
            "id": f"rev_{sha256_of({'enc': enc['id']})[:12]}",
            "encounter_id": enc["id"],
            "review_status": status,
            "ready_to_submit": status == "green",
            "findings": findings,
            "revision": 2 if update else 1,
        }

    # ---- response handling ----------------------------------------------------------------
    @staticmethod
    def _review(response: Any) -> tuple[str | None, str, list[dict[str, Any]]]:
        r = response or {}
        return r.get("id"), r.get("review_status", "unknown"), r.get("findings", [])

    def summarize_response(self, rec: Encounter, response: Any) -> str:
        ref, status, findings = self._review(response)
        if not findings:
            return f"{ref} [green]GREEN · ready to submit[/]"
        color = "red" if status == "red" else "yellow"
        est = sum(Decimal(f["est_revenue_usd"]) for f in findings)
        extra = f" [dim](+${est:,.2f} found)[/]" if est else ""
        return f"{ref} [{color}]{status.upper()}[/] [yellow]⚑ {', '.join(f['rule'] for f in findings)}[/]{extra}"

    def build_handoff(self, synced: list[tuple[Encounter, str, Any]], stats: dict[str, Any]) -> SyntraHandoff:
        items: list[WorkItem] = []
        counts = {"green": 0, "suggested": 0, "red": 0}
        total = recovered = Decimal("0.00")
        for rec, action, response in synced:
            ref, status, findings = self._review(response)
            counts[status] = counts.get(status, 0) + 1
            total += rec.total
            est = sum((Decimal(f["est_revenue_usd"]) for f in findings), Decimal("0.00"))
            recovered += est
            if not findings:
                continue
            items.append(WorkItem(
                id=f"item:{rec.encounter_id}:{sha256_of(rec.model_dump(mode='json'))[:10]}",
                encounter_id=rec.encounter_id,
                action=action,  # type: ignore[arg-type]
                review_status=status,  # type: ignore[arg-type]
                patient=f"{rec.initials} · MRN …{rec.mrn[-4:]}",
                payer=rec.payer.name,
                date_of_service=rec.date_of_service,
                codes=" ".join(_line(c) for c in rec.charges) + " | " + ", ".join(rec.diagnoses),
                total_charge_usd=f"{rec.total:.2f}",
                est_revenue_usd=f"{est:.2f}",
                flags=[Flag(code=f["rule"], severity=f["severity"], category=f["category"], message=f["message"],
                            suggested_edit=f["suggested_edit"]) for f in findings],
            ))
        digest = Digest(
            run_id=stats["run_id"], customer=self.config.customer, synced=stats["synced"],
            created=stats["created"], updated=stats["updated"], green=counts["green"],
            suggested=counts["suggested"], red=counts["red"], quarantined=stats["quarantined"],
            skipped=stats["skipped"], retries=stats["retries"], total_charges_usd=f"{total:.2f}",
            est_recovered_usd=f"{recovered:.2f}",
        ) if synced else None
        return SyntraHandoff(channel=self.config.downstream.target, digest=digest, items=items)


ADAPTER = SyntraAdapter
