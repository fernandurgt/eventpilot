import os
import tempfile
import uuid

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp(prefix='eventpilot-test-')}/t.db")
os.environ.setdefault("COOKIE_SECURE", "false")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

H = {"X-Requested-With": "eventpilot"}


@pytest.fixture(scope="session", autouse=True)
def _lifespan():
    with TestClient(app):
        yield


def make_account(org="Aurora Quartet"):
    c = TestClient(app, base_url="https://test", headers=H)
    email = f"user-{uuid.uuid4().hex[:12]}@example.com"
    r = c.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "correct-horse-123", "organization": org},
    )
    assert r.status_code == 201, r.text
    c.email = email
    return c


@pytest.fixture()
def account():
    return make_account()


@pytest.fixture()
def other():
    return make_account("Other Act")


def make_event(c, date="2030-06-15", name="Marta Vidal"):
    client_id = c.post("/api/v1/clients", json={"name": name}).json()["id"]
    r = c.post(
        "/api/v1/events",
        json={"client_id": client_id, "date": date, "venue": "Girona", "kind": "Wedding"},
    )
    assert r.status_code == 201, r.text
    return r.json()


def make_proposal(c, event_id, total="550.00"):
    items = [
        {"description": "Ceremony set", "quantity": 1, "unit_price": "250.00"},
        {"description": "Cocktail set", "quantity": 1, "unit_price": "300.00"},
    ]
    r = c.post(f"/api/v1/events/{event_id}/proposals", json={"items": items})
    assert r.status_code == 201, r.text
    assert r.json()["total"] == total
    return r.json()


def confirm(c, event_id, proposal_id, deposit="100.00", due="2030-05-01"):
    return c.post(
        f"/api/v1/events/{event_id}/confirm",
        json={"proposal_id": proposal_id, "deposit": deposit, "deposit_due": due},
    )
