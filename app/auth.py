from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any

from fastapi import Request

from app import db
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


def _matches_api_token(tok: str) -> str | None:
    if not tok:
        return None
    if WORKER_API_TOKEN and hmac.compare_digest(tok, WORKER_API_TOKEN):
        return "worker_token"
    try:
        custom_key = (db.get_settings().get("intake_api_key") or "").strip()
        if custom_key and hmac.compare_digest(tok, custom_key):
            return "intake_key"
    except Exception:
        pass
    return None


def get_request_identity(request: Request) -> dict[str, Any] | None:
    """
    Returns authenticated identity or None.
    Supports:
      1) Session cookie `vg_session` (Browser / Mobile Web App)
      2) `Authorization: Bearer <token>` (Worker / AI Intake API)
      3) `X-API-Key: <token>` or `?api_key=<token>` (External AI tools / Custom GPT / n8n)
    """
    if not APP_AUTH_ENABLED:
        return {"sub": APP_USERNAME, "kind": "local_open"}

    auth_hdr = request.headers.get("authorization") or ""
    if auth_hdr.lower().startswith("bearer "):
        tok = auth_hdr[7:].strip()
        kind = _matches_api_token(tok)
        if kind:
            return {"sub": "api_client", "kind": kind}
        verified = _verify(tok)
        if verified:
            return {"sub": verified, "kind": "bearer"}

    api_key = (request.headers.get("x-api-key") or request.query_params.get("api_key") or "").strip()
    if api_key:
        kind = _matches_api_token(api_key)
        if kind:
            return {"sub": "intake_ai", "kind": kind}

    cookie = request.cookies.get(SESSION_COOKIE) or ""
    verified = _verify(cookie)
    if verified:
        return {"sub": verified, "kind": "cookie"}

    return None
