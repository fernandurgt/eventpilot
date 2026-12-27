import os
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    create_engine,
    event,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./eventpilot.db")
_is_sqlite = DATABASE_URL.startswith("sqlite")


def _env_int(env: dict, name: str, default: int, low: int, high: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}, got {value}")
    return value


def pool_settings(env: dict | None = None) -> dict:
    """Connection-pool sizing from the environment, with safe defaults.

    Defaults (5 + 10 overflow) suit one API worker against PostgreSQL.
    Rule of thumb when scaling out: workers * (pool_size + max_overflow)
    must stay below PostgreSQL max_connections, or put PgBouncer in front
    (see docs/SCALING.md). SQLite ignores most of this in practice: WAL
    allows concurrent readers, writes still serialize on one writer.
    """
    env = os.environ if env is None else env
    return {
        "pool_size": _env_int(env, "DB_POOL_SIZE", 5, 1, 100),
        "max_overflow": _env_int(env, "DB_MAX_OVERFLOW", 10, 0, 200),
        "pool_timeout": _env_int(env, "DB_POOL_TIMEOUT", 30, 1, 300),
        "pool_recycle": _env_int(env, "DB_POOL_RECYCLE", 1800, -1, 86400),
    }


def _engine_kwargs(url: str) -> dict:
    if url.startswith("sqlite"):
        if ":memory:" in url or url in ("sqlite://", "sqlite:///"):
            # In-memory SQLite: one shared connection, pool sizing N/A.
            return {"connect_args": {"check_same_thread": False}, "poolclass": StaticPool}
        return {"connect_args": {"check_same_thread": False}, **pool_settings()}
    return {"pool_pre_ping": True, **pool_settings()}


engine = create_engine(DATABASE_URL, **_engine_kwargs(DATABASE_URL))

if _is_sqlite:

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


Session = sessionmaker(engine, expire_on_commit=False, autoflush=False)


def uid() -> str:
    return str(uuid.uuid4())


def now() -> datetime:
    return datetime.now(UTC)


Money = Numeric(12, 2)


class Base(DeclarativeBase):
    pass


class Id:
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)


class Org(Id, Base):
    __tablename__ = "organizations"
    name: Mapped[str] = mapped_column(String(100))


class User(Id, Base):
    __tablename__ = "users"
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    password_hash: Mapped[str]
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)


class Login(Base):
    __tablename__ = "sessions"
    __table_args__ = (Index("ix_sessions_user_expires", "user_id", "expires"),)
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    expires: Mapped[float]


class Owned(Id):
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))


class Client(Owned, Base):
    __tablename__ = "clients"
    __table_args__ = (Index("ix_clients_org_name", "org_id", "name"),)
    name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(30), nullable=True)


class Event(Owned, Base):
    __tablename__ = "events"
    __table_args__ = (
        Index("ix_events_org_date", "org_id", "date"),
        Index("ix_events_org_status_date", "org_id", "status", "date"),
        # One confirmed event per organization and date, enforced by the
        # database itself, not only by application checks. Partial unique
        # index: supported by PostgreSQL and SQLite.
        Index(
            "uq_events_one_confirmed_per_date",
            "org_id",
            "date",
            unique=True,
            sqlite_where=text("status = 'CONFIRMED'"),
            postgresql_where=text("status = 'CONFIRMED'"),
        ),
        CheckConstraint(
            "status IN ('NEW_INQUIRY', 'PROPOSAL_SENT', 'CONFIRMED')", name="ck_events_status"
        ),
    )
    client_id: Mapped[str] = mapped_column(ForeignKey("clients.id"), index=True)
    date: Mapped[date]
    venue: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(20), default="NEW_INQUIRY")


class Proposal(Owned, Base):
    __tablename__ = "proposals"
    __table_args__ = (
        UniqueConstraint("event_id", "version"),
        Index("ix_proposals_event_status", "event_id", "status"),
        Index("ix_proposals_org_event", "org_id", "event_id"),
        CheckConstraint("status IN ('DRAFT', 'SENT', 'ACCEPTED')", name="ck_proposals_status"),
        CheckConstraint("total >= 0", name="ck_proposals_total_nonneg"),
    )
    event_id: Mapped[str] = mapped_column(ForeignKey("events.id"))
    version: Mapped[int]
    status: Mapped[str] = mapped_column(String(20), default="DRAFT")
    snapshot: Mapped[dict] = mapped_column(JSON)  # immutable: items, client, terms
    total: Mapped[Decimal] = mapped_column(Money)


class Due(Owned, Base):
    __tablename__ = "payment_schedules"
    __table_args__ = (
        Index("ix_dues_event_due", "event_id", "due_date"),
        CheckConstraint("amount > 0", name="ck_dues_amount_pos"),
    )
    event_id: Mapped[str] = mapped_column(ForeignKey("events.id"))
    amount: Mapped[Decimal] = mapped_column(Money)
    due_date: Mapped[date]


class Payment(Owned, Base):
    __tablename__ = "payments"
    __table_args__ = (
        Index("ix_payments_event", "event_id"),
        CheckConstraint("amount > 0", name="ck_payments_amount_pos"),
    )
    event_id: Mapped[str] = mapped_column(ForeignKey("events.id"))
    amount: Mapped[Decimal] = mapped_column(Money)
    method: Mapped[str] = mapped_column(String(40))
    paid_at: Mapped[datetime] = mapped_column(default=now)


class IdempotencyKey(Owned, Base):
    """Stored result of a write that carried an Idempotency-Key header.

    A retry with the same key and payload replays the stored response
    instead of applying the write twice; the same key with a different
    payload is a 409. Only successful responses are stored. Rows are
    pruned by the outbox worker after IDEMPOTENCY_RETENTION_DAYS
    (default 7). Timestamps are epoch seconds, like sessions.expires.
    """

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("org_id", "scope", "key", name="uq_idempotency_org_scope_key"),
        Index("ix_idempotency_created", "created_at"),
    )
    scope: Mapped[str] = mapped_column(String(80))  # e.g. "payment:<event_id>"
    key: Mapped[str] = mapped_column(String(128))
    request_hash: Mapped[str] = mapped_column(String(64))
    response_status: Mapped[int] = mapped_column(Integer)
    response_body: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[float] = mapped_column(Float)


class OutboxEvent(Owned, Base):
    """Transactional outbox row: written in the same transaction as the
    business change, delivered later by the worker (app/outbox.py).

    Delivery is at-least-once: consumers must dedupe on the event id.
    Status flow: PENDING -> DONE, or PENDING -> (retry with backoff)
    -> DEAD after the attempt budget. Payloads carry ids and amounts
    only, never client names, emails or free text.
    """

    __tablename__ = "outbox_events"
    __table_args__ = (
        Index("ix_outbox_status_next", "status", "next_attempt_at"),
        Index("ix_outbox_org_created", "org_id", "created_at"),
        CheckConstraint(
            "status IN ('PENDING', 'DONE', 'DEAD')", name="ck_outbox_status"
        ),
    )
    type: Mapped[str] = mapped_column(String(64))  # e.g. "payment.recorded"
    aggregate_id: Mapped[str] = mapped_column(String(36))  # event id
    payload: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[float] = mapped_column(Float)  # epoch seconds
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[float] = mapped_column(Float)  # epoch seconds
    processed_at: Mapped[float | None] = mapped_column(Float, nullable=True)
