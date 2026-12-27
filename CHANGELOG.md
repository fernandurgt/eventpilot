# Changelog

## 0.4.1 — 2026-12-25

Leaner interface, same product: visible UI text cut by ~45% on the seeded
dashboard (286 → 157 words including placeholders, measured headless).
Removed the tagline, folio line, KPI notes, intake/auth explanations,
numbered form sections, helper text and footer; labels, filters and
buttons shortened to the decision or action they serve. Simulated demo
data stays labelled. No API, auth or data changes.

## 0.4.0 — 2026-12-25

Scalability foundations (measured, no distributed-systems theatre):

- Observability: `X-Request-ID` echoed when valid, generated otherwise;
  structured JSON access logs (method, route template, status, duration;
  no PII/bodies/query strings); Prometheus `/metrics`
  (`http_requests_total`, latency histogram, outbox/idempotency counters)
  with route-template labels for bounded cardinality; `/readyz` returns
  503 when the DB is unreachable while `/healthz` liveness stays
  DB-independent. Example `observability/prometheus.yml` and Grafana
  dashboard JSON included, labelled untested against live systems.
- Idempotency: `Idempotency-Key` on event confirmation and payment
  recording. Retries replay the stored response verbatim
  (`Idempotency-Replayed: true`); same key with a different payload is
  409; races resolve on the unique constraint. UI sends one key per
  panel submission. Keys pruned after `IDEMPOTENCY_RETENTION_DAYS` (7).
- Transactional outbox: `proposal.sent`, `event.confirmed` and
  `payment.recorded` commit atomically with the business change
  (payloads carry ids/amounts only). Worker `python -m app.outbox`
  (`--once` or poll loop; Compose `worker` profile) claims with
  `SKIP LOCKED` on PostgreSQL, retries with exponential backoff+jitter,
  dead-letters after the attempt budget keeping `last_error`, and
  delivers to a labelled local file sink (simulated; no email/webhook).
- Connection pool configurable via `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` /
  `DB_POOL_TIMEOUT` / `DB_POOL_RECYCLE` with validated defaults.
- Concurrent load test `scripts/load_test.py` (stdlib; self-contained
  seeded server): mixed reads at 1,000 simulated events saturate at
  ~114–117 req/s from 10 to 50 clients on the shared-CPU build sandbox
  (p50 4.17 ms at concurrency 1; zero errors at every level) — the
  single-process ceiling, documented with caveats in README and
  docs/SCALING.md. CI runs a load-test smoke.
- `docs/SCALING.md`: current architecture (Mermaid), bottlenecks in
  order, trigger-based path (stateless scale-out + LB → managed
  Postgres/pooler → Redis → real queue → object storage/CDN →
  Kubernetes when justified), component→problem→trigger→cost table,
  failure modes, operating notes. Explicitly no Kafka/microservices
  until evidence demands them.
- Compose app healthcheck on `/readyz`; optional worker service.
- 26 tests (13 new: observability, idempotency, outbox/worker, pool).

## 0.3.0 — 2026-12-25

- Interface redesigned as a light "booking ledger": warm off-white paper,
  ink-blue type, one burnt-orange accent, serif display headings, mono
  figures for money and dates. The generic dark dashboard is gone — no
  KPI cards, no coloured side bars, no pill badges. Totals are a ruled
  ledger strip; engagements are itinerary rows with a date block, a
  typographic status stamp and the balance set right in mono; the new
  inquiry form is a numbered intake sheet with ruled underline fields.
  Login/registration share the same sheet. System fonts only (CSP-safe),
  AA contrast on paper, responsive with no horizontal overflow.
- No API, auth, seed or business-rule changes. 13 tests, unchanged.

## 0.2.1 — 2026-12-25

- Fixed the simulated demo account: it now uses
  `demo@eventpilot.example`; the previous `.local` address was rejected by
  `EmailStr` validation at login (422) before the password was ever
  checked. Seed script, README and UI
  version updated; regression test seeds the demo data and logs in for real.
- 13 tests.

## 0.2.0 — 2026-12-24

Performance:
- Fixed N+1 serialization: event pages now use a constant number of batched
  queries (4,503 → 8 queries/request at 1,000 seeded events).
- Dashboard aggregates in SQL instead of loading every event into memory
  (657 ms → 6.0 ms median in the local benchmark).
- Pagination (`limit`/`offset`, max 200) and status filter on list endpoints.
- Composite indexes, check constraints, and a partial unique index enforcing
  one confirmed event per organization/date in the database.
- GZip, PDF render cache (bounded LRU) with ETag/304, SQLite WAL pragmas,
  PostgreSQL pool pre-ping.

Security:
- Security headers (CSP, frame denial, nosniff, referrer/permissions policy),
  API `no-store`, request ids, `Server-Timing`, 64 KB body cap.
- Login rate limit keyed by IP+email with bounded memory; dummy-hash timing
  parity for unknown emails; Argon2 rehash-on-login; expired-session cleanup.
- Strict request models (unknown fields rejected), registration race handled.

Product/UI:
- Premium dark UI, 100% English, KPI cards, status filters, inline proposal
  builder / confirmation / payment panels (no browser prompts), toasts.
- Simulated demo seed script (password from environment, never hard-coded).
- English proposal PDF.

Engineering:
- 12 tests (flow, isolation, security, pagination, aggregates, PDF ETag),
  Ruff lint, GitHub Actions CI (lint + tests + benchmark smoke + Docker smoke).
- Slimmer production requirements, non-root container with healthcheck,
  hardened Compose, correct `.gitignore`/`.dockerignore`, MIT license.

## 0.1.0 — MVP

- FastAPI + SQLAlchemy + PostgreSQL monolith: accounts, inquiries, versioned
  proposals with PDF, confirmation with deposit schedule, payments, dashboard.
