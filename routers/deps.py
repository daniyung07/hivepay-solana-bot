"""
routers/deps.py
Shared authentication, admin authorization, cookie, and session-manager helpers.
"""

from __future__ import annotations

import os
import re
import sys
from typing import Any, Dict, Optional

from fastapi import HTTPException, Request
from fastapi.responses import Response

from config import MERCHANT_EMAIL, SESSION_TOKEN_TTL_DAYS
import solana_db

SESSION_COOKIE_NAME = "hivepay_session"


def get_session_manager():
    """Resolve active WhatsAppSessionManager from server module so test patches apply cleanly."""
    srv = sys.modules.get("server")
    if srv is not None and hasattr(srv, "session_manager"):
        return srv.session_manager
    raise RuntimeError("server.session_manager is not initialized")


def looks_like_secret_key_or_seed(value: str) -> bool:
    """Reject accidental pasting of seed phrases or JSON private keys."""
    cleaned = (value or "").strip()
    if not cleaned:
        return False
    if cleaned.startswith("[") and "," in cleaned:
        return True
    words = cleaned.split()
    if len(words) >= 6:
        return True
    if re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{64,100}", cleaned):
        return True
    return False


def get_admin_emails() -> set[str]:
    """Return authorized founder/admin emails configured via ADMIN_EMAILS and MERCHANT_EMAIL."""
    emails = set()
    raw_env = os.getenv("ADMIN_EMAILS", "")
    for chunk in raw_env.split(","):
        c = chunk.strip().lower()
        if c:
            emails.add(c)
    default_admin = (os.getenv("MERCHANT_EMAIL") or MERCHANT_EMAIL or "daniyung07@gmail.com").strip().lower()
    if default_admin:
        emails.add(default_admin)
    return emails


def is_platform_admin(merchant: Optional[Dict[str, Any]]) -> bool:
    if not merchant:
        return False
    em = (merchant.get("email") or "").strip().lower()
    return bool(em and em in get_admin_emails())


def is_local_loopback_request(request: Request) -> bool:
    host = (request.client.host if request.client else "").strip().lower()
    if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        return False
    for hdr in ("X-Forwarded-For", "X-Real-IP"):
        raw = (request.headers.get(hdr) or "").split(",")[0].strip().lower()
        if raw and raw not in ("127.0.0.1", "::1", "localhost"):
            return False
    return True


def extract_auth_token(request: Request, allow_query_token: bool = False) -> str:
    """Read Bearer header first, then HttpOnly session cookie (and optional query param for SSE)."""
    auth_header = (request.headers.get("Authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    cookie_tok = (request.cookies.get(SESSION_COOKIE_NAME) or "").strip()
    if cookie_tok:
        return cookie_tok
    if allow_query_token:
        return (request.query_params.get("token") or "").strip()
    return ""


def get_authenticated_context(request: Request, allow_query_token: bool = False) -> Dict[str, Any]:
    """Authenticate an incoming request using its DB-backed session token."""
    token = extract_auth_token(request, allow_query_token=allow_query_token)
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated. Please sign in.")
    ctx = solana_db.get_merchant_by_session_token(token)
    if not ctx:
        raise HTTPException(status_code=401, detail="Session expired or invalid. Please sign in again.")
    mid = int(ctx["merchant"]["id"])
    ctx["whatsapp_session"] = get_session_manager().get_status(mid, merchant=ctx["merchant"])
    return ctx


def set_auth_cookie(response: Response, request: Request, token: str) -> None:
    fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    is_https = request.url.scheme == "https" or fwd_proto == "https"
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=is_https,
        max_age=SESSION_TOKEN_TTL_DAYS * 86400,
        path="/",
    )
