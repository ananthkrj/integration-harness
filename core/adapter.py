"""The adapter contract. Everything company-specific lives behind this interface;
everything in core/ is written once and never edited per prospect."""

from __future__ import annotations

import importlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

import yaml
from pydantic import BaseModel

from core.mock import FaultPlan

ADAPTERS_DIR = Path(__file__).resolve().parent.parent / "adapters"


@dataclass
class PlatformConfig:
    name: str
    base_url: str
    docs_note: str = ""
    rate_per_sec: float = 10
    concurrency: int = 4


@dataclass
class DownstreamConfig:
    tool: str
    target: str  # e.g. "#rcm-workqueue"
    live_env_var: str = ""  # env var holding the live webhook / token


@dataclass
class AdapterConfig:
    company: str
    vertical: str
    scenario: str
    customer: str
    source_system: str
    record_noun: str
    key_fields: list[str]
    platform: PlatformConfig
    downstream: DownstreamConfig
    faults: FaultPlan = field(default_factory=FaultPlan)
    input_file: str = "sample_dirty_input.json"

    @classmethod
    def load(cls, path: Path) -> "AdapterConfig":
        d = yaml.safe_load(path.read_text())
        return cls(
            company=d["company"],
            vertical=d["vertical"],
            scenario=d["scenario"],
            customer=d["customer"],
            source_system=d["source_system"],
            record_noun=d.get("record_noun", "record"),
            key_fields=list(d["idempotency"]["key_fields"]),
            platform=PlatformConfig(**d["platform"]),
            downstream=DownstreamConfig(**d["downstream"]),
            faults=FaultPlan.from_dict(d.get("faults")),
            input_file=d.get("input_file", "sample_dirty_input.json"),
        )


class Adapter(ABC):
    """Subclass in adapters/<name>/schema_map.py and expose it as ``ADAPTER``."""

    #: Pydantic model whose validators turn one messy raw record into a clean one.
    InputModel: ClassVar[type[BaseModel]]
    #: Root model handed to the TypeScript downstream step; types.ts is generated from it.
    HandoffModel: ClassVar[type[BaseModel]]
    #: Fields whose repairs are most worth showing first in logs (others follow).
    note_priority: ClassVar[list[str]] = []

    def __init__(self, name: str, root: Path):
        self.name = name
        self.root = root
        self.config = AdapterConfig.load(root / "config.yaml")

    # ---- input -----------------------------------------------------------
    def load_raw(self) -> list[dict[str, Any]]:
        data = json.loads((self.root / self.config.input_file).read_text())
        return data["records"] if isinstance(data, dict) else data

    def raw_label(self, raw: dict[str, Any], index: int) -> str:
        """Best-effort identifier for a record that failed validation."""
        for k, v in raw.items():
            if "id" in k.lower() and v:
                return str(v).strip()
        return f"row {index + 1}"

    # ---- per-record hooks ------------------------------------------------
    @abstractmethod
    def record_id(self, rec: BaseModel) -> str: ...

    @abstractmethod
    def describe(self, rec: BaseModel) -> str:
        """One short, domain-flavored line for logs (mind PII/PHI)."""

    @abstractmethod
    def to_platform(self, rec: BaseModel, action: str) -> tuple[str, str, Any]:
        """Map a clean record to (method, path, body) for the target platform's API."""

    @abstractmethod
    def platform_handler(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        """Mock of the platform's server-side behavior: returns (status, json)."""

    @abstractmethod
    def summarize_response(self, rec: BaseModel, response: Any) -> str:
        """One short line describing what the platform did with the record."""

    @abstractmethod
    def build_handoff(self, synced: list[tuple[BaseModel, str, Any]], stats: dict[str, Any]) -> BaseModel:
        """Build the downstream handoff from (record, action, platform_response) tuples."""


def load_adapter(name: str) -> Adapter:
    root = ADAPTERS_DIR / name
    if not (root / "schema_map.py").exists():
        available = ", ".join(list_adapters()) or "none"
        raise SystemExit(f"Unknown adapter {name!r}. Available: {available}")
    module = importlib.import_module(f"adapters.{name}.schema_map")
    cls = getattr(module, "ADAPTER")
    return cls(name, root)


def list_adapters() -> list[str]:
    return sorted(
        p.name for p in ADAPTERS_DIR.iterdir()
        if p.is_dir() and not p.name.startswith(("_", ".")) and (p / "schema_map.py").exists()
    )
