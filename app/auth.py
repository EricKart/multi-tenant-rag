import datetime as dt
from dataclasses import dataclass
from uuid import UUID

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import settings
from .db import pool, tenant_tx

ph = PasswordHasher()
_DUMMY = ph.hash("timing-equaliser")
bearer = HTTPBearer(auto_error=False)
RANK = {"viewer": 0, "editor": 1, "admin": 2}


@dataclass(frozen=True)
class Ctx:
    tenant_id: UUID
    user_id: UUID
    role: str


def login(slug, email, password):
    with pool.connection() as c:
        row = c.execute("SELECT * FROM auth_lookup(%s,%s)", (slug, email)).fetchone()
    try:
        ph.verify(row["password_hash"] if row else _DUMMY, password)
    except VerifyMismatchError:
        row = None
    if not row:
        raise HTTPException(401, "invalid credentials")
    now = dt.datetime.now(dt.UTC)
    return jwt.encode({"sub": str(row["user_id"]), "tid": str(row["tenant_id"]), "iat": now, "iss": "eip",
                       "exp": now + dt.timedelta(minutes=settings.token_minutes)}, settings.jwt_secret, "HS256")


def current(cred: HTTPAuthorizationCredentials | None = Depends(bearer)) -> Ctx:
    """Tenant comes only from the signed token; role is re-read so demotion and
    deactivation take effect immediately."""
    if not cred:
        raise HTTPException(401, "missing token")
    try:
        p = jwt.decode(cred.credentials, settings.jwt_secret, ["HS256"], issuer="eip",
                       options={"require": ["exp", "sub", "tid"]})
        probe = Ctx(UUID(p["tid"]), UUID(p["sub"]), "viewer")
    except (jwt.PyJWTError, ValueError):
        raise HTTPException(401, "invalid token")
    with tenant_tx(probe) as c:
        u = c.execute("SELECT role FROM users WHERE id=%s AND active", (probe.user_id,)).fetchone()
    if not u:
        raise HTTPException(401, "invalid token")
    return Ctx(probe.tenant_id, probe.user_id, u["role"])


def require(role):
    def dep(ctx: Ctx = Depends(current)):
        if RANK[ctx.role] < RANK[role]:
            raise HTTPException(403, f"requires {role}")
        return ctx
    return dep
