"""<Company> adapter: <source system> -> <Company API shape> -> <downstream tool>.

Contract (see core/adapter.py): InputModel, HandoffModel, record_id, describe, to_platform,
platform_handler, summarize_response, build_handoff. All data is synthetic.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from core.adapter import Adapter
from core.idempotency import sha256_of
from core.normalize import clean_str, note, parse_date, remap_keys

KEY_ALIASES = {"id": "shipment_id"}


class Record(BaseModel):
    model_config = ConfigDict(extra="ignore")
    shipment_id: str
    ship_date: date

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, raw: Any, info: ValidationInfo) -> Any:
        return remap_keys(raw, KEY_ALIASES)

    @field_validator("ship_date", mode="before")
    @classmethod
    def _date(cls, v: Any, info: ValidationInfo) -> date:
        d = parse_date(v)
        note(info, "ship_date", v, d.isoformat())
        return d


class Flag(BaseModel):
    code: Literal["EXAMPLE_FLAG"]
    message: str


class WorkItem(BaseModel):
    id: str
    record_id: str
    action: Literal["create", "update"]
    flags: list[Flag]


class Handoff(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    adapter: Literal["_template"] = "_template"
    channel: str
    digest: dict[str, Any] | None
    items: list[WorkItem]  # contract: every item has a stable `id`


class TemplateAdapter(Adapter):
    InputModel = Record
    HandoffModel = Handoff
    note_priority: list[str] = []

    def record_id(self, rec: Record) -> str:
        return rec.shipment_id

    def describe(self, rec: Record) -> str:
        return f"ships {rec.ship_date}"

    def to_platform(self, rec: Record, action: str) -> tuple[str, str, Any]:
        return ("POST" if action == "create" else "PUT"), "/v1/shipments", rec.model_dump(mode="json")

    def platform_handler(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        return 201, {"id": f"shp_{sha256_of(body)[:8]}", "status": "accepted", "flags": []}

    def summarize_response(self, rec: Record, response: Any) -> str:
        return f"{response['id']} {response['status']}"

    def build_handoff(self, synced, stats) -> Handoff:
        items = [WorkItem(id=f"item:{r.shipment_id}:{sha256_of(r.model_dump(mode='json'))[:10]}",
                          record_id=r.shipment_id, action=a, flags=[Flag(**f) for f in resp["flags"]])
                 for r, a, resp in synced if resp["flags"]]
        return Handoff(channel=self.config.downstream.target, digest=stats if synced else None, items=items)


ADAPTER = TemplateAdapter
