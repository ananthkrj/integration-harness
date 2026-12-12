"""Reflex adapter: an enterprise's legacy internal-tools CMDB export -> Reflex Cloud app deploy configs
(cloud.yml / `reflex deploy` vocabulary) -> ServiceNow change requests for the cutover CAB.

Reflex publishes no public REST API for hosting: apps are deployed with the `reflex deploy` CLI, configured by
`cloud.yml`, with secrets set as environment variables (`--env` / `--envfile` / Settings > Secrets). So the platform
here is an illustrative mock endpoint whose body uses the documented `cloud.yml` keys (name, description,
projectname, regions, vmtype, hostname, envfile, packages, include_db, strategy, provider) plus the
`--min-instances` / `--max-instances` flags. Region codes are the 18 documented Reflex Cloud regions; VM types are
the ones named in Reflex's docs (`reflex cloud vmtypes` is the source of truth).

All data is synthetic: the company, people, apps, phone numbers and hostnames are invented.
"""

from __future__ import annotations

import calendar
import re
import uuid
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from core.adapter import Adapter
from core.idempotency import sha256_of
from core.normalize import (
    clean_str, is_nullish, normalize_us_phone, note, parse_date, parse_money, remap_keys, split_list,
)

# --------------------------------------------------------------------------- reference data

KEY_ALIASES = {
    **dict.fromkeys(["asset_tag", "cmdb_id", "ci_id", "app"], "app_id"),
    **dict.fromkeys(["name", "application", "application_name"], "app_name"),
    **dict.fromkeys(["business_unit", "bu", "project", "projectname"], "project_name"),
    **dict.fromkeys(["owner", "app_owner", "owner_contact"], "owner_email"),
    **dict.fromkeys(["on_call", "on_call_#", "oncall", "on_call_phone", "pager"], "oncall_phone"),
    **dict.fromkeys(["stack", "framework", "current_stack"], "legacy_stack"),
    **dict.fromkeys(["hosting_region", "region", "location"], "regions"),
    **dict.fromkeys(["instance_size", "size", "vm_type", "machine_type"], "vmtype"),
    **dict.fromkeys(["deploy_strategy", "rollout", "rollout_strategy"], "strategy"),
    **dict.fromkeys(["url", "subdomain", "custom_subdomain"], "hostname"),
    **dict.fromkeys(["env_vars", "env", "environment", "secrets"], "secret_names"),
    **dict.fromkeys(["uses_sqlite", "sqlite", "local_db"], "include_db"),
    **dict.fromkeys(["data_class", "classification"], "data_classification"),
    **dict.fromkeys(["auth_method", "authentication"], "auth"),
    **dict.fromkeys(["budget_mo", "budget", "monthly_budget"], "monthly_budget_usd"),
    **dict.fromkeys(["cutover", "go_live", "go_live_date", "target_date"], "cutover_date"),
}

# Reflex Cloud regions (docs: /docs/hosting/regions) -> country.
REGIONS = {
    "ams": "NL", "arn": "SE", "bom": "IN", "cdg": "FR", "dfw": "US", "ewr": "US", "fra": "DE", "gru": "BR",
    "iad": "US", "jnb": "ZA", "lax": "US", "lhr": "GB", "nrt": "JP", "ord": "US", "sjc": "US", "sin": "SG",
    "syd": "AU", "yyz": "CA",
}
EU_UK = {"ams", "arn", "cdg", "fra", "lhr"}  # GDPR-scoped footprint (EU + UK adequacy)
REGION_ALIASES = {
    **dict.fromkeys(["virginia", "ashburn", "useast", "northernvirginia"], "iad"),
    **dict.fromkeys(["sanjose", "uswest", "siliconvalley"], "sjc"),
    **dict.fromkeys(["london", "uk"], "lhr"), "frankfurt": "fra", "amsterdam": "ams", "paris": "cdg",
    "stockholm": "arn", "chicago": "ord", "dallas": "dfw", "newark": "ewr", "secaucus": "ewr",
    "losangeles": "lax", "toronto": "yyz", "sydney": "syd", "tokyo": "nrt", "singapore": "sin",
    "mumbai": "bom", "saopaulo": "gru", "johannesburg": "jnb",
}
DEFAULT_REGIONS = {"sjc": 1}  # Reflex Cloud default when no region is configured

# VM type ids named in Reflex's docs (c<vCPU>m<GB>); `reflex cloud vmtypes` lists the live set.
VM_TYPES = {"c1m1", "c2m2", "c2m4", "c4m4"}
STRATEGIES = {"immediate", "rolling", "bluegreen", "canary"}

BUSINESS_UNITS = {
    **dict.fromkeys(["supplychain", "sc", "scm"], "Supply Chain"),
    **dict.fromkeys(["finance", "fin"], "Finance"),
    **dict.fromkeys(["operations", "ops", "plantops"], "Operations"),
    **dict.fromkeys(["commercial", "sales"], "Commercial"),
    **dict.fromkeys(["ehs", "safety"], "EHS"),
}
STACKS = {"streamlit": "streamlit", "dash": "dash", "plotly": "dash", "flask": "flask", "django": "django",
          "retool": "retool", "excel": "excel_vba", "vba": "excel_vba", "shiny": "shiny"}

DNS_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")


def luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def slug(s: str) -> str:
    return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9]+", "-", s.lower())).strip("-")


def parse_regions(v: Any) -> dict[str, int]:
    """'iad:2, lhr' / 'Virginia x2; London' / ['fra','ams'] / {'iad': 2} -> {'iad': 2, 'lhr': 1}."""
    if isinstance(v, dict):
        items = [f"{k}:{n}" for k, n in v.items()]
    elif isinstance(v, (list, tuple)):
        items = [str(i) for i in v]
    else:
        items = [] if is_nullish(v) else re.split(r"[;,+|]", str(v))
    out: dict[str, int] = {}
    unknown: list[str] = []
    for item in items:
        s = (clean_str(item) or "").lower()
        if not s:
            continue
        m = re.fullmatch(r"(.+?)\s*(?:[:=x×*]\s*|\(\s*)(\d+)\s*\)?", s)
        name, count = (m.group(1), int(m.group(2))) if m else (s, 1)
        key = re.sub(r"[^a-z0-9]", "", re.sub(r"\(.*?\)", "", name))
        code = key if key in REGIONS else REGION_ALIASES.get(key)
        if code is None:
            unknown.append(name.strip())
            continue
        out[code] = out.get(code, 0) + count
    if unknown:
        raise ValueError(f"{', '.join(repr(u) for u in unknown)} not a Reflex Cloud region "
                         f"(valid: {', '.join(sorted(REGIONS))})")
    return out


def parse_vmtype(v: Any) -> str:
    """'c2m4' / '2 vCPU / 4 GB' / '2cpu-4gb' -> 'c2m4'."""
    s = (clean_str(v) or "").lower()
    if not s:
        return "c1m1"
    if re.fullmatch(r"c\d+m\d+", s):
        out = s
    elif m := re.fullmatch(r"(\d+)\s*v?cpus?\s*[/,x-]?\s*(\d+)\s*(?:gb|gib|g)\s*(?:ram|mem(?:ory)?)?", s):
        out = f"c{m[1]}m{m[2]}"
    else:
        out = s
    if out not in VM_TYPES:
        raise ValueError(f"{v!r} is not a Reflex Cloud VM type ({', '.join(sorted(VM_TYPES))}; "
                         "see `reflex cloud vmtypes`)")
    return out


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
            leap = " (not a leap year)" if mo == 2 and d == 29 else ""
            raise ValueError(f"{s!r} is not a calendar date{leap}") from None
        raise


# --------------------------------------------------------------------------- normalized model

class InternalApp(BaseModel):
    """One legacy internal tool to be cut over onto Reflex Cloud, normalized from any inventory layout."""

    model_config = ConfigDict(extra="ignore")

    app_id: str
    app_name: str  # -> cloud.yml `name`
    project_name: str  # -> cloud.yml `projectname`
    owner_email: str
    oncall_phone: str | None = None
    legacy_stack: str
    regions: dict[str, int] = Field(min_length=1)
    vmtype: str = "c1m1"
    strategy: str = "immediate"
    hostname: str
    secret_names: list[str] = Field(default_factory=list)
    secrets_in_export: bool = False
    include_db: bool = False
    min_instances: int | None = None
    max_instances: int | None = None
    provider: Literal["reflex-cloud", "gcp"] = "reflex-cloud"
    data_classification: Literal["public", "internal", "confidential", "restricted"]
    residency: Literal["none", "EU", "US"] = "none"
    auth: Literal["sso", "basic", "none"]
    monthly_budget_usd: Decimal | None = None
    cutover_date: date

    @property
    def instances(self) -> int:
        return sum(self.regions.values())

    # -- shape ----------------------------------------------------------------
    @model_validator(mode="before")
    @classmethod
    def _shape(cls, raw: Any, info: ValidationInfo) -> Any:
        if not isinstance(raw, dict):
            raise ValueError("record must be an object")
        data = remap_keys(raw, KEY_ALIASES)
        # legacy 'Autoscale: 2-6' -> min/max instances
        if "autoscale" in data:
            packed = data.pop("autoscale")
            if m := re.fullmatch(r"\s*(\d+)\s*(?:-|to|–|\.\.)\s*(\d+)\s*", str(packed or "")):
                data["min_instances"], data["max_instances"] = int(m[1]), int(m[2])
                note(info, "autoscale", packed, f"min_instances={m[1]} max_instances={m[2]}")
        # legacy 'Data Class: Restricted (EU PII)' carries residency inline
        dc = clean_str(data.get("data_classification"))
        if dc and (m := re.search(r"\((EU|US)\b[^)]*\)", dc, re.I)) and is_nullish(data.get("residency")):
            data["residency"] = m.group(1).upper()
            data["data_classification"] = dc[: m.start()].strip()
            note(info, "data_classification", dc, f"{data['data_classification'].lower()} · residency={m.group(1).upper()}")
        # legacy 'Env Vars' may contain KEY=value pairs: keep names, drop values, remember they leaked
        sec = data.get("secret_names")
        if isinstance(sec, str) and "=" in sec:
            pairs = [p for p in re.split(r"[;\n]", sec) if p.strip()]
            data["secret_names"] = [p.split("=", 1)[0] for p in pairs]
            data["secrets_in_export"] = True
            note(info, "secret_names", f"{len(pairs)} KEY=value pairs",
                 f"{len(pairs)} names kept, values discarded (never stored or sent)")
        return data

    # -- identifiers ------------------------------------------------------------
    @field_validator("app_id", mode="before")
    @classmethod
    def _app_id(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("CMDB app id is missing")
        digits = re.sub(r"\D", "", s)
        if len(digits) != 5:
            raise ValueError(f"CMDB app id {s!r} is not APP-#####")
        if not luhn_ok(digits):
            raise ValueError(f"CMDB app id {s!r} fails its Luhn check digit (likely a transposed digit)")
        out = f"APP-{digits}"
        note(info, "app_id", v, out)
        return out

    @field_validator("app_name", mode="before")
    @classmethod
    def _name(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("app name is missing")
        out = slug(s)
        note(info, "app_name", v, out)
        return out

    @field_validator("project_name", mode="before")
    @classmethod
    def _project(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v)
        if s is None:
            raise ValueError("business unit / Reflex project is missing")
        out = BUSINESS_UNITS.get(re.sub(r"[^a-z]", "", s.lower()))
        if out is None:
            raise ValueError(f"business unit {s!r} has no Reflex project")
        note(info, "project_name", v, out)
        return out

    # -- people -------------------------------------------------------------------
    @field_validator("owner_email", mode="before")
    @classmethod
    def _owner(cls, v: Any, info: ValidationInfo) -> str:
        s = clean_str(v) or ""
        m = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", s)
        if not m:
            raise ValueError(f"no owner email in {v!r} (every app needs an accountable owner)")
        out = m.group(0).lower()
        note(info, "owner_email", v, out)
        return out

    @field_validator("oncall_phone", mode="before")
    @classmethod
    def _phone(cls, v: Any, info: ValidationInfo) -> str | None:
        if is_nullish(v):
            return None
        try:
            out = normalize_us_phone(v)
        except ValueError:
            note(info, "oncall_phone", v, "dropped (invalid, non-blocking)")
            return None
        note(info, "oncall_phone", v, out)
        return out

    # -- deploy config --------------------------------------------------------------
    @field_validator("legacy_stack", mode="before")
    @classmethod
    def _stack(cls, v: Any, info: ValidationInfo) -> str:
        s = (clean_str(v) or "").lower()
        out = next((STACKS[w] for w in re.findall(r"[a-z]+", s) if w in STACKS), None)
        if out is None:
            raise ValueError(f"unknown legacy stack {v!r}")
        note(info, "legacy_stack", v, out)
        return out

    @field_validator("regions", mode="before")
    @classmethod
    def _regions(cls, v: Any, info: ValidationInfo) -> dict[str, int]:
        out = parse_regions(v)
        if not out:
            out = dict(DEFAULT_REGIONS)
            note(info, "regions", v, "sjc:1 (Reflex Cloud default)")
            return out
        note(info, "regions", v, ", ".join(f"{k}:{n}" for k, n in out.items()))
        return out

    @field_validator("vmtype", mode="before")
    @classmethod
    def _vm(cls, v: Any, info: ValidationInfo) -> str:
        out = parse_vmtype(v)
        note(info, "vmtype", v, out)
        return out

    @field_validator("strategy", mode="before")
    @classmethod
    def _strategy(cls, v: Any, info: ValidationInfo) -> str:
        if is_nullish(v):
            return "immediate"
        out = re.sub(r"[^a-z]", "", str(v).lower())
        if out not in STRATEGIES:
            raise ValueError(f"deploy strategy {v!r} is not one of {', '.join(sorted(STRATEGIES))}")
        note(info, "strategy", v, out)
        return out

    @field_validator("hostname", mode="before")
    @classmethod
    def _hostname(cls, v: Any, info: ValidationInfo) -> str:
        s = (clean_str(v) or "").lower()
        s = re.sub(r"^[a-z]+://", "", s).split("/")[0].split(".")[0]  # full URL -> leftmost label
        out = slug(s)[:63].strip("-")
        if not DNS_LABEL.match(out):
            raise ValueError(f"hostname {v!r} cannot become a DNS label")
        note(info, "hostname", v, out)
        return out

    @field_validator("secret_names", mode="before")
    @classmethod
    def _secrets(cls, v: Any, info: ValidationInfo) -> list[str]:
        names = sorted({re.sub(r"[^A-Z0-9]+", "_", n.upper()).strip("_") for n in split_list(v)})
        bad = [n for n in names if not ENV_NAME.match(n)]
        if bad:
            raise ValueError(f"invalid environment variable names {bad}")
        if not isinstance(v, list):
            note(info, "secret_names", v, ", ".join(names))
        return names

    @field_validator("include_db", "secrets_in_export", mode="before")
    @classmethod
    def _bool(cls, v: Any, info: ValidationInfo) -> bool:
        if isinstance(v, bool):
            return v
        s = (clean_str(v) or "").lower()
        head = re.split(r"[^a-z0-9]+", s)[0] if s else ""
        out = head in {"y", "yes", "true", "1", "x", "sqlite"}
        if s not in {"y", "yes", "true", "1", "n", "no", "false", "0", ""}:
            note(info, info.field_name, v, out)
        return out

    @field_validator("min_instances", "max_instances", mode="before")
    @classmethod
    def _int(cls, v: Any) -> int | None:
        return None if is_nullish(v) else int(str(v).strip())

    @field_validator("provider", mode="before")
    @classmethod
    def _provider(cls, v: Any) -> str:
        s = (clean_str(v) or "reflex-cloud").lower()
        return "gcp" if "gcp" in s or "google" in s else "reflex-cloud"

    # -- governance -------------------------------------------------------------------
    @field_validator("data_classification", mode="before")
    @classmethod
    def _dc(cls, v: Any, info: ValidationInfo) -> str:
        s = (clean_str(v) or "").lower()
        out = {"public": "public", "internal": "internal", "internal only": "internal",
               "confidential": "confidential", "restricted": "restricted", "pii": "restricted"}.get(s)
        if out is None:
            raise ValueError(f"data classification {v!r} is not public/internal/confidential/restricted")
        return out

    @field_validator("residency", mode="before")
    @classmethod
    def _res(cls, v: Any) -> str:
        s = (clean_str(v) or "").upper()
        return s if s in {"EU", "US"} else "none"

    @field_validator("auth", mode="before")
    @classmethod
    def _auth(cls, v: Any, info: ValidationInfo) -> str:
        s = (clean_str(v) or "none").lower()
        out = "sso" if re.search(r"sso|saml|oidc", s) else "basic" if re.search(r"basic|password|shared", s) else "none"
        note(info, "auth", v, out)
        return out

    @field_validator("monthly_budget_usd", mode="before")
    @classmethod
    def _budget(cls, v: Any, info: ValidationInfo) -> Decimal | None:
        if is_nullish(v):
            return None
        out = parse_money(v)
        if not (isinstance(v, (int, float)) or re.fullmatch(r"\d+(\.\d+)?", str(v).strip())):
            note(info, "monthly_budget_usd", v, f"{out}")
        return out

    @field_validator("cutover_date", mode="before")
    @classmethod
    def _cutover(cls, v: Any, info: ValidationInfo) -> date:
        d = parse_strict_date(v)
        note(info, "cutover_date", v, d.isoformat())
        return d

    # -- cross-field rules --------------------------------------------------------------
    @model_validator(mode="after")
    def _rules(self) -> "InternalApp":
        if (self.min_instances is None) != (self.max_instances is None):
            raise ValueError("autoscaling needs both min_instances and max_instances")
        if self.min_instances is not None and not 1 <= self.min_instances <= self.max_instances:  # type: ignore[operator]
            raise ValueError(f"min_instances {self.min_instances} > max_instances {self.max_instances}")
        return self


# --------------------------------------------------------------------------- downstream handoff contract

FlagCode = Literal["SQLITE_NOT_PERSISTENT", "AUTOSCALE_GCP_ONLY", "SECRETS_EXPOSED_IN_EXPORT",
                   "DATA_RESIDENCY_VIOLATION", "SSO_REQUIRED"]
Queue = Literal["data_platform", "platform_eng", "security", "privacy"]

ASSIGNMENT_GROUP: dict[str, str] = {
    "data_platform": "Data Platform",
    "platform_eng": "Platform Engineering",
    "security": "Information Security",
    "privacy": "Privacy & Compliance",
}


class Flag(BaseModel):
    code: FlagCode
    severity: Literal["warning", "error"]
    queue: Queue
    message: str


class WorkItem(BaseModel):
    """A cutover Reflex accepted but held (or warned on) until a human signs off."""
    id: str
    app_id: str
    action: Literal["create", "update"]
    app_name: str
    project: str
    owner: str = Field(description="Minimum-necessary: owner initials only (no email / phone)")
    legacy_stack: str
    regions: str
    vmtype: str
    data_classification: str
    cutover_date: date
    deployment_status: Literal["queued", "held"]
    assignment_group: str
    deploy_ref: str
    flags: list[Flag]


class Digest(BaseModel):
    run_id: str
    customer: str
    synced: int
    created: int
    updated: int
    queued: int
    held: int
    needs_attention: int
    quarantined: int
    skipped: int
    retries: int
    instances: int
    monthly_budget_usd: str


class ReflexHandoff(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    adapter: Literal["reflex"] = "reflex"
    channel: str
    digest: Digest | None
    items: list[WorkItem]


# --------------------------------------------------------------------------- adapter

ENDPOINT = "/v1/apps"


def _initials(email: str) -> str:
    parts = [p for p in re.split(r"[._-]", email.split("@")[0]) if p]
    return "".join(p[0].upper() for p in parts[:2]) or "?"


class ReflexAdapter(Adapter):
    InputModel = InternalApp
    HandoffModel = ReflexHandoff
    note_priority = ["secret_names", "regions", "vmtype", "autoscale", "data_classification", "hostname",
                     "owner_email", "cutover_date", "auth", "oncall_phone", "monthly_budget_usd", "strategy",
                     "legacy_stack", "project_name", "app_name", "app_id", "include_db"]

    def raw_label(self, raw: dict[str, Any], index: int) -> str:
        v = remap_keys(raw, KEY_ALIASES).get("app_id")
        digits = re.sub(r"\D", "", str(v or ""))
        return f"APP-{digits}" if digits else super().raw_label(raw, index)

    def record_id(self, rec: InternalApp) -> str:
        return rec.app_id

    def describe(self, rec: InternalApp) -> str:
        regions = "+".join(f"{k}×{n}" if n > 1 else k for k, n in rec.regions.items())
        return f"{rec.app_name} · {rec.legacy_stack} → {rec.vmtype} @ {regions} · cutover {rec.cutover_date}"

    # ---- map: InternalApp -> cloud.yml-shaped deploy request ---------------------------------------
    def to_platform(self, rec: InternalApp, action: str) -> tuple[str, str, Any]:
        cloud_yml = {
            "name": rec.app_name,
            "description": f"Migrated from {rec.legacy_stack} · CMDB {rec.app_id}",
            "projectname": rec.project_name,
            "regions": dict(sorted(rec.regions.items())),
            "vmtype": rec.vmtype,
            "hostname": rec.hostname,
            "envfile": ".env",
            "packages": [],
            "include_db": rec.include_db,
            "strategy": rec.strategy,
            "provider": rec.provider,
        }
        body = {
            "cloud_yml": cloud_yml,
            # `reflex deploy --min-instances/--max-instances` (documented as Google Cloud only)
            **({"cli": {"min_instances": rec.min_instances, "max_instances": rec.max_instances}}
               if rec.min_instances is not None else {}),
            # names only: values are entered by the owner in Settings > Secrets, never shipped by the harness
            "secrets": [{"name": n, "sensitive": True} for n in rec.secret_names],
            "labels": {
                "cmdb_app_id": rec.app_id, "data_classification": rec.data_classification,
                "residency": rec.residency, "auth": rec.auth, "secrets_in_export": rec.secrets_in_export,
                "cutover_date": rec.cutover_date.isoformat(),
            },
        }
        if action == "create":
            return "POST", ENDPOINT, body
        return "PUT", f"{ENDPOINT}/{rec.app_name}", body

    # ---- mock of Reflex Cloud's server-side deploy checks ---------------------------------------
    def platform_handler(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        if not ((method == "POST" and path == ENDPOINT) or
                (method == "PUT" and re.fullmatch(rf"{ENDPOINT}/[a-z0-9-]+", path))):
            return 404, {"detail": f"Not Found: {method} {path}"}
        cfg, labels = body.get("cloud_yml", {}), body.get("labels", {})
        bad = [r for r in cfg.get("regions", {}) if r not in REGIONS]
        if bad or cfg.get("vmtype") not in VM_TYPES or cfg.get("strategy") not in STRATEGIES:
            return 422, {"detail": f"invalid deploy config (regions={bad}, vmtype={cfg.get('vmtype')!r})"}

        checks: list[dict[str, Any]] = []

        def check(code: str, severity: str, queue: str, msg: str) -> None:
            checks.append({"code": code, "severity": severity, "queue": queue, "message": msg})

        if cfg.get("include_db"):
            check("SQLITE_NOT_PERSISTENT", "error", "data_platform",
                  "include_db bundles the local SQLite file, which Reflex Cloud does not persist; move data to a "
                  "managed database and set DB_URL before cutover")
        if "cli" in body and cfg.get("provider") != "gcp":
            c = body["cli"]
            check("AUTOSCALE_GCP_ONLY", "warning", "platform_eng",
                  f"min/max instances {c['min_instances']}-{c['max_instances']} only apply on Google Cloud "
                  f"(Enterprise); on reflex-cloud capacity is the fixed regions count "
                  f"({sum(cfg['regions'].values())})")
        if labels.get("secrets_in_export"):
            names = ", ".join(s["name"] for s in body.get("secrets", []))
            check("SECRETS_EXPOSED_IN_EXPORT", "error", "security",
                  f"secret values appeared in the legacy CMDB export; rotate {names} and enter new values in "
                  "Settings > Secrets before cutover")
        if labels.get("residency") == "EU" and (out := sorted(set(cfg["regions"]) - EU_UK)):
            check("DATA_RESIDENCY_VIOLATION", "error", "privacy",
                  f"EU-resident data but deploying to {', '.join(f'{r} ({REGIONS[r]})' for r in out)}; "
                  f"restrict regions to {', '.join(sorted(EU_UK))}")
        if labels.get("data_classification") in {"confidential", "restricted"} and labels.get("auth") != "sso":
            check("SSO_REQUIRED", "error", "security",
                  f"{labels['data_classification']} data behind '{labels.get('auth')}' auth; enable workspace "
                  "SSO/SAML and role-based access before go-live")

        status = "held" if any(c["severity"] == "error" for c in checks) else "queued"
        update = method == "PUT"
        app_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"reflex:{cfg['name']}"))
        dep = sha256_of({"app": cfg["name"], "body": body})[:12]
        return (200 if update else 201), {
            "app": {"id": app_uuid, "name": cfg["name"], "project": cfg.get("projectname"),
                    "hostname": cfg.get("hostname")},
            "deployment": {"id": f"dep_{dep}", "status": status, "strategy": cfg["strategy"],
                           "regions": cfg["regions"], "vmtype": cfg["vmtype"]},
            "checks": checks,
        }

    # ---- response handling ----------------------------------------------------------------
    @staticmethod
    def _outcome(response: Any) -> tuple[str | None, str, list[dict[str, Any]]]:
        dep = (response or {}).get("deployment") or {}
        return dep.get("id"), dep.get("status", "unknown"), (response or {}).get("checks", [])

    def summarize_response(self, rec: InternalApp, response: Any) -> str:
        ref, status, checks = self._outcome(response)
        if checks:
            color = "red" if status == "held" else "yellow"
            return f"{ref} [{color}]{status.upper()}[/] [yellow]⚑ {', '.join(c['code'] for c in checks)}[/]"
        return f"{ref} [green]QUEUED[/] [dim]({rec.strategy}, {rec.instances} instance{'s' * (rec.instances > 1)})[/]"

    def build_handoff(self, synced: list[tuple[InternalApp, str, Any]], stats: dict[str, Any]) -> ReflexHandoff:
        items: list[WorkItem] = []
        queued = held = instances = 0
        budget = Decimal("0.00")
        for rec, action, response in synced:
            ref, status, checks = self._outcome(response)
            queued += status == "queued"
            held += status == "held"
            instances += rec.instances
            budget += rec.monthly_budget_usd or Decimal("0.00")
            if not checks:
                continue
            first = next((c for c in checks if c["severity"] == "error"), checks[0])
            items.append(WorkItem(
                id=f"item:{rec.app_id}:{sha256_of(rec.model_dump(mode='json'))[:10]}",
                app_id=rec.app_id,
                action=action,  # type: ignore[arg-type]
                app_name=rec.app_name,
                project=rec.project_name,
                owner=_initials(rec.owner_email),
                legacy_stack=rec.legacy_stack,
                regions=", ".join(f"{k}:{n}" for k, n in sorted(rec.regions.items())),
                vmtype=rec.vmtype,
                data_classification=rec.data_classification,
                cutover_date=rec.cutover_date,
                deployment_status=status,  # type: ignore[arg-type]
                assignment_group=ASSIGNMENT_GROUP[first["queue"]],
                deploy_ref=ref or "n/a",
                flags=[Flag(**c) for c in checks],
            ))
        digest = Digest(
            run_id=stats["run_id"], customer=self.config.customer, synced=stats["synced"],
            created=stats["created"], updated=stats["updated"], queued=queued, held=held,
            needs_attention=len(items), quarantined=stats["quarantined"], skipped=stats["skipped"],
            retries=stats["retries"], instances=instances, monthly_budget_usd=f"{budget:.2f}",
        ) if synced else None
        return ReflexHandoff(channel=self.config.downstream.target, digest=digest, items=items)


ADAPTER = ReflexAdapter
