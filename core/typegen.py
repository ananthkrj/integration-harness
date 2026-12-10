"""Pydantic -> JSON Schema -> TypeScript.

Python is the single source of truth for the downstream contract; adapters/<name>/types.ts
is regenerated whenever the schema hash changes, so the TS client can never drift.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from pydantic import BaseModel

REPO = Path(__file__).resolve().parent.parent
JSON2TS = REPO / "node_modules" / ".bin" / "json2ts"


def _strip_field_titles(node):
    """Pydantic titles every field; json2ts would emit a type alias per title. Keep model titles only."""
    if isinstance(node, dict):
        for key, sub in node.items():
            if key == "properties":
                for prop in sub.values():
                    prop.pop("title", None)
            _strip_field_titles(sub)
    elif isinstance(node, list):
        for sub in node:
            _strip_field_titles(sub)
    return node


def ensure_types(model: type[BaseModel], out: Path) -> tuple[bool, str]:
    """Returns (regenerated?, short schema hash)."""
    schema = _strip_field_titles(model.model_json_schema(mode="serialization"))
    digest = hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()[:12]
    marker = f"schema-sha256: {digest}"
    if out.exists() and marker in out.read_text().split("\n", 3)[1]:
        return False, digest
    if not JSON2TS.exists():
        raise SystemExit("json2ts not found - run `npm install` first")
    banner = (
        "/* eslint-disable */\n"
        f"// {marker}\n"
        f"// AUTO-GENERATED from {model.__module__}.{model.__name__} by core/typegen.py. Do not edit."
    )
    tmp = out.with_suffix(".schema.json")
    tmp.write_text(json.dumps(schema, indent=2))
    try:
        subprocess.run(
            [str(JSON2TS), "-i", str(tmp), "-o", str(out), "--bannerComment", banner,
             "--additionalProperties", "false", "--unreachableDefinitions"],
            check=True, capture_output=True, text=True,
        )
    finally:
        tmp.unlink(missing_ok=True)
    return True, digest
