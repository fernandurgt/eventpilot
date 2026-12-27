from tests.conftest import confirm, make_event, make_proposal


def test_full_flow_and_isolation(account, other):
    a, b = account, other
    client_id = a.post("/api/v1/clients", json={"name": "Ana"}).json()["id"]
    data = {"client_id": client_id, "date": "2030-06-15", "venue": "Girona", "kind": "Wedding"}
    assert b.post("/api/v1/events", json=data).status_code == 404  # other org's client
    e = a.post("/api/v1/events", json=data).json()
    p = make_proposal(a, e["id"])
    assert b.post(f"/api/v1/proposals/{p['id']}/send", json={}).status_code == 404
    assert confirm(a, e["id"], p["id"]).status_code == 409  # not sent yet
    assert a.post(f"/api/v1/proposals/{p['id']}/send", json={}).status_code == 200
    r = confirm(a, e["id"], p["id"])
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "CONFIRMED"
    assert r.json()["schedule"] == [
        {"amount": "100.00", "due_date": "2030-05-01"},
        {"amount": "450.00", "due_date": "2030-06-15"},
    ]
    pay = lambda v: a.post(f"/api/v1/events/{e['id']}/payments", json={"amount": v, "method": "Transfer"})  # noqa: E731
    assert pay("100.00").json()["balance"] == "450.00"
    assert pay("999.00").status_code == 409  # overpayment refused
    assert pay("450.00").json()["balance"] == "0.00"
    assert b.get("/api/v1/events").json()["items"] == []
    dash = a.get("/api/v1/dashboard").json()
    assert dash["confirmed"] == 1 and dash["contracted"] == "550.00" and dash["receivable"] == "0.00"


def test_one_confirmed_event_per_date(account):
    e1 = make_event(account, date="2030-07-01", name="One")
    e2 = make_event(account, date="2030-07-01", name="Two")
    for e in (e1, e2):
        p = make_proposal(account, e["id"])
        account.post(f"/api/v1/proposals/{p['id']}/send", json={})
        e["_p"] = p["id"]
    assert confirm(account, e1["id"], e1["_p"]).status_code == 200
    assert confirm(account, e2["id"], e2["_p"]).status_code == 409


def test_proposal_versions_are_immutable_and_sequential(account):
    e = make_event(account)
    p1 = make_proposal(account, e["id"])
    p2 = account.post(
        f"/api/v1/events/{e['id']}/proposals",
        json={"items": [{"description": "Full day", "quantity": 1, "unit_price": "900.00"}]},
    ).json()
    assert (p1["version"], p2["version"], p2["total"]) == (1, 2, "900.00")
    account.post(f"/api/v1/proposals/{p2['id']}/send", json={})
    assert confirm(account, e["id"], p2["id"]).status_code == 200
    # No new proposals or re-sends after confirmation.
    assert account.post(
        f"/api/v1/events/{e['id']}/proposals",
        json={"items": [{"description": "X", "quantity": 1, "unit_price": "1.00"}]},
    ).status_code == 409
    assert account.post(f"/api/v1/proposals/{p1['id']}/send", json={}).status_code == 409


def test_invalid_deposit_and_unconfirmed_payment(account):
    e = make_event(account)
    p = make_proposal(account, e["id"])
    account.post(f"/api/v1/proposals/{p['id']}/send", json={})
    assert confirm(account, e["id"], p["id"], deposit="999.00").status_code == 422
    assert confirm(account, e["id"], p["id"], due="2030-12-31").status_code == 422
    assert account.post(
        f"/api/v1/events/{e['id']}/payments", json={"amount": "10.00", "method": "Cash"}
    ).status_code == 409


def test_pagination_and_status_filter(account):
    for i in range(7):
        make_event(account, date=f"2030-08-{10 + i:02d}", name=f"Client {i}")
    page = account.get("/api/v1/events?limit=3&offset=3").json()
    assert page["total"] == 7 and len(page["items"]) == 3 and page["limit"] == 3
    assert account.get("/api/v1/events?status=CONFIRMED").json()["total"] == 0
    assert account.get("/api/v1/events?status=NEW_INQUIRY").json()["total"] == 7
    assert account.get("/api/v1/events?limit=9999").status_code == 422
    clients = account.get("/api/v1/clients?limit=2").json()
    assert clients["total"] == 7 and len(clients["items"]) == 2
