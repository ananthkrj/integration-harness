"""Orchestrates: ingest -> normalize/validate -> dedupe -> map -> sync -> downstream (TS)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from core.adapter import Adapter
from core.idempotency import Action, IdempotencyStore, dedupe
from core.ingest import Quarantined, validate_all, write_dead_letter
from core.mock import MockPlatform
from core.typegen import REPO, ensure_types
from core.worker import Job, RetryPolicy, SyncWorker

console = Console(highlight=False)
STAGES = 6
MAX_NOTES = 3


def _short(v: Any, n: int = 28) -> str:
    s = repr(v) if isinstance(v, str) else str(v)
    return s if len(s) <= n else s[: n - 1] + "…"


def stage(i: int, title: str, sub: str = "") -> None:
    console.print()
    console.print(Text.assemble((f"[{i}/{STAGES}] ", "bold cyan"), (title, "bold"), ("  " + sub, "dim")))


def run(adapter: Adapter, *, live: bool = False, reset: bool = False, seed: int = 7, verbose: bool = False) -> int:
    cfg = adapter.config
    out = REPO / "out" / adapter.name
    if reset and out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    run_id = uuid.uuid4().hex[:8]

    down_mode = "LIVE" if live else "mock"
    console.print(Panel.fit(
        Text.assemble(
            ("Target    ", "dim"), (f"{cfg.company}", "bold magenta"), (f"  ·  {cfg.vertical}\n", "magenta"),
            ("Scenario  ", "dim"), (f"{cfg.scenario}\n", ""),
            ("Flow      ", "dim"), (f"{cfg.source_system} → {cfg.platform.name} → {cfg.downstream.tool} {cfg.downstream.target}\n", ""),
            ("Mode      ", "dim"), (f"platform: mock (seed {seed})  ·  downstream: {down_mode}  ·  run {run_id}", "dim"),
        ),
        title="[bold]FDE Integration Harness[/]", border_style="cyan",
    ))

    # 1. INGEST ------------------------------------------------------------
    raws = adapter.load_raw()
    layouts = len({frozenset(r.keys()) for r in raws})
    stage(1, "INGEST", f"{cfg.input_file}")
    console.print(f"  Loaded [bold]{len(raws)}[/] raw {cfg.record_noun}s from {cfg.customer}'s {cfg.source_system} "
                  f"[dim]({layouts} distinct field layouts)[/]")

    # 2. NORMALIZE + VALIDATE ----------------------------------------------
    stage(2, "NORMALIZE + VALIDATE", f"Pydantic v2 · {adapter.InputModel.__name__}")
    normalized, quarantined = validate_all(adapter, raws)
    repairs = 0
    for n in normalized:
        repairs += len(n.notes)
        console.print(f"  [green]✓[/] {adapter.record_id(n.record):<10} {adapter.describe(n.record)}")
        prio = {f: i for i, f in enumerate(adapter.note_priority)}
        notes = sorted(n.notes, key=lambda x: prio.get(x[0], len(prio)))
        shown = notes if verbose else notes[:MAX_NOTES]
        for field, before, after in shown:
            console.print(f"      [dim]{field:<16}[/] [yellow]{_short(before)}[/] [dim]→[/] [green]{_short(after, 48)}[/]")
        if len(n.notes) > len(shown):
            console.print(f"      [dim]… +{len(n.notes) - len(shown)} more fixes (--verbose)[/]")
    for q in quarantined:
        console.print(f"  [red]✗[/] {q.label:<10} [red]quarantined[/] → {q.reasons[0]}")
        for r in q.reasons[1:]:
            console.print(f"  {'':<12} [red]  also[/] → {r}")
    console.print(f"  [dim]{len(normalized)} valid · {repairs} field repairs · {len(quarantined)} quarantined → dead_letter.jsonl[/]")

    # 3. DEDUPE ------------------------------------------------------------
    store = IdempotencyStore(out / "state.db")
    prior = store.count()
    stage(3, "DEDUPE", f"SHA-256(canonical JSON of {', '.join(cfg.key_fields)}) · ledger has {prior} synced")
    dd = dedupe(
        (n.record for n in normalized),
        dump=lambda r: r.model_dump(mode="json"),
        key_fields=cfg.key_fields,
        namespace=adapter.name,
        store=store,
    )
    in_batch = [d for d in dd.skipped if store.get(d.key) is None]
    from_ledger = [d for d in dd.skipped if store.get(d.key) is not None]
    for d in in_batch:
        console.print(f"  [blue]=[/] {adapter.record_id(d.record):<10} exact replay inside export → skipped "
                      f"[dim](key {d.key[:10]}…)[/]")
    for old, new in dd.superseded:
        console.print(f"  [yellow]Δ[/] {adapter.record_id(new.record):<10} corrected revision supersedes earlier row "
                      f"[dim](changed: {', '.join(new.changed)})[/]")
    if from_ledger:
        uniq = list(dict.fromkeys(adapter.record_id(d.record) for d in from_ledger))
        ids = ", ".join(uniq[:4])
        more = f" +{len(uniq) - 4}" if len(uniq) > 4 else ""
        console.print(f"  [blue]↷[/] {len(from_ledger)} already synced & unchanged → skipped [dim]({ids}{more})[/]")
    for d in dd.to_sync:
        if d.action is Action.UPDATE:
            console.print(f"  [yellow]↺[/] {adapter.record_id(d.record):<10} changed since last sync → UPDATE")
    creates = sum(d.action is Action.CREATE for d in dd.to_sync)
    updates = len(dd.to_sync) - creates
    console.print(f"  [dim]{len(dd.to_sync)} to sync ({creates} create, {updates} update) · {len(dd.skipped)} skipped · "
                  f"{len(dd.superseded)} superseded[/]")

    # 4. MAP ---------------------------------------------------------------
    stage(4, "MAP", f"→ {cfg.platform.name} API shape")
    jobs: list[Job] = []
    shapes: Counter[str] = Counter()
    requests_log = []
    for d in dd.to_sync:
        method, path, body = adapter.to_platform(d.record, d.action.value)
        jobs.append(Job(id=adapter.record_id(d.record), idempotency_key=d.key, method=method, path=path,
                        body=body, meta=d))
        requests_log.append({"id": adapter.record_id(d.record), "method": method, "path": path, "body": body})
        for e in (body or {}).get("entry", []) if isinstance(body, dict) else []:
            shapes[f"{e['request']['method']} {e['resource']['resourceType']}"] += 1
    (out / "platform_requests.json").write_text(json.dumps(requests_log, indent=2, default=str))
    if shapes:
        console.print("  " + "  ·  ".join(f"{k} ×{v}" for k, v in sorted(shapes.items())))
    if cfg.platform.docs_note:
        console.print(f"  [dim]{cfg.platform.docs_note}[/]")
    console.print(f"  [dim]{len(jobs)} payloads → out/{adapter.name}/platform_requests.json[/]")

    # 5. SYNC --------------------------------------------------------------
    stage(5, "SYNC", f"async httpx · {cfg.platform.rate_per_sec:g} req/s token bucket · "
                     f"{cfg.platform.concurrency} concurrent · Idempotency-Key per {cfg.record_noun}")
    mock = MockPlatform(handler=adapter.platform_handler, faults=cfg.faults, seed=seed)
    retries = 0

    def on_event(kind: str, job: Job, info: dict[str, Any]) -> None:
        nonlocal retries
        if kind == "retry":
            retries += 1
            why = "Retry-After" if info["reason"] == "HTTP 429" else "backoff+jitter"
            console.print(f"  [yellow]↻[/] {job.id:<10} {info['reason']} → retry #{info['attempt'] - 1} "
                          f"in {info['delay']:.2f}s [dim]({why})[/]")
        elif kind == "fail":
            console.print(f"  [red]✗[/] {job.id:<10} {info['reason']} → dead letter")

    results = asyncio.run(_sync(jobs, cfg, mock, on_event, seed))
    synced: list[tuple[Any, str, Any]] = []
    sync_failed: list[Quarantined] = []
    for r in results:
        d = r.job.meta
        if r.ok:
            store.mark_synced(d.key, d.content, r.job.id, _ref(r.body))
            synced.append((d.record, d.action.value, r.body))
            replay = " [cyan]· replayed via Idempotency-Key, no duplicate write[/]" if r.replayed else ""
            tries = f" [dim](attempt {r.attempts})[/]" if r.attempts > 1 else ""
            console.print(f"  [green]✓[/] {r.job.id:<10} {r.status} {adapter.summarize_response(d.record, r.body)}"
                          f"{tries}{replay}")
        else:
            sync_failed.append(Quarantined(label=r.job.id, raw=r.job.body, reasons=[r.error or "unknown"], stage="sync"))
    store.close()
    write_dead_letter(out / "dead_letter.jsonl", quarantined + sync_failed)
    if jobs:
        console.print(f"  [dim]{len(synced)}/{len(jobs)} synced · {retries} retries · server-side writes: "
                      f"{mock.writes} (exactly-once ✓)[/]" if mock.writes == len(synced) else
                      f"  [red]{mock.writes} server writes for {len(synced)} records[/]")
    else:
        console.print("  [dim]nothing to sync[/]")

    # 6. DOWNSTREAM (TypeScript) ------------------------------------------
    stage(6, "DOWNSTREAM", f"TypeScript client → {cfg.downstream.tool} {cfg.downstream.target}")
    stats = {
        "run_id": run_id, "raw": len(raws), "valid": len(normalized), "quarantined": len(quarantined) + len(sync_failed),
        "skipped": len(dd.skipped), "superseded": len(dd.superseded), "synced": len(synced),
        "created": sum(a == "create" for _, a, _ in synced), "updated": sum(a == "update" for _, a, _ in synced),
        "retries": retries,
    }
    handoff = _merge_outbox(adapter, out, adapter.build_handoff(synced, stats))
    types_path = adapter.root / "types.ts"
    regenerated, digest = ensure_types(adapter.HandoffModel, types_path)
    console.print(f"  [dim]types.ts {'regenerated' if regenerated else 'in sync'} from "
                  f"{adapter.HandoffModel.__name__} (schema {digest})[/]")
    posted = _run_ts(adapter, out, live)

    # SUMMARY --------------------------------------------------------------
    t = Table(title=f"{cfg.company} · {cfg.customer}", title_style="bold", show_header=False, box=None, padding=(0, 2))
    rows = [
        (f"Raw {cfg.record_noun}s ingested", stats["raw"]),
        ("Normalized (field repairs)", f"{stats['valid']} ({repairs})"),
        ("Quarantined → dead letter", stats["quarantined"]),
        ("Duplicates skipped", stats["skipped"]),
        ("Superseded by corrections", stats["superseded"]),
        (f"Synced to {cfg.company}", f"{stats['synced']} ({stats['created']} create, {stats['updated']} update)"),
        ("Retries absorbed", stats["retries"]),
        (f"{cfg.downstream.tool} messages posted", posted),
    ]
    for k, v in rows:
        t.add_row(Text(k, style="dim"), Text(str(v), style="bold"))
    console.print()
    console.print(Panel.fit(t, border_style="green", subtitle=f"[dim]{time.perf_counter() - t0:.1f}s · out/{adapter.name}/[/]"))
    _ = handoff
    return 0


async def _sync(jobs, cfg, mock, on_event, seed):
    async with httpx.AsyncClient(base_url="https://mock.invalid", transport=mock.transport(), timeout=10) as client:
        worker = SyncWorker(client, rate_per_sec=cfg.platform.rate_per_sec, concurrency=cfg.platform.concurrency,
                            policy=RetryPolicy(), on_event=on_event, seed=seed)
        return await worker.run(jobs)


def _ref(body: Any) -> str | None:
    if isinstance(body, dict):
        for e in body.get("entry", []):
            loc = e.get("response", {}).get("location")
            if loc:
                return loc
    return None


def _merge_outbox(adapter: Adapter, out: Path, handoff):
    """Transactional-outbox semantics: items not yet acknowledged by the TS step are carried forward."""
    ledger_path = out / "downstream_ledger.json"
    posted = set(json.loads(ledger_path.read_text())) if ledger_path.exists() else set()
    data = handoff.model_dump(mode="json")
    prev_path = out / "handoff.json"
    if prev_path.exists():
        prev = json.loads(prev_path.read_text())
        new_ids = {i["id"] for i in data["items"]}
        carry = [i for i in prev.get("items", []) if i["id"] not in posted and i["id"] not in new_ids]
        data["items"] = carry + data["items"]
    handoff = adapter.HandoffModel.model_validate(data)
    prev_path.write_text(json.dumps(handoff.model_dump(mode="json"), indent=2))
    return handoff


def _run_ts(adapter: Adapter, out: Path, live: bool) -> int:
    tsx = REPO / "node_modules" / ".bin" / "tsx"
    cmd = [str(tsx), str(REPO / "core" / "ts" / "sync.ts"), "--adapter", adapter.name, "--out", str(out)]
    env = dict(os.environ)
    if live:
        var = adapter.config.downstream.live_env_var
        if not env.get(var):
            console.print(f"  [red]--live needs ${var}; falling back to mock[/]")
        else:
            cmd.append("--live")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=REPO)
    posted = 0
    assert proc.stdout
    for line in proc.stdout:
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            console.print(f"  [dim]{line.rstrip()}[/]")
            continue
        kind = ev.get("event")
        if kind == "post":
            posted += 1
            console.print(f"  [green]✓[/] {ev['status']} {ev['label']}"
                          + (f" [dim](attempt {ev['attempt']})[/]" if ev["attempt"] > 1 else ""))
        elif kind == "retry":
            console.print(f"  [yellow]↻[/] {ev['reason']} on {ev['label']} → retry in {ev['delay']:.2f}s [dim](Retry-After)[/]")
        elif kind == "skip":
            console.print(f"  [blue]↷[/] {ev['count']} messages already delivered (downstream ledger) → skipped")
        elif kind == "preview":
            console.print(Panel(ev["text"], title=f"[dim]{ev['title']}[/]", border_style="dim", width=78, padding=(0, 1)))
        elif kind == "info":
            console.print(f"  [dim]{ev['message']}[/]")
        elif kind == "error":
            console.print(f"  [red]✗ {ev['message']}[/]")
    proc.wait()
    if proc.returncode != 0:
        err = proc.stderr.read() if proc.stderr else ""
        console.print(f"  [red]TypeScript step failed (exit {proc.returncode})[/]\n[dim]{err[-1500:]}[/]")
    return posted
