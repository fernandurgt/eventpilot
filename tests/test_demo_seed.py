"""Regression test: the seeded demo account must be able to log in.

The v0.2 seed created the demo user with a `.local` address, which
`EmailStr` validation rejects, so login returned 422 before the password
was ever checked. This test runs the real seed script entry point and
then performs a real login with the seeded credentials.
"""

import importlib.util
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app
from tests.conftest import H

SEED_PATH = Path(__file__).resolve().parents[1] / "scripts" / "seed_demo.py"


def _load_seed():
    spec = importlib.util.spec_from_file_location("seed_demo", SEED_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_seeded_demo_account_can_log_in(monkeypatch):
    seed = _load_seed()
    assert seed.EMAIL == "demo@eventpilot.example"
    password = "demo-regression-password"
    monkeypatch.setenv("DEMO_PASSWORD", password)

    assert seed.main() == 0
    # Idempotent: a second run seeds nothing and still succeeds.
    assert seed.main() == 0

    client = TestClient(app, base_url="https://test", headers=H)
    response = client.post(
        "/api/v1/auth/login",
        json={"email": seed.EMAIL, "password": password},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"email": "demo@eventpilot.example"}
    assert client.cookies.get("session")

    me = client.get("/api/v1/auth/me")
    assert me.status_code == 200, me.text
    assert me.json()["email"] == "demo@eventpilot.example"

    dashboard = client.get("/api/v1/dashboard")
    assert dashboard.status_code == 200, dashboard.text
    assert dashboard.json()["confirmed"] == 2
