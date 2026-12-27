import hashlib
import os
import secrets
import threading
import time
from collections import defaultdict

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .db import Login, Org, Session, User

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])
hasher = PasswordHasher()
TTL = 60 * 60 * 12
WINDOW, MAX_KEYS = 300, 10_000
MAX_ATTEMPTS = {"login": 10, "register": 30}  # per 5 minutes
_attempts: dict[str, list[float]] = defaultdict(list)
_lock = threading.Lock()
# Precomputed dummy hash so unknown-email logins cost the same Argon2 verify
# as real ones (timing side channel), without hashing attacker input.
_DUMMY_HASH = hasher.hash(secrets.token_urlsafe(32))


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def db():
    with Session() as s:
        yield s


def cookie_secure() -> bool:
    return os.getenv("COOKIE_SECURE", "true").strip().lower() != "false"


def current(request: Request, s=Depends(db)) -> User:
    row = s.get(Login, digest(request.cookies.get("session", "")))
    if not row:
        raise HTTPException(401, "Invalid session")
    if row.expires < time.time():
        s.delete(row)
        s.commit()
        raise HTTPException(401, "Invalid session")
    user = s.get(User, row.user_id)
    if not user:
        raise HTTPException(401, "Invalid session")
    return user


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    email: EmailStr
    password: str = Field(min_length=10, max_length=128)


class Register(Credentials):
    organization: str = Field(min_length=2, max_length=100)


def start(s, user, response):
    token = secrets.token_urlsafe(32)
    s.add(Login(token_hash=digest(token), user_id=user.id, expires=time.time() + TTL))
    s.commit()
    response.set_cookie(
        "session", token, max_age=TTL, path="/", httponly=True,
        samesite="strict", secure=cookie_secure(),
    )
    return {"email": user.email}


def throttle(request: Request, scope: str, email: str = "") -> None:
    """In-memory rate limit (single process; see README limits).

    Keyed by client IP + scope + email so one attacker cannot lock out an
    account from everywhere, and bounded so the map cannot grow forever.
    """
    host = request.client.host if request.client else "unknown"
    key = f"{scope}:{host}:{email.lower()}"
    t = time.monotonic()
    with _lock:
        if len(_attempts) > MAX_KEYS:
            for k in [k for k, v in _attempts.items() if not v or t - v[-1] >= WINDOW]:
                del _attempts[k]
        hits = [x for x in _attempts[key] if t - x < WINDOW]
        if len(hits) >= MAX_ATTEMPTS.get(scope, 10):
            _attempts[key] = hits
            raise HTTPException(429, "Too many attempts; wait 5 minutes")
        hits.append(t)
        _attempts[key] = hits


@router.post("/register", status_code=201)
def register(body: Register, request: Request, response: Response, s=Depends(db)):
    throttle(request, "register")
    if s.scalar(select(User.id).where(User.email == body.email.lower())):
        raise HTTPException(409, "Could not create the account")
    org = Org(name=body.organization)
    s.add(org)
    s.flush()
    user = User(email=body.email.lower(), password_hash=hasher.hash(body.password), org_id=org.id)
    s.add(user)
    try:
        s.flush()
    except IntegrityError:  # concurrent registration with the same email
        s.rollback()
        raise HTTPException(409, "Could not create the account") from None
    return start(s, user, response)


@router.post("/login")
def login(body: Credentials, request: Request, response: Response, s=Depends(db)):
    throttle(request, "login", body.email)
    user = s.scalar(select(User).where(User.email == body.email.lower()))
    try:
        hasher.verify(user.password_hash if user else _DUMMY_HASH, body.password)
        if not user:
            raise VerificationError()
    except VerificationError:
        raise HTTPException(401, "Invalid credentials") from None
    if hasher.check_needs_rehash(user.password_hash):
        user.password_hash = hasher.hash(body.password)
    return start(s, user, response)


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response, s=Depends(db)):
    row = s.get(Login, digest(request.cookies.get("session", "")))
    if row:
        s.delete(row)
        s.commit()
    response.delete_cookie("session", path="/", httponly=True, samesite="strict", secure=cookie_secure())


@router.get("/me")
def me(user=Depends(current), s=Depends(db)):
    org = s.get(Org, user.org_id)
    return {"email": user.email, "organization": org.name if org else None}
