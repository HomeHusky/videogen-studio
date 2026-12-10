from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any

from fastapi import Request

from app.config import (
    APP_AUTH_ENABLED,
    APP_PASSWORD,
    APP_SECRET_KEY,
    APP_USERNAME,
    WORKER_API_TOKEN,
)

SESSION_COOKIE = "vg_session"


def _sign(value: str) -> str:
    mac = hmac.new(APP_SECRET_KEY.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{value}.{mac}"


def _verify(token: str) -> str | None:
    if not token or "." not in token:
        return None
    val, mac = token.rsplit(".", 1)
    expected = hmac.new(APP_SECRET_KEY.encode("utf-8"), val.encode("utf-8"), hashlib.sha256).hexdigest()
    if hmac.compare_digest(mac, expected):
        return val
    return None


def issue_session_cookie(username: str) -> str:
    return _sign(f"user:{username}")


def issue_worker_token(username: str) -> str:
    return _sign(f"worker:{username}")


def check_credentials(username: str, password: str) -> bool:
    return hmac.compare_digest(username.strip(), APP_USERNAME) and hmac.compare_digest(
        password, APP_PASSWORD
    )


def get_request_identity(request: Request) -> dict[str, Any] | None:
    """
    Returns authenticated identity or None.
    Supports:
      1) Session cookie `vg_session` (for Browser / Mobile Web App)
      2) `Authorization: Bearer <token>` (for Antigravity /schedule Worker via WORKER_API_TOKEN or login token)
    """
    if not APP_AUTH_ENABLED:
        return {"sub": APP_USERNAME, "kind": "local_open"}

    auth_hdr = request.headers.get("authorization") or ""
    if auth_hdr.lower().startswith("bearer "):
        tok = auth_hdr[7:].strip()
        if WORKER_API_TOKEN and hmac.compare_digest(tok, WORKER_API_TOKEN):
            return {"sub": "schedule_worker", "kind": "worker_token"}
        verified = _verify(tok)
        if verified:
            return {"sub": verified, "kind": "bearer"}

    cookie = request.cookies.get(SESSION_COOKIE) or ""
    verified = _verify(cookie)
    if verified:
        return {"sub": verified, "kind": "cookie"}

    return None
