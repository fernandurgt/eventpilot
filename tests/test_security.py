import uuid

from fastapi.testclient import TestClient

from app import main
from app.main import app
from tests.conftest import H, make_event, make_proposal


def anon():
    return TestClient(app, base_url="https://test", headers=H)


def test_unauthenticated_and_csrf(account):
    assert anon().get("/api/v1/events").status_code == 401
    assert anon().get("/api/v1/dashboard").status_code == 401
    # Authenticated cookie but missing CSRF header on a write.
    raw = TestClient(app, base_url="https://test", cookies=dict(account.cookies))
    assert raw.post("/api/v1/clients", json={"name": "X"}).status_code == 403


def test_security_headers_and_health(account):
    r = account.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert account.get("/readyz").status_code == 200
    for header in ("content-security-policy", "x-content-type-options", "x-frame-options",
                   "referrer-policy", "x-request-id", "server-timing"):
        assert header in r.headers, header
    assert account.get("/api/v1/dashboard").headers["cache-control"] == "no-store"


def test_login_wrong_password_unknown_email_and_logout(account):
    c = anon()
    bad = {"email": account.email, "password": "wrong-password-1"}
    assert c.post("/api/v1/auth/login", json=bad).status_code == 401
    unknown = {"email": f"nobody-{uuid.uuid4().hex[:8]}@example.com", "password": "wrong-password-1"}
    assert c.post("/api/v1/auth/login", json=unknown).status_code == 401
    ok = {"email": account.email, "password": "correct-horse-123"}
    assert c.post("/api/v1/auth/login", json=ok).status_code == 200
    assert c.get("/api/v1/auth/me").json()["email"] == account.email
    assert c.post("/api/v1/auth/logout", json={}).status_code == 204
    assert c.get("/api/v1/auth/me").status_code == 401


def test_duplicate_registration_and_validation(account):
    dup = {"email": account.email, "password": "correct-horse-123", "organization": "Copy"}
    assert anon().post("/api/v1/auth/register", json=dup).status_code == 409
    short = {"email": "new@example.com", "password": "short", "organization": "Band"}
    assert anon().post("/api/v1/auth/register", json=short).status_code == 422
    assert account.post("/api/v1/clients", json={"name": "Ana", "admin": True}).status_code == 422
    assert account.post("/api/v1/clients", json={"name": "  "}).status_code == 422
    big = {"name": "Ana", "phone": "x" * 70000}
    assert account.post("/api/v1/clients", json=big).status_code in (413, 422)


def test_pdf_etag_and_isolation(account, other, monkeypatch):
    monkeypatch.setattr(main, "render", lambda p: b"%PDF-fake-" + p.id.encode())
    e = make_event(account)
    p = make_proposal(account, e["id"])
    r = account.get(f"/api/v1/proposals/{p['id']}/pdf")
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    etag = r.headers["etag"]
    r2 = account.get(f"/api/v1/proposals/{p['id']}/pdf", headers={"If-None-Match": etag})
    assert r2.status_code == 304
    assert other.get(f"/api/v1/proposals/{p['id']}/pdf").status_code == 404


def test_dashboard_aggregates(account):
    e = make_event(account, date="2030-09-01")
    p = make_proposal(account, e["id"])
    account.post(f"/api/v1/proposals/{p['id']}/send", json={})
    dash = account.get("/api/v1/dashboard").json()
    assert dash["pending"] == 1 and dash["confirmed"] == 0 and dash["contracted"] == "0.00"
    from tests.conftest import confirm
    assert confirm(account, e["id"], p["id"], due="2030-08-01").status_code == 200
    account.post(f"/api/v1/events/{e['id']}/payments", json={"amount": "100.00", "method": "Transfer"})
    dash = account.get("/api/v1/dashboard").json()
    assert dash["contracted"] == "550.00" and dash["receivable"] == "450.00"
    assert len(dash["upcoming"]) == 1


def test_login_rate_limit():
    c = anon()
    email = f"limited-{uuid.uuid4().hex[:8]}@example.com"
    codes = [
        c.post("/api/v1/auth/login", json={"email": email, "password": "wrong-password-1"}).status_code
        for _ in range(11)
    ]
    assert codes[:10] == [401] * 10 and codes[10] == 429
