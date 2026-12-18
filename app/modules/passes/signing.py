"""Ed25519-signed visitor pass tokens: verifiable at the gate with no network.

Token format (the QR content):  BNY1.<base64url(payload JSON)>.<base64url(signature)>

The payload carries pass id, tower, validity window, entry type, visitor name and key id. The gate
app caches the public key(s) and verifies the signature locally; only the API holds the private
key, so a pass cannot be forged or edited (e.g. extending `exp`) without the signature failing.
The key is derived from PASS_SIGNING_SECRET with HKDF, and `kid` lets several keys be valid during
a rotation.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

TOKEN_PREFIX = "BNY1"  # noqa: S105 - format marker, not a secret


class InvalidPassToken(ValueError):
    pass


def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def b64u_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass(frozen=True, slots=True)
class SigningKey:
    kid: str
    private_key: Ed25519PrivateKey
    public_raw: bytes

    @property
    def public_b64u(self) -> str:
        return b64u_encode(self.public_raw)


def derive_signing_key(secret: str) -> SigningKey:
    seed = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"binaya-visitor-pass", info=b"ed25519-v1").derive(
        secret.encode()
    )
    private_key = Ed25519PrivateKey.from_private_bytes(seed)
    public_raw = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return SigningKey(kid=hashlib.sha256(public_raw).hexdigest()[:8], private_key=private_key, public_raw=public_raw)


@dataclass(frozen=True, slots=True)
class PassClaims:
    pass_id: str
    tower_id: str
    not_before: int
    expires: int
    entry: str  # "s" single, "m" multi
    visitor: str
    kid: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "v": 1,
            "pid": self.pass_id,
            "tw": self.tower_id,
            "nbf": self.not_before,
            "exp": self.expires,
            "e": self.entry,
            "n": self.visitor,
            "kid": self.kid,
        }


def sign_pass(
    key: SigningKey,
    *,
    pass_id: str,
    tower_id: str,
    valid_from: datetime,
    valid_until: datetime,
    entry_type: str,
    visitor: str,
) -> str:
    claims = PassClaims(
        pass_id=pass_id,
        tower_id=tower_id,
        not_before=int(valid_from.timestamp()),
        expires=int(valid_until.timestamp()),
        entry="s" if entry_type == "single" else "m",
        visitor=visitor[:60],
        kid=key.kid,
    )
    payload = json.dumps(claims.to_payload(), separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()
    signature = key.private_key.sign(payload)
    return f"{TOKEN_PREFIX}.{b64u_encode(payload)}.{b64u_encode(signature)}"


def verify_pass_token(token: str, public_keys: dict[str, bytes]) -> PassClaims:
    """Checks structure and signature only; validity window and status are checked by the caller."""
    parts = token.strip().split(".")
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
        raise InvalidPassToken("Not a Binaya pass")
    try:
        payload_bytes = b64u_decode(parts[1])
        signature = b64u_decode(parts[2])
        payload = json.loads(payload_bytes)
    except (ValueError, json.JSONDecodeError) as exc:
        raise InvalidPassToken("Malformed pass") from exc
    public_raw = public_keys.get(str(payload.get("kid")))
    if public_raw is None:
        raise InvalidPassToken("Unknown signing key")
    try:
        Ed25519PublicKey.from_public_bytes(public_raw).verify(signature, payload_bytes)
    except InvalidSignature as exc:
        raise InvalidPassToken("Signature does not match") from exc
    try:
        return PassClaims(
            pass_id=str(payload["pid"]),
            tower_id=str(payload["tw"]),
            not_before=int(payload["nbf"]),
            expires=int(payload["exp"]),
            entry=str(payload["e"]),
            visitor=str(payload.get("n", "")),
            kid=str(payload["kid"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise InvalidPassToken("Incomplete pass") from exc
