"""
routers/auth_router.py
Merchant registration, login, OTP phone verification, password reset, logout, and /api/auth/me.
Protected by sliding-window rate limiting and brute-force lockouts.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import time
from typing import Any, Dict, Optional
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
import httpx
from pydantic import BaseModel

from config import PUBLIC_BASE_URL, SESSION_TOKEN_TTL_DAYS, SOLANA_CLUSTER, get_solana_cluster
import otp_delivery
import solana_db
import solana_engine
from routers.deps import (
    SESSION_COOKIE_NAME,
    build_tier_info,
    extract_auth_token,
    get_authenticated_context,
    get_session_manager,
    is_local_loopback_request,
    is_platform_admin,
    set_auth_cookie,
)
from routers.rate_limit import enforce_rate_limit

logger = logging.getLogger("SolabortAuthRouter")
router = APIRouter()


class RegisterMerchantRequest(BaseModel):
    name: str
    email: Optional[str] = ""
    phone: Optional[str] = ""
    password: str
    wallet: Optional[str] = ""
    wallet_type: Optional[str] = "custodial"
    whatsapp_engine: Optional[str] = "baileys"
    terms_accepted: bool = False
    phone_verification_token: Optional[str] = ""


class LoginMerchantRequest(BaseModel):
    identifier: str
    password: str


class ForgotPasswordRequest(BaseModel):
    identifier: str


class ResetPasswordRequest(BaseModel):
    identifier: str
    code: str
    new_password: str


class SendPhoneOtpRequest(BaseModel):
    phone: str


class VerifyPhoneOtpRequest(BaseModel):
    phone: str
    code: str


class GoogleAuthRequest(BaseModel):
    id_token: Optional[str] = ""
    supabase_access_token: Optional[str] = ""
    terms_accepted: bool = True


class WalletNonceRequest(BaseModel):
    wallet_pubkey: str


class WalletVerifyRequest(BaseModel):
    wallet_pubkey: str
    nonce: str
    signature: Any
    name: Optional[str] = ""
    terms_accepted: bool = True


_SUPABASE_GOOGLE_CACHE: Dict[str, Any] = {"checked_at": 0.0, "enabled": False}


_LOCAL_HOSTNAMES = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "testserver", "testclient"}


def _extract_hostname(raw: str) -> str:
    txt = (raw or "").strip()
    if not txt:
        return ""
    try:
        parsed = urlparse(txt if "://" in txt else f"//{txt}")
        return (parsed.hostname or "").strip().lower().rstrip(".")
    except Exception:
        return ""


def _is_railway_hostname(hostname: str) -> bool:
    hn = (hostname or "").strip().lower().rstrip(".")
    return hn == "railway.app" or hn.endswith(".railway.app")


def _is_local_hostname(hostname: str) -> bool:
    hn = (hostname or "").strip().lower().rstrip(".")
    return hn in _LOCAL_HOSTNAMES


def _is_valid_host_header(val: str) -> bool:
    txt = (val or "").strip()
    if not txt:
        return False
    if not re.fullmatch(r"(\[[0-9a-fA-F:]+\]|[a-zA-Z0-9.-]+)(:\d{1,5})?", txt):
        return False
    return bool(_extract_hostname(txt))


DEFAULT_PUBLIC_BASE_URL = "https://solabort.vercel.app"
_ALLOWED_PUBLIC_HOSTS = {
    "solabort.vercel.app",
    "solabot.vercel.app",
    "localhost",
    "127.0.0.1",
    "testserver",
}


def _get_allowed_origin_hosts() -> set[str]:
    hosts = set(_ALLOWED_PUBLIC_HOSTS)
    for raw in (os.getenv("PUBLIC_BASE_URL"), os.getenv("WEB_PORTAL_URL"), PUBLIC_BASE_URL):
        hn = _extract_hostname(raw or "")
        if hn and not _is_railway_hostname(hn):
            hosts.add(hn)
    for raw_item in (os.getenv("ALLOWED_PUBLIC_HOSTS") or "").split(","):
        hn = _extract_hostname(raw_item)
        if hn and not _is_railway_hostname(hn):
            hosts.add(hn)
    return hosts


def _configured_public_origin() -> str:
    for raw in (os.getenv("PUBLIC_BASE_URL"), os.getenv("WEB_PORTAL_URL"), PUBLIC_BASE_URL):
        cleaned = (raw or "").strip().rstrip("/")
        if not cleaned:
            continue
        try:
            parsed = urlparse(cleaned)
        except Exception:
            continue
        scheme = (parsed.scheme or "").lower()
        netloc = (parsed.netloc or "").strip()
        hn = (parsed.hostname or "").strip().lower().rstrip(".")
        if scheme not in ("http", "https") or not netloc or not hn:
            continue
        if _is_railway_hostname(hn) or _is_local_hostname(hn):
            continue
        return f"{scheme}://{netloc}".rstrip("/")
    return ""


def _get_request_origin(request: Request) -> str:
    raw_xfp = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    raw_xfh = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    raw_host = (request.headers.get("host") or "").split(",")[0].strip()
    allowed_hosts = _get_allowed_origin_hosts()
    for cand in (raw_xfh, raw_host):
        if not _is_valid_host_header(cand):
            continue
        hn = _extract_hostname(cand)
        if not hn or _is_railway_hostname(hn) or hn not in allowed_hosts:
            continue
        if raw_xfp in ("http", "https"):
            proto = raw_xfp
        elif hn.endswith(".vercel.app"):
            proto = "https"
        else:
            proto = (request.url.scheme or "http").lower()
        return f"{proto}://{cand}".rstrip("/")
    configured = _configured_public_origin()
    if configured:
        return configured
    base = str(request.base_url).rstrip("/")
    base_hn = _extract_hostname(base)
    if base_hn in allowed_hosts and not _is_railway_hostname(base_hn):
        return base
    return DEFAULT_PUBLIC_BASE_URL


def _is_supabase_google_enabled() -> bool:
    url = (os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
    pub = (os.getenv("SUPABASE_PUBLISHABLE_KEY") or os.getenv("SUPABASE_ANON_KEY") or "").strip()
    if not url or not pub:
        return False
    now = time.monotonic()
    if now - float(_SUPABASE_GOOGLE_CACHE.get("checked_at") or 0.0) < 60.0:
        return bool(_SUPABASE_GOOGLE_CACHE.get("enabled"))
    enabled = False
    try:
        res = httpx.get(f"{url}/auth/v1/settings", headers={"apikey": pub}, timeout=4.0)
        if res.status_code == 200:
            ext = (res.json() or {}).get("external") or {}
            enabled = bool(ext.get("google"))
    except Exception:
        enabled = False
    _SUPABASE_GOOGLE_CACHE["checked_at"] = now
    _SUPABASE_GOOGLE_CACHE["enabled"] = enabled
    return enabled


def _google_oauth_client_creds() -> tuple[str, str]:
    cid = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    csec = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
    return cid, csec


def _finalize_google_merchant_login(
    *,
    email: str,
    name: str,
    google_sub: str,
    terms_accepted: bool = True,
) -> Dict[str, Any]:
    res = solana_db.upsert_google_merchant(
        email=email,
        name=name,
        google_sub=google_sub,
        terms_accepted=terms_accepted,
    )
    acct = res["merchant"]
    mid = int(acct["id"])
    if acct.get("terms_accepted") and not (acct.get("wallet") or "").strip() and acct.get("wallet_type") == "custodial":
        cust_user = solana_db.create_custodial_user(
            solana_db._wallet_table_handle(acct["phone"]),
            overwrite=False,
        )
        updated = solana_db.update_merchant_wallet_binding(
            merchant_id=mid,
            wallet_pubkey=cust_user["pubkey"],
            wallet_type="custodial",
            terms_accepted=True,
        )
        acct = updated["merchant"]

    sess = solana_db.create_auth_session(mid, ttl_days=SESSION_TOKEN_TTL_DAYS)
    settings = solana_db.get_merchant_settings(mid, include_secrets=False)
    wa_sess = get_session_manager().get_status(mid, merchant=acct)
    sub = res.get("subscription")
    return {
        "success": True,
        "created": bool(res.get("created")),
        "token": sess["token"],
        "is_admin": is_platform_admin(acct),
        **build_tier_info(acct, sub),
        "merchant": acct,
        "subscription": sub,
        "settings": settings,
        "whatsapp_session": wa_sess,
    }


def _verify_google_id_token(id_token: str, expected_aud: str) -> Dict[str, Any]:
    try:
        res = httpx.get(
            "https://oauth2.googleapis.com/tokeninfo",
            params={"id_token": id_token},
            timeout=8.0,
        )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Failed to verify Google ID token: {exc}") from exc
    if res.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid or expired Google ID token.")
    claims = res.json() or {}
    if expected_aud and str(claims.get("aud") or "").strip() != expected_aud:
        raise HTTPException(status_code=401, detail="Google token audience mismatch.")
    if str(claims.get("email_verified") or "").lower() not in ("true", "1"):
        raise HTTPException(status_code=401, detail="Google email address is not verified.")
    email = str(claims.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=401, detail="Google token is missing an email address.")
    return {
        "email": email,
        "name": str(claims.get("name") or claims.get("given_name") or "").strip(),
        "sub": str(claims.get("sub") or "").strip(),
    }


def _verify_supabase_google_token(access_token: str) -> Dict[str, Any]:
    url = (os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
    api_key = (
        os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        or os.getenv("SUPABASE_PUBLISHABLE_KEY")
        or os.getenv("SUPABASE_ANON_KEY")
        or ""
    ).strip()
    if not url or not api_key:
        raise HTTPException(status_code=400, detail="Supabase Auth is not configured on this server.")
    try:
        res = httpx.get(
            f"{url}/auth/v1/user",
            headers={"Authorization": f"Bearer {access_token}", "apikey": api_key},
            timeout=8.0,
        )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Failed to verify Google session: {exc}") from exc
    if res.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid or expired Google OAuth session.")
    user = res.json() or {}
    app_meta = user.get("app_metadata") or {}
    providers = app_meta.get("providers") or []
    identities = user.get("identities") or []
    has_google = app_meta.get("provider") == "google" or "google" in providers or any(
        (ident or {}).get("provider") == "google" for ident in identities
    )
    if not has_google:
        raise HTTPException(status_code=401, detail="OAuth session was not issued by Google.")
    if not (user.get("email_confirmed_at") or user.get("confirmed_at")):
        raise HTTPException(status_code=401, detail="Google email is not confirmed.")
    email = str(user.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=401, detail="Google user profile is missing an email address.")
    meta = user.get("user_metadata") or {}
    return {
        "email": email,
        "name": str(meta.get("full_name") or meta.get("name") or "").strip(),
        "sub": str(meta.get("sub") or user.get("id") or "").strip(),
    }


@router.post("/api/auth/register")
def api_register_merchant(req: RegisterMerchantRequest, request: Request):
    """Create a new merchant account (Custodial by default once Terms are accepted) and issue auth session."""
    enforce_rate_limit(
        request,
        action="register",
        subject=(req.phone or req.email or "anon"),
        per_subject_limit=10,
        per_ip_limit=30,
        window_seconds=60,
    )
    try:
        req_wtype = (req.wallet_type or "custodial").strip().lower()
        if req_wtype not in ("custodial", "non_custodial"):
            req_wtype = "custodial"
        clean_req_wallet = (req.wallet or "").strip()
        if req_wtype == "non_custodial" and clean_req_wallet and not solana_engine.is_valid_pubkey(clean_req_wallet):
            raise HTTPException(status_code=400, detail="Invalid Solana public wallet address.")
        clean_phone = (req.phone or "").strip()
        phone_verified = (
            solana_db.consume_phone_verification_token(
                clean_phone,
                req.phone_verification_token or "",
            )
            if clean_phone
            else False
        )
        acct = solana_db.register_merchant(
            name=req.name,
            email=(req.email or "").strip(),
            phone=clean_phone,
            password=req.password,
            wallet=clean_req_wallet,
            wallet_type=req_wtype,
            terms_accepted=bool(req.terms_accepted),
            phone_verified=phone_verified,
        )
        mid = int(acct["id"])
        import config as _cfg
        req_engine = (req.whatsapp_engine or "baileys").strip().lower()
        if req_engine not in ("baileys", "selenium") or not _cfg.ENABLE_SELENIUM_ENGINE:
            req_engine = "baileys"
        solana_db.update_merchant_settings(mid, {"whatsapp_engine": req_engine})
        if req.terms_accepted and not clean_req_wallet and req_wtype == "custodial":
            cust_user = solana_db.create_custodial_user(
                solana_db._wallet_table_handle(acct["phone"]),
                overwrite=False,
            )
            updated = solana_db.update_merchant_wallet_binding(
                merchant_id=mid,
                wallet_pubkey=cust_user["pubkey"],
                wallet_type="custodial",
                terms_accepted=True,
            )
            acct = updated["merchant"]
        elif req_wtype == "non_custodial" and clean_req_wallet:
            solana_db.link_non_custodial_wallet(
                solana_db._wallet_table_handle(acct["phone"]),
                clean_req_wallet,
            )

        sess = solana_db.create_auth_session(mid, ttl_days=SESSION_TOKEN_TTL_DAYS)
        settings = solana_db.get_merchant_settings(mid, include_secrets=False)
        wa_sess = get_session_manager().get_status(mid, merchant=acct)

        payload = {
            "success": True,
            "token": sess["token"],
            "is_admin": is_platform_admin(acct),
            **build_tier_info(acct, None),
            "merchant": acct,
            "subscription": None,
            "settings": settings,
            "whatsapp_session": wa_sess,
        }
        resp = JSONResponse(content=payload)
        set_auth_cookie(resp, request, sess["token"])
        return resp
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))


@router.post("/api/auth/login")
def api_login_merchant(req: LoginMerchantRequest, request: Request):
    """Authenticate merchant via email or phone + password and issue DB-backed session token."""
    enforce_rate_limit(
        request,
        action="login",
        subject=req.identifier,
        per_subject_limit=12,
        per_ip_limit=50,
        window_seconds=60,
    )
    try:
        res = solana_db.authenticate_merchant(identifier=req.identifier, password=req.password)
        merchant = res["merchant"]
        mid = int(merchant["id"])
        sess = solana_db.create_auth_session(mid, ttl_days=SESSION_TOKEN_TTL_DAYS)
        settings = solana_db.get_merchant_settings(mid, include_secrets=False)
        wa_sess = get_session_manager().get_status(mid, merchant=merchant)

        payload = {
            "success": True,
            "token": sess["token"],
            "is_admin": is_platform_admin(merchant),
            **build_tier_info(merchant, res.get("subscription")),
            **res,
            "settings": settings,
            "whatsapp_session": wa_sess,
        }
        resp = JSONResponse(content=payload)
        set_auth_cookie(resp, request, sess["token"])
        return resp
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=401, detail=str(err))


@router.post("/api/auth/forgot-password")
def api_forgot_password(req: ForgotPasswordRequest, request: Request):
    """Issue a time-limited 6-digit password reset code without revealing account existence."""
    enforce_rate_limit(
        request,
        action="forgot_password",
        subject=req.identifier,
        per_subject_limit=6,
        per_ip_limit=25,
        window_seconds=60,
    )
    clean_ident = (req.identifier or "").strip()
    if not clean_ident:
        raise HTTPException(status_code=400, detail="Enter your registered email or phone number.")
    try:
        res = solana_db.create_password_reset_code(clean_ident)
        logger.warning(
            "[AUTH] Password reset code issued for merchant #%s (%s / %s): %s",
            res["merchant_id"],
            res["email"],
            res["phone"],
            res["code"],
        )
        delivery = otp_delivery.deliver_otp(
            code=res["code"],
            purpose="password_reset",
            phone=res["phone"],
            email=res["email"],
        )
        payload: Dict[str, Any] = {
            "success": True,
            "message": "If your account exists, a 6-digit reset code was issued (check local preview/logs).",
            "expires_in_minutes": 15,
            "delivery": delivery,
        }
        if is_local_loopback_request(request):
            payload["local_preview_code"] = res["code"]
        return payload
    except solana_db.SolanaDBError:
        return {
            "success": True,
            "message": "If your account exists, a 6-digit reset code was issued.",
            "expires_in_minutes": 15,
        }


@router.post("/api/auth/reset-password")
def api_reset_password(req: ResetPasswordRequest, request: Request):
    """Reset merchant password after validating the 6-digit reset code."""
    enforce_rate_limit(
        request,
        action="reset_password",
        subject=req.identifier,
        per_subject_limit=8,
        per_ip_limit=30,
        window_seconds=60,
    )
    cur_tok = extract_auth_token(request)
    cur_ctx = solana_db.get_merchant_by_session_token(cur_tok) if cur_tok else None
    try:
        updated = solana_db.reset_merchant_password_with_code(
            identifier=req.identifier,
            code=req.code,
            new_password=req.new_password,
        )
        if cur_ctx and int(cur_ctx["merchant"]["id"]) == int(updated["merchant"]["id"]):
            new_sess = solana_db.create_auth_session(
                int(updated["merchant"]["id"]),
                ttl_days=SESSION_TOKEN_TTL_DAYS,
            )
            resp = JSONResponse(
                content={
                    "success": True,
                    "message": "Password reset successfully.",
                    "token": new_sess["token"],
                }
            )
            set_auth_cookie(resp, request, new_sess["token"])
            return resp
        return {
            "success": True,
            "message": "Password reset successfully. Sign in with your new password.",
        }
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))


@router.post("/api/auth/phone/send-code")
def api_send_phone_otp(req: SendPhoneOtpRequest, request: Request):
    """Send a 6-digit phone verification OTP code before registration or profile update."""
    enforce_rate_limit(
        request,
        action="phone_otp_send",
        subject=req.phone,
        per_subject_limit=6,
        per_ip_limit=30,
        window_seconds=60,
    )
    try:
        res = solana_db.create_phone_verification_code(req.phone)
        logger.info("[AUTH] Phone verification OTP for %s: %s", res["phone"], res["code"])
        delivery = otp_delivery.deliver_otp(
            code=res["code"],
            purpose="phone_verification",
            phone=res["phone"],
        )
        payload: Dict[str, Any] = {
            "success": True,
            "phone": res["phone"],
            "expires_in_minutes": 15,
            "delivery": delivery,
        }
        if is_local_loopback_request(request):
            payload["local_preview_code"] = res["code"]
        return payload
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))


@router.post("/api/auth/phone/verify-code")
def api_verify_phone_otp(req: VerifyPhoneOtpRequest, request: Request):
    """Verify phone OTP code and return a short-lived verification_token."""
    enforce_rate_limit(
        request,
        action="phone_otp_verify",
        subject=req.phone,
        per_subject_limit=10,
        per_ip_limit=40,
        window_seconds=60,
    )
    try:
        res = solana_db.verify_phone_verification_code(req.phone, req.code)
        return {
            "success": True,
            "verified": True,
            "phone": res["phone"],
            "verification_token": res["verification_token"],
        }
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))


@router.post("/api/auth/logout")
def api_logout_merchant(request: Request):
    """Revoke current session token and clear browser auth cookie."""
    token = extract_auth_token(request)
    if token:
        solana_db.revoke_auth_session(token)
    resp = JSONResponse(content={"success": True})
    resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return resp


@router.get("/api/auth/me")
def api_auth_me(request: Request):
    """Return authenticated user profile, bound wallet, balance, settings, WhatsApp state, progression, and activity."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    mid = int(merchant["id"])
    cluster = get_solana_cluster()
    is_devnet = cluster != "mainnet-beta"

    balance_sol: Optional[float] = None
    balance_usdc: float = 0.0
    wallet = (merchant.get("wallet") or "").strip()
    if wallet and solana_engine.is_valid_pubkey(wallet):
        try:
            balance_sol = round(float(solana_engine.get_balance(wallet)), 4)
        except Exception:
            balance_sol = None
        try:
            balance_usdc = round(float(solana_engine.get_usdc_balance(wallet)), 4)
        except Exception:
            balance_usdc = 0.0

    activity = solana_db.list_merchant_activity(mid, merchant["phone"], limit=10)
    settlement_ledger = solana_db.get_merchant_settlement_ledger(mid, merchant["phone"], limit=25)
    progression = solana_db.get_merchant_progression(
        mid,
        merchant["phone"],
        wallet_balance_sol=balance_sol,
        wallet_balance_usdc=balance_usdc,
        wa_session=ctx["whatsapp_session"],
        is_devnet=is_devnet,
    )
    import command_router as _cmd_router

    sol_rate = float((ctx.get("settings") or {}).get("sol_naira_rate") or 93500.0)
    platform_rate = float(_cmd_router.get_platform_sol_naira_rate())
    market_rates = solana_engine.get_sol_market_rates(sol_rate)
    license_history = solana_db.list_merchant_license_history(
        merchant["phone"],
        merchant_email=merchant.get("email"),
    )

    return {
        "authenticated": True,
        "is_admin": is_platform_admin(merchant),
        **build_tier_info(merchant, ctx.get("subscription")),
        "merchant": merchant,
        "wallet_balance_sol": balance_sol,
        "wallet_balance_usdc": balance_usdc,
        "market_rates": market_rates,
        "platform_sol_naira_rate": platform_rate,
        "solana_cluster": cluster,
        "is_devnet": is_devnet,
        "subscription": ctx["subscription"],
        "license_history": license_history,
        "settings": ctx["settings"],
        "whatsapp_session": ctx["whatsapp_session"],
        "progression": progression,
        "activity": activity,
        "settlement_ledger": settlement_ledger,
    }


@router.get("/api/auth/google/config")
def api_google_auth_config(request: Request):
    """Report active Google Sign-In / Sign-Up method and callback URL cleanly."""
    cid, csec = _google_oauth_client_creds()
    origin = _get_request_origin(request)
    if cid and csec:
        return {
            "enabled": True,
            "mode": "google_oauth",
            "client_id": cid,
            "callback_url": f"{origin}/api/auth/google/callback",
        }
    if _is_supabase_google_enabled():
        return {
            "enabled": True,
            "mode": "supabase_google",
            "client_id": "",
            "callback_url": f"{origin}/",
        }
    return {
        "enabled": False,
        "mode": "unconfigured",
        "client_id": "",
        "callback_url": f"{origin}/api/auth/google/callback",
    }


@router.get("/api/auth/google/start")
def api_google_auth_start(request: Request):
    """Initiate verified Google OAuth2 (PKCE) or Supabase Google redirect flow."""
    origin = _get_request_origin(request)
    cid, csec = _google_oauth_client_creds()
    if cid and csec:
        state = secrets.token_urlsafe(24)
        code_verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode("ascii")).digest()
        ).rstrip(b"=").decode("ascii")
        callback_url = f"{origin}/api/auth/google/callback"
        solana_db.set_system_kv(
            f"oauth_state:{state}",
            json.dumps({"cv": code_verifier, "cb": callback_url, "exp": time.time() + 600}),
        )
        qs = urlencode(
            {
                "client_id": cid,
                "redirect_uri": callback_url,
                "response_type": "code",
                "scope": "openid email profile",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "access_type": "online",
                "prompt": "select_account",
            }
        )
        return RedirectResponse(url=f"https://accounts.google.com/o/oauth2/v2/auth?{qs}", status_code=302)

    if _is_supabase_google_enabled():
        supa_url = (os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
        qs = urlencode({"provider": "google", "redirect_to": f"{origin}/"})
        return RedirectResponse(url=f"{supa_url}/auth/v1/authorize?{qs}", status_code=302)

    return RedirectResponse(url="/?google_auth_error=not_configured", status_code=302)


@router.get("/api/auth/google/callback")
def api_google_auth_callback(
    request: Request,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
):
    """Handle Google OAuth2 callback, verify ID token, create Option 1 wallet, and set session cookie."""
    if error or not code or not state:
        return RedirectResponse(url="/?google_auth_error=cancelled", status_code=302)

    raw_state = solana_db.get_system_kv(f"oauth_state:{state}")
    solana_db.set_system_kv(f"oauth_state:{state}", "")
    if not raw_state:
        return RedirectResponse(url="/?google_auth_error=invalid_state", status_code=302)
    try:
        st_obj = json.loads(raw_state)
    except Exception:
        return RedirectResponse(url="/?google_auth_error=invalid_state", status_code=302)
    if float(st_obj.get("exp") or 0) < time.time():
        return RedirectResponse(url="/?google_auth_error=expired", status_code=302)

    cid, csec = _google_oauth_client_creds()
    if not cid or not csec:
        return RedirectResponse(url="/?google_auth_error=not_configured", status_code=302)

    try:
        tok_res = httpx.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": cid,
                "client_secret": csec,
                "redirect_uri": st_obj.get("cb") or f"{_get_request_origin(request)}/api/auth/google/callback",
                "grant_type": "authorization_code",
                "code_verifier": st_obj.get("cv") or "",
            },
            timeout=10.0,
        )
        if tok_res.status_code != 200:
            return RedirectResponse(url="/?google_auth_error=exchange_failed", status_code=302)
        tok_json = tok_res.json() or {}
        id_tok = str(tok_json.get("id_token") or "").strip()
        if not id_tok:
            return RedirectResponse(url="/?google_auth_error=missing_id_token", status_code=302)
        profile = _verify_google_id_token(id_tok, cid)
        payload = _finalize_google_merchant_login(
            email=profile["email"],
            name=profile["name"],
            google_sub=profile["sub"],
            terms_accepted=True,
        )
    except HTTPException:
        return RedirectResponse(url="/?google_auth_error=verify_failed", status_code=302)
    except Exception as exc:
        logger.warning("Google callback error: %s", exc)
        return RedirectResponse(url="/?google_auth_error=failed", status_code=302)

    target = "/dashboard/overview"
    resp = RedirectResponse(url=target, status_code=302)
    set_auth_cookie(resp, request, payload["token"])
    return resp


@router.post("/api/auth/google")
def api_google_auth_exchange(req: GoogleAuthRequest, request: Request):
    """Authenticate or create a merchant via verified Google ID token or Supabase Google access token."""
    enforce_rate_limit(
        request,
        action="login",
        subject="google_oauth",
        per_subject_limit=20,
        per_ip_limit=50,
        window_seconds=60,
    )
    id_tok = (req.id_token or "").strip()
    supa_tok = (req.supabase_access_token or "").strip()
    if id_tok:
        cid, _ = _google_oauth_client_creds()
        if not cid:
            raise HTTPException(status_code=400, detail="GOOGLE_CLIENT_ID is not configured on this server.")
        profile = _verify_google_id_token(id_tok, cid)
    elif supa_tok:
        profile = _verify_supabase_google_token(supa_tok)
    else:
        raise HTTPException(status_code=400, detail="id_token or supabase_access_token is required.")

    try:
        payload = _finalize_google_merchant_login(
            email=profile["email"],
            name=profile["name"],
            google_sub=profile["sub"],
            terms_accepted=bool(req.terms_accepted),
        )
        resp = JSONResponse(content=payload)
        set_auth_cookie(resp, request, payload["token"])
        return resp
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))


def _decode_solana_signature(raw_sig: Any):
    """Parse an Ed25519 signature from bytes list, Base64, or Base58 into a solders Signature."""
    from solders.signature import Signature

    if isinstance(raw_sig, list):
        if len(raw_sig) != 64:
            raise ValueError("Signature byte array must be 64 bytes.")
        return Signature.from_bytes(bytes(int(b) & 0xFF for b in raw_sig))

    s = str(raw_sig or "").strip()
    if not s:
        raise ValueError("Signature is required.")

    # Try Base58 first if it looks like a 64-byte Base58 signature
    try:
        return Signature.from_string(s)
    except Exception:
        pass

    # Fallback to Base64 (standard browser Uint8Array -> btoa encoding)
    try:
        padded = s + ("=" * ((4 - len(s) % 4) % 4))
        raw_bytes = base64.b64decode(padded, validate=True)
        if len(raw_bytes) == 64:
            return Signature.from_bytes(raw_bytes)
    except Exception:
        pass

    raise ValueError("Invalid Solana Ed25519 signature encoding.")


@router.post("/api/auth/wallet/nonce")
def api_wallet_auth_nonce(req: WalletNonceRequest, request: Request):
    """Issue a single-use 5-minute Sign-In With Solana (SIWS) challenge message."""
    enforce_rate_limit(
        request,
        action="login",
        subject="wallet_nonce",
        per_subject_limit=30,
        per_ip_limit=60,
        window_seconds=60,
    )
    pk_str = (req.wallet_pubkey or "").strip()
    if not solana_engine.is_valid_pubkey(pk_str):
        raise HTTPException(status_code=400, detail="Invalid Solana wallet public key.")

    nonce = secrets.token_urlsafe(24)
    origin = _get_request_origin(request)
    issued_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    message = (
        f"Sign in to Solabort\n"
        f"Domain: {origin}\n"
        f"Wallet: {pk_str}\n"
        f"Nonce: {nonce}\n"
        f"Issued At: {issued_at}"
    )
    solana_db.set_system_kv(
        f"siws_nonce:{nonce}",
        json.dumps({"pubkey": pk_str, "message": message, "exp": time.time() + 300}),
    )
    return {"success": True, "nonce": nonce, "message": message, "expires_in": 300}


@router.post("/api/auth/wallet/verify")
def api_wallet_auth_verify(req: WalletVerifyRequest, request: Request):
    """Verify Ed25519 signature over single-use SIWS nonce and issue HttpOnly session cookie."""
    from solders.pubkey import Pubkey

    enforce_rate_limit(
        request,
        action="login",
        subject=req.wallet_pubkey,
        per_subject_limit=20,
        per_ip_limit=50,
        window_seconds=60,
    )
    pk_str = (req.wallet_pubkey or "").strip()
    nonce = (req.nonce or "").strip()
    if not solana_engine.is_valid_pubkey(pk_str):
        raise HTTPException(status_code=400, detail="Invalid Solana wallet public key.")
    if not nonce:
        raise HTTPException(status_code=400, detail="Challenge nonce is required.")

    kv_key = f"siws_nonce:{nonce}"
    raw_rec = solana_db.get_system_kv(kv_key)
    # Consume immediately so nonces are strictly single-use
    solana_db.set_system_kv(kv_key, "")
    if not raw_rec:
        raise HTTPException(status_code=401, detail="Invalid or already used sign-in challenge. Try again.")

    try:
        rec = json.loads(raw_rec)
    except Exception:
        raise HTTPException(status_code=401, detail="Corrupted sign-in challenge.")

    if float(rec.get("exp") or 0) < time.time():
        raise HTTPException(status_code=401, detail="Sign-in challenge expired. Try again.")
    if str(rec.get("pubkey") or "").strip() != pk_str:
        raise HTTPException(status_code=401, detail="Wallet public key does not match sign-in challenge.")

    try:
        pk_obj = Pubkey.from_string(pk_str)
        sig_obj = _decode_solana_signature(req.signature)
        msg_bytes = str(rec.get("message") or "").encode("utf-8")
        verified = bool(sig_obj.verify(pk_obj, msg_bytes))
    except Exception as exc:
        raise HTTPException(status_code=401, detail=f"Invalid wallet signature: {exc}") from exc

    if not verified:
        raise HTTPException(status_code=401, detail="Wallet signature verification failed.")

    try:
        res = solana_db.upsert_wallet_merchant(
            wallet_pubkey=pk_str,
            name=req.name or "",
            terms_accepted=bool(req.terms_accepted),
        )
        acct = res["merchant"]
        mid = int(acct["id"])
        sess = solana_db.create_auth_session(mid, ttl_days=SESSION_TOKEN_TTL_DAYS)
        settings = solana_db.get_merchant_settings(mid, include_secrets=False)
        wa_sess = get_session_manager().get_status(mid, merchant=acct)
        sub = res.get("subscription")
        payload = {
            "success": True,
            "created": bool(res.get("created")),
            "token": sess["token"],
            "is_admin": is_platform_admin(acct),
            **build_tier_info(acct, sub),
            "merchant": acct,
            "subscription": sub,
            "settings": settings,
            "whatsapp_session": wa_sess,
        }
        resp = JSONResponse(content=payload)
        set_auth_cookie(resp, request, sess["token"])
        return resp
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))
