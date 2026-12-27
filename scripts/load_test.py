"""Concurrent load test: throughput and tail latency under parallel load.

The sequential benchmark (scripts/benchmark.py) proves per-request cost
and query counts; this script proves behaviour under concurrency: many
simultaneous clients against a real uvicorn server over HTTP.

Default mode is self-contained and reproducible: it seeds a throwaway
SQLite database with simulated events, spawns uvicorn (1 worker, the
documented MVP topology) on a free port, warms up, hammers it, and
shuts it down. Numbers are this-machine, local-loopback, SQLite --
a regression yardstick, not a production capacity claim.

Usage:
    python scripts/load_test.py --concurrency 20 --requests 1000
    python scripts/load_test.py --concurrency 50 --requests 2000 --events 1000
    python scripts/load_test.py --base-url http://127.0.0.1:8000 --cookie "session=..."

Standard library only (urllib + threads), so it runs with just
requirements.txt installed.
"""

import argparse
import hashlib
import json
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATHS = {
    "dashboard": ["/api/v1/dashboard"],
    "events": ["/api/v1/events?limit=50"],
    "mixed": ["/api/v1/dashboard", "/api/v1/events?limit=50", "/api/v1/clients?limit=50"],
}


def percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    rank = max(1, -(-len(sorted_values) * pct // 100))  # ceil, nearest-rank
    return sorted_values[min(int(rank), len(sorted_values)) - 1]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def seed_database(db_path: Path, n_events: int) -> str:
    """Insert simulated data directly; return a session token."""
    sys.path.insert(0, str(ROOT))
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"
    os.environ["COOKIE_SECURE"] = "false"
    from sqlalchemy import insert

    from app.db import (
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
        engine,
        uid,
    )

    Base.metadata.create_all(engine)
    org, user, token = uid(), uid(), "load-test-token"
    with Session() as s:
        s.execute(insert(Org), [{"id": org, "name": "Load (simulated)"}])
        s.execute(insert(User), [{"id": user, "email": "load@example.com",
                                  "password_hash": "x", "org_id": org}])
        s.execute(insert(Login), [{"token_hash": hashlib.sha256(token.encode()).hexdigest(),
                                   "user_id": user, "expires": time.time() + 3600}])
        clients = [{"id": uid(), "org_id": org, "name": f"Client {i:04d} (simulated)",
                    "email": None, "phone": None} for i in range(100)]
        s.execute(insert(Client), clients)
        events, proposals, dues, payments = [], [], [], []
        base = date(2030, 1, 1)
        for i in range(n_events):
            eid = uid()
            status = "CONFIRMED" if i % 2 == 0 else (
                "PROPOSAL_SENT" if i % 4 == 1 else "NEW_INQUIRY")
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
    engine.dispose()
    return token


def wait_ready(base_url: str, proc: subprocess.Popen, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited early with code {proc.returncode}")
        try:
            with urllib.request.urlopen(base_url + "/readyz", timeout=2) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            time.sleep(0.2)
    raise RuntimeError("server did not become ready in time")


def one_request(base_url: str, path: str, cookie: str) -> tuple[int, float]:
    req = urllib.request.Request(
        base_url + path,
        headers={"Cookie": cookie, "X-Requested-With": "eventpilot"},
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        exc.read()
        status = exc.code
    except (urllib.error.URLError, OSError):
        status = 0  # connection-level failure counts as an error
    return status, (time.perf_counter() - started) * 1000


def run_load(base_url: str, cookie: str, paths: list[str],
             concurrency: int, requests: int) -> dict:
    # Warm-up (JIT-free runtime, but fills pool/caches), discarded.
    for i in range(min(20, requests)):
        one_request(base_url, paths[i % len(paths)], cookie)

    jobs = [paths[i % len(paths)] for i in range(requests)]
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(lambda p: one_request(base_url, p, cookie), jobs))
    wall = time.perf_counter() - started

    latencies = sorted(ms for _status, ms in results)
    statuses: dict[int, int] = {}
    for status, _ms in results:
        statuses[status] = statuses.get(status, 0) + 1
    errors = sum(count for status, count in statuses.items() if status != 200)
    return {
        "requests": requests,
        "concurrency": concurrency,
        "wall_seconds": round(wall, 3),
        "throughput_rps": round(requests / wall, 1),
        "errors": errors,
        "statuses": {str(k): v for k, v in sorted(statuses.items())},
        "p50_ms": round(percentile(latencies, 50), 2),
        "p95_ms": round(percentile(latencies, 95), 2),
        "p99_ms": round(percentile(latencies, 99), 2),
        "max_ms": round(latencies[-1], 2) if latencies else 0.0,
        "mean_ms": round(statistics.fmean(latencies), 2) if latencies else 0.0,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--events", type=int, default=1000,
                        help="simulated events to seed (self-contained mode)")
    parser.add_argument("--endpoint", choices=sorted(PATHS), default="mixed")
    parser.add_argument("--base-url", help="test an already-running server instead")
    parser.add_argument("--cookie", default="", help='session cookie for --base-url, e.g. "session=..."')
    args = parser.parse_args()
    if args.concurrency < 1 or args.requests < 1:
        parser.error("--concurrency and --requests must be >= 1")
    paths = PATHS[args.endpoint]

    proc = None
    tmp = None
    try:
        if args.base_url:
            base_url, cookie = args.base_url.rstrip("/"), args.cookie
            mode = f"external server {base_url}"
        else:
            tmp = tempfile.TemporaryDirectory(prefix="eventpilot-load-")
            db_path = Path(tmp.name) / "load.db"
            token = seed_database(db_path, args.events)
            port = free_port()
            env = {**os.environ, "DATABASE_URL": f"sqlite:///{db_path}",
                   "COOKIE_SECURE": "false", "LOG_LEVEL": "WARNING"}
            proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "app.main:app",
                 "--host", "127.0.0.1", "--port", str(port), "--workers", "1",
                 "--log-level", "warning"],
                cwd=ROOT, env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            base_url, cookie = f"http://127.0.0.1:{port}", f"session={token}"
            wait_ready(base_url, proc)
            mode = (f"self-contained: uvicorn 1 worker, SQLite WAL, "
                    f"{args.events} simulated events, loopback HTTP")
        result = run_load(base_url, cookie, paths, args.concurrency, args.requests)
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        if tmp is not None:
            tmp.cleanup()

    print(f"mode: {mode}")
    print(f"endpoint mix: {args.endpoint} {paths}")
    print(json.dumps(result, indent=2))
    print(f"summary: {result['throughput_rps']} req/s at concurrency "
          f"{result['concurrency']}, p50 {result['p50_ms']} ms, "
          f"p95 {result['p95_ms']} ms, p99 {result['p99_ms']} ms, "
          f"errors {result['errors']}/{result['requests']}")
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
