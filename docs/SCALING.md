# Scaling EventPilot

How this MVP scales, what breaks first, and what to add **when a measured
trigger says so** — not before. The deliberate position: a modular monolith
with real foundations (indexes, batched queries, idempotency, transactional
outbox, observability) beats a distributed system nobody needs yet. Every
component below earns its place by naming the problem it solves, the trigger
that justifies it, and its cost.

## Current architecture (v0.4.1)

```mermaid
flowchart LR
    B[Browser<br/>vanilla JS ledger UI] -->|JSON + session cookie| API[FastAPI app<br/>1 uvicorn worker]
    API -->|SQLAlchemy, pooled| DB[(PostgreSQL 16<br/>or SQLite WAL locally)]
    API -->|same transaction| OB[(outbox_events<br/>table in same DB)]
    W[Outbox worker<br/>python -m app.outbox] -->|claim SKIP LOCKED<br/>retry + backoff + DEAD| OB
    W -->|labelled local sink| SINK[outbox-sink.jsonl<br/>simulated delivery]
    P[Prometheus] -->|scrape| M[/metrics/]
    API --- M
    LB[Load balancer / orchestrator] -->|liveness| H[/healthz/]
    LB -->|readiness, DB check| R[/readyz/]
```

One deployable API process plus an optional worker process, one database.
No cache server, no queue broker, no orchestrator — yet, and on purpose.

### Foundations already in place

| Foundation | Where | Why it matters at scale |
| --- | --- | --- |
| Batched serialization, SQL aggregates, pagination (max 200) | `app/main.py` `views()`, `dashboard()` | Constant queries per request (8–10 at 1,000 events, was 4,503); page cost does not grow with table size |
| Composite + partial unique indexes, check constraints | `app/db.py` | The database enforces one-confirmed-gig-per-date even if app instances race |
| Row locks on confirm/payment | `confirm()`, `pay()` | Concurrent writes to the same event/org serialize on the row, not on hope |
| Idempotency-Key on confirm + payment | `idempotent()` in `app/main.py` | Client retries / double-clicks / LB replays cannot double-book or double-charge; same key + different payload = 409 |
| Transactional outbox + worker | `app/outbox.py` | Domain events (`proposal.sent`, `event.confirmed`, `payment.recorded`) commit atomically with the business change; delivery is at-least-once with exponential backoff, jitter and a dead-letter state |
| Request ids, JSON logs, Prometheus metrics | `app/observability.py` | `X-Request-ID` echoed/generated, one JSON log line per request (route template, status, duration — no PII), `http_requests_total` + latency histogram with bounded label cardinality |
| Liveness vs readiness split | `/healthz`, `/readyz` | DB outage drains traffic (503 readiness) instead of restart-looping every instance (liveness has no DB dependency) |
| Configurable connection pool | `DB_POOL_*` env, `pool_settings()` | Pool sized per deployment; validated, documented defaults |
| Bounded in-process state | PDF LRU cache (32), rate-limit map (capped keys) | Memory stays predictable in one process |
| Stateless sessions | Hashed tokens in DB, cookie carries only the token | Any API instance can serve any request once in-process state moves out (below) |

## Measured behaviour (this machine, honest caveats)

Sequential per-request cost is in the README benchmark (dashboard 6.0 ms
median, 10 queries, 1,000 simulated events, in-process client). Concurrency
behaviour is measured by `scripts/load_test.py`, which spawns a real uvicorn
server (1 worker) over loopback HTTP against seeded SQLite:

Mixed read load (`/api/v1/dashboard`, `/api/v1/events?limit=50`,
`/api/v1/clients?limit=50` in rotation), 1,000 simulated events, 1 uvicorn
worker, SQLite WAL, loopback HTTP, measured 2026-12-25 on the build sandbox
(load client and server sharing the same CPU allocation):

| Concurrency | Requests | Throughput | p50 | p95 | p99 | Errors |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 300 | 239.0 req/s | 4.17 ms | 5.64 ms | 6.03 ms | 0 |
| 5 | 1,000 | 162.2 req/s | 19.98 ms | 60.78 ms | 93.73 ms | 0 |
| 10 | 1,000 | 114.5 req/s | 56.42 ms | 191.23 ms | 290.95 ms | 0 |
| 20 | 1,000 | 113.8 req/s | 132.85 ms | 339.53 ms | 383.17 ms | 0 |
| 50 | 1,000 | 116.8 req/s | 383.76 ms | 817.42 ms | 1,082.73 ms | 0 |

Reading the curve: per-request service time is ~4 ms; throughput saturates
flat (~114–117 req/s from 10 to 50 clients) while latency grows linearly —
classic queueing at a single-process ceiling, with no errors and no
collapse. Low-concurrency throughput reads higher partly because client and
server share CPU: at concurrency 1 they alternate, at 50 the client's own
threads compete with the server. On a separate load host the ceiling would
move; the shape is the finding. It also localizes the bottleneck: queries
per request are constant (8–10), so the next lever is horizontal workers
(step 1), not database tuning.

Reproduce: `python scripts/load_test.py --concurrency 20 --requests 1000`


Caveats that are part of the result, not fine print: load client and server
shared one sandbox CPU allocation, so absolute throughput is a floor, not a
capacity claim; SQLite WAL allows concurrent readers but serializes writers;
one Python worker is GIL-bound for CPU work. What the test does prove:
zero errors under parallel load, tail latency grows by queueing (Little's
law), and the first saturation point is the single process — exactly the
trigger for step 1 below.

## Bottlenecks, in the order they will bite

1. **Single API process (GIL + in-process state).** Rate limiting and the
   PDF cache live in process memory, so the app runs one worker on purpose.
   CPU-bound work (JSON, PDF rendering) cannot use more than ~1 core.
2. **Database write serialization.** SQLite: one writer at a time.
   PostgreSQL: row locks on hot events/orgs, then connection count
   (`workers × (pool_size + max_overflow)` vs `max_connections`).
3. **PDF rendering CPU.** WeasyPrint renders synchronously on download,
   mitigated by immutable snapshots + bounded LRU cache + ETag/304. A burst
   of first-time renders for distinct proposals is the spike to watch
   (`http_request_duration_seconds` by route shows it).
4. **Outbox sink throughput.** One worker, batch claims; a slow real
   webhook sink would hold claim locks for the batch duration. Dead-letter
   rows need a human/alert path, not silent accumulation.
5. **Noisy-neighbour tenants.** One org with 100k events shares indexes and
   pool with everyone; pagination caps page cost, but dashboard aggregates
   scan that org's rows. Per-org rate limits / quotas come before sharding.

## The path, by trigger

| Step | Component | Problem it solves | Add it when (trigger) | Cost / trade-off |
| --- | --- | --- | --- | --- |
| 1 | **Stateless horizontal API + load balancer** (N uvicorn workers/instances behind LB, readiness-gated) | Single-process CPU ceiling; deploys without downtime | p95 latency rises under concurrency while DB is idle; or zero-downtime deploys required | Must first move rate limit + PDF cache out of process (steps 2–3) or accept per-instance limits; sessions already stateless |
| 2 | **Managed PostgreSQL + PgBouncer pooler** | SQLite single-writer; connection storms from many workers | Any real multi-user deployment; write contention or `pool_timeout` waits in logs | Money/ops; migrations (Alembic) become mandatory before this |
| 3 | **Redis** (shared rate limit, PDF/response cache, idempotency hot store if needed) | Per-instance state diverges when scaling out | The moment step 1 ships; rate-limit bypass by instance-hopping is observable | Another stateful service to run/back up; cache invalidation discipline |
| 4 | **Real queue for async work** (e.g. SQS/Redis Streams/RabbitMQ) fed from the outbox | Worker polling + file sink do not deliver email/webhooks/PDF jobs at volume | First real notification (email/webhook) or PDF pre-rendering need; outbox lag (`PENDING` age) grows | At-least-once consumer design, DLQ operations, broker cost. The outbox table stays: it is what makes enqueue atomic |
| 5 | **Object storage (S3-compatible) + CDN** for proposal PDFs | PDF bytes through the API process; repeat renders | PDF download bandwidth/CPU visible in metrics; proposals shared by link | Signed URLs, lifecycle/retention policy, GDPR erasure across copies |
| 6 | **Kubernetes** (or equivalent orchestrator) | Scheduling, autoscaling, self-healing across many services | Multiple services (API, worker, queue consumers) + autoscaling need + a team to operate it | Real operational complexity; before this trigger, Compose/a PaaS/a single VM with systemd is the honest answer |
| — | **Kafka / microservices / sharding** | Event streaming at very high volume; independent team scaling | Sustained event volume or org count orders of magnitude beyond a booking tool for musicians; multiple teams blocked on one deployable | Distributed transactions, schema governance, on-call burden. Named here to say: not on this roadmap until evidence appears |

## Failure modes and current behaviour

| Failure | Behaviour today | Gap / next step |
| --- | --- | --- |
| DB down | `/readyz` 503 (LB drains), `/healthz` still 200 (no restart loop), requests 500 with request id in JSON log | Alert on readiness flapping + 5xx rate from `/metrics` |
| Downstream sink down | Outbox retries with backoff+jitter, then `DEAD` with `last_error` kept; booking flow unaffected | Alert on `DEAD` count / oldest `PENDING` age; replay tooling for dead letters |
| Duplicate submit / retry storm | Idempotency-Key replays stored response; unique constraint resolves races; UI reuses one key per panel | Keys pruned after 7 days by the worker (`IDEMPOTENCY_RETENTION_DAYS`) |
| Two confirms race for one date | Org row lock + partial unique index → one 200, one 409 | — |
| Slow PDF render burst | LRU cache + ETag; render is per immutable version | Step 4/5: render in worker, serve from object storage |
| Worker dies mid-batch | Transaction rolls back, rows stay `PENDING`, redelivered (at-least-once; sink records event id for dedupe) | Multiple workers safe on PostgreSQL via `SKIP LOCKED`; SQLite = one worker |
| Metrics endpoint exposed | No user data, but route/traffic shape visible | Restrict `/metrics` at LB/network layer in real deploys |
| Clock skew | Outbox/idempotency timestamps are epoch seconds from the app clock | NTP on hosts; generous retention/backoff windows absorb small skew |

## Operating notes

- **Pool sizing:** start `DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=10` per worker.
  Budget: `workers × (pool_size + max_overflow) < max_connections − headroom`
  for admin/migrations. Beyond ~4 workers, put PgBouncer (transaction mode)
  in front instead of growing pools. `DB_POOL_TIMEOUT` (30 s) turns pool
  exhaustion into a visible error instead of an unbounded queue;
  `DB_POOL_RECYCLE` (1800 s) avoids stale connections behind proxies.
- **Worker:** `python -m app.outbox` (loop) or `--once` (cron). Batch size
  `--limit` (50), poll `--interval` (2 s). Env: `OUTBOX_MAX_ATTEMPTS` (5),
  `OUTBOX_BASE_DELAY_SECONDS` (5), `OUTBOX_SINK_PATH`. On PostgreSQL several
  workers may run; on SQLite run exactly one.
- **Logs:** JSON lines on stdout, `LOG_LEVEL` env. Access log fields:
  `ts, level, msg, request_id, method, route, status, duration_ms`.
  Health/readiness/metrics log at DEBUG to keep signal. No PII, no bodies,
  no query strings — safe to ship to a log aggregator.
- **Metrics:** `GET /metrics` (Prometheus text). Series:
  `http_requests_total{method,route,status}`,
  `http_request_duration_seconds{method,route}`,
  `outbox_events_enqueued_total{type}`, `idempotency_replays_total{scope}`.
  Route labels are templates, so cardinality is bounded by the route table.
  Worker delivery is logged, not scraped (separate process); queue-depth
  alerting on `outbox_events` is the first dashboard to build for real.
- **Backups/migrations before any real pilot:** Alembic migrations (today
  `create_all` at startup), tested PostgreSQL backups, HTTPS +
  `COOKIE_SECURE=true`, secrets management, privacy review. Scaling work
  does not substitute for these.

## What "big-company ready" means here

Not the component count — the reasoning: measure first (benchmark + load
test + metrics), fix the bottleneck the data names (N+1 → batched queries;
single process → stateless scale-out), make writes safe under retries
(idempotency) and side effects atomic (outbox), and keep every future
component behind a written trigger with its cost. That is the difference
between architecture and decoration.
