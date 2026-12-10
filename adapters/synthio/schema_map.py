"""Synthio Labs adapter: a biopharma's legacy CRM HCP target-list export -> HCP profiles in the context layer
behind Synthio's Jarvis (field copilot) and Ather (HCP medical-information) agents -> Slack data-stewardship queue.

Synthio Labs publishes no API documentation, so `POST/PATCH /v1/hcp-profiles` is an illustrative shape built from
what their site says the agents use: CRM call history, territory calendars, HCP/prescribing data, and Veeva /
Salesforce integration. Specialty codes are real NUCC taxonomy codes. All data is synthetic.

The readiness flags are the commercial-compliance checks a pharma ops team needs *before* an AI copilot starts
suggesting next-best actions to reps: PDMA sample eligibility (valid state license), state gift/meal laws,
commercial-medical firewall for KOLs, email consent, and territory alignment.
"""

from __future__ import annotations

import re
import uuid
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from core.adapter import Adapter
from core.idempotency import sha256_of
from core.normalize import (
    clean_str, is_nullish, normalize_us_phone, note, parse_date, remap_keys, split_person_name, title_name,
)

# --------------------------------------------------------------------------- reference data

KEY_ALIASES = {
    "npi_number": "npi", "npi_no": "npi",
    "physician": "hcp_name", "name": "hcp_name", "prescriber": "hcp_name",
    "degree": "credentials", "credential": "credentials",
    "spec": "specialty", "specialty_code": "specialty", "taxonomy": "specialty",
    "addr": "line1", "address1": "line1", "street": "line1", "address2": "line2",
    "city_st_zip": "city_state_zip",
    "office_ph": "phone", "office_phone": "phone",
    "email_address": "email", "e_mail": "email",
    "terr": "territory_id", "territory": "territory_id",
    "decile": "rx_decile",
    "lic": "license_no", "license_number": "license_no",
    "lic_st": "license_state",
    "lic_exp": "license_exp", "license_expiration": "license_exp",
    "no_email": "email_opt_out",
    "access": "access_status",
    "kol": "kol_flag",
    "last_detail": "last_call_date",
    "channel": "last_call_channel",
}

# Real NUCC Health Care Provider Taxonomy codes for the specialties in this extract.
TAXONOMY = {
    "207RC0000X": "Cardiovascular Disease",
    "207R00000X": "Internal Medicine",
    "207Q00000X": "Family Medicine",
    "207RE0101X": "Endocrinology, Diabetes & Metabolism",
    "207N00000X": "Dermatology",
    "207RR0500X": "Rheumatology",
    "207RX0202X": "Medical Oncology",
    "2084N0400X": "Neurology",
    "207RG0100X": "Gastroenterology",
    "207RP1001X": "Pulmonary Disease",
    "363LF0000X": "Nurse Practitioner, Family",
    "363A00000X": "Physician Assistant",
}
SPECIALTY_ALIASES = {
    **dict.fromkeys(["cardiology", "cardio", "card", "cv", "cardiovascular disease"], "207RC0000X"),
    **dict.fromkeys(["internal medicine", "im", "internist"], "207R00000X"),
    **dict.fromkeys(["family medicine", "fm", "family practice", "gp", "general practice"], "207Q00000X"),
    **dict.fromkeys(["endocrinology", "endo"], "207RE0101X"),
    **dict.fromkeys(["dermatology", "derm"], "207N00000X"),
    **dict.fromkeys(["rheumatology", "rheum"], "207RR0500X"),
    **dict.fromkeys(["medical oncology", "med onc", "onc", "oncology", "hem onc"], "207RX0202X"),
    **dict.fromkeys(["neurology", "neuro"], "2084N0400X"),
    **dict.fromkeys(["gastroenterology", "gi", "gastro"], "207RG0100X"),
    **dict.fromkeys(["pulmonary disease", "pulm", "pulmonology"], "207RP1001X"),
    **dict.fromkeys(["fnp", "np", "nurse practitioner"], "363LF0000X"),
    **dict.fromkeys(["pa", "pa-c", "physician assistant"], "363A00000X"),
}
TAXONOMY_FORMAT = re.compile(r"^[0-9]{3}[0-9A-Z]{6}X$")

CREDENTIALS = {"MD": "MD", "DO": "DO", "NP": "NP", "FNP": "FNP", "PAC": "PA-C", "PA": "PA-C", "PHARMD": "PharmD",
               "RN": "RN", "PHD": "PhD"}
CRED_SUFFIX = re.compile(r"[,\s]+(M\.?D\.?|D\.?O\.?|F?N\.?P\.?|P\.?A\.?-?C\.?|PHARM\.?D\.?|PH\.?D\.?|R\.?N\.?)\s*$",
                         re.IGNORECASE)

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
STATE_LOOKUP = {**{k.lower(): k for k in STATES}, **{v.lower(): k for k, v in STATES.items()}}

# The customer's territory alignment (would come from their alignment file on a real deployment).
TERRITORIES = {
    "T-WEST-101": {"CA", "NV"},
    "T-WEST-102": {"WA", "OR"},
    "T-NE-201": {"MA", "VT", "NH", "ME", "PA"},
    "T-MW-301": {"IL", "WI", "MN"},
    "T-SE-401": {"GA", "FL"},
    "T-SW-501": {"TX", "AZ"},
}
_TERR_KEY = {re.sub(r"[^A-Z0-9]", "", t): t for t in TERRITORIES}

# States with notable restrictions on gifts/meals to HCPs (VT gift ban + disclosure law; MN $50/yr gift cap).
GIFT_LAW_STATES = {"VT": "Vermont gift ban & disclosure law", "MN": "Minnesota $50/yr gift limit"}

ACCESS = {
    **dict.fromkeys(["open", "accessible", "full access"], "open"),
    **dict.fromkeys(["appointment only", "appt only", "by appointment", "appointment"], "appointment_only"),
    **dict.fromkeys(["no see", "no-see", "nosee", "restricted", "no access"], "no_see"),
    **dict.fromkeys(["virtual only", "remote only"], "virtual_only"),
}
CHANNELS = {
    **dict.fromkeys(["in-person", "in person", "f2f", "face to face", "face-to-face", "live"], "in_person"),
    **dict.fromkeys(["virtual", "zoom", "teams", "video", "remote"], "virtual"),
    **dict.fromkeys(["phone", "call", "telephone"], "phone"),
    **dict.fromkeys(["email", "approved email", "ae"], "email"),
}
TRUE_TOKENS = {"y", "yes", "true", "1", "x"}
FALSE_TOKENS = {"n", "no", "false", "0"}
EMAIL = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$")
CSZ = re.compile(r"^(?P<city>.+?),\s*(?P<state>[A-Za-z .]+?)\s+(?P<zip>\d{4,5}(?:-\d{4})?)$")


def npi_luhn_ok(npi: str) -> bool:
    """NPI check digit: Luhn over '80840' + first 9 digits (CMS NPI standard)."""
    total = 0
    for i, ch in enumerate(reversed("80840" + npi)):
        d = int(ch)
        if i % 2 == 1:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _bool(v: Any) -> bool:
    if is_nullish(v):
        return False
    s = str(v).strip().lower()
    if s in TRUE_TOKENS:
        return True
    if s in FALSE_TOKENS:
        return False
    raise ValueError(f"unrecognized yes/no value {v!r}")


def _canon_credential(s: str) -> str:
    key = re.sub(r"[^A-Za-z]", "", s).upper()
    if key not in CREDENTIALS:
        raise ValueError(f"unrecognized credential {s!r}")
    return CREDENTIALS[key]


# --------------------------------------------------------------------------- normalized model

class Specialty(BaseModel):
    taxonomy_code: str
    display: str


class HCP(BaseModel):
    """One healthcare professional on the field team's target list, normalized from either CRM layout."""

    model_config = ConfigDict(extra="ignore")

    npi: str
    first_name: str
    middle_name: str | None = None
    last_name: str
    credentials: str
    specialty: Specialty
    line1: str
    line2: str | None = None
    city: str
    state: str
    zip: str = Field(pattern=r"^\d{5}(-\d{4})?$")
    phone: str | None = None
    email: str | None = None
    territory_id: str
    tier: int = Field(ge=1, le=3)
    rx_decile: int | None = Field(default=None, ge=0, le=10)
    license_no: str | None = None
    license_state: str | None = None
    license_exp: date | None = None
    email_opt_out: bool = False
    access_status: Literal["open", "appointment_only", "no_see", "virtual_only"] = "open"
    kol_flag: bool = False
    last_call_date: date | None = None
    last_call_channel: Literal["in_person", "virtual", "phone", "email"] | None = None

    # -- shape ---------------------------------------------------------------------------
    @model_validator(mode="before")
    @classmethod
    def _shape(cls, raw: Any, info: ValidationInfo) -> Any:
        if not isinstance(raw, dict):
            raise ValueError("record must be an object")
        data = remap_keys(raw, KEY_ALIASES)
        if "hcp_name" in data:
            src = clean_str(data.pop("hcp_name")) or ""
            name, creds = src, []
            while m := CRED_SUFFIX.search(name):  # "PATEL, ANJALI MD" / "Maria Garcia, PA-C"
                creds.insert(0, m.group(1))
                name = name[: m.start()]
            first, last = split_person_name(name)
            first, _, middle = first.partition(" ")
            data["first_name"], data["last_name"], data["middle_name"] = first, last, middle or None
            if creds and is_nullish(data.get("credentials")):
                data["credentials"] = creds[-1]
            note(info, "name", src, f"given={first}" + (f" middle={middle}" if middle else "") +
                 f" family={last}" + (f" creds={creds[-1]}" if creds else ""))
        if "city_state_zip" in data:
            src = clean_str(data.pop("city_state_zip")) or ""
            m = CSZ.match(src)
            if not m:
                raise ValueError(f"unparseable City/St/Zip {src!r}")
            data["city"], data["state"], data["zip"] = m["city"], m["state"], m["zip"]
            note(info, "city_state_zip", src, f"city={m['city']} state={m['state']} zip={m['zip']}")
        return data

    # -- identity --------------------------------------------------------------------------
    @field_validator("npi", mode="before")
    @classmethod
    def _npi(cls, v: Any, info: ValidationInfo) -> str:
        s = re.sub(r"\D", "", str(v or ""))
        if len(s) != 10:
            raise ValueError(f"NPI must be 10 digits, got {v!r}")
        if not npi_luhn_ok(s):
            raise ValueError(f"NPI {s} fails CMS Luhn check digit")
        note(info, "npi", v, s)
        return s

    @field_validator("first_name", "last_name", "middle_name", "line1", "line2", mode="before")
    @classmethod
    def _text(cls, v: Any) -> str | None:
        return clean_str(v)

    @field_validator("credentials", mode="before")
    @classmethod
    def _creds(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("credentials missing (needed to determine prescribing/sample eligibility)")
        out = _canon_credential(s)
        note(info, "credentials", v, out)
        return out

    @field_validator("specialty", mode="before")
    @classmethod
    def _specialty(cls, v: Any, info: ValidationInfo) -> Any:
        if isinstance(v, (dict, Specialty)):
            return v
        s = clean_str(v)
        if s is None:
            raise ValueError("specialty is missing")
        code = s.upper() if TAXONOMY_FORMAT.match(s.upper()) else SPECIALTY_ALIASES.get(s.lower())
        if code is None:
            raise ValueError(f"unrecognized specialty {v!r}")
        if code not in TAXONOMY:
            raise ValueError(f"{code} is not a recognized NUCC taxonomy code")
        note(info, "specialty", v, f"{TAXONOMY[code]} [{code}]")
        return {"taxonomy_code": code, "display": TAXONOMY[code]}

    # -- practice location ---------------------------------------------------------------------
    @field_validator("city", mode="before")
    @classmethod
    def _city(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("city is missing")
        out = title_name(s) if (s.islower() or s.isupper()) else s
        note(info, "city", v, out)
        return out

    @field_validator("state", "license_state", mode="before")
    @classmethod
    def _state(cls, v: Any, info: ValidationInfo) -> str | None:
        if info.field_name == "license_state" and is_nullish(v):
            return None
        code = STATE_LOOKUP.get((clean_str(v) or "").lower().rstrip("."))
        if code is None:
            raise ValueError(f"{v!r} is not a valid USPS state code")
        note(info, info.field_name, v, code)
        return code

    @field_validator("zip", mode="before")
    @classmethod
    def _zip(cls, v: Any, info: ValidationInfo) -> str:
        s = re.sub(r"[^\d-]", "", str(v or ""))
        base, _, plus4 = s.partition("-")
        if len(base) == 4:  # spreadsheet tools strip the leading zero of New England ZIPs
            base = "0" + base
            note(info, "zip", v, f"{base}{'-' + plus4 if plus4 else ''} (restored leading zero)")
        return f"{base}-{plus4}" if plus4 else base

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

    @field_validator("email", mode="before")
    @classmethod
    def _email(cls, v: Any, info: ValidationInfo) -> str | None:
        s = clean_str(v)
        if s is None:
            return None
        out = s.lower()
        if not EMAIL.match(out):
            note(info, "email", v, "dropped (invalid, non-blocking)")
            return None
        note(info, "email", v, out)
        return out

    # -- commercial segmentation ------------------------------------------------------------------
    @field_validator("territory_id", mode="before")
    @classmethod
    def _territory(cls, v: Any, info: ValidationInfo) -> str:
        key = re.sub(r"[^A-Z0-9]", "", str(v or "").upper())
        key = key if key.startswith("T") else "T" + key
        terr = _TERR_KEY.get(key)
        if terr is None:
            raise ValueError(f"unknown territory {v!r} (not in the customer's alignment file)")
        note(info, "territory_id", v, terr)
        return terr

    @field_validator("tier", mode="before")
    @classmethod
    def _tier(cls, v: Any, info: ValidationInfo) -> int:
        s = (clean_str(v) or "").lower().replace("tier", "").strip()
        out = {"a": 1, "b": 2, "c": 3}.get(s) or (int(s) if s.isdigit() else None)
        if out is None:
            raise ValueError(f"unrecognized tier {v!r}")
        if str(v).strip() != str(out):
            note(info, "tier", v, out)
        return out

    @field_validator("rx_decile", mode="before")
    @classmethod
    def _decile(cls, v: Any, info: ValidationInfo) -> int | None:
        if is_nullish(v):
            return None
        digits = re.sub(r"\D", "", str(v))
        if not digits:
            raise ValueError(f"unrecognized decile {v!r}")
        note(info, "rx_decile", v, int(digits))
        return int(digits)

    @field_validator("license_no", mode="before")
    @classmethod
    def _license(cls, v: Any, info: ValidationInfo) -> str | None:
        s = clean_str(v)
        if s is None:
            return None
        out = s.upper()
        note(info, "license_no", v, out)
        return out

    @field_validator("license_exp", "last_call_date", mode="before")
    @classmethod
    def _dates(cls, v: Any, info: ValidationInfo) -> date | None:
        if is_nullish(v):
            return None
        d = parse_date(v)
        note(info, info.field_name, v, d.isoformat())
        return d

    # -- engagement + compliance indicators ------------------------------------------------------
    @field_validator("email_opt_out", "kol_flag", mode="before")
    @classmethod
    def _flags(cls, v: Any, info: ValidationInfo) -> bool:
        out = _bool(v)
        if out:
            note(info, info.field_name, v, True)
        return out

    @field_validator("access_status", mode="before")
    @classmethod
    def _access(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v)
        if s is None:
            return "open"
        out = ACCESS.get(s.lower())
        if out is None:
            raise ValueError(f"unrecognized access status {v!r}")
        note(info, "access_status", v, out)
        return out

    @field_validator("last_call_channel", mode="before")
    @classmethod
    def _channel(cls, v: Any, info: ValidationInfo) -> str | None:
        s = clean_str(v)
        if s is None:
            return None
        out = CHANNELS.get(s.lower())
        if out is None:
            raise ValueError(f"unrecognized call channel {v!r}")
        note(info, "last_call_channel", v, out)
        return out

    # -- cross-field rules -------------------------------------------------------------------------
    @model_validator(mode="after")
    def _rules(self) -> "HCP":
        if self.last_call_date and self.last_call_date > date.today():
            raise ValueError(f"last call date {self.last_call_date} is in the future (likely a typo)")
        if self.license_state is None and self.license_no:
            self.license_state = self.state
        return self


# --------------------------------------------------------------------------- downstream handoff contract

FlagCode = Literal["SAMPLE_ELIGIBILITY_BLOCKED", "STATE_GIFT_LAW", "MEDICAL_ONLY_KOL", "EMAIL_CONSENT_OPT_OUT",
                   "TERRITORY_MISALIGNED"]
Queue = Literal["sample_ops", "compliance", "consent", "territory_ops"]


class Flag(BaseModel):
    code: FlagCode
    severity: Literal["warning", "error"]
    queue: Queue
    message: str


class WorkItem(BaseModel):
    """An HCP profile Synthio accepted that needs a data-stewardship decision before agents use it."""
    id: str
    npi_last4: str
    action: Literal["create", "update"]
    hcp: str = Field(description="Business contact display only: initial, surname, credentials")
    specialty: str
    state: str
    territory_id: str
    synthio_profile_id: str | None
    flags: list[Flag]


class Digest(BaseModel):
    run_id: str
    customer: str
    synced: int
    created: int
    updated: int
    agent_ready: int
    needs_review: int
    quarantined: int
    skipped: int
    retries: int
    territories: int


class SynthioHandoff(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    adapter: Literal["synthio"] = "synthio"
    channel: str
    digest: Digest | None
    items: list[WorkItem]


# --------------------------------------------------------------------------- adapter

def readiness_flags(rec: HCP) -> list[Flag]:
    """Commercial-compliance checks to clear before Jarvis/Ather act on this HCP."""
    flags: list[Flag] = []
    if rec.license_exp is None or rec.license_exp < date.today() or rec.license_state != rec.state:
        why = ("no state license on file" if rec.license_exp is None else
               f"{rec.license_state} license expired {rec.license_exp}" if rec.license_exp < date.today() else
               f"license is for {rec.license_state} but practice is in {rec.state}")
        flags.append(Flag(code="SAMPLE_ELIGIBILITY_BLOCKED", severity="error", queue="sample_ops",
                          message=f"{why}; PDMA requires a valid license in the practice state before sample "
                                  "requests can be fulfilled"))
    if rec.state in GIFT_LAW_STATES:
        flags.append(Flag(code="STATE_GIFT_LAW", severity="warning", queue="compliance",
                          message=f"{GIFT_LAW_STATES[rec.state]}; suppress meal/gift suggestions in rep briefs"))
    if rec.kol_flag:
        flags.append(Flag(code="MEDICAL_ONLY_KOL", severity="error", queue="compliance",
                          message="active KOL relationship; per the customer's commercial-medical firewall, route "
                                  "engagement through Medical Affairs, not field rep next-best-actions"))
    if rec.email_opt_out:
        flags.append(Flag(code="EMAIL_CONSENT_OPT_OUT", severity="warning", queue="consent",
                          message="opted out of approved email; exclude the email channel from follow-up suggestions"))
    if rec.state not in TERRITORIES[rec.territory_id]:
        home = next((t for t, states in TERRITORIES.items() if rec.state in states), "none")
        flags.append(Flag(code="TERRITORY_MISALIGNED", severity="warning", queue="territory_ops",
                          message=f"practice state {rec.state} isn't in {rec.territory_id}; alignment file suggests "
                                  f"{home}. Fix before territory calendars and briefs are generated"))
    return flags


class SynthioAdapter(Adapter):
    InputModel = HCP
    HandoffModel = SynthioHandoff
    note_priority = ["name", "specialty", "city_state_zip", "zip", "territory_id", "npi", "credentials",
                     "kol_flag", "email_opt_out", "access_status", "last_call_channel", "tier", "rx_decile",
                     "license_exp", "last_call_date", "state", "phone", "email"]

    def __init__(self, name, root):
        super().__init__(name, root)
        self._profiles: dict[str, dict[str, Any]] = {}  # mock server state: npi -> profile

    def raw_label(self, raw: dict[str, Any], index: int) -> str:
        for k in ("npi", "NPI #"):
            if raw.get(k):
                return f"NPI {str(raw[k]).strip()}"
        return f"row {index + 1}"

    def record_id(self, rec: HCP) -> str:
        return f"NPI {rec.npi}"

    def describe(self, rec: HCP) -> str:
        return (f"{rec.first_name[0]}. {rec.last_name}, {rec.credentials} · {rec.specialty.display} · "
                f"{rec.state} · {rec.territory_id}")

    # ---- map: HCP -> illustrative Synthio HCP-profile payload ----------------------------------
    def _profile_body(self, rec: HCP) -> dict[str, Any]:
        address = {"line1": rec.line1, "city": rec.city, "state": rec.state, "postalCode": rec.zip}
        if rec.line2:
            address["line2"] = rec.line2
        body: dict[str, Any] = {
            "name": {"given": rec.first_name, "family": rec.last_name,
                     **({"middle": rec.middle_name} if rec.middle_name else {})},
            "credentials": rec.credentials,
            "specialty": {"system": "http://nucc.org/provider-taxonomy", "code": rec.specialty.taxonomy_code,
                          "display": rec.specialty.display},
            "practiceAddress": address,
            "contact": {k: v for k, v in (("phone", rec.phone), ("email", rec.email)) if v},
            "territoryId": rec.territory_id,
            "segmentation": {"tier": rec.tier, **({"rxDecile": rec.rx_decile} if rec.rx_decile is not None else {})},
            "stateLicenses": ([{"state": rec.license_state, "number": rec.license_no,
                                "expiresOn": rec.license_exp.isoformat() if rec.license_exp else None}]
                              if rec.license_no else []),
            "consent": {"approvedEmail": "opted_out" if rec.email_opt_out else "not_recorded"},
            "engagement": {
                "accessStatus": rec.access_status,
                **({"lastInteraction": {"date": rec.last_call_date.isoformat(),
                                        **({"channel": rec.last_call_channel} if rec.last_call_channel else {})}}
                   if rec.last_call_date else {}),
            },
            "kol": rec.kol_flag,
        }
        return body

    def to_platform(self, rec: HCP, action: str) -> tuple[str, str, Any]:
        body = self._profile_body(rec)
        if action == "create":
            return "POST", "/v1/hcp-profiles", {"npi": rec.npi, **body}
        return "PATCH", f"/v1/hcp-profiles/{rec.npi}", body

    # ---- mock of the platform's server-side behavior -----------------------------------------
    @staticmethod
    def _allowed_channels(body: dict[str, Any]) -> list[str]:
        access = body["engagement"]["accessStatus"]
        channels = ["virtual", "phone"] + ([] if access in {"no_see", "virtual_only"} else ["in_person"])
        if body["consent"]["approvedEmail"] != "opted_out" and body["contact"].get("email"):
            channels.append("email")
        return sorted(channels)

    def platform_handler(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        if method == "POST" and path == "/v1/hcp-profiles":
            missing = [f for f in ("npi", "name", "specialty", "territoryId") if not body.get(f)]
            if missing:
                return 422, {"error": "validation_error", "message": f"missing {', '.join(missing)}"}
            npi = body["npi"]
            if npi in self._profiles:
                return 409, {"error": "conflict", "message": f"HCP profile for NPI {npi} already exists"}
            profile = {"profileId": f"hcp_{uuid.uuid5(uuid.NAMESPACE_URL, f'synthio:{npi}').hex[:12]}", **body}
            self._profiles[npi] = profile
            status = 201
        elif method == "PATCH" and path.startswith("/v1/hcp-profiles/"):
            npi = path.rsplit("/", 1)[-1]
            # Mock state lives for one run; the ledger only PATCHes profiles created on an earlier run.
            existing = self._profiles.get(npi) or {
                "profileId": f"hcp_{uuid.uuid5(uuid.NAMESPACE_URL, f'synthio:{npi}').hex[:12]}", "npi": npi}
            profile = {**existing, **body}
            self._profiles[npi] = profile
            status = 200
        else:
            return 404, {"error": "not_found", "message": path}
        return status, {
            "profileId": profile["profileId"],
            "npi": profile["npi"],
            "status": "indexed",
            "agents": ["jarvis", "ather"],
            "allowedChannels": self._allowed_channels(profile),
        }

    # ---- response handling --------------------------------------------------------------------
    def summarize_response(self, rec: HCP, response: Any) -> str:
        head = f"{response['profileId']} {response['status']} · channels: {','.join(response['allowedChannels'])}"
        flags = readiness_flags(rec)
        if not flags:
            return f"{head} [green]AGENT_READY[/]"
        color = "red" if any(f.severity == "error" for f in flags) else "yellow"
        return f"{head} [{color}]⚑ {', '.join(f.code for f in flags)}[/]"

    def build_handoff(self, synced: list[tuple[HCP, str, Any]], stats: dict[str, Any]) -> SynthioHandoff:
        items: list[WorkItem] = []
        for rec, action, response in synced:
            flags = readiness_flags(rec)
            if not flags:
                continue
            items.append(WorkItem(
                id=f"item:{rec.npi}:{sha256_of(rec.model_dump(mode='json'))[:10]}",
                npi_last4=f"…{rec.npi[-4:]}",
                action=action,  # type: ignore[arg-type]
                hcp=f"{rec.first_name[0]}. {rec.last_name}, {rec.credentials}",
                specialty=rec.specialty.display,
                state=rec.state,
                territory_id=rec.territory_id,
                synthio_profile_id=response.get("profileId"),
                flags=flags,
            ))
        digest = Digest(
            run_id=stats["run_id"], customer=self.config.customer, synced=stats["synced"],
            created=stats["created"], updated=stats["updated"], agent_ready=len(synced) - len(items),
            needs_review=len(items), quarantined=stats["quarantined"], skipped=stats["skipped"],
            retries=stats["retries"], territories=len({r.territory_id for r, _, _ in synced}),
        ) if synced else None
        return SynthioHandoff(channel=self.config.downstream.target, digest=digest, items=items)


ADAPTER = SynthioAdapter
