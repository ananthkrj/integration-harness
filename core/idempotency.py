"""Deterministic SHA-256 idempotency.

Two hashes per record:
  * key_hash     - identity (adapter-chosen business key fields, e.g. encounter_id).
  * content_hash - the full normalized record.

Hashes are computed over *canonical JSON* (sorted keys, no whitespace, normalized
scalars) of the *normalized* record, so whitespace / casing / key-order / date
format differences in the raw payload can never defeat dedup.

Decision table (in-batch + across runs, persisted in SQLite):
  new key                         -> CREATE
  known key, same content         -> SKIP     (already synced, replay-safe)
  known key, different content    -> UPDATE   (customer re-sent a corrected record)
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Sequence


def _default(o: Any) -> Any:
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    if isinstance(o, Decimal):
        return format(o.normalize(), "f")
    if isinstance(o, Enum):
        return o.value
    if isinstance(o, (set, frozenset)):
        return sorted(o)
    raise TypeError(f"not canonicalizable: {type(o).__name__}")


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_default)


def sha256_of(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def key_hash(record: dict[str, Any], key_fields: Sequence[str], namespace: str) -> str:
    missing = [f for f in key_fields if record.get(f) in (None, "")]
    if missing:
        raise ValueError(f"idempotency key fields missing: {missing}")
    return sha256_of({"ns": namespace, **{f: record[f] for f in key_fields}})


def diff_fields(a: dict[str, Any], b: dict[str, Any]) -> list[str]:
    return sorted(k for k in a.keys() | b.keys() if canonical_json(a.get(k)) != canonical_json(b.get(k)))


class Action(str, Enum):
    CREATE = "create"
    UPDATE = "update"
    SKIP = "skip"


@dataclass
class Decision:
    record: Any
    key: str
    content: str
    action: Action
    changed: list[str] = field(default_factory=list)


@dataclass
class DedupResult:
    to_sync: list[Decision]
    skipped: list[Decision]
    superseded: list[tuple[Decision, Decision]]  # (older, newer) within the same batch


class IdempotencyStore:
    """Tiny SQLite ledger of what has been successfully synced."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS synced ("
            " key TEXT PRIMARY KEY, content TEXT NOT NULL, record_id TEXT,"
            " platform_ref TEXT, synced_at TEXT NOT NULL)"
        )

    def get(self, key: str) -> str | None:
        row = self.db.execute("SELECT content FROM synced WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def mark_synced(self, key: str, content: str, record_id: str, platform_ref: str | None) -> None:
        self.db.execute(
            "INSERT INTO synced VALUES (?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET"
            " content=excluded.content, platform_ref=excluded.platform_ref, synced_at=excluded.synced_at",
            (key, content, record_id, platform_ref, datetime.now(timezone.utc).isoformat()),
        )
        self.db.commit()

    def count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM synced").fetchone()[0]

    def close(self) -> None:
        self.db.close()


def dedupe(
    records: Iterable[Any],
    *,
    dump,  # record -> dict (normalized, JSON-able)
    key_fields: Sequence[str],
    namespace: str,
    store: IdempotencyStore,
) -> DedupResult:
    """Collapse in-batch duplicates (last write wins), then diff against the ledger."""
    latest: dict[str, Decision] = {}
    skipped: list[Decision] = []
    superseded: list[tuple[Decision, Decision]] = []
    dumps: dict[int, dict[str, Any]] = {}

    for rec in records:
        data = dump(rec)
        k = key_hash(data, key_fields, namespace)
        d = Decision(record=rec, key=k, content=sha256_of(data), action=Action.CREATE)
        dumps[id(d)] = data
        prev = latest.get(k)
        if prev is None:
            latest[k] = d
        elif prev.content == d.content:
            d.action = Action.SKIP
            skipped.append(d)  # exact replay inside the same export
        else:
            d.changed = diff_fields(dumps[id(prev)], data)
            superseded.append((prev, d))
            latest[k] = d

    to_sync: list[Decision] = []
    for k, d in latest.items():
        prior = store.get(k)
        if prior is None:
            d.action = Action.CREATE
            to_sync.append(d)
        elif prior == d.content:
            d.action = Action.SKIP
            skipped.append(d)
        else:
            d.action = Action.UPDATE
            to_sync.append(d)
    return DedupResult(to_sync=to_sync, skipped=skipped, superseded=superseded)
