"""Reproducible local benchmark: seeds simulated data, times read endpoints,
counts SQL queries per request.

Usage: python scripts/benchmark.py [--events 1000] [--rounds 30]
Throwaway SQLite file; numbers are this-machine, single-process, in-process
TestClient (no network, no TLS). Compare like with like.
"""
import argparse
import hashlib
import os
import statistics
import sys
import tempfile
import time
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
tmp = tempfile.mkdtemp(prefix="eventpilot-bench-")
os.environ["DATABASE_URL"] = f"sqlite:///{tmp}/bench.db"
os.environ["COOKIE_SECURE"] = "false"
os.environ.setdefault("LOG_LEVEL", "WARNING")  # keep benchmark output readable

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import event, insert  # noqa: E402

from app import db as dbmod  # noqa: E402
from app.db import (  # noqa: E402
    Base,
    Client,
    Due,
    Event,
    Login,
    Org,
    Payment,
    Proposal,
    Session,
    User,
    uid,
)
from app.main import app  # noqa: E402


def seed(n: int) -> str:
    Base.metadata.create_all(dbmod.engine)
    org, user, token = uid(), uid(), "bench-token"
    with Session() as s:
        s.execute(insert(Org), [{"id": org, "name": "Bench (simulated)"}])
        s.execute(insert(User), [{"id": user, "email": "bench@example.com",
                                  "password_hash": "x", "org_id": org}])
        s.execute(insert(Login), [{"token_hash": hashlib.sha256(token.encode()).hexdigest(),
                                   "user_id": user, "expires": time.time() + 3600}])
        clients = [{"id": uid(), "org_id": org, "name": f"Client {i:04d} (simulated)",
                    "email": None, "phone": None} for i in range(100)]
        s.execute(insert(Client), clients)
        events, proposals, dues, payments = [], [], [], []
        base = date(2030, 1, 1)
        for i in range(n):
            eid = uid()
            if i % 2 == 0:
                status = "CONFIRMED"
            elif i % 4 == 1:
                status = "PROPOSAL_SENT"
            else:
                status = "NEW_INQUIRY"
            events.append({"id": eid, "org_id": org, "client_id": clients[i % 100]["id"],
                           "date": base + timedelta(days=i), "venue": f"Venue {i % 50}",
                           "kind": "Wedding", "status": status})
            if status != "NEW_INQUIRY":
                proposals.append({"id": uid(), "org_id": org, "event_id": eid, "version": 1,
                                  "status": "ACCEPTED" if status == "CONFIRMED" else "SENT",
                                  "snapshot": {}, "total": Decimal("1000.00")})
            if status == "CONFIRMED":
                dues.append({"id": uid(), "org_id": org, "event_id": eid,
                             "amount": Decimal("300.00"), "due_date": base + timedelta(days=i)})
                payments.append({"id": uid(), "org_id": org, "event_id": eid,
                                 "amount": Decimal("300.00"), "method": "Transfer"})
        s.execute(insert(Event), events)
        s.execute(insert(Proposal), proposals)
        s.execute(insert(Due), dues)
        s.execute(insert(Payment), payments)
        s.commit()
    return token


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--events", type=int, default=1000)
    parser.add_argument("--rounds", type=int, default=30)
    args = parser.parse_args()
    token = seed(args.events)
    queries = {"n": 0}

    @event.listens_for(dbmod.engine, "before_cursor_execute")
    def count(*_args):
        queries["n"] += 1

    paths = ["/api/v1/dashboard", "/api/v1/events?limit=50",
             "/api/v1/events?limit=200", "/api/v1/clients?limit=50"]
    print(f"seed: {args.events} events, 100 clients (simulated), SQLite, rounds={args.rounds}")
    headers = {"X-Requested-With": "eventpilot"}
    with TestClient(app, headers=headers, cookies={"session": token}) as client:
        for path in paths:
            times, counts = [], []
            for _ in range(args.rounds + 3):  # 3 warm-up rounds, discarded
                queries["n"] = 0
                started = time.perf_counter()
                response = client.get(path)
                elapsed = (time.perf_counter() - started) * 1000
                assert response.status_code == 200, (path, response.status_code)
                times.append(elapsed)
                counts.append(queries["n"])
            times, counts = sorted(times[3:]), counts[3:]
            p95 = times[int(len(times) * 0.95) - 1]
            print(f"{path:32s} median {statistics.median(times):7.2f} ms  "
                  f"p95 {p95:7.2f} ms  queries/req {statistics.median(counts):.0f}")


if __name__ == "__main__":
    main()
