"""Seed clearly-labelled simulated demo data.

Usage (password is never hard-coded):
  DEMO_PASSWORD='choose-a-strong-one' python scripts/seed_demo.py
Then sign in as demo@eventpilot.example with that password.
Refuses to run twice for the same demo account.
"""
import os
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from argon2 import PasswordHasher  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.db import Base, Client, Due, Event, Org, Payment, Proposal, Session, User, engine  # noqa: E402

EMAIL = "demo@eventpilot.example"


def main() -> int:
    password = os.getenv("DEMO_PASSWORD", "")
    if len(password) < 10:
        print("Set DEMO_PASSWORD (10+ characters) first; no default credential is created.")
        return 2
    Base.metadata.create_all(engine)
    with Session() as s:
        if s.scalar(select(User.id).where(User.email == EMAIL)):
            print(f"{EMAIL} already exists; nothing seeded.")
            return 0
        org = Org(name="Aurora Quartet (simulated demo)")
        s.add(org)
        s.flush()
        s.add(User(email=EMAIL, password_hash=PasswordHasher().hash(password), org_id=org.id))
        today = date.today()
        gigs = [
            ("Marta Vidal (simulated)", 21, "Masia Can Riera, Girona", "Wedding ceremony + cocktail",
             "CONFIRMED", "1450.00", "400.00"),
            ("Hotel Miramar (simulated)", 35, "Hotel Miramar, Barcelona", "Corporate dinner",
             "PROPOSAL_SENT", "900.00", "0.00"),
            ("Joan Puig (simulated)", 49, "Celler de Can Roca area, Girona", "Birthday party",
             "NEW_INQUIRY", None, "0.00"),
            ("Festival del Mar (simulated)", 63, "Port Vell, Barcelona", "Open-air concert",
             "CONFIRMED", "2200.00", "2200.00"),
        ]
        for name, days, venue, kind, status, total, paid in gigs:
            client = Client(org_id=org.id, name=name)
            s.add(client)
            s.flush()
            event = Event(org_id=org.id, client_id=client.id, date=today + timedelta(days=days),
                          venue=venue, kind=kind, status=status)
            s.add(event)
            s.flush()
            if total:
                amount = Decimal(total)
                s.add(Proposal(
                    org_id=org.id, event_id=event.id, version=1,
                    status="ACCEPTED" if status == "CONFIRMED" else "SENT",
                    snapshot={"organization": org.name, "client": name,
                              "date": event.date.isoformat(), "venue": venue, "kind": kind,
                              "items": [{"description": "Live performance (simulated)", "quantity": 1,
                                         "unit_price": total, "line": total}],
                              "terms": "Simulated demo data."},
                    total=amount,
                ))
                if status == "CONFIRMED":
                    deposit = min(Decimal("400.00"), amount)
                    s.add(Due(org_id=org.id, event_id=event.id, amount=deposit,
                              due_date=today + timedelta(days=max(days - 14, 1))))
                    if amount > deposit:
                        s.add(Due(org_id=org.id, event_id=event.id, amount=amount - deposit,
                                  due_date=event.date))
                    if Decimal(paid) > 0:
                        s.add(Payment(org_id=org.id, event_id=event.id,
                                      amount=Decimal(paid), method="Bank transfer (simulated)"))
        s.commit()
    print(f"Seeded simulated demo data. Sign in as {EMAIL} with DEMO_PASSWORD.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
