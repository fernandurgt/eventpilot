import hashlib
import json
import re
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from .auth import current, db, router
from .db import Base, Client, Due, Event, IdempotencyKey, Org, Payment, Proposal, engine, uid
from .observability import (
    IDEMPOTENCY_REPLAYS,
    get_logger,
    observe_http,
    render_metrics,
    request_id_var,
    resolve_request_id,
)
from .outbox import enqueue
from .pdf import etag_for, render

log = get_logger()

MAX_BODY_BYTES = 64 * 1024
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@asynccontextmanager
async def lifespan(_app):
    Base.metadata.create_all(engine)
    yield


app = FastAPI(
    title="EventPilot",
    version="0.4.1",
    description="Booking pipeline for musicians: inquiry, versioned proposal PDF, confirmation, payments.",
    lifespan=lifespan,
)
app.include_router(router)
app.add_middleware(GZipMiddleware, minimum_size=1024)

CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)


def _route_template(request: Request, status: int) -> str:
    """Bounded-cardinality label: the route pattern, never raw ids."""
    route = request.scope.get("route")
    template = getattr(route, "path", None)
    if template:
        return template
    return "static" if status < 400 else "unmatched"


@app.middleware("http")
async def guard(request: Request, call_next):
    request_id = resolve_request_id(request.headers.get("x-request-id"))
    token = request_id_var.set(request_id)
    started = time.perf_counter()
    status = 500
    try:
        # CSRF: cookie sessions are SameSite=Strict and writes additionally
        # require a custom header a cross-site form cannot set.
        if request.method not in ("GET", "HEAD", "OPTIONS") and (
            request.headers.get("x-requested-with") != "eventpilot"
        ):
            response = JSONResponse({"detail": "Request refused (CSRF check)"}, 403)
        elif (length := request.headers.get("content-length")) and length.isdigit() and int(
            length
        ) > MAX_BODY_BYTES:
            response = JSONResponse({"detail": "Request body too large"}, 413)
        else:
            response = await call_next(request)
        status = response.status_code
    except Exception:
        log.exception("unhandled error", extra={"event": "http_error",
                                                 "method": request.method,
                                                 "route": _route_template(request, status)})
        raise
    finally:
        duration = time.perf_counter() - started
        route = _route_template(request, status)
        # /metrics scraping itself is excluded so dashboards do not
        # inflate the very series they graph.
        if request.url.path != "/metrics":
            observe_http(request.method, route, status, duration)
        log.log(
            10 if request.url.path in ("/healthz", "/readyz", "/metrics") else 20,
            "http request",
            extra={"event": "http_request", "method": request.method, "route": route,
                   "status": status, "duration_ms": round(duration * 1000, 2)},
        )
        request_id_var.reset(token)
    response.headers.setdefault("Content-Security-Policy", CSP)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers["X-Request-ID"] = request_id
    response.headers["Server-Timing"] = f"app;dur={duration * 1000:.1f}"
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


def cents(value) -> Decimal:
    return Decimal(value).quantize(Decimal("0.01"), ROUND_HALF_UP)


def own(s, model, row_id, user, lock=False):
    q = select(model).where(model.id == row_id, model.org_id == user.org_id)
    row = s.scalar(q.with_for_update() if lock else q)
    if not row:
        raise HTTPException(404, "Not found")
    return row


def paid_total(s, event_id) -> Decimal:
    return cents(
        s.scalar(
            select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.event_id == event_id)
        )
    )


def accepted(s, event_id):
    return s.scalar(
        select(Proposal).where(Proposal.event_id == event_id, Proposal.status == "ACCEPTED")
    )


def views(s, events: list[Event]) -> list[dict]:
    """Serialize events with a constant number of queries (no N+1).

    Five batched queries regardless of page size: clients, proposals,
    payment schedule, payment sums (plus the events query done by caller).
    """
    if not events:
        return []
    ids = [e.id for e in events]
    client_names = dict(
        s.execute(
            select(Client.id, Client.name).where(Client.id.in_({e.client_id for e in events}))
        ).all()
    )
    proposals: dict[str, list[Proposal]] = defaultdict(list)
    for p in s.scalars(
        select(Proposal).where(Proposal.event_id.in_(ids)).order_by(Proposal.version)
    ):
        proposals[p.event_id].append(p)
    dues: dict[str, list[Due]] = defaultdict(list)
    for d in s.scalars(select(Due).where(Due.event_id.in_(ids)).order_by(Due.due_date)):
        dues[d.event_id].append(d)
    paid = dict(
        s.execute(
            select(Payment.event_id, func.coalesce(func.sum(Payment.amount), 0))
            .where(Payment.event_id.in_(ids))
            .group_by(Payment.event_id)
        ).all()
    )
    out = []
    for e in events:
        props = proposals.get(e.id, [])
        acc = next((p for p in props if p.status == "ACCEPTED"), None)
        total = cents(acc.total) if acc else Decimal("0.00")
        out.append(
            {
                "id": e.id,
                "date": e.date,
                "venue": e.venue,
                "kind": e.kind,
                "status": e.status,
                "client": client_names.get(e.client_id, ""),
                "total": str(total),
                "balance": str(total - cents(paid.get(e.id, 0))) if acc else "0.00",
                "proposals": [
                    {"id": p.id, "version": p.version, "status": p.status, "total": str(cents(p.total))}
                    for p in props
                ],
                "schedule": [
                    {"amount": str(cents(d.amount)), "due_date": d.due_date} for d in dues.get(e.id, [])
                ],
            }
        )
    return out


def view(s, event: Event) -> dict:
    return views(s, [event])[0]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ClientIn(Strict):
    name: str = Field(min_length=1, max_length=120)
    email: EmailStr | None = None
    phone: str | None = Field(None, max_length=30)


class EventIn(Strict):
    client_id: str = Field(min_length=36, max_length=36)
    date: date
    venue: str = Field(min_length=1, max_length=200)
    kind: str = Field(min_length=1, max_length=60)


class Item(Strict):
    description: str = Field(min_length=1, max_length=200)
    quantity: int = Field(gt=0, le=1000)
    unit_price: Decimal = Field(ge=0, le=1_000_000, decimal_places=2)


class ProposalIn(Strict):
    items: list[Item] = Field(min_length=1, max_length=50)
    terms: str = Field("", max_length=2000)


class ConfirmIn(Strict):
    proposal_id: str = Field(min_length=36, max_length=36)
    deposit: Decimal = Field(ge=0, decimal_places=2)
    deposit_due: date


class PaymentIn(Strict):
    amount: Decimal = Field(gt=0, decimal_places=2)
    method: str = Field(min_length=1, max_length=40)


Limit = Query(50, ge=1, le=200)
Offset = Query(0, ge=0)


@app.get("/healthz", tags=["ops"])
def healthz():
    return {"status": "ok", "version": app.version}


@app.get("/readyz", tags=["ops"])
def readyz(s=Depends(db)):
    """Readiness: can this instance actually serve traffic (DB reachable)?

    Liveness (/healthz) deliberately does not check the database: a DB
    outage should drain traffic via readiness, not restart-loop every
    instance. Load balancers / orchestrators should gate on this.
    """
    try:
        s.execute(text("SELECT 1"))
    except Exception:
        log.warning("readiness check failed", extra={"event": "readyz_failed"})
        return JSONResponse({"status": "not_ready"}, 503)
    return {"status": "ready"}


@app.get("/metrics", tags=["ops"], include_in_schema=False)
def metrics():
    """Prometheus exposition. Unauthenticated by design for scraping;
    restrict it at the network/load-balancer layer in any real deploy
    (it reveals route names and traffic shape, never user data)."""
    body, content_type = render_metrics()
    return Response(body, media_type=content_type)


_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _request_hash(scope: str, body: BaseModel) -> str:
    canonical = json.dumps(
        {"scope": scope, "body": jsonable_encoder(body)}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def idempotent(s, user, scope: str, key: str | None, body: BaseModel, execute):
    """Run a write at most once per (org, scope, Idempotency-Key).

    No header: plain execution (backwards compatible). With a header:
    the first successful response is stored in the same transaction as
    the write; a retry with the same key+payload replays it verbatim
    (``Idempotency-Replayed: true``) instead of double-applying; the
    same key with a different payload is a 409. Failed attempts store
    nothing, so a corrected retry can still succeed. ``execute`` must
    flush but not commit; this wrapper owns the commit so the business
    rows, outbox event and stored response land atomically.
    """
    if key is None:
        status, payload = execute()
        s.commit()
        return JSONResponse(jsonable_encoder(payload), status)
    if not _IDEMPOTENCY_KEY_RE.match(key):
        raise HTTPException(422, "Invalid Idempotency-Key")
    digest = _request_hash(scope, body)
    existing = s.scalar(
        select(IdempotencyKey).where(
            IdempotencyKey.org_id == user.org_id,
            IdempotencyKey.scope == scope,
            IdempotencyKey.key == key,
        )
    )
    if existing is not None:
        if existing.request_hash != digest:
            raise HTTPException(409, "Idempotency-Key already used with a different payload")
        IDEMPOTENCY_REPLAYS.labels(scope=scope.split(":", 1)[0]).inc()
        return JSONResponse(
            existing.response_body,
            existing.response_status,
            headers={"Idempotency-Replayed": "true"},
        )
    status, payload = execute()
    stored = jsonable_encoder(payload)
    s.add(
        IdempotencyKey(
            org_id=user.org_id,
            scope=scope,
            key=key,
            request_hash=digest,
            response_status=status,
            response_body=stored,
            created_at=time.time(),
        )
    )
    try:
        s.commit()
    except IntegrityError:
        # Concurrent request with the same key won the race: replay its
        # stored response (or 409 if the payloads differ).
        s.rollback()
        winner = s.scalar(
            select(IdempotencyKey).where(
                IdempotencyKey.org_id == user.org_id,
                IdempotencyKey.scope == scope,
                IdempotencyKey.key == key,
            )
        )
        if winner is None or winner.request_hash != digest:
            raise HTTPException(
                409, "Idempotency-Key already used with a different payload"
            ) from None
        IDEMPOTENCY_REPLAYS.labels(scope=scope.split(":", 1)[0]).inc()
        return JSONResponse(
            winner.response_body,
            winner.response_status,
            headers={"Idempotency-Replayed": "true"},
        )
    return JSONResponse(stored, status)


@app.get("/api/v1/clients", tags=["clients"])
def clients(limit: int = Limit, offset: int = Offset, u=Depends(current), s=Depends(db)):
    total = s.scalar(select(func.count()).select_from(Client).where(Client.org_id == u.org_id))
    rows = s.scalars(
        select(Client)
        .where(Client.org_id == u.org_id)
        .order_by(Client.name, Client.id)
        .limit(limit)
        .offset(offset)
    )
    return {
        "items": [{"id": c.id, "name": c.name, "email": c.email, "phone": c.phone} for c in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@app.post("/api/v1/clients", status_code=201, tags=["clients"])
def new_client(body: ClientIn, u=Depends(current), s=Depends(db)):
    c = Client(org_id=u.org_id, **body.model_dump())
    s.add(c)
    s.commit()
    return {"id": c.id, "name": c.name}


@app.get("/api/v1/events", tags=["events"])
def events(
    limit: int = Limit,
    offset: int = Offset,
    status: Literal["NEW_INQUIRY", "PROPOSAL_SENT", "CONFIRMED"] | None = None,
    u=Depends(current),
    s=Depends(db),
):
    where = [Event.org_id == u.org_id]
    if status:
        where.append(Event.status == status)
    total = s.scalar(select(func.count()).select_from(Event).where(*where))
    rows = list(
        s.scalars(
            select(Event).where(*where).order_by(Event.date, Event.id).limit(limit).offset(offset)
        )
    )
    return {"items": views(s, rows), "total": total, "limit": limit, "offset": offset}


@app.post("/api/v1/events", status_code=201, tags=["events"])
def new_event(body: EventIn, u=Depends(current), s=Depends(db)):
    own(s, Client, body.client_id, u)
    e = Event(org_id=u.org_id, **body.model_dump())
    s.add(e)
    s.commit()
    return view(s, e)


@app.post("/api/v1/events/{event_id}/proposals", status_code=201, tags=["proposals"])
def new_proposal(event_id: str, body: ProposalIn, u=Depends(current), s=Depends(db)):
    e = own(s, Event, event_id, u, lock=True)
    if e.status == "CONFIRMED":
        raise HTTPException(409, "Event already confirmed")
    version = (s.scalar(select(func.max(Proposal.version)).where(Proposal.event_id == event_id)) or 0) + 1
    items = [
        {
            "description": i.description,
            "quantity": i.quantity,
            "unit_price": str(cents(i.unit_price)),
            "line": str(cents(i.quantity * i.unit_price)),
        }
        for i in body.items
    ]
    total = sum((Decimal(i["line"]) for i in items), Decimal(0))
    if total > Decimal("9999999999.99"):
        raise HTTPException(422, "Proposal total is too large")
    org_name, client_name = s.execute(
        select(Org.name, Client.name)
        .join(Client, Client.org_id == Org.id)
        .where(Org.id == u.org_id, Client.id == e.client_id)
    ).one()
    snap = {
        "organization": org_name,
        "client": client_name,
        "date": e.date.isoformat(),
        "venue": e.venue,
        "kind": e.kind,
        "items": items,
        "terms": body.terms,
    }
    p = Proposal(org_id=u.org_id, event_id=event_id, version=version, snapshot=snap, total=total)
    s.add(p)
    s.commit()
    return {"id": p.id, "version": version, "total": str(cents(total))}


@app.post("/api/v1/proposals/{proposal_id}/send", tags=["proposals"])
def send(proposal_id: str, u=Depends(current), s=Depends(db)):
    p = own(s, Proposal, proposal_id, u)
    e = own(s, Event, p.event_id, u, lock=True)
    if p.status != "DRAFT" or e.status == "CONFIRMED":
        raise HTTPException(409, "Invalid state transition")
    p.status, e.status = "SENT", "PROPOSAL_SENT"
    enqueue(s, u.org_id, "proposal.sent", e.id,
            {"event_id": e.id, "proposal_id": p.id, "version": p.version})
    s.commit()
    return view(s, e)


@app.get("/api/v1/proposals/{proposal_id}/pdf", tags=["proposals"])
def pdf(proposal_id: str, request: Request, u=Depends(current), s=Depends(db)):
    p = own(s, Proposal, proposal_id, u)
    etag = etag_for(p)
    headers = {
        "Content-Disposition": f'attachment; filename="proposal-v{p.version}.pdf"',
        "ETag": etag,
        "Cache-Control": "private, max-age=3600",
    }
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(render(p), media_type="application/pdf", headers=headers)


@app.post("/api/v1/events/{event_id}/confirm", tags=["events"])
def confirm(
    event_id: str,
    body: ConfirmIn,
    u=Depends(current),
    s=Depends(db),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    def execute():
        # Lock the organization row so two confirmations cannot race for
        # a date; the partial unique index is the database backstop.
        s.scalar(select(Org).where(Org.id == u.org_id).with_for_update())
        e = own(s, Event, event_id, u, lock=True)
        p = own(s, Proposal, body.proposal_id, u)
        if p.event_id != e.id or p.status != "SENT" or e.status == "CONFIRMED":
            raise HTTPException(409, "Only a sent proposal for this event can be accepted")
        if s.scalar(
            select(Event.id).where(
                Event.org_id == u.org_id, Event.date == e.date, Event.status == "CONFIRMED"
            )
        ):
            raise HTTPException(409, "Another event is already confirmed on this date")
        total = cents(p.total)
        if body.deposit > total or body.deposit_due > e.date:
            raise HTTPException(422, "Invalid deposit")
        p.status, e.status = "ACCEPTED", "CONFIRMED"
        for amount, due in ((body.deposit, body.deposit_due), (total - body.deposit, e.date)):
            if amount > 0:
                s.add(Due(org_id=u.org_id, event_id=event_id, amount=amount, due_date=due))
        enqueue(
            s, u.org_id, "event.confirmed", e.id,
            {"event_id": e.id, "proposal_id": p.id, "total": str(total),
             "deposit": str(cents(body.deposit))},
        )
        s.flush()
        return 200, view(s, e)

    try:
        return idempotent(s, u, f"confirm:{event_id}", idempotency_key, body, execute)
    except IntegrityError:
        s.rollback()
        raise HTTPException(409, "Another event is already confirmed on this date") from None


@app.post("/api/v1/events/{event_id}/payments", status_code=201, tags=["payments"])
def pay(
    event_id: str,
    body: PaymentIn,
    u=Depends(current),
    s=Depends(db),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    def execute():
        e = own(s, Event, event_id, u, lock=True)
        p = accepted(s, event_id)
        if not p or body.amount > cents(p.total) - paid_total(s, event_id):
            raise HTTPException(409, "Event is not confirmed or amount exceeds the balance")
        payment = Payment(id=uid(), org_id=u.org_id, event_id=event_id, **body.model_dump())
        s.add(payment)
        # Amount only: method is free text and stays out of the payload.
        enqueue(
            s, u.org_id, "payment.recorded", e.id,
            {"event_id": e.id, "payment_id": payment.id,
             "amount": str(cents(body.amount))},
        )
        s.flush()
        return 201, view(s, e)

    return idempotent(s, u, f"payment:{event_id}", idempotency_key, body, execute)


@app.get("/api/v1/dashboard", tags=["dashboard"])
def dashboard(u=Depends(current), s=Depends(db)):
    """Aggregates in SQL; never loads the whole event list into memory."""
    counts = dict(
        s.execute(
            select(Event.status, func.count())
            .where(Event.org_id == u.org_id)
            .group_by(Event.status)
        ).all()
    )
    contracted = cents(
        s.scalar(
            select(func.coalesce(func.sum(Proposal.total), 0))
            .join(Event, Event.id == Proposal.event_id)
            .where(
                Event.org_id == u.org_id,
                Event.status == "CONFIRMED",
                Proposal.status == "ACCEPTED",
            )
        )
    )
    paid_sum = cents(
        s.scalar(
            select(func.coalesce(func.sum(Payment.amount), 0))
            .join(Event, Event.id == Payment.event_id)
            .where(Event.org_id == u.org_id, Event.status == "CONFIRMED")
        )
    )
    upcoming = list(
        s.scalars(
            select(Event)
            .where(
                Event.org_id == u.org_id,
                Event.status == "CONFIRMED",
                Event.date >= date.today(),
            )
            .order_by(Event.date, Event.id)
            .limit(5)
        )
    )
    return {
        "confirmed": counts.get("CONFIRMED", 0),
        "pending": counts.get("PROPOSAL_SENT", 0),
        "inquiries": counts.get("NEW_INQUIRY", 0),
        "contracted": str(contracted),
        "receivable": str(contracted - paid_sum),
        "upcoming": views(s, upcoming),
    }


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
