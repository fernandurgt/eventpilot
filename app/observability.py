"""Observability: request ids, structured JSON logs, Prometheus metrics.

Deliberately small and dependency-light (prometheus-client only):

- Every request gets an id: a valid incoming ``X-Request-ID`` is echoed,
  anything else is replaced with a fresh uuid. The id is available to log
  records through a context variable, so API and worker logs can be
  correlated without passing it around by hand.
- Logs are one JSON object per line on stdout (12-factor style; the
  platform collects them). HTTP access logs carry method, route template,
  status and duration only -- never the raw path (ids), query string,
  headers, body, email or any other PII/secret.
- Metrics use route templates as labels (``/api/v1/events/{event_id}/...``),
  never raw ids, so label cardinality stays bounded by the route table.
"""

import contextvars
import json
import logging
import os
import re
import sys
import uuid
from datetime import UTC, datetime

from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def resolve_request_id(incoming: str | None) -> str:
    """Echo a sane client/proxy request id; never reflect arbitrary input."""
    if incoming and _REQUEST_ID_RE.match(incoming):
        return incoming
    return uuid.uuid4().hex


class JsonFormatter(logging.Formatter):
    """One JSON object per line; merges structured fields from `extra=`."""

    _FIELDS = ("event", "method", "route", "status", "duration_ms", "outbox_type", "attempts")

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": request_id_var.get(),
        }
        for field in self._FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        if record.exc_info:
            payload["exc_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
        return json.dumps(payload, ensure_ascii=False)


def get_logger(name: str = "eventpilot") -> logging.Logger:
    logger = logging.getLogger(name)
    if not getattr(logger, "_eventpilot_configured", False):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
        logger.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
        logger.propagate = False
        logger._eventpilot_configured = True  # type: ignore[attr-defined]
    return logger


# Dedicated registry: exactly the series below, no default process metrics
# mixed in, and tests can scrape /metrics without global-state surprises.
REGISTRY = CollectorRegistry()

HTTP_REQUESTS = Counter(
    "http_requests_total",
    "HTTP requests by method, route template and status code.",
    ["method", "route", "status"],
    registry=REGISTRY,
)
HTTP_DURATION = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration in seconds by method and route template.",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
    registry=REGISTRY,
)
OUTBOX_ENQUEUED = Counter(
    "outbox_events_enqueued_total",
    "Domain events written to the transactional outbox, by type.",
    ["type"],
    registry=REGISTRY,
)
IDEMPOTENCY_REPLAYS = Counter(
    "idempotency_replays_total",
    "Write requests answered from a stored idempotent response, by scope kind.",
    ["scope"],
    registry=REGISTRY,
)


def observe_http(method: str, route: str, status: int, duration_seconds: float) -> None:
    HTTP_REQUESTS.labels(method=method, route=route, status=str(status)).inc()
    HTTP_DURATION.labels(method=method, route=route).observe(duration_seconds)


def render_metrics() -> tuple[bytes, str]:
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
