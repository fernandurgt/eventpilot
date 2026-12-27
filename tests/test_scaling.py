"""Scalability slice: observability, idempotency, outbox, pool config."""

import json
import logging
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import IdempotencyKey, OutboxEvent, Session, User, pool_settings
from app.main import app
from app.observability import JsonFormatter, request_id_var
from app.outbox import backoff_delay, enqueue, file_sink, process_batch, prune_idempotency_keys
from tests.conftest import confirm, make_event, make_proposal


def confirmed_event(c, date="2031-03-15"):
    e = make_event(c, date=date)
    p = make_proposal(c, e["id"])
    assert c.post(f"/api/v1/proposals/{p['id']}/send", json={}).status_code == 200
    assert confirm(c, e["id"], p["id"]).status_code == 200
    return e, p


def org_id_for(c):
    with Session() as s:
        return s.scalar(select(User.org_id).where(User.email == c.email))


def outbox_rows(event_id):
    with Session() as s:
        return list(
            s.scalars(
                select(OutboxEvent)
                .where(OutboxEvent.aggregate_id == event_id)
                .order_by(OutboxEvent.created_at, OutboxEvent.id)
            )
        )


# --- observability -------------------------------------------------------


def test_request_id_echoed_generated_and_sanitized(account):
    r = account.get("/api/v1/dashboard", headers={"X-Request-ID": "trace-123_ABC"})
    assert r.headers["x-request-id"] == "trace-123_ABC"

    r = account.get("/api/v1/dashboard")
    assert len(r.headers["x-request-id"]) == 32  # generated uuid hex

    # Arbitrary client input is never reflected back.
    r = account.get("/api/v1/dashboard", headers={"X-Request-ID": "bad id\nwith junk!"})
    assert r.headers["x-request-id"] != "bad id\nwith junk!"
    assert len(r.headers["x-request-id"]) == 32


def test_metrics_expose_route_templates_not_ids_or_pii(account):
    e = make_event(account, date="2031-04-01")
    account.get("/api/v1/dashboard")
    r = TestClient(app).get("/metrics")
    assert r.status_code == 200
    assert "text/plain" in r.headers["content-type"]
    body = r.text
    assert "http_requests_total" in body
    assert "http_request_duration_seconds_bucket" in body
    assert 'route="/api/v1/dashboard"' in body
    assert "outbox_events_enqueued_total" in body
    # Bounded cardinality + privacy: no raw ids, no emails in labels.
    assert e["id"] not in body
    assert account.email not in body


def test_readyz_ok_and_503_when_db_down_but_healthz_stays_up(account):
    assert account.get("/readyz").status_code == 200

    from app.auth import db as db_dep

    class BrokenSession:
        def execute(self, *_a, **_k):
            raise RuntimeError("database unreachable")

    def broken_db():
        yield BrokenSession()

    app.dependency_overrides[db_dep] = broken_db
    try:
        client = TestClient(app, base_url="https://test")
        assert client.get("/readyz").status_code == 503
        # Liveness must not depend on the DB (no restart loops on DB outage).
        assert client.get("/healthz").status_code == 200
    finally:
        app.dependency_overrides.pop(db_dep, None)


def test_json_log_formatter_is_structured_and_pii_free():
    record = logging.LogRecord(
        "eventpilot", logging.INFO, __file__, 1, "http request", (), None
    )
    record.event = "http_request"
    record.method = "POST"
    record.route = "/api/v1/events/{event_id}/payments"
    record.status = 201
    record.duration_ms = 3.5
    token = request_id_var.set("req-42")
    try:
        payload = json.loads(JsonFormatter().format(record))
    finally:
        request_id_var.reset(token)
    assert payload["request_id"] == "req-42"
    assert payload["route"] == "/api/v1/events/{event_id}/payments"
    assert payload["status"] == 201
    assert "email" not in payload and "path" not in payload


def test_pool_settings_defaults_overrides_and_validation():
    assert pool_settings({}) == {
        "pool_size": 5, "max_overflow": 10, "pool_timeout": 30, "pool_recycle": 1800,
    }
    assert pool_settings({"DB_POOL_SIZE": "20", "DB_MAX_OVERFLOW": "0"})["pool_size"] == 20
    with pytest.raises(ValueError):
        pool_settings({"DB_POOL_SIZE": "lots"})
    with pytest.raises(ValueError):
        pool_settings({"DB_POOL_SIZE": "0"})


# --- idempotency ---------------------------------------------------------


def test_payment_idempotency_replay_and_conflict(account):
    e, _p = confirmed_event(account)
    url = f"/api/v1/events/{e['id']}/payments"
    body = {"amount": "100.00", "method": "Transfer"}
    first = account.post(url, json=body, headers={"Idempotency-Key": "pay-key-1"})
    assert first.status_code == 201 and first.json()["balance"] == "450.00"
    assert "idempotency-replayed" not in first.headers

    replay = account.post(url, json=body, headers={"Idempotency-Key": "pay-key-1"})
    assert replay.status_code == 201
    assert replay.headers["idempotency-replayed"] == "true"
    assert replay.json() == first.json()  # verbatim stored response

    # Applied exactly once: balance and outbox prove it.
    rows = account.get("/api/v1/events?status=CONFIRMED").json()["items"]
    assert next(r for r in rows if r["id"] == e["id"])["balance"] == "450.00"
    payments = [r for r in outbox_rows(e["id"]) if r.type == "payment.recorded"]
    assert len(payments) == 1

    # Same key, different payload: conflict, nothing applied.
    conflict = account.post(
        url, json={"amount": "50.00", "method": "Transfer"},
        headers={"Idempotency-Key": "pay-key-1"},
    )
    assert conflict.status_code == 409

    # A new key is a new payment.
    second = account.post(url, json=body, headers={"Idempotency-Key": "pay-key-2"})
    assert second.status_code == 201 and second.json()["balance"] == "350.00"


def test_confirm_idempotency_makes_retry_safe(account):
    e = make_event(account, date="2031-05-20")
    p = make_proposal(account, e["id"])
    account.post(f"/api/v1/proposals/{p['id']}/send", json={})
    url = f"/api/v1/events/{e['id']}/confirm"
    body = {"proposal_id": p["id"], "deposit": "100.00", "deposit_due": "2030-05-01"}

    first = account.post(url, json=body, headers={"Idempotency-Key": "confirm-1"})
    assert first.status_code == 200

    # Without idempotency this retry would be a confusing 409.
    replay = account.post(url, json=body, headers={"Idempotency-Key": "confirm-1"})
    assert replay.status_code == 200
    assert replay.headers["idempotency-replayed"] == "true"
    assert replay.json() == first.json()

    different = account.post(
        url, json={**body, "deposit": "200.00"}, headers={"Idempotency-Key": "confirm-1"}
    )
    assert different.status_code == 409
    assert account.post(url, json=body).status_code == 409  # no key: old behaviour


def test_invalid_idempotency_key_rejected(account):
    e, _p = confirmed_event(account, date="2031-06-10")
    r = account.post(
        f"/api/v1/events/{e['id']}/payments",
        json={"amount": "10.00", "method": "Cash"},
        headers={"Idempotency-Key": "bad key with spaces"},
    )
    assert r.status_code == 422


# --- outbox --------------------------------------------------------------


def test_domain_events_enqueued_atomically_without_pii(account):
    e, _p = confirmed_event(account, date="2031-07-01")
    account.post(
        f"/api/v1/events/{e['id']}/payments",
        json={"amount": "100.00", "method": "Transfer from Marta Vidal"},
    )
    rows = outbox_rows(e["id"])
    assert [r.type for r in rows] == ["proposal.sent", "event.confirmed", "payment.recorded"]
    assert all(r.status == "PENDING" for r in rows)
    blob = json.dumps([r.payload for r in rows])
    assert "Marta Vidal" not in blob and account.email not in blob
    payment_payload = rows[-1].payload
    assert payment_payload["amount"] == "100.00" and payment_payload["payment_id"]


def test_worker_delivers_and_marks_done(account):
    e, _p = confirmed_event(account, date="2031-08-15")
    delivered = []
    stats = process_batch(sink=delivered.append, limit=500)
    assert stats["delivered"] >= 2
    mine = [d for d in delivered if d["aggregate_id"] == e["id"]]
    assert [d["type"] for d in mine] == ["proposal.sent", "event.confirmed"]
    assert all(r.status == "DONE" and r.processed_at for r in outbox_rows(e["id"]))


def test_worker_retry_backoff_then_dead_letter(account):
    org_id = org_id_for(account)
    with Session() as s:
        row = enqueue(s, org_id, "payment.recorded", "agg-retry", {"amount": "1.00"})
        s.commit()
        row_id = row.id

    def boom(_event):
        raise RuntimeError("downstream down")

    t0 = time.time()
    stats = process_batch(sink=boom, now=t0, limit=500, base_delay=5, jitter=0)
    assert stats["retried"] >= 1
    with Session() as s:
        row = s.get(OutboxEvent, row_id)
        assert row.status == "PENDING" and row.attempts == 1
        assert row.next_attempt_at == pytest.approx(t0 + 5)
        assert "downstream down" in row.last_error
        due = row.next_attempt_at

    # Not due yet: a batch before next_attempt_at must not claim it.
    stats = process_batch(sink=boom, now=t0 + 1, limit=500, base_delay=5, jitter=0)
    with Session() as s:
        assert s.get(OutboxEvent, row_id).attempts == 1

    stats = process_batch(
        sink=boom, now=due, limit=500, base_delay=5, jitter=0, max_attempts=2
    )
    assert stats["dead"] >= 1
    with Session() as s:
        row = s.get(OutboxEvent, row_id)
        assert row.status == "DEAD" and row.attempts == 2 and row.last_error

    assert backoff_delay(1, base=5, jitter=0) == 5
    assert backoff_delay(3, base=5, jitter=0) == 20
    assert backoff_delay(99, base=5, jitter=0) == 3600  # capped


def test_worker_dead_letters_unknown_type_and_file_sink_is_labelled(account, tmp_path, monkeypatch):
    org_id = org_id_for(account)
    now = time.time()
    with Session() as s:
        bogus = OutboxEvent(
            org_id=org_id, type="bogus.type", aggregate_id="agg-bogus", payload={},
            status="PENDING", attempts=0, next_attempt_at=now, created_at=now,
        )
        good = enqueue(s, org_id, "event.confirmed", "agg-good", {"event_id": "agg-good"})
        s.add(bogus)
        s.commit()
        bogus_id, good_id = bogus.id, good.id

    sink_path = tmp_path / "sink.jsonl"
    monkeypatch.setenv("OUTBOX_SINK_PATH", str(sink_path))
    process_batch(sink=file_sink, now=now + 1, limit=500, max_attempts=1, jitter=0)

    with Session() as s:
        assert s.get(OutboxEvent, bogus_id).status == "DEAD"
        assert s.get(OutboxEvent, good_id).status == "DONE"
    lines = [json.loads(line) for line in sink_path.read_text().splitlines()]
    mine = [line for line in lines if line["event_id"] == good_id]
    assert len(mine) == 1
    assert "simulated" in mine[0]["sink"]  # never pretends to be a real webhook


def test_worker_prunes_old_idempotency_keys(account):
    org_id = org_id_for(account)
    old = time.time() - 30 * 86400
    with Session() as s:
        s.add(IdempotencyKey(
            org_id=org_id, scope="payment:x", key="ancient", request_hash="0" * 64,
            response_status=201, response_body={}, created_at=old,
        ))
        s.commit()
    assert prune_idempotency_keys() >= 1
    with Session() as s:
        assert s.scalar(
            select(IdempotencyKey).where(IdempotencyKey.key == "ancient")
        ) is None
