# EventPilot

[![CI](https://github.com/fernandurgt/eventpilot/actions/workflows/ci.yml/badge.svg)](https://github.com/fernandurgt/eventpilot/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Booking pipeline for musicians and small acts: **inquiry → versioned proposal
PDF → confirmation → deposit schedule → payments**, with a dashboard that
answers three questions at a glance: what is confirmed, what is still pending,
and how much money is still receivable.

> **Honesty note.** EventPilot is a portfolio MVP, not a production product.
> It has no real customers, no email sending, no online payments and no
> invoicing or tax calculation. Demo/benchmark data is simulated and labelled
> as such. The engineering is real: tenant isolation, immutable proposal
> versions, database-enforced one-confirmed-gig-per-date, Argon2id sessions,
> idempotent writes, a transactional outbox with a retrying worker,
> Prometheus metrics and JSON logs, tests, CI, a reproducible benchmark
> and a concurrent load test. How it would scale — and what deliberately
> was not added yet — is written down in [docs/SCALING.md](docs/SCALING.md).

## Screenshots

Captured from the running app with seeded simulated demo data (see
"Demo data" below). The interface is a light "booking ledger" — warm
paper, serif headings, mono figures, ruled lines instead of dashboard
cards: totals strip, a short intake form, engagements as itinerary
rows with a status stamp and the balance in mono. Visible text is kept
to labels, values and actions.

![EventPilot dashboard with simulated demo data](docs/screenshots/dashboard.png)

![EventPilot confirmed events and payment panel with simulated demo data](docs/screenshots/confirmed-events.png)

## Performance (measured, reproducible)

The original MVP serialized each event with its own queries (N+1) and built
the dashboard by loading every event into memory. v0.2 batches serialization
into a constant number of queries, aggregates the dashboard in SQL, paginates
list endpoints and adds composite indexes.

Measured with `scripts/benchmark.py`: 1,000 simulated events, 100 clients,
SQLite, single process, in-process HTTP client (no network/TLS), 30 rounds
after warm-up, on the build machine used for v0.2. Absolute numbers will
differ on other hardware; the query counts will not.

| Endpoint | Before (median) | v0.2 (median) | v0.2 p95 | SQL queries/request |
| --- | ---: | ---: | ---: | ---: |
| `GET /api/v1/dashboard` | 657 ms | **6.0 ms** | 6.8 ms | 4,503 → **10** |
| `GET /api/v1/events?limit=50` | 671 ms (unpaginated) | **7.1 ms** | 7.7 ms | 4,503 → **8** |
| `GET /api/v1/events?limit=200` | — | 15.5 ms | 16.1 ms | **8** |
| `GET /api/v1/clients?limit=50` | 3.8 ms | 3.6 ms | 4.2 ms | **4** |

With 10,000 seeded events the dashboard median was 15.1 ms and a 50-event
page 7.0 ms — page cost stays flat because it is paginated and batched.
This is a local SQLite measurement, not a production capacity claim:
PostgreSQL over a network will have different absolute numbers.

Reproduce it:

```powershell
python scripts/benchmark.py --events 1000 --rounds 30
```

### Concurrency (load test, measured)

`scripts/load_test.py` spawns a real uvicorn server (1 worker, SQLite WAL,
1,000 simulated events) and drives parallel clients over loopback HTTP
(mixed dashboard / event page / client page). Measured 2026-12-25 with the
load client and server sharing one sandbox CPU allocation — absolute
throughput is a floor, the saturation shape is the finding:

| Concurrency | Throughput | p50 | p95 | p99 | Errors |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 (300 req) | 239.0 req/s | 4.17 ms | 5.64 ms | 6.03 ms | 0 |
| 5 | 162.2 req/s | 19.98 ms | 60.78 ms | 93.73 ms | 0 |
| 10 | 114.5 req/s | 56.42 ms | 191.23 ms | 290.95 ms | 0 |
| 20 | 113.8 req/s | 132.85 ms | 339.53 ms | 383.17 ms | 0 |
| 50 | 116.8 req/s | 383.76 ms | 817.42 ms | 1,082.73 ms | 0 |

Throughput saturates flat from 10 to 50 clients while latency grows
linearly: queueing at the single-process ceiling, zero errors, no
collapse. Queries per request stay constant, so the next scaling lever
is horizontal workers after moving in-process state out — the full
trigger-based path (LB → managed Postgres/pooler → Redis → real queue →
object storage/CDN → Kubernetes only when justified) is in
[docs/SCALING.md](docs/SCALING.md).

```powershell
python scripts/load_test.py --concurrency 20 --requests 1000
```

## Run it

Docker (PostgreSQL + app, bound to localhost only):

```powershell
docker compose up --build
```

Then open http://localhost:8000 (API docs at `/docs`, liveness at
`/healthz`, DB readiness at `/readyz`, Prometheus metrics at `/metrics`).

Outbox worker (delivers `proposal.sent` / `event.confirmed` /
`payment.recorded` events to a labelled local file sink — simulated
delivery, no email/webhook is sent):

```powershell
python -m app.outbox --once
python -m app.outbox
docker compose --profile worker up
```

Local Python 3.12+ with SQLite (no Docker; PDF rendering additionally needs
WeasyPrint's system libraries, which the Docker image already includes):

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
$env:COOKIE_SECURE = "false"
uvicorn app.main:app --reload --port 8000
```

One command per line: Windows PowerShell 5.1 does not accept `&&`.

### Demo data (simulated)

```powershell
$env:DEMO_PASSWORD = "choose-a-strong-password"
python scripts/seed_demo.py
```

Creates `demo@eventpilot.example` with clearly labelled simulated gigs. No
default credential exists; the script refuses to run without `DEMO_PASSWORD`
and refuses to seed twice.

### Tests and lint

```powershell
python -m pytest -q
ruff check app tests scripts
```

26 tests cover the full booking flow, tenant isolation, one-confirmed-per-date,
immutable proposal versions, overpayment refusal, pagination/filtering,
dashboard aggregates, CSRF, security headers, login/logout, duplicate
registration, login rate limiting, demo-seed login, PDF ETag/304 behaviour,
request-id echo/sanitization, metrics cardinality (route templates, no ids
or emails), readiness 503 vs liveness, JSON log shape, pool-config
validation, idempotent confirm/payment replay and payload-conflict 409,
outbox enqueue without PII, and worker delivery / retry backoff /
dead-letter / unknown-type / retention pruning.

## Architecture

Deliberately a small monolith — one deployable, no build step, no JavaScript
framework — because the domain is a single pipeline and the MVP must stay
easy to run and defend:

```text
Browser (vanilla HTML/CSS/JS, static/index.html — light booking-ledger UI)
   |  JSON + session cookie + X-Requested-With + Idempotency-Key (writes)
FastAPI app (app/main.py)  -- rules, pagination, batched views, dashboard SQL
   |-- app/auth.py           -- Argon2id, hashed session tokens, rate limiting
   |-- app/pdf.py            -- Jinja2 + WeasyPrint, bounded LRU render cache, ETag
   |-- app/observability.py  -- request ids, JSON logs, Prometheus metrics
   |-- app/outbox.py         -- transactional outbox + worker (retry/DLQ)
   `-- app/db.py             -- SQLAlchemy models, indexes, constraints, pool config
PostgreSQL 16 (Docker) or SQLite (local/tests/benchmark)
Worker (python -m app.outbox) -- claims outbox rows, delivers to local sink
```

```mermaid
flowchart LR
    B[Browser] -->|JSON + cookie| API[FastAPI, 1 worker]
    API --> DB[(PostgreSQL / SQLite WAL)]
    API -->|same transaction| OB[(outbox_events)]
    W[Outbox worker] -->|SKIP LOCKED, backoff, DEAD| OB
    W --> SINK[local file sink, simulated]
    P[Prometheus] -->|scrape| API
```

Example scrape config and Grafana dashboard JSON live in `observability/`
(labelled: not tested against live Prometheus/Grafana). Bottlenecks,
failure modes and the trigger-based scaling path: [docs/SCALING.md](docs/SCALING.md).

Why each piece: FastAPI for typed validation and OpenAPI with little code;
SQLAlchemy for explicit queries (the N+1 fix is visible in `views()`);
PostgreSQL for row locks and the partial unique index in real deployments;
WeasyPrint because proposals are documents, and HTML/CSS is the fastest way
to a decent PDF; vanilla JS because one page does not justify a framework
build chain. There is no Java in this project and none is claimed: it is a
Python/backend proof, complementary to Java/Spring Boot work elsewhere.

## Business rules

- Event states: `NEW_INQUIRY → PROPOSAL_SENT → CONFIRMED`.
- Every commercial change is a new proposal version; a version's snapshot
  (items, client, terms) is never edited after creation.
- Only a sent proposal can be accepted. One confirmed event per organization
  and date — checked in the application under a row lock **and** enforced by
  a partial unique index in the database.
- Confirmation creates the payment schedule: deposit by its due date, the
  remainder on the event date. Payments can never exceed the balance.
- Money is EUR `Decimal` / `NUMERIC(12,2)` end to end; floats never touch it.
- Every row is organization-scoped; another organization's ids return 404,
  not 403, so existence is not leaked.

## Security

- Argon2id password hashing with rehash-on-login when parameters age;
  unknown-email logins verify against a dummy hash (timing parity).
- Session tokens are random, stored only as SHA-256 hashes, in
  `HttpOnly; SameSite=Strict` cookies (`Secure` unless explicitly disabled
  for local HTTP). Expired sessions are deleted on use; logout revokes.
- CSRF: SameSite=Strict plus a required custom header on every write.
- Rate limiting: 10 login attempts / 5 min per IP+email, 30 registrations /
  5 min per IP (in-memory, single process — see limits).
- Strict input validation (unknown fields rejected, length/amount bounds),
  64 KB request-body cap, security headers (CSP, frame denial, nosniff,
  referrer/permissions policy), `Cache-Control: no-store` on the API,
  gzip for larger responses, `Server-Timing`, and `X-Request-ID` echo
  (validated, never reflected raw).
- Idempotent writes: `Idempotency-Key` on confirm/payment replays the
  stored response on retry and 409s on key reuse with a different
  payload; the UI sends one key per panel submission.
- Observability without PII: JSON access logs carry method, route
  template, status and duration only; metrics labels are route
  templates, never ids or emails. `/metrics` is unauthenticated for
  scraping — restrict it at the network/LB layer in any real deploy.
- Container runs as a non-root user with dropped capabilities; Compose binds
  the app to `127.0.0.1` and does not publish the database port. The Compose
  database password is a labelled local-only default — override
  `POSTGRES_PASSWORD` anywhere real.

## API sketch

```text
POST /api/v1/auth/register | /login | /logout      GET /api/v1/auth/me
GET  /api/v1/dashboard                              aggregates + next 5 gigs
GET  /api/v1/clients?limit=50&offset=0              POST /api/v1/clients
GET  /api/v1/events?limit=50&offset=0&status=...    POST /api/v1/events
POST /api/v1/events/{id}/proposals                  new immutable version
POST /api/v1/proposals/{id}/send                    GET  /api/v1/proposals/{id}/pdf
POST /api/v1/events/{id}/confirm                    deposit + schedule
POST /api/v1/events/{id}/payments                   never above balance
GET  /healthz  /readyz  /metrics                    liveness / DB readiness / Prometheus
```

Confirm and payment accept an `Idempotency-Key` header (see Security).
Domain events land in the transactional outbox in the same commit and
are delivered by `python -m app.outbox` (at-least-once, backoff,
dead-letter). Pool and worker tuning via `DB_POOL_*` / `OUTBOX_*` /
`LOG_LEVEL` env vars — see `.env.example` and docs/SCALING.md.

List endpoints return `{items, total, limit, offset}` with `limit` capped at 200.

## Limits and honest roadmap

- Tables are created at startup (`create_all`); there are no migrations yet.
  Adding Alembic is the first step before any real pilot with existing data.
- Rate limiting and the PDF cache are in-process, so the app runs one worker
  on purpose. Horizontal scaling needs shared storage (e.g. Redis) first.
  The measured saturation point and the ordered, trigger-based path out
  of this are documented in docs/SCALING.md — no Kafka/Kubernetes theatre
  in an MVP.
- Outbox delivery goes to a labelled local file sink (simulated). No email
  or webhook is sent; a real transport replaces the sink function, and a
  real queue replaces polling, when notification volume justifies it.
  Dead-letter rows are kept with `last_error` for inspection; alerting on
  them is deployment work, not built in.
- No password recovery, email verification, roles (owner/member/viewer),
  cancellations, per-organization time zones, multi-gig-per-day policy,
  file storage, or GDPR tooling (export/erasure) yet.
- Before a real pilot: HTTPS with `COOKIE_SECURE=true`, secrets management,
  tested backups, Alembic migrations, and a privacy review.

## License

MIT — see [LICENSE](LICENSE).
