"""Validation stage: raw dicts -> clean Pydantic models, or quarantine with reasons."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from core.adapter import Adapter


@dataclass
class Normalized:
    record: BaseModel
    notes: list[tuple[str, Any, Any]]  # (field, before, after)


@dataclass
class Quarantined:
    label: str
    raw: dict[str, Any]
    reasons: list[str]
    stage: str = "validation"


def _fmt_error(err: dict[str, Any]) -> str:
    loc = ".".join(str(p) for p in err["loc"] if p != "__root__") or "record"
    msg = err["msg"].removeprefix("Value error, ")
    return f"{loc}: {msg}"


def validate_all(adapter: Adapter, raws: list[dict[str, Any]]) -> tuple[list[Normalized], list[Quarantined]]:
    ok: list[Normalized] = []
    bad: list[Quarantined] = []
    for i, raw in enumerate(raws):
        ctx: dict[str, Any] = {"notes": []}
        try:
            rec = adapter.InputModel.model_validate(raw, context=ctx)
        except ValidationError as exc:
            reasons = list(dict.fromkeys(_fmt_error(e) for e in exc.errors(include_url=False)))
            bad.append(Quarantined(label=adapter.raw_label(raw, i), raw=raw, reasons=reasons))
        else:
            ok.append(Normalized(record=rec, notes=ctx["notes"]))
    return ok, bad


def write_dead_letter(path: Path, items: list[Quarantined]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for q in items:
            f.write(json.dumps({"id": q.label, "stage": q.stage, "reasons": q.reasons, "raw": q.raw}, default=str) + "\n")
