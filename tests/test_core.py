from datetime import date
from decimal import Decimal

import httpx
import pytest
from pydantic import BaseModel

from core.idempotency import Action, IdempotencyStore, canonical_json, dedupe, key_hash
from core.mock import FaultPlan, MockPlatform
from core.normalize import normalize_us_phone, parse_date, parse_money, remap_keys, split_person_name
from core.worker import Job, RetryPolicy, SyncWorker


# ---------------------------------------------------------------- normalize
@pytest.mark.parametrize("raw", ["03/07/1984", "1984-3-7", "7-Mar-1984", "19840307", "Mar 7, 1984", "1984-03-07T10:00:00Z"])
def test_parse_date_formats(raw):
    assert parse_date(raw) == date(1984, 3, 7)


def test_parse_date_rejects_garbage():
    with pytest.raises(ValueError):
        parse_date("N/A")


@pytest.mark.parametrize("raw", ["(415) 555-0134", "415.555.0134", "+1 415 555 0134", "4155550134 x12"])
def test_phone_e164(raw):
    assert normalize_us_phone(raw) == "+14155550134"


def test_money_and_names_and_keys():
    assert parse_money("$1,450.00") == Decimal("1450.00")
    assert parse_money("(40)") == Decimal("-40.00")
    assert split_person_name("DOE, JANE") == ("Jane", "Doe")
    assert split_person_name("marcus o'NEIL") == ("Marcus", "O'Neil")
    assert remap_keys({"PatientName": "x", "Chart No": 1, "DOB": "y"}, {"chart_no": "mrn"}) == \
        {"patient_name": "x", "mrn": 1, "dob": "y"}


# ---------------------------------------------------------------- idempotency
def test_canonical_json_is_order_invariant():
    assert canonical_json({"b": 1, "a": [1, {"d": 2, "c": 3}]}) == canonical_json({"a": [1, {"c": 3, "d": 2}], "b": 1})
    assert key_hash({"id": "X", "n": 1}, ["id"], "ns") == key_hash({"n": 2, "id": "X"}, ["id"], "ns")


class Rec(BaseModel):
    id: str
    amount: Decimal


def _dedupe(recs, store):
    return dedupe(recs, dump=lambda r: r.model_dump(mode="json"), key_fields=["id"], namespace="t", store=store)


def test_dedupe_create_skip_update_across_runs(tmp_path):
    store = IdempotencyStore(tmp_path / "s.db")
    r1 = _dedupe([Rec(id="A", amount=1), Rec(id="A", amount=1), Rec(id="B", amount=2)], store)
    assert [d.action for d in r1.to_sync] == [Action.CREATE, Action.CREATE]
    assert len(r1.skipped) == 1  # in-batch exact replay
    for d in r1.to_sync:
        store.mark_synced(d.key, d.content, d.record.id, None)

    r2 = _dedupe([Rec(id="A", amount=1), Rec(id="B", amount=3)], store)
    assert [(d.record.id, d.action) for d in r2.to_sync] == [("B", Action.UPDATE)]
    assert [d.record.id for d in r2.skipped] == ["A"]


def test_dedupe_last_write_wins_in_batch(tmp_path):
    r = _dedupe([Rec(id="A", amount=1), Rec(id="A", amount=5)], IdempotencyStore(tmp_path / "s.db"))
    assert len(r.to_sync) == 1 and r.to_sync[0].record.amount == 5
    assert r.superseded[0][1].changed == ["amount"]


# ---------------------------------------------------------------- worker + mock
async def _no_sleep(_):
    return None


def _job(i="J1"):
    return Job(id=i, idempotency_key=f"key-{i}", method="POST", path="/x", body={"i": i})


async def test_worker_retries_429_then_succeeds():
    calls = []

    def handler(req):
        calls.append(req.headers["Idempotency-Key"])
        if len(calls) < 3:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(201, json={"ok": True})

    slept = []

    async def sleep(s):
        slept.append(s)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://t") as c:
        res = await SyncWorker(c, rate_per_sec=1000, sleep=sleep).send(_job())
    assert res.ok and res.attempts == 3
    assert slept == [2.0, 2.0]  # honored Retry-After
    assert set(calls) == {"key-J1"}  # same idempotency key on every attempt


async def test_worker_does_not_retry_client_errors():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(422, json={"e": 1})),
                                 base_url="http://t") as c:
        res = await SyncWorker(c, rate_per_sec=1000, sleep=_no_sleep).send(_job())
    assert not res.ok and res.attempts == 1 and res.status == 422


async def test_worker_gives_up_after_max_attempts():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503)), base_url="http://t") as c:
        res = await SyncWorker(c, rate_per_sec=1000, policy=RetryPolicy(max_attempts=3), sleep=_no_sleep).send(_job())
    assert not res.ok and res.attempts == 3


async def test_commit_then_timeout_is_exactly_once():
    mock = MockPlatform(handler=lambda m, p, b: (201, {"id": b["i"]}),
                        faults=FaultPlan(commit_then_timeout=1.0, latency_s=0), seed=1)
    async with httpx.AsyncClient(transport=mock.transport(), base_url="http://t") as c:
        res = await SyncWorker(c, rate_per_sec=1000, sleep=_no_sleep).send(_job())
    assert res.ok and res.replayed and res.attempts == 2
    assert mock.writes == 1  # server did the work once despite the client retrying
