"""Transactional outbox: enqueue domain events, deliver them in a worker.

Why an outbox instead of calling a webhook/email API inside the request:
the event row commits in the *same* database transaction as the business
change, so a confirmed gig can never lose its "event.confirmed" fact, and
a slow or down downstream never blocks or rolls back the booking. The
worker delivers at-least-once with exponential backoff and a dead-letter
state; consumers dedupe on the event id.

The default sink appends one JSON line per event to a local file
(``OUTBOX_SINK_PATH``, default ``./outbox-sink.jsonl``). It is a labelled
local sink for the MVP -- no email or webhook is sent. Swapping in a real
transport means replacing :func:`file_sink` (or publishing to a queue:
see docs/SCALING.md), not touching the API.

Run the worker:

    python -m app.outbox --once     # one batch (cron / tests)
    python -m app.outbox            # poll loop (service / compose profile)
"""

import argparse
import json
import os
import random
import time
from pathlib import Path

from sqlalchemy import delete, select

from .db import IdempotencyKey, OutboxEvent, Session
from .observability import OUTBOX_ENQUEUED, get_logger

log = get_logger("eventpilot.outbox")

KNOWN_TYPES = ("proposal.sent", "event.confirmed", "payment.recorded")
MAX_ATTEMPTS = int(os.getenv("OUTBOX_MAX_ATTEMPTS", "5"))
BASE_DELAY_SECONDS = float(os.getenv("OUTBOX_BASE_DELAY_SECONDS", "5"))
MAX_DELAY_SECONDS = 3600.0


def enqueue(session, org_id: str, event_type: str, aggregate_id: str, payload: dict) -> OutboxEvent:
    """Add an outbox row to the caller's transaction (caller commits)."""
    if event_type not in KNOWN_TYPES:
        raise ValueError(f"Unknown outbox event type: {event_type}")
    now = time.time()
    row = OutboxEvent(
        org_id=org_id,
        type=event_type,
        aggregate_id=aggregate_id,
        payload=payload,
        status="PENDING",
        attempts=0,
        next_attempt_at=now,
        created_at=now,
    )
    session.add(row)
    OUTBOX_ENQUEUED.labels(type=event_type).inc()
    return row


def file_sink(event: dict) -> None:
    """Default sink: append a labelled JSON line to a local file.

    Simulated delivery for the MVP. The event id is included so a real
    downstream could dedupe at-least-once redeliveries.
    """
    path = Path(os.getenv("OUTBOX_SINK_PATH", "./outbox-sink.jsonl"))
    line = {
        "event_id": event["id"],
        "type": event["type"],
        "aggregate_id": event["aggregate_id"],
        "payload": event["payload"],
        "delivered_at": time.time(),
        "sink": "local-file (simulated; no email/webhook sent)",
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, ensure_ascii=False) + "\n")


def _claim(session, now: float, limit: int) -> list[OutboxEvent]:
    """Fetch due PENDING rows.

    On PostgreSQL, FOR UPDATE SKIP LOCKED lets several workers run side by
    side without double-claiming. SQLite has no row locks: run one worker
    (the documented MVP topology).
    """
    query = (
        select(OutboxEvent)
        .where(OutboxEvent.status == "PENDING", OutboxEvent.next_attempt_at <= now)
        .order_by(OutboxEvent.created_at, OutboxEvent.id)
        .limit(limit)
    )
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        query = query.with_for_update(skip_locked=True)
    return list(session.scalars(query))


def backoff_delay(attempts: int, base: float = BASE_DELAY_SECONDS, jitter: float = 1.0) -> float:
    """Exponential backoff with jitter, capped: base * 2^(attempts-1)."""
    delay = min(base * (2 ** max(attempts - 1, 0)), MAX_DELAY_SECONDS)
    if jitter:
        delay += random.uniform(0, jitter)
    return delay


def process_batch(
    session_factory=Session,
    sink=file_sink,
    now: float | None = None,
    limit: int = 50,
    max_attempts: int = MAX_ATTEMPTS,
    base_delay: float = BASE_DELAY_SECONDS,
    jitter: float = 1.0,
) -> dict:
    """Deliver one batch of due events; returns counters for logs/tests.

    The claim and the status updates share one transaction: on
    PostgreSQL the SKIP LOCKED row locks are held until commit, so a
    second worker skips these rows instead of double-delivering. The
    trade-off is that a slow sink holds locks for the batch duration --
    fine for the local file sink; a slow webhook sink should claim
    smaller batches (see docs/SCALING.md). Delivery stays at-least-once:
    if the commit fails after the sink succeeded, the event is
    redelivered and the consumer dedupes on the event id. Failures
    retry with backoff and land in DEAD (dead letter) once the attempt
    budget is spent, keeping last_error for inspection.
    """
    now = time.time() if now is None else now
    stats = {"claimed": 0, "delivered": 0, "retried": 0, "dead": 0}
    with session_factory() as session:
        rows = _claim(session, now, limit)
        stats["claimed"] = len(rows)
        for row in rows:
            event = {
                "id": row.id,
                "type": row.type,
                "aggregate_id": row.aggregate_id,
                "payload": row.payload,
            }
            try:
                if row.type not in KNOWN_TYPES:
                    raise ValueError(f"Unknown outbox event type: {row.type}")
                sink(event)
            except Exception as exc:  # sink failures must not kill the worker
                row.attempts += 1
                row.last_error = f"{type(exc).__name__}: {exc}"[:500]
                if row.attempts >= max_attempts:
                    row.status = "DEAD"
                    stats["dead"] += 1
                    log.error(
                        "outbox event dead-lettered",
                        extra={"event": "outbox_dead", "outbox_type": row.type,
                               "attempts": row.attempts},
                    )
                else:
                    row.next_attempt_at = now + backoff_delay(row.attempts, base_delay, jitter)
                    stats["retried"] += 1
                    log.warning(
                        "outbox delivery failed; will retry",
                        extra={"event": "outbox_retry", "outbox_type": row.type,
                               "attempts": row.attempts},
                    )
            else:
                row.status = "DONE"
                row.processed_at = now
                row.last_error = None
                stats["delivered"] += 1
        session.commit()
    return stats


def prune_idempotency_keys(session_factory=Session, now: float | None = None) -> int:
    """Drop stored idempotent responses past their retention window."""
    days = float(os.getenv("IDEMPOTENCY_RETENTION_DAYS", "7"))
    cutoff = (time.time() if now is None else now) - days * 86400
    with session_factory() as session:
        result = session.execute(
            delete(IdempotencyKey).where(IdempotencyKey.created_at < cutoff)
        )
        session.commit()
        return result.rowcount or 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="EventPilot outbox worker")
    parser.add_argument("--once", action="store_true", help="process one batch and exit")
    parser.add_argument("--interval", type=float, default=2.0, help="poll seconds (loop mode)")
    parser.add_argument("--limit", type=int, default=50, help="max events per batch")
    args = parser.parse_args(argv)

    from .db import Base, engine

    Base.metadata.create_all(engine)
    while True:
        stats = process_batch(limit=args.limit)
        pruned = prune_idempotency_keys()
        if stats["claimed"] or pruned:
            log.info(
                "outbox batch processed",
                extra={"event": "outbox_batch", "attempts": stats["claimed"]},
            )
            print(json.dumps({"outbox": stats, "idempotency_keys_pruned": pruned}))
        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
