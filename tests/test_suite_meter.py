from pathlib import Path
import runpy
import sqlite3
from threading import Event

import httpx
import pytest


SUITE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "examples/evaluate_b2_suite.py"))


def meter(tmp_path, handler, cap=8_000_000):
    ledger = tmp_path / "cost.db"
    with sqlite3.connect(ledger) as db:
        db.execute("CREATE TABLE requests(id PRIMARY KEY, trial, amount, pending, prompt, hit, output)")
    client = httpx.Client(base_url="https://example.invalid", transport=httpx.MockTransport(handler))
    return SUITE["Meter"](client, ledger, cap, 0, "trial", Event()), ledger


def test_settlement_counts_cache_and_output(tmp_path):
    usage = {"prompt_tokens": 100, "completion_tokens": 10, "prompt_cache_hit_tokens": 60}
    counter, ledger = meter(tmp_path, lambda request: httpx.Response(200, json={"usage": usage}))
    with counter.client:
        counter.post("/chat", json={"max_tokens": 2048})
    with sqlite3.connect(ledger) as db:
        assert db.execute("SELECT amount,pending FROM requests").fetchone() == (16_240, 0)


def test_refuse_before_sending_if_reservation_would_exceed_cap(tmp_path):
    counter, _ = meter(tmp_path, lambda request: pytest.fail("unreserved request"), cap=1)
    with counter.client, pytest.raises(RuntimeError, match="budget exhausted"):
        counter.post("/chat", json={"max_tokens": 2048})


def test_missing_usage_retains_full_reservation_and_stops(tmp_path):
    counter, ledger = meter(tmp_path, lambda request: httpx.Response(200, json={}))
    with counter.client, pytest.raises(KeyError):
        counter.post("/chat", json={"max_tokens": 2048})
    with sqlite3.connect(ledger) as db:
        amount, pending = db.execute("SELECT amount,pending FROM requests").fetchone()
    assert amount > 0 and pending and counter.stop.is_set()
