from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from typing import Any

from fastapi import Depends, Header, HTTPException, Query, status

from app.config import jwt_secret
from app.db import connect


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def create_token(actor_id: str, role: str, expires_in: int = 3600) -> str:
    header = _b64encode(b'{"alg":"HS256","typ":"JWT"}')
    payload = _b64encode(
        json.dumps(
            {"sub": actor_id, "role": role, "exp": int(time.time()) + expires_in},
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    signature = hmac.new(jwt_secret().encode(), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64encode(signature)}"


def decode_token(token: str) -> dict[str, Any]:
    try:
        header_part, payload_part, signature_part = token.split(".")
        signing_input = f"{header_part}.{payload_part}".encode("ascii")
        signature = _b64decode(signature_part)
        expected = hmac.new(jwt_secret().encode(), signing_input, hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("Invalid signature")
        header = json.loads(_b64decode(header_part))
        claims = json.loads(_b64decode(payload_part))
        if header != {"alg": "HS256", "typ": "JWT"}:
            raise ValueError("Unsupported token")
        if not isinstance(claims.get("exp"), int) or claims["exp"] <= int(time.time()):
            raise ValueError("Expired token")
        if claims.get("role") not in {"customer", "restaurant", "rider", "admin"}:
            raise ValueError("Invalid role")
        if not isinstance(claims.get("sub"), str):
            raise ValueError("Invalid subject")
        return claims
    except (ValueError, TypeError, KeyError, json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "invalid_token", "message": "A valid, unexpired JWT is required."},
            headers={"WWW-Authenticate": "Bearer"},
        ) from None


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    return f"{_b64encode(salt)}${_b64encode(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        salt_part, digest_part = encoded.split("$", 1)
        expected = _b64decode(digest_part)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), _b64decode(salt_part), 310_000)
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def actor_from_token(token: str) -> dict[str, Any]:
    claims = decode_token(token)
    connection = connect()
    try:
        actor = connection.execute(
            "SELECT id, role, capacity FROM users WHERE id = ?", (claims["sub"],)
        ).fetchone()
    finally:
        connection.close()
    if actor is None or actor["role"] != claims["role"]:
        raise HTTPException(
            status_code=401,
            detail={"code": "invalid_token", "message": "The account for this token is unavailable."},
            headers={"WWW-Authenticate": "Bearer"},
        )
    return {"id": actor["id"], "role": actor["role"], "capacity": actor["capacity"]}


def get_actor(
    authorization: str | None = Header(default=None),
    token: str | None = Query(default=None),
) -> dict[str, Any]:
    bearer = None
    if authorization:
        scheme, _, credentials = authorization.partition(" ")
        if scheme.lower() == "bearer" and credentials:
            bearer = credentials
    selected = bearer or token
    if not selected:
        raise HTTPException(
            status_code=401,
            detail={"code": "authentication_required", "message": "A bearer JWT is required."},
            headers={"WWW-Authenticate": "Bearer"},
        )
    return actor_from_token(selected)


def require_role(actor: dict[str, Any], *roles: str) -> None:
    if actor["role"] not in roles:
        raise HTTPException(
            status_code=403,
            detail={"code": "forbidden", "message": "This role cannot perform that action."},
        )
