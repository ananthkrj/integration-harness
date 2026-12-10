"""Commure adapter: legacy practice-management export -> FHIR R4 transaction Bundles
(Patient, Coverage, Encounter, Claim) for Commure RCM -> Slack work queue for billing ops.

All data is synthetic. Payer IDs are illustrative clearinghouse-style IDs.
"""

from __future__ import annotations

import re
import uuid
from datetime import date
from decimal import Decimal
from enum import Enum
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
    "enc_id": "encounter_id", "encounter": "encounter_id", "encounter_number": "encounter_id", "visit_id": "encounter_id",
    "chart_no": "mrn", "medical_record_number": "mrn", "patient_id": "mrn",
    "name": "patient_name", "pt_name": "patient_name",
    "birth_date": "dob", "date_of_birth": "dob", "birthdate": "dob",
    "gender": "sex",
    "phone_number": "phone", "home_phone": "phone",
    "ins": "payer", "insurance": "payer", "primary_payer": "payer", "payer_name": "payer",
    "ins_id": "member_id", "subscriber_id": "member_id", "insurance_id": "member_id", "policy_number": "member_id",
    "dos": "date_of_service", "service_date": "date_of_service", "visit_date": "date_of_service",
    "provider_npi": "rendering_npi", "npi": "rendering_npi",
    "dx": "diagnoses", "dx_codes": "diagnoses", "diagnosis_codes": "diagnoses", "icd10": "diagnoses",
    "procedures": "lines", "charges": "lines", "cpt_lines": "lines",
    "location": "facility", "clinic": "facility",
}


class PayerKind(str, Enum):
    commercial = "commercial"
    medicare = "medicare"
    medicaid = "medicaid"
    self_pay = "self_pay"
    unmapped = "unmapped"


class Payer(BaseModel):
    name: str
    payer_id: str | None
    kind: PayerKind


_P = {
    "bcbs": ("Blue Shield of California", "94036", PayerKind.commercial),
    "aetna": ("Aetna", "60054", PayerKind.commercial),
    "uhc": ("UnitedHealthcare", "87726", PayerKind.commercial),
    "cigna": ("Cigna", "62308", PayerKind.commercial),
    "mcr": ("Medicare Part B (Noridian JE)", "01112", PayerKind.medicare),
    "mcd": ("Medi-Cal", "610442", PayerKind.medicaid),
    "self": ("Self-pay", None, PayerKind.self_pay),
}
PAYER_ALIASES = {
    **dict.fromkeys(["bcbsca", "bcbsofca", "blueshieldofca", "blueshieldofcalifornia", "blueshieldca"], "bcbs"),
    **dict.fromkeys(["aetna", "aetnappo", "aetnahmo"], "aetna"),
    **dict.fromkeys(["uhc", "unitedhealthcare", "unitedhealthcareppo", "united"], "uhc"),
    **dict.fromkeys(["cigna", "cignappo"], "cigna"),
    **dict.fromkeys(["medicare", "medicarepartb", "medicareb", "noridian"], "mcr"),
    **dict.fromkeys(["medical", "medicaid", "medicalmanagedcare"], "mcd"),
    **dict.fromkeys(["selfpay", "self", "cash", "uninsured"], "self"),
}

ICD10 = re.compile(r"^[A-TV-Z][0-9][0-9A-Z](\.[0-9A-Z]{1,4})?$")
CPT_HCPCS = re.compile(r"^(\d{4}[0-9FT]|[A-V]\d{4})$")
MBI = re.compile(r"^[1-9][AC-HJKMNP-RT-Y][AC-HJKMNP-RT-Y0-9]\d[AC-HJKMNP-RT-Y][AC-HJKMNP-RT-Y0-9]\d"
                 r"[AC-HJKMNP-RT-Y]{2}\d{2}$")
LINE_STR = re.compile(r"^(?P<code>[A-Za-z0-9]{5})(?:-(?P<mods>[A-Za-z0-9]{2}(?:-[A-Za-z0-9]{2})*))?"
                      r"\s*(?:x\s*(?P<units>\d+))?\s*(?:@\s*(?P<charge>.+))?$")

NPI_SYSTEM = "http://hl7.org/fhir/sid/us-npi"
MRN_SYSTEM = "https://aldercreek.example.org/fhir/sid/mrn"
ENC_SYSTEM = "https://aldercreek.example.org/fhir/sid/encounter"
COV_SYSTEM = "https://aldercreek.example.org/fhir/sid/coverage"
ICD10_SYSTEM = "http://hl7.org/fhir/sid/icd-10-cm"
CPT_SYSTEM = "http://www.ama-assn.org/go/cpt"
HCPCS_SYSTEM = "urn:oid:2.16.840.1.113883.6.285"


def npi_luhn_ok(npi: str) -> bool:
    """NPI check digit: Luhn over '80840' + first 9 digits (CMS NPI standard)."""
    total = 0
    for i, ch in enumerate(reversed("80840" + npi)):
        d = int(ch)
        if i % 2 == 1:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


# --------------------------------------------------------------------------- normalized model

class ChargeLine(BaseModel):
    model_config = ConfigDict(frozen=True)
    cpt: str = Field(pattern=CPT_HCPCS.pattern)
    modifiers: list[str] = Field(default_factory=list)
    units: int = Field(ge=1, le=99)
    charge: Decimal = Field(gt=0, decimal_places=2)


class Encounter(BaseModel):
    """One billable outpatient encounter, normalized from any export layout."""

    model_config = ConfigDict(extra="ignore")

    encounter_id: str
    mrn: str = Field(pattern=r"^[A-Z0-9]{6,12}$")
    first_name: str
    last_name: str
    dob: date
    sex: Literal["male", "female", "other", "unknown"]
    phone: str | None = None
    payer: Payer
    member_id: str | None = None
    date_of_service: date
    rendering_npi: str
    diagnoses: list[str] = Field(min_length=1)
    lines: list[ChargeLine] = Field(min_length=1)
    facility: str | None = None

    @property
    def total(self) -> Decimal:
        return sum((ln.charge * ln.units for ln in self.lines), Decimal("0.00"))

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
            note(info, "name", raw.get("patient_name") or raw.get("PatientName"), f"given={first} family={last}")
        return data

    # -- identifiers ------------------------------------------------------------
    @field_validator("encounter_id", mode="before")
    @classmethod
    def _enc(cls, v: Any) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("encounter id is missing")
        return s.upper()

    @field_validator("mrn", mode="before")
    @classmethod
    def _mrn(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("MRN is missing")
        out = re.sub(r"(?i)^mrn|[^0-9A-Za-z]", "", s).upper()
        out = out.zfill(8) if out.isdigit() else out
        note(info, "mrn", v, out)
        return out

    @field_validator("rendering_npi", mode="before")
    @classmethod
    def _npi(cls, v: Any) -> str:
        s = re.sub(r"\D", "", str(v or ""))
        if len(s) != 10:
            raise ValueError(f"NPI must be 10 digits, got {v!r}")
        if not npi_luhn_ok(s):
            raise ValueError(f"NPI {s} fails CMS Luhn check digit")
        return s

    @field_validator("member_id", mode="before")
    @classmethod
    def _member(cls, v: Any, info: ValidationInfo) -> str | None:
        if is_nullish(v):
            return None
        out = re.sub(r"[\s\-]", "", str(v)).upper()
        note(info, "member_id", v, out)
        return out

    # -- demographics -------------------------------------------------------------
    @field_validator("first_name", "last_name", mode="before")
    @classmethod
    def _names(cls, v: Any) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("name is missing")
        return s

    @field_validator("dob", "date_of_service", mode="before")
    @classmethod
    def _dates(cls, v: Any, info: ValidationInfo) -> date:
        d = parse_date(v)
        note(info, info.field_name, v, d.isoformat())
        return d

    @field_validator("sex", mode="before")
    @classmethod
    def _sex(cls, v: Any, info: ValidationInfo) -> str:
        s = (clean_str(v) or "").lower()
        out = {"f": "female", "female": "female", "2": "female", "m": "male", "male": "male", "1": "male",
               "x": "other", "nonbinary": "other", "other": "other"}.get(s, "unknown")
        note(info, "sex", v, out)
        return out

    @field_validator("phone", mode="before")
    @classmethod
    def _phone(cls, v: Any, info: ValidationInfo) -> str | None:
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
    def _payer(cls, v: Any, info: ValidationInfo) -> Payer:
        if isinstance(v, (dict, Payer)):
            return v  # already structured
        s = clean_str(v)
        if s is None:
            raise ValueError("payer is missing (use 'SELF PAY' explicitly for uninsured)")
        key = PAYER_ALIASES.get(re.sub(r"[^a-z]", "", s.lower()))
        payer = Payer(name=_P[key][0], payer_id=_P[key][1], kind=_P[key][2]) if key else \
            Payer(name=s, payer_id=None, kind=PayerKind.unmapped)
        note(info, "payer", v, f"{payer.name}" + (f" [{payer.payer_id}]" if payer.payer_id else
                                                     " [unmapped]" if key is None else ""))
        return payer

    @field_validator("diagnoses", mode="before")
    @classmethod
    def _dx(cls, v: Any, info: ValidationInfo) -> list[str]:
        out = []
        for code in split_list(v):
            c = re.sub(r"[\s.]", "", code).upper()
            c = c if len(c) <= 3 else f"{c[:3]}.{c[3:]}"
            if not ICD10.match(c):
                raise ValueError(f"invalid ICD-10-CM code {code!r}")
            out.append(c)
        out = list(dict.fromkeys(out))
        note(info, "diagnoses", v, ", ".join(out))
        return out

    @field_validator("lines", mode="before")
    @classmethod
    def _lines(cls, v: Any, info: ValidationInfo) -> list[dict[str, Any]]:
        # ';' / '|' only: commas appear inside amounts like "$1,450.00"
        items = [i.strip() for i in re.split(r"[;|]", v) if i.strip()] if isinstance(v, str) else (v or [])
        out = []
        for item in items:
            if isinstance(item, str):
                m = LINE_STR.match(item.strip())
                if not m:
                    raise ValueError(f"unparseable charge line {item!r}")
                code, mods, units, charge = m["code"], m["mods"], m["units"], m["charge"]
            else:
                item = remap_keys(item, {"cpt": "code", "proc": "code", "qty": "units", "amount": "charge", "fee": "charge"})
                code, mods, units, charge = str(item.get("code", "")), None, item.get("units"), item.get("charge")
                if m := re.match(r"^([A-Za-z0-9]{5})[- ]([A-Za-z0-9 \-]+)$", code.strip()):
                    code, mods = m.group(1), m.group(2)
            modifiers = [x.upper() for x in re.split(r"[- ]", mods or "") if x]
            out.append({"cpt": code.strip().upper(), "modifiers": modifiers,
                        "units": int(units) if not is_nullish(units) else 1, "charge": parse_money(charge)})
        if isinstance(v, str) or any(ln["modifiers"] for ln in out):
            note(info, "lines", v, "; ".join(
                f"{ln['cpt']}{'-' + '-'.join(ln['modifiers']) if ln['modifiers'] else ''} ×{ln['units']} ${ln['charge']}"
                for ln in out))
        return out

    @field_validator("facility", mode="before")
    @classmethod
    def _facility(cls, v: Any) -> str | None:
        s = clean_str(v)
        return s.replace(" - ", " – ") if s else None

    # -- cross-field rules ----------------------------------------------------------
    @model_validator(mode="after")
    def _rules(self) -> "Encounter":
        if self.date_of_service > date.today():
            raise ValueError(f"date_of_service {self.date_of_service} is in the future (likely a typo)")
        if self.dob > self.date_of_service:
            raise ValueError("dob is after date_of_service")
        if self.dob.year < 1900:
            raise ValueError(f"implausible dob {self.dob}")
        return self


# --------------------------------------------------------------------------- downstream handoff contract

FlagCode = Literal["PRIOR_AUTH_REQUIRED", "MODIFIER_25_REVIEW", "ELIGIBILITY_UNVERIFIED", "PAYER_UNMAPPED", "MBI_INVALID"]
Queue = Literal["prior_auth", "coding", "eligibility", "payer_enrollment"]


class Flag(BaseModel):
    code: FlagCode
    severity: Literal["warning", "error"]
    queue: Queue
    message: str


class WorkItem(BaseModel):
    """A claim that Commure accepted but needs a human before submission."""
    id: str
    encounter_id: str
    action: Literal["create", "update"]
    patient: str = Field(description="Minimum-necessary PHI: initials + MRN last 4")
    payer: str
    date_of_service: date
    total_charge_usd: str
    claim_ref: str | None
    flags: list[Flag]


class Digest(BaseModel):
    run_id: str
    customer: str
    synced: int
    created: int
    updated: int
    ready_to_submit: int
    needs_attention: int
    self_pay: int
    quarantined: int
    skipped: int
    retries: int
    total_charges_usd: str


class CommureHandoff(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    adapter: Literal["commure"] = "commure"
    channel: str
    digest: Digest | None
    items: list[WorkItem]


# --------------------------------------------------------------------------- adapter

def _uuid(*parts: str) -> str:
    return f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, '/'.join(parts))}"


class CommureAdapter(Adapter):
    InputModel = Encounter
    HandoffModel = CommureHandoff
    note_priority = ["payer", "diagnoses", "lines", "member_id", "date_of_service", "dob", "phone", "mrn", "name", "sex"]

    def record_id(self, rec: Encounter) -> str:
        return rec.encounter_id

    def describe(self, rec: Encounter) -> str:
        return (f"{rec.first_name} {rec.last_name} · {rec.payer.name} · "
                f"{len(rec.lines)} line{'s' * (len(rec.lines) > 1)} ${rec.total:,.2f}")

    # ---- map: Encounter -> FHIR R4 transaction Bundle ---------------------------------
    def to_platform(self, rec: Encounter, action: str) -> tuple[str, str, Any]:
        ids = {r: _uuid(self.name, rec.encounter_id, r) for r in ("Patient", "Coverage", "Encounter", "Claim")}
        npi = {"system": NPI_SYSTEM, "value": rec.rendering_npi}

        def entry(rtype: str, resource: dict[str, Any], ident: str) -> dict[str, Any]:
            req = ({"method": "POST", "url": rtype, "ifNoneExist": f"identifier={ident}"} if action == "create"
                   else {"method": "PUT", "url": f"{rtype}?identifier={ident}"})
            return {"fullUrl": ids[rtype], "resource": {"resourceType": rtype, **resource}, "request": req}

        patient = {
            "identifier": [{"system": MRN_SYSTEM, "value": rec.mrn}],
            "name": [{"family": rec.last_name, "given": rec.first_name.split(" ")}],
            "gender": rec.sex, "birthDate": rec.dob.isoformat(),
            **({"telecom": [{"system": "phone", "value": rec.phone, "use": "home"}]} if rec.phone else {}),
        }
        encounter = {
            "identifier": [{"system": ENC_SYSTEM, "value": rec.encounter_id}],
            "status": "finished",
            "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB"},
            "subject": {"reference": ids["Patient"]},
            "period": {"start": rec.date_of_service.isoformat()},
            "participant": [{"individual": {"identifier": npi}}],
            **({"serviceProvider": {"display": rec.facility}} if rec.facility else {}),
        }
        entries = [
            entry("Patient", patient, f"{MRN_SYSTEM}|{rec.mrn}"),
            entry("Encounter", encounter, f"{ENC_SYSTEM}|{rec.encounter_id}"),
        ]
        if rec.payer.kind is not PayerKind.self_pay:
            cov_ident = f"{rec.payer.payer_id or 'unmapped'}-{rec.member_id or rec.mrn}"
            coverage = {
                "identifier": [{"system": COV_SYSTEM, "value": cov_ident}],
                "status": "active",
                "beneficiary": {"reference": ids["Patient"]},
                "payor": [{"display": rec.payer.name,
                           **({"identifier": {"system": "urn:payer-id", "value": rec.payer.payer_id}}
                              if rec.payer.payer_id else {})}],
                **({"subscriberId": rec.member_id} if rec.member_id else {}),
                "extension": [{"url": "urn:harness:payer-kind", "valueCode": rec.payer.kind.value}],
            }
            entries.insert(1, entry("Coverage", coverage, f"{COV_SYSTEM}|{cov_ident}"))
        claim = {
            "identifier": [{"system": ENC_SYSTEM, "value": f"{rec.encounter_id}-clm"}],
            "status": "active",
            "type": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/claim-type", "code": "professional"}]},
            "use": "claim",
            "patient": {"reference": ids["Patient"]},
            "created": rec.date_of_service.isoformat(),
            "provider": {"identifier": npi},
            "priority": {"coding": [{"code": "normal"}]},
            "insurance": ([{"sequence": 1, "focal": True, "coverage": {"reference": ids["Coverage"]}}]
                          if rec.payer.kind is not PayerKind.self_pay else []),
            "diagnosis": [{"sequence": i, "diagnosisCodeableConcept": {"coding": [{"system": ICD10_SYSTEM, "code": c}]}}
                          for i, c in enumerate(rec.diagnoses, 1)],
            "item": [{
                "sequence": i,
                "encounter": [{"reference": ids["Encounter"]}],
                "productOrService": {"coding": [{"system": CPT_SYSTEM if ln.cpt[0].isdigit() else HCPCS_SYSTEM,
                                                 "code": ln.cpt}]},
                **({"modifier": [{"coding": [{"code": m}]} for m in ln.modifiers]} if ln.modifiers else {}),
                "quantity": {"value": ln.units},
                "unitPrice": {"value": float(ln.charge), "currency": "USD"},
                "net": {"value": float(ln.charge * ln.units), "currency": "USD"},
            } for i, ln in enumerate(rec.lines, 1)],
            "total": {"value": float(rec.total), "currency": "USD"},
        }
        entries.append(entry("Claim", claim, f"{ENC_SYSTEM}|{rec.encounter_id}-clm"))
        return "POST", "/fhir", {"resourceType": "Bundle", "type": "transaction", "entry": entries}

    # ---- mock of Commure RCM's server-side behavior (claim scrubber) --------------------
    def platform_handler(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        if method != "POST" or path != "/fhir" or body.get("type") != "transaction":
            return 400, {"resourceType": "OperationOutcome",
                         "issue": [{"severity": "error", "code": "invalid", "diagnostics": "expected transaction Bundle"}]}
        res = {e["resource"]["resourceType"]: e for e in body["entry"]}
        claim, cov = res["Claim"]["resource"], res.get("Coverage", {}).get("resource")
        issues: list[dict[str, Any]] = []

        def flag(code: str, severity: str, queue: str, msg: str) -> None:
            issues.append({"severity": severity, "code": "business-rule", "diagnostics": msg,
                           "details": {"coding": [{"system": "urn:commure:scrub", "code": code}],
                                       "text": queue}})

        codes = [i["productOrService"]["coding"][0]["code"] for i in claim["item"]]
        if cov is None:
            status = "PATIENT_STATEMENT_QUEUED"
        else:
            kind = cov["extension"][0]["valueCode"]
            payer_id = cov["payor"][0].get("identifier", {}).get("value")
            if kind == "unmapped":
                flag("PAYER_UNMAPPED", "error", "payer_enrollment",
                     f"'{cov['payor'][0]['display']}' has no clearinghouse payer ID; map before submission")
            if kind == "commercial" and not cov.get("subscriberId"):
                flag("ELIGIBILITY_UNVERIFIED", "warning", "eligibility",
                     "no member ID on file; run 270/271 eligibility check")
            if kind == "medicare" and not MBI.match(cov.get("subscriberId", "")):
                flag("MBI_INVALID", "error", "eligibility",
                     "member ID is not a valid MBI (legacy SSN-based HICNs rejected since 2020)")
            if payer_id == "60054" and any(c.isdigit() and 70010 <= int(c) <= 79999 for c in codes):
                flag("PRIOR_AUTH_REQUIRED", "error", "prior_auth",
                     "advanced imaging for Aetna requires prior authorization number")
            if len(codes) > 1 and any("25" in [m["coding"][0]["code"] for m in i.get("modifier", [])]
                                      for i in claim["item"]):
                flag("MODIFIER_25_REVIEW", "warning", "coding",
                     "modifier 25 E/M billed with same-day service; confirm separate documentation")
            status = "NEEDS_ATTENTION" if issues else "READY_TO_SUBMIT"

        update = body["entry"][0]["request"]["method"] == "PUT"
        out_entries = []
        for e in body["entry"]:
            rtype = e["resource"]["resourceType"]
            rid = f"{rtype[:3].lower()}-{sha256_of(e['request'])[:8]}"
            resp: dict[str, Any] = {"status": "200 OK" if update else "201 Created",
                                    "location": f"{rtype}/{rid}/_history/{2 if update else 1}"}
            if rtype == "Claim":
                resp["outcome"] = {"resourceType": "OperationOutcome",
                                   "issue": issues or [{"severity": "information", "code": "informational",
                                                        "diagnostics": status}],
                                   "extension": [{"url": "urn:commure:claim-status", "valueCode": status}]}
            out_entries.append({"response": resp})
        return 200, {"resourceType": "Bundle", "type": "transaction-response", "entry": out_entries}

    # ---- response handling ----------------------------------------------------------------
    @staticmethod
    def _claim_outcome(response: Any) -> tuple[str | None, str, list[dict[str, Any]]]:
        for e in response.get("entry", []):
            r = e["response"]
            if "outcome" in r:
                oc = r["outcome"]
                status = oc["extension"][0]["valueCode"]
                issues = [i for i in oc["issue"] if i["severity"] != "information"]
                return r["location"].split("/_history")[0], status, issues
        return None, "UNKNOWN", []

    def summarize_response(self, rec: Encounter, response: Any) -> str:
        ref, status, issues = self._claim_outcome(response)
        n = len(response.get("entry", []))
        if issues:
            codes = ", ".join(i["details"]["coding"][0]["code"] for i in issues)
            return f"{ref} [yellow]⚑ {codes}[/] [dim]({n} resources)[/]"
        color = "green" if status == "READY_TO_SUBMIT" else "cyan"
        return f"{ref} [{color}]{status}[/] [dim]({n} resources)[/]"

    def build_handoff(self, synced: list[tuple[Encounter, str, Any]], stats: dict[str, Any]) -> CommureHandoff:
        items: list[WorkItem] = []
        ready = self_pay = 0
        total = Decimal("0.00")
        for rec, action, response in synced:
            total += rec.total
            ref, status, issues = self._claim_outcome(response)
            ready += status == "READY_TO_SUBMIT"
            self_pay += status == "PATIENT_STATEMENT_QUEUED"
            if not issues:
                continue
            items.append(WorkItem(
                id=f"item:{rec.encounter_id}:{sha256_of(rec.model_dump(mode='json'))[:10]}",
                encounter_id=rec.encounter_id,
                action=action,  # type: ignore[arg-type]
                patient=f"{rec.first_name[0]}.{rec.last_name[0]}. · MRN …{rec.mrn[-4:]}",
                payer=rec.payer.name,
                date_of_service=rec.date_of_service,
                total_charge_usd=f"{rec.total:.2f}",
                claim_ref=ref,
                flags=[Flag(code=i["details"]["coding"][0]["code"], severity=i["severity"],
                            queue=i["details"]["text"], message=i["diagnostics"]) for i in issues],
            ))
        digest = Digest(
            run_id=stats["run_id"], customer=self.config.customer, synced=stats["synced"],
            created=stats["created"], updated=stats["updated"], ready_to_submit=ready,
            needs_attention=len(items), self_pay=self_pay, quarantined=stats["quarantined"],
            skipped=stats["skipped"], retries=stats["retries"], total_charges_usd=f"{total:.2f}",
        ) if synced else None
        return CommureHandoff(channel=self.config.downstream.target, digest=digest, items=items)


ADAPTER = CommureAdapter
