"""Password hashing (Argon2id), access tokens (JWT, HS256) and opaque token helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from app.core.tenancy import Principal, Role

# OWASP-recommended Argon2id parameters (19 MiB, 2 iterations).
_hasher = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
_JWT_ALGORITHM = "HS256"
_ISSUER = "binaya-api"


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    return _hasher.check_needs_rehash(password_hash)


# A real hash to verify against when the email is unknown, so timing does not reveal accounts.
DUMMY_PASSWORD_HASH = _hasher.hash("timing-equaliser-not-a-real-password")


@dataclass(frozen=True, slots=True)
class AccessClaims:
    principal: Principal
    expires_at: int


def create_access_token(principal: Principal, *, secret: str, ttl_seconds: int) -> tuple[str, int]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": _ISSUER,
        "sub": str(principal.user_id),
        "org": str(principal.org_id) if principal.org_id else None,
        "role": principal.role.value,
        "name": principal.name,
        "towers": "*" if principal.all_towers else [str(t) for t in principal.tower_ids],
        "units": [str(u) for u in principal.unit_ids],
        "iat": now,
        "exp": now + ttl_seconds,
        "jti": secrets.token_hex(8),
    }
    return jwt.encode(claims, secret, algorithm=_JWT_ALGORITHM), ttl_seconds


def decode_access_token(token: str, *, secret: str) -> AccessClaims:
    """Raises jwt.PyJWTError for anything invalid or expired."""
    claims = jwt.decode(
        token,
        secret,
        algorithms=[_JWT_ALGORITHM],
        issuer=_ISSUER,
        options={"require": ["sub", "exp", "iat", "role"]},
    )
    towers = claims.get("towers") or []
    principal = Principal(
        user_id=uuid.UUID(claims["sub"]),
        org_id=uuid.UUID(claims["org"]) if claims.get("org") else None,
        role=Role(claims["role"]),
        name=str(claims.get("name") or ""),
        all_towers=towers == "*",
        tower_ids=tuple(uuid.UUID(t) for t in towers) if isinstance(towers, list) else (),
        unit_ids=tuple(uuid.UUID(u) for u in claims.get("units") or []),
    )
    return AccessClaims(principal=principal, expires_at=int(claims["exp"]))


def new_opaque_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def hmac_sign(secret: str, message: str) -> str:
    digest = hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest[:18]).decode().rstrip("=")


def hmac_verify(secret: str, message: str, signature: str) -> bool:
    return hmac.compare_digest(hmac_sign(secret, message), signature)


_CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"  # no 0/O/1/I/L: easy to read out at a gate


def human_code(length: int = 7) -> str:
    raw = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(length))
    return f"{raw[:3]}-{raw[3:]}"
