"""
server.py
FastAPI Web Portal, Health Endpoints, Non-Custodial Signing Page & Licensing Wizard
for the Solana WhatsApp Bot.
"""

from contextlib import asynccontextmanager
import html
import json
import logging
import math
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

from config import (
    AUTO_RESUME_SESSIONS,
    CHROME_PROFILE_DIR,
    HEADLESS_MODE,
    MERCHANT_EMAIL,
    PUBLIC_BASE_URL,
    SESSION_STATE_FILE,
    SESSION_TOKEN_TTL_DAYS,
    SOLANA_CLUSTER,
    WHATSAPP_QR_FILE,
)
import command_router
import otp_delivery
import paystack_engine
import qr_svg
import rate_limiter
from session_manager import WhatsAppSessionManager
import solana_db
import solana_engine
from routers.auth_router import (
    RegisterMerchantRequest,
    SendPhoneOtpRequest,
    VerifyPhoneOtpRequest,
    _get_request_origin,
    api_auth_me as _base_api_auth_me,
    api_register_merchant,
    api_send_phone_otp,
    api_verify_phone_otp,
    router as auth_router,
)
from routers.dashboard_router import router as dashboard_router
from routers.admin_router import router as admin_router
from routers.pollar_router import router as pollar_router
from routers.gamification import build_gamification_payload, router as gamification_router
from routers.realtime import router as realtime_router
from routers.baileys_router import router as baileys_router
from routers.deps import (
    SESSION_COOKIE_NAME,
    extract_auth_token as _extract_auth_token,
    get_admin_emails as _get_admin_emails,
    get_authenticated_context as _get_authenticated_context,
    is_local_loopback_request as _is_local_loopback_request,
    is_platform_admin as _is_platform_admin,
    looks_like_secret_key_or_seed as _looks_like_secret_key_or_seed,
    require_merchant_license as _require_merchant_license,
    set_auth_cookie as _set_auth_cookie,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("SolabortServer")

session_manager = WhatsAppSessionManager()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Resume active per-user WhatsApp workers on boot and shut them down cleanly on exit."""
    env_resume = os.getenv("AUTO_RESUME_SESSIONS")
    should_resume = (
        env_resume.strip().lower() in ("1", "true", "yes")
        if env_resume is not None
        else AUTO_RESUME_SESSIONS
    )
    if should_resume and not os.getenv("PYTEST_CURRENT_TEST"):
        session_manager.resume_active_sessions()
    try:
        yield
    finally:
        session_manager.shutdown_all()


app = FastAPI(title="Solabort Solana Bot Manager", version="2.4.0", lifespan=lifespan)

_RATE_LIMITED_AUTH_PATHS = {
    "/api/auth/signup": "signup",
    "/api/auth/register": "signup",
    "/api/auth/login": "login",
    "/api/auth/forgot-password": "forgot_password",
    "/api/auth/reset-password": "reset_password",
    "/api/auth/send-phone-otp": "send_phone_otp",
    "/api/auth/phone/send-code": "send_phone_otp",
    "/api/auth/verify-phone-otp": "verify_phone_otp",
    "/api/auth/phone/verify-code": "verify_phone_otp",
}


@app.middleware("http")
async def auth_rate_limit_middleware(request: Request, call_next):
    action = _RATE_LIMITED_AUTH_PATHS.get(request.url.path)
    if action and request.method.upper() == "POST":
        ip = rate_limiter.get_client_ip(request)
        allowed, retry_after = rate_limiter.auth_rate_limiter.check(f"{action}:{ip}")
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={
                    "detail": f"Too many {action.replace('_', ' ')} attempts. Please wait {retry_after}s and retry."
                },
                headers={"Retry-After": str(retry_after)},
            )
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/api/auth/me")
def api_auth_me_with_gamification(request: Request):
    """Return authenticated merchant context enriched with `gamification` alongside `progression`."""
    payload = _base_api_auth_me(request)
    if isinstance(payload, dict) and "gamification" not in payload:
        prog = payload.get("progression") or {}
        payload["gamification"] = build_gamification_payload(prog)
    return payload


@app.post("/api/auth/signup")
def api_signup_alias(req: RegisterMerchantRequest, request: Request):
    """Alias for /api/auth/register."""
    return api_register_merchant(req, request)


@app.post("/api/auth/send-phone-otp")
def api_send_phone_otp_alias(req: SendPhoneOtpRequest, request: Request):
    """Alias for /api/auth/phone/send-code."""
    return api_send_phone_otp(req, request)


@app.post("/api/auth/verify-phone-otp")
def api_verify_phone_otp_alias(req: VerifyPhoneOtpRequest, request: Request):
    """Alias for /api/auth/phone/verify-code."""
    return api_verify_phone_otp(req, request)


app.include_router(auth_router)
app.include_router(realtime_router)
app.include_router(gamification_router)
app.include_router(dashboard_router)
app.include_router(admin_router)
app.include_router(pollar_router)
app.include_router(baileys_router)


class UpdateProfileRequest(BaseModel):
    identifier: str
    name: Optional[str] = None
    wallet: Optional[str] = None
    password: Optional[str] = None
    current_password: Optional[str] = None


class CreateCustodialWalletRequest(BaseModel):
    phone: str


class ConnectExternalWalletRequest(BaseModel):
    phone: str
    solana_wallet: str


class BuyTokenRequest(BaseModel):
    phone: str
    email: Optional[str] = None
    plan_days: int = 30  # 7 or 30 days


class RedeemTokenRequest(BaseModel):
    phone: Optional[str] = None
    token_code: str
    solana_wallet: Optional[str] = None
    email: Optional[str] = None
    wallet_type: str = "non_custodial"


class VerifySubscriptionRequest(BaseModel):
    phone: Optional[str] = None
    email: Optional[str] = None


class ConfirmPendingTxRequest(BaseModel):
    signature: str


# -----------------------------------------------------------------------------
# Helper Functions
# -----------------------------------------------------------------------------
def _read_session_state() -> Optional[Dict[str, Any]]:
    """Read WhatsApp runtime state written by whatsapp_bot.py if available."""
    state_path = Path(SESSION_STATE_FILE)
    if not state_path.exists():
        return None
    try:
        raw = state_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except Exception as exc:
        logger.warning("Failed to parse session_state.json: %s", exc)
    return None


def _build_whatsapp_status_payload() -> Dict[str, Any]:
    """Assemble live WhatsApp Web connection and QR status payload."""
    qr_available = Path(WHATSAPP_QR_FILE).exists()
    state = _read_session_state()

    if state is not None:
        connected = bool(state.get("connected", False))
        status = str(state.get("status") or ("ONLINE" if connected else "NEEDS_QR"))
        headless = bool(state.get("headless", HEADLESS_MODE))
        message = str(state.get("message") or "").strip()
        if not message:
            if connected:
                message = "WhatsApp Web is authenticated and actively listening."
            elif qr_available:
                message = "Scan the WhatsApp QR code below to link your device."
            else:
                message = "Waiting for WhatsApp Web session or QR code."
        return {
            "connected": connected,
            "status": status,
            "qr_available": qr_available,
            "headless": headless,
            "message": message,
        }

    port_file = Path(CHROME_PROFILE_DIR) / "DevToolsActivePort"
    is_chrome_active = port_file.exists()

    if is_chrome_active:
        return {
            "connected": True,
            "status": "ONLINE",
            "qr_available": qr_available,
            "headless": bool(HEADLESS_MODE),
            "message": "WhatsApp Web is authenticated and actively listening on normal profile.",
        }

    return {
        "connected": False,
        "status": "NEEDS_QR",
        "qr_available": qr_available,
        "headless": bool(HEADLESS_MODE),
        "message": (
            "Scan the QR code to link WhatsApp Web."
            if qr_available
            else "WhatsApp Web session is not currently running. Scan the QR code to pair."
        ),
    }


def _js_json(value: Any) -> str:
    """Safely serialize a value for inline <script> blocks without </script> breakout."""
    return json.dumps(value).replace("</", "<\\/")


def _render_sign_not_found_html(tx_id: str) -> str:
    safe_id = html.escape(tx_id or "", quote=True)
    return f"""<!DOCTYPE html>
<html lang="en" class="dark">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Transaction Not Found - Solabort</title>
    <link rel="stylesheet" href="/static/tailwind.min.css?v=4.5">
    <link rel="stylesheet" href="/static/portal.css?v=4.5">
</head>
<body class="min-h-screen antialiased flex items-center justify-center p-4">
    <div class="hp-card max-w-md w-full p-6 text-center space-y-4">
        <h1 class="text-lg font-bold hp-text">Signing Link Not Found</h1>
        <p class="text-xs hp-text-muted">No active signing request exists for <code class="mono hp-danger-text">{safe_id}</code>.</p>
        <a href="/" class="btn-snap hp-btn-secondary inline-flex px-4 py-2 text-xs">
            &larr; Back to Solabort Portal
        </a>
    </div>
</body>
</html>"""


def _render_sign_page_html(tx: Dict[str, Any]) -> str:
    """Render mobile-friendly self-custody signing page matching Solabort DESIGN.md."""
    tx_id = tx["id"]
    sender_handle = tx.get("sender_handle", "")
    sender_pubkey = tx.get("sender_pubkey", "")
    recipient_handle = tx.get("recipient_handle", "")
    recipient_pubkey = tx.get("recipient_pubkey", "")
    amount_sol = float(tx.get("amount_sol", 0.0))
    tx_type = tx.get("tx_type", "SEND")
    status = tx.get("status", "AWAITING_SIGNATURE")
    unsigned_tx_b64 = tx.get("unsigned_tx_b64", "")
    solana_pay_url = tx.get("solana_pay_url", "")
    memo = tx.get("memo", "") or ""
    confirmed_sig = tx.get("confirmed_tx_sig") or ""
    import config as _cfg
    cluster = _cfg.get_solana_cluster()
    browser_rpc_url = _cfg.get_solana_browser_rpc_url()

    status_badge_class = {
        "AWAITING_SIGNATURE": "hp-badge hp-badge-warn",
        "CONFIRMED": "hp-badge hp-badge-accent",
        "CANCELLED": "hp-badge hp-badge-danger",
        "EXPIRED": "hp-badge",
    }.get(status, "hp-badge")

    confirmed_explorer = (
        solana_engine.build_tx_explorer_url(confirmed_sig) if confirmed_sig else ""
    )

    e_tx_id = html.escape(tx_id, quote=True)
    e_sender_handle = html.escape(sender_handle, quote=True)
    e_sender_pubkey = html.escape(sender_pubkey, quote=True)
    e_recipient_handle = html.escape(recipient_handle, quote=True)
    e_recipient_pubkey = html.escape(recipient_pubkey, quote=True)
    e_tx_type = html.escape(tx_type, quote=True)
    e_status = html.escape(status, quote=True)
    e_cluster = html.escape(cluster.upper(), quote=True)
    e_unsigned_b64 = html.escape(unsigned_tx_b64, quote=True)
    e_pay_url = html.escape(solana_pay_url, quote=True)
    e_memo = html.escape(memo, quote=True)
    e_confirmed_sig = html.escape(confirmed_sig, quote=True)
    e_confirmed_explorer = html.escape(confirmed_explorer, quote=True)

    memo_block = ""
    if memo:
        memo_block = (
            f'<div class="md:col-span-2 hp-subcard p-3">'
            f'<div class="text-[11px] font-medium hp-text-muted">Memo / Note</div>'
            f'<div class="mt-1 text-xs hp-text break-words">{e_memo}</div></div>'
        )

    confirmed_banner = ""
    if status == "CONFIRMED" and confirmed_sig:
        confirmed_banner = (
            f'<div id="confirmed-banner" class="rounded-lg p-4 space-y-2 hp-alert-accent">'
            f'<div class="text-xs font-semibold">Transaction Confirmed On-Chain</div>'
            f'<div class="mono text-[11px] break-all">Signature: {e_confirmed_sig}</div>'
            f'<a href="{e_confirmed_explorer}" target="_blank" rel="noreferrer" class="hp-tx-link text-xs">View on Solana Explorer &rarr;</a>'
            f'</div>'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Sign Solana Transaction {e_tx_id} - Solabort</title>
    <link rel="icon" type="image/svg+xml" href="/favicon.ico">
    <script>
        (function () {{
            try {{
                var saved = localStorage.getItem('hivepay_theme');
                var useLight = saved ? saved === 'light' : false;
                document.documentElement.classList.add(useLight ? 'light' : 'dark');
            }} catch (e) {{
                document.documentElement.classList.add('dark');
            }}
        }})();
    </script>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
    <link rel="stylesheet" href="/static/tailwind.min.css?v=4.5">
    <link rel="stylesheet" href="/static/portal.css?v=4.7">
    <script src="https://unpkg.com/@solana/web3.js@1.95.8/lib/index.iife.min.js"></script>
</head>
<body class="min-h-screen antialiased flex flex-col items-center p-4 sm:p-6">
    <div class="w-full hp-sign-shell space-y-5">
        <header class="flex flex-wrap items-center justify-between gap-3 border-b hp-divider pb-4">
            <div class="flex items-center gap-3 min-w-0">
                <svg class="h-8 w-8 shrink-0" viewBox="0 0 28 28" fill="none" aria-hidden="true">
                    <rect width="28" height="28" rx="7" fill="#047857" />
                    <path d="M19.5 8.5H12.2C10.16 8.5 8.5 10.16 8.5 12.2C8.5 14.24 10.16 15.9 12.2 15.9H15.8C16.85 15.9 17.7 16.75 17.7 17.8C17.7 18.85 16.85 19.7 15.8 19.7H8.5" stroke="#ffffff" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" />
                    <circle cx="19.5" cy="8.5" r="1.4" fill="#a7f3d0" />
                </svg>
                <div class="min-w-0">
                    <h1 class="text-base font-semibold tracking-tight hp-text">Solabort Self-Custody Signer</h1>
                    <p class="text-xs hp-text-muted">Non-custodial transaction approval</p>
                </div>
            </div>
            <div class="flex items-center gap-2 shrink-0">
                <span class="mono hp-badge hp-badge-info text-[10px]">{e_cluster}</span>
                <span id="tx-status-badge" class="mono text-[10px] {status_badge_class}">{e_status}</span>
            </div>
        </header>

        {confirmed_banner}

        <section class="hp-card p-5 space-y-4">
            <div class="flex flex-wrap items-center justify-between gap-3 border-b hp-divider pb-3">
                <div>
                    <div class="text-xs font-medium hp-text-muted">Amount to approve</div>
                    <div class="mono tabular-nums text-3xl font-bold tracking-tight hp-accent-text">{amount_sol:g} SOL</div>
                </div>
                <div class="text-right">
                    <span class="mono hp-badge text-xs">{e_tx_type}</span>
                    <div class="mono text-[11px] hp-text-muted mt-1">ID: {e_tx_id}</div>
                </div>
            </div>

            <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
                <div class="hp-subcard p-3">
                    <div class="text-[11px] font-medium hp-text-muted">From ({e_sender_handle})</div>
                    <div class="mono text-xs hp-text break-all mt-1">{e_sender_pubkey}</div>
                </div>
                <div class="hp-subcard p-3">
                    <div class="text-[11px] font-medium hp-text-muted">To ({e_recipient_handle})</div>
                    <div class="mono text-xs hp-accent-text break-all mt-1">{e_recipient_pubkey}</div>
                </div>
                {memo_block}
            </div>

            <div class="pt-1 space-y-2.5">
                <button id="btn-sign-extension" type="button" onclick="signWithBrowserWallet()"
                    class="btn-snap hp-btn-primary w-full h-11 px-4 text-sm">
                    Approve &amp; Sign with Phantom / Solflare
                </button>
                <div class="grid grid-cols-1 sm:grid-cols-2 gap-2">
                    <a href="{e_pay_url}"
                        class="btn-snap hp-btn-secondary w-full h-10 px-4 text-xs">
                        Open in Wallet App (Solana Pay)
                    </a>
                    <a id="btn-open-phantom-mobile" href="#" rel="noreferrer"
                        class="btn-snap hp-btn-secondary w-full h-10 px-4 text-xs">
                        Open in Phantom Mobile
                    </a>
                </div>
                <div id="sign-feedback" aria-live="polite" class="hidden text-xs rounded-lg p-3"></div>
            </div>
        </section>

        <section class="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div class="hp-card p-5 flex flex-col items-center justify-center text-center space-y-3">
                <div class="text-xs font-semibold hp-text">Scan with Mobile Wallet</div>
                <div id="solana-pay-qr" class="hp-qr-live rounded-lg p-2.5 inline-flex items-center justify-center border hp-divider"></div>
                <p class="text-[11px] hp-text-muted">Works with Phantom, Solflare, Backpack, and Solana Pay wallets.</p>
            </div>

            <div class="hp-card p-5 space-y-3 flex flex-col justify-between">
                <div>
                    <div class="flex items-center justify-between gap-2 mb-1.5">
                        <label for="unsigned-payload" class="text-xs font-semibold hp-text">Base64 Unsigned TX</label>
                        <button type="button" onclick="copyPayload()" class="btn-snap hp-btn-secondary h-7 px-2.5 text-[11px]">
                            Copy Payload
                        </button>
                    </div>
                    <textarea id="unsigned-payload" readonly rows="4"
                        class="hp-input mono w-full p-2.5 text-[11px]">{e_unsigned_b64}</textarea>
                </div>

                <form onsubmit="submitManualSignature(event)" class="space-y-2 pt-3 border-t hp-divider">
                    <label for="manual-tx-sig" class="block text-xs font-medium hp-text-secondary">Manual TX Signature Verification</label>
                    <input id="manual-tx-sig" type="text" placeholder="Paste confirmed Solana TX signature..."
                        value="{e_confirmed_sig}"
                        class="hp-input mono w-full h-9 px-3 text-xs">
                    <button id="btn-manual-confirm" type="submit"
                        class="btn-snap hp-btn-secondary w-full h-9 px-4 text-xs">
                        Verify Signature On-Chain
                    </button>
                </form>
            </div>
        </section>

        <div class="text-center pt-1">
            <a href="/dashboard/transfers" class="hp-link-subtle text-xs">&larr; Return to Solabort Portal</a>
        </div>
    </div>

    <script>
        const TX_ID = {_js_json(tx_id)};
        const SENDER_PUBKEY = {_js_json(sender_pubkey)};
        const UNSIGNED_TX_B64 = {_js_json(unsigned_tx_b64)};
        const SOLANA_PAY_URL = {_js_json(solana_pay_url)};
        const CLUSTER = {_js_json(cluster)};
        const BROWSER_RPC_URL = {_js_json(browser_rpc_url)};

        window.addEventListener('DOMContentLoaded', () => {{
            const qrContainer = document.getElementById('solana-pay-qr');
            if (qrContainer && SOLANA_PAY_URL) {{
                const img = document.createElement('img');
                img.src = `/api/qr-svg?data=${{encodeURIComponent(SOLANA_PAY_URL)}}&ec_level=M&size=192`;
                img.alt = 'Solana Pay QR Code';
                img.width = 192;
                img.height = 192;
                img.className = 'block rounded';
                qrContainer.replaceChildren(img);
            }}
            const phantomMob = document.getElementById('btn-open-phantom-mobile');
            if (phantomMob && typeof window !== 'undefined' && window.location) {{
                const currentHref = window.location.href;
                const refOrigin = window.location.origin;
                phantomMob.href = `https://phantom.app/ul/browse/${{encodeURIComponent(currentHref)}}?ref=${{encodeURIComponent(refOrigin)}}`;
            }}
        }});

        function showFeedback(message, isError = false, explorerUrl = '') {{
            const box = document.getElementById('sign-feedback');
            box.classList.remove('hidden', 'hp-alert-danger', 'hp-alert-accent');
            if (isError) {{
                box.classList.add('hp-alert-danger');
            }} else {{
                box.classList.add('hp-alert-accent');
            }}
            box.textContent = String(message || '');
            if (explorerUrl && /^https?:\\/\\//i.test(String(explorerUrl))) {{
                const a = document.createElement('a');
                a.href = String(explorerUrl);
                a.target = '_blank';
                a.rel = 'noreferrer';
                a.className = 'ml-1.5 underline font-semibold';
                a.textContent = 'View Explorer \u2192';
                box.appendChild(a);
            }}
        }}

        function copyPayload() {{
            const el = document.getElementById('unsigned-payload');
            el.select();
            navigator.clipboard.writeText(el.value).then(() => {{
                showFeedback('Copied Base64 unsigned transaction payload to clipboard.', false);
            }}).catch(() => {{
                showFeedback('Select the payload box and press Ctrl+C to copy.', false);
            }});
        }}

        async function confirmSignatureWithBackend(signature) {{
            const res = await fetch(`/api/tx/${{encodeURIComponent(TX_ID)}}/confirm`, {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify({{ signature }})
            }});
            const data = await res.json();
            if (!res.ok) {{
                throw new Error(data.detail || 'On-chain verification failed.');
            }}
            const badge = document.getElementById('tx-status-badge');
            if (badge) {{
                badge.textContent = 'CONFIRMED';
                badge.className = 'mono text-[10px] hp-badge hp-badge-accent';
            }}
            const sigInput = document.getElementById('manual-tx-sig');
            if (sigInput) sigInput.value = signature;
            showFeedback('Transaction verified and confirmed on Solana.', false, data.explorer_url || '');
            return data;
        }}

        async function signWithBrowserWallet() {{
            const btn = document.getElementById('btn-sign-extension');
            const provider = (window.phantom && window.phantom.solana) || window.solflare || window.solana;
            if (!provider) {{
                showFeedback('No Phantom or Solflare browser extension detected here. On mobile, tap "Open in Phantom Mobile" or scan the QR code below.', true);
                return;
            }}
            if (typeof solanaWeb3 === 'undefined') {{
                showFeedback('Solana Web3 library failed to load. Check internet connection or sign via Solana Pay below.', true);
                return;
            }}

            btn.disabled = true;
            btn.textContent = 'Waiting for Wallet Approval...';
            try {{
                await provider.connect();
                const connectedKey = provider.publicKey ? provider.publicKey.toString() : '';
                if (connectedKey && SENDER_PUBKEY && connectedKey !== SENDER_PUBKEY) {{
                    showFeedback(`Connected wallet (${{connectedKey.slice(0, 6)}}...) differs from expected sender (${{SENDER_PUBKEY.slice(0, 6)}}...). Switch accounts in your wallet and retry.`, true);
                    btn.disabled = false;
                    btn.textContent = 'Approve & Sign with Phantom / Solflare';
                    return;
                }}

                const raw = atob(UNSIGNED_TX_B64);
                const bytes = new Uint8Array(raw.length);
                for (let i = 0; i < raw.length; i++) {{
                    bytes[i] = raw.charCodeAt(i);
                }}
                const tx = solanaWeb3.Transaction.from(bytes);

                let txSig = '';
                if (typeof provider.signAndSendTransaction === 'function') {{
                    const result = await provider.signAndSendTransaction(tx);
                    txSig = (result && result.signature) ? result.signature : String(result);
                }} else if (typeof provider.signTransaction === 'function') {{
                    const signed = await provider.signTransaction(tx);
                    const rpcUrl = BROWSER_RPC_URL || (CLUSTER === 'mainnet-beta'
                        ? 'https://api.mainnet-beta.solana.com'
                        : (CLUSTER === 'testnet' ? 'https://api.testnet.solana.com' : 'https://api.devnet.solana.com'));
                    const connection = new solanaWeb3.Connection(rpcUrl, 'confirmed');
                    txSig = await connection.sendRawTransaction(signed.serialize());
                }} else {{
                    throw new Error('Wallet provider does not support signAndSendTransaction.');
                }}

                btn.textContent = 'Confirming On-Chain...';
                showFeedback(`Broadcasted signature ${{txSig}}. Confirming on Solana...`, false);
                await new Promise(r => setTimeout(r, 1500));
                await confirmSignatureWithBackend(txSig);
            }} catch (err) {{
                showFeedback(err.message || 'Wallet signing cancelled or failed.', true);
            }} finally {{
                btn.disabled = false;
                btn.textContent = 'Approve & Sign with Phantom / Solflare';
            }}
        }}

        async function submitManualSignature(event) {{
            event.preventDefault();
            const sig = document.getElementById('manual-tx-sig').value.trim();
            if (!sig) {{
                showFeedback('Please paste your Solana transaction signature first.', true);
                return;
            }}
            const btn = document.getElementById('btn-manual-confirm');
            btn.disabled = true;
            btn.textContent = 'Verifying On-Chain...';
            try {{
                await confirmSignatureWithBackend(sig);
            }} catch (err) {{
                showFeedback(err.message || 'Verification failed. Wait a few seconds and retry.', true);
            }} finally {{
                btn.disabled = false;
                btn.textContent = 'Verify Signature On-Chain';
            }}
        }}
    </script>
</body>
</html>"""


# -----------------------------------------------------------------------------
# 1. HEALTH, STATIC ASSETS, RUNTIME INFO & WHATSAPP CLOUD ENDPOINTS
# -----------------------------------------------------------------------------
FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" fill="none">'
    '<rect width="64" height="64" rx="16" fill="#047857"/>'
    '<path d="M44 19.5H27.5C22.8 19.5 19 23.3 19 28C19 32.7 22.8 36.5 27.5 36.5H36.5C38.9 36.5 40.8 38.4 40.8 40.8C40.8 43.2 38.9 45.1 36.5 45.1H20" '
    'stroke="#ffffff" stroke-width="5.8" stroke-linecap="round" stroke-linejoin="round"/>'
    '<circle cx="44" cy="19.5" r="3.2" fill="#a7f3d0"/>'
    '</svg>'
)


@app.get("/favicon.ico")
def favicon():
    """Serve an inline SVG favicon so browsers do not log 404s."""
    return Response(
        content=FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/static/{asset_name}")
def serve_static_asset(asset_name: str):
    """Safely serve local CSS/JS static assets from ./static without path traversal."""
    if not asset_name or ".." in asset_name or "/" in asset_name or "\\" in asset_name:
        raise HTTPException(status_code=404, detail="Static asset not found.")
    static_dir = Path(os.path.join(BASE_DIR, "static")).resolve()
    target_path = (static_dir / asset_name).resolve()
    if target_path.parent != static_dir or not target_path.is_file():
        raise HTTPException(status_code=404, detail="Static asset not found.")

    suffix = target_path.suffix.lower()
    if suffix == ".css":
        media_type = "text/css; charset=utf-8"
    elif suffix == ".js":
        media_type = "application/javascript; charset=utf-8"
    else:
        media_type = "application/octet-stream"

    return Response(
        content=target_path.read_bytes(),
        media_type=media_type,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/public/runtime-info")
def api_public_runtime_info():
    """Return active Solana cluster flags and live bot WhatsApp contact digits for public UI."""
    import config as _cfg

    cluster = _cfg.get_solana_cluster()
    bot_digits = ""
    try:
        online_sessions = solana_db.list_whatsapp_sessions(status_filter="ONLINE")
        for s in online_sessions:
            cand = re.sub(r"\D", "", str(s.get("connected_phone") or s.get("bot_phone") or ""))
            if len(cand) >= 7:
                bot_digits = cand
                break
    except Exception:
        bot_digits = ""

    if not bot_digits:
        env_num = re.sub(r"\D", "", str(os.getenv("BOT_WHATSAPP_NUMBER", "") or ""))
        bot_digits = env_num if len(env_num) >= 7 else "2349134105732"

    return {
        "solana_cluster": cluster,
        "is_devnet": cluster != "mainnet-beta",
        "usdc_mint": _cfg.get_solana_usdc_mint(),
        "browser_rpc_url": _cfg.get_solana_browser_rpc_url(),
        "whatsapp_number": bot_digits,
        "bot_phone": f"+{bot_digits}",
    }


@app.get("/api/qr-svg")
def api_qr_svg(data: str = "", size: int = 256, ec_level: str = "M"):
    """Generate an offline ISO-18004 QR code as an SVG image."""
    cleaned = (data or "").strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Query parameter 'data' is required.")
    if len(cleaned.encode("utf-8")) > 700:
        raise HTTPException(status_code=400, detail="QR data is too long (max 700 bytes).")
    try:
        svg = qr_svg.render_qr_svg(cleaned, ec_level=ec_level, size=size)
    except qr_svg.QREncodeError as err:
        raise HTTPException(status_code=400, detail=str(err))
    return Response(
        content=svg,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=300"},
    )


@app.get("/api/paystack/resolve-account")
def api_paystack_resolve_account_get(
    request: Request,
    account_number: str = "",
    bank_code: str = "",
    bank_name: str = "",
):
    """GET query-param variant of Paystack NUBAN account resolution."""
    ctx = _get_authenticated_context(request)
    _require_merchant_license(ctx, "Paystack account lookup")
    mid = int(ctx["merchant"]["id"])
    settings = solana_db.get_merchant_settings(mid, include_secrets=True)
    custom_key = (settings.get("paystack_secret_key") or "").strip() or None
    try:
        res = paystack_engine.resolve_bank_account(
            account_number=account_number,
            bank_code=bank_code,
            bank_name=bank_name,
            secret_key=custom_key,
        )
        return {"success": True, **res}
    except paystack_engine.PaystackError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.post("/webhook/paystack")
async def paystack_webhook(request: Request):
    """
    HMAC-SHA512 verified Paystack webhook receiver.
    Checks `x-paystack-signature` against platform or merchant Paystack secret key.
    """
    raw_body = await request.body()
    signature = (request.headers.get("x-paystack-signature") or "").strip()
    if not signature:
        raise HTTPException(status_code=401, detail="Missing x-paystack-signature header.")

    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON webhook payload.")

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid Paystack webhook payload.")

    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    reference = str(data.get("reference") or "").strip()
    order = solana_db.get_order_by_reference(reference) if reference else None

    verified = paystack_engine.verify_webhook_signature(raw_body, signature)
    if (
        not verified
        and order
        and str(order.get("routing_mode") or "").strip().lower() == "own_paystack"
        and not str(reference).startswith("DEP-")
        and order.get("merchant_id") is not None
    ):
        m_settings = solana_db.get_merchant_settings(int(order["merchant_id"]), include_secrets=True)
        custom_secret = (m_settings.get("paystack_secret_key") or "").strip()
        if custom_secret:
            verified = paystack_engine.verify_webhook_signature(
                raw_body, signature, secret_key=custom_secret
            )

    if not verified:
        raise HTTPException(status_code=401, detail="Invalid Paystack webhook signature.")

    event = str(payload.get("event") or "").strip().lower()
    if event != "charge.success" or not reference:
        return {"status": "ignored", "verified": True, "event": event}

    # Check payment-gated license tokens first
    def _parse_webhook_amount_kobo(raw_amt: Any) -> float:
        if raw_amt is None or isinstance(raw_amt, bool):
            raise HTTPException(status_code=400, detail="Missing or invalid Paystack webhook amount.")
        try:
            amt_val = float(raw_amt)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid Paystack webhook amount.")
        if not math.isfinite(amt_val) or amt_val <= 0:
            raise HTTPException(status_code=400, detail="Invalid Paystack webhook amount.")
        return amt_val

    lic_tok = solana_db.get_license_token(reference)
    if lic_tok is not None and not order:
        lic_prices = {7: 5000.0, 30: 15000.0}
        expected_lic = lic_prices.get(int(lic_tok.get("plan_days") or 30), 15000.0)
        amount_kobo = _parse_webhook_amount_kobo(data.get("amount"))
        if (amount_kobo / 100.0) < (expected_lic - 0.5):
            raise HTTPException(status_code=400, detail="Underpaid Paystack license amount.")
        lic_tok = solana_db.mark_license_token_paid(reference) or lic_tok
        auto_redeemed = False
        if lic_tok.get("status") == "UNUSED":
            meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
            cust = data.get("customer") if isinstance(data.get("customer"), dict) else {}
            buyer_phone = str(meta.get("buyer_phone") or lic_tok.get("issued_for_phone") or "").strip()
            buyer_email = str(
                meta.get("buyer_email")
                or cust.get("email")
                or lic_tok.get("issued_for_email")
                or ""
            ).strip().lower()
            buyer_acc = None
            if meta.get("merchant_id") is not None:
                try:
                    buyer_acc = solana_db.get_merchant_by_id(int(meta["merchant_id"]))
                except Exception:
                    buyer_acc = None
            if not buyer_acc and buyer_phone:
                buyer_acc = solana_db.get_merchant_account(buyer_phone)
            if not buyer_acc and buyer_email:
                buyer_acc = solana_db.get_merchant_account(buyer_email)
            buyer_m = (buyer_acc or {}).get("merchant") or {}
            buyer_wallet = (buyer_m.get("wallet") or "").strip()
            if buyer_m and buyer_wallet and solana_engine.is_valid_pubkey(buyer_wallet):
                try:
                    wtype = (buyer_m.get("wallet_type") or "non_custodial").strip().lower()
                    if wtype not in ("custodial", "non_custodial"):
                        wtype = "non_custodial"
                    solana_db.redeem_license_token(
                        token_code=lic_tok["token_code"],
                        phone_handle=buyer_m["phone"],
                        pasted_wallet_pubkey=buyer_wallet,
                        merchant_email=(buyer_m.get("email") or "").strip().lower() or None,
                        wallet_type=wtype,
                    )
                    if wtype == "non_custodial":
                        existing_user = solana_db.get_user(buyer_m["phone"])
                        if (
                            existing_user is None
                            or existing_user.get("wallet_type") != "non_custodial"
                            or existing_user.get("pubkey") != buyer_wallet
                        ):
                            solana_db.link_non_custodial_wallet(buyer_m["phone"], buyer_wallet)
                    auto_redeemed = True
                except Exception as exc:
                    logger.warning("Webhook license auto-redeem skipped for %s: %s", reference, exc)
        return {
            "status": "ok",
            "verified": True,
            "reference": reference,
            "license_ready": True,
            "auto_redeemed": auto_redeemed,
        }

    if not order:
        return {"status": "received", "verified": True, "reference": reference, "fulfilled": False}

    if order.get("status") != "PENDING":
        return {
            "status": "already_processed",
            "verified": True,
            "reference": reference,
            "order_status": order.get("status"),
        }

    amount_kobo = _parse_webhook_amount_kobo(data.get("amount"))
    paid_naira = amount_kobo / 100.0
    if paid_naira < (float(order["amount_naira"]) - 0.5):
        raise HTTPException(status_code=400, detail="Underpaid Paystack webhook amount.")

    order_routing = str(order.get("routing_mode") or "").strip().lower()
    if order_routing != "own_paystack":
        platform_min_naira = round(
            float(order["amount_sol"]) * command_router.get_platform_sol_naira_rate() * 0.95,
            2,
        )
        if paid_naira < platform_min_naira:
            raise HTTPException(
                status_code=400,
                detail="Paid Naira amount is below platform SOL cost floor.",
            )

    buyer_user = solana_db.get_user(order["buyer_handle"])
    recipient_pubkey = (buyer_user or {}).get("pubkey") or ""
    if not recipient_pubkey and str(reference).startswith("DEP-") and order.get("merchant_id"):
        m_acc = solana_db.get_merchant_by_id(int(order["merchant_id"]))
        m_rec = (m_acc or {}).get("merchant") or {}
        m_wallet = (m_rec.get("wallet") or "").strip()
        if m_wallet and solana_engine.is_valid_pubkey(m_wallet):
            recipient_pubkey = m_wallet
    if not recipient_pubkey:
        return {
            "status": "received",
            "verified": True,
            "reference": reference,
            "fulfilled": False,
            "reason": "buyer_wallet_missing",
        }

    if not solana_db.claim_order_for_fulfillment(reference):
        return {
            "status": "already_processing",
            "verified": True,
            "reference": reference,
        }

    try:
        fulfill_kp, kp_err = command_router.resolve_order_fulfillment_keypair(order)
        if fulfill_kp is None:
            solana_db.release_order_claim(reference)
            return {
                "status": "received",
                "verified": True,
                "reference": reference,
                "fulfilled": False,
                "reason": kp_err or "merchant_non_custodial",
            }
        treasury_pubkey = str(fulfill_kp.pubkey())
        treasury_bal = float(solana_engine.get_balance(treasury_pubkey))
        amt_sol = float(order["amount_sol"])
        if treasury_bal < amt_sol:
            solana_db.release_order_claim(reference)
            return {
                "status": "received",
                "verified": True,
                "reference": reference,
                "fulfilled": False,
                "reason": "treasury_underfunded",
            }
        tx_res = solana_engine.send_sol(
            sender_keypair=fulfill_kp,
            recipient_pubkey_str=recipient_pubkey,
            amount_sol=amt_sol,
        )
        solana_db.mark_order_completed(reference, tx_res["signature"])
        return {
            "status": "ok",
            "verified": True,
            "reference": reference,
            "fulfilled": True,
            "tx_sig": tx_res["signature"],
        }
    except Exception as exc:
        solana_db.release_order_claim(reference)
        logger.warning("Paystack webhook fulfillment deferred for ref=%s: %s", reference, exc)
        return {
            "status": "received",
            "verified": True,
            "reference": reference,
            "fulfilled": False,
            "reason": str(exc),
        }


@app.get("/health")
def health_check():
    """Health check endpoint verifying SQLite connectivity and WhatsApp runtime status."""
    conn = None
    try:
        conn = solana_db._get_connection()
        conn.execute("SELECT 1;").fetchone()
    except Exception as exc:
        logger.error("Health check database failure: %s", exc)
        return JSONResponse(
            status_code=503,
            content={"ok": False, "db": f"error: {exc}", "whatsapp": None},
        )
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass

    wa_state = _read_session_state()
    if wa_state is None:
        wa_state = _build_whatsapp_status_payload()

    return {
        "ok": True,
        "db": "ok",
        "whatsapp": wa_state,
        "active_sessions": session_manager.count_running_sessions(),
    }


@app.get("/api/whatsapp/status")
def api_whatsapp_status(request: Request, key: str = ""):
    """Get WhatsApp worker status (requires admin QR key or authenticated merchant session)."""
    if _is_valid_admin_qr_key(key):
        return _read_session_state() or _build_whatsapp_status_payload()
    ctx = _get_authenticated_context(request)
    return ctx["whatsapp_session"]


@app.get("/api/whatsapp/qr")
def api_whatsapp_qr(request: Request, key: str = ""):
    """Serve live WhatsApp QR PNG (requires admin QR key or authenticated merchant session)."""
    if _is_valid_admin_qr_key(key):
        qr_path = _resolve_qr_image_path()
        if qr_path is not None:
            try:
                return Response(
                    content=qr_path.read_bytes(),
                    media_type="image/png",
                    headers={"Cache-Control": "no-store"},
                )
            except Exception as exc:
                logger.warning("Failed to read WhatsApp QR image: %s", exc)
        return JSONResponse(
            status_code=404,
            content={"detail": "WhatsApp QR code image is not currently available."},
        )

    ctx = _get_authenticated_context(request)
    qr_bytes = session_manager.get_qr_bytes(int(ctx["merchant"]["id"]))
    if qr_bytes:
        return Response(
            content=qr_bytes,
            media_type="image/png",
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        status_code=404,
        content={"detail": "WhatsApp QR code image is not currently available."},
    )


def _resolve_qr_image_path() -> Optional[Path]:
    """Locate the most recent active WhatsApp QR image across global or session storage."""
    import config as _cfg

    global_qr = Path(WHATSAPP_QR_FILE)
    if global_qr.exists() and global_qr.is_file():
        return global_qr
    raw_dir = getattr(_cfg, "SESSIONS_DIR", "") or getattr(_cfg, "SESSIONS_ROOT_DIR", "")
    sessions_dir = Path(str(raw_dir)) if raw_dir else None
    if sessions_dir is not None and sessions_dir.exists() and sessions_dir.is_dir():
        candidates = []
        for pattern in ("*/whatsapp_qr.png", "*/wa_qr.png"):
            candidates.extend(sessions_dir.glob(pattern))
        candidates = sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True)
        if candidates:
            return candidates[0]
    return None


def _is_valid_admin_qr_key(key: str) -> bool:
    """Validate the cloud QR viewer access token via constant-time comparison."""
    import hmac
    import config as _cfg

    expected = (os.getenv("ADMIN_QR_KEY") or getattr(_cfg, "ADMIN_QR_KEY", "") or "").strip()
    provided = (key or "").strip()
    if not expected or not provided:
        return False
    return hmac.compare_digest(provided, expected)


@app.get("/qr", response_class=HTMLResponse)
def admin_whatsapp_qr_page(key: str = ""):
    """Auto-refreshing cloud WhatsApp QR scanner protected by ADMIN_QR_KEY."""
    import html as _html
    import urllib.parse

    if not _is_valid_admin_qr_key(key):
        return HTMLResponse(
            content=(
                "<!doctype html><html><body style='font-family:system-ui;padding:32px;'>"
                "<h1>403 Forbidden</h1><p>Missing or invalid <code>?key=</code> parameter.</p>"
                "</body></html>"
            ),
            status_code=403,
            headers={"Cache-Control": "no-store"},
        )

    wa_state = _read_session_state() or _build_whatsapp_status_payload()
    status_str = str(wa_state.get("status") or "STARTING").upper()
    qr_path = _resolve_qr_image_path()

    if status_str == "ONLINE" or bool(wa_state.get("authenticated")):
        body = (
            "<h1 style='color:#16a34a;'>WhatsApp Connected</h1>"
            f"<p>Status: <strong>{_html.escape(status_str)}</strong>. "
            "Session is persisted on volume storage.</p>"
        )
    elif qr_path is not None:
        encoded_key = urllib.parse.quote(key, safe="")
        body = (
            "<h1>Scan WhatsApp QR Code</h1>"
            "<p>Open WhatsApp -> Linked Devices -> Link a Device. Page refreshes every 5 seconds.</p>"
            f"<img src='/qr/image?key={encoded_key}&ts={int(qr_path.stat().st_mtime)}' "
            "alt='WhatsApp Login QR' style='max-width:340px;border:1px solid #e2e8f0;border-radius:12px;background:#fff;padding:12px;' />"
        )
    else:
        body = (
            "<h1>Waiting for WhatsApp QR...</h1>"
            f"<p>Current status: <strong>{_html.escape(status_str)}</strong>. "
            "Page refreshes every 5 seconds.</p>"
        )

    page = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta http-equiv='refresh' content='5'>"
        "<title>Solabort WhatsApp QR</title></head>"
        "<body style='font-family:system-ui,-apple-system,sans-serif;background:#0f172a;color:#f8fafc;"
        "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;text-align:center;'>"
        f"<div style='background:#1e293b;padding:32px;border-radius:16px;max-width:440px;'>{body}</div>"
        "</body></html>"
    )
    return HTMLResponse(content=page, headers={"Cache-Control": "no-store"})


@app.get("/qr/image")
def admin_whatsapp_qr_image(key: str = ""):
    """Serve the QR PNG behind ADMIN_QR_KEY for /qr."""
    if not _is_valid_admin_qr_key(key):
        return JSONResponse(status_code=403, content={"detail": "Forbidden"})
    qr_path = _resolve_qr_image_path()
    if qr_path is None:
        return JSONResponse(status_code=404, content={"detail": "QR image not available"})
    return Response(
        content=qr_path.read_bytes(),
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


# -----------------------------------------------------------------------------
# 2. LEGACY PROFILE, WALLET & LICENSING TOKEN ENDPOINTS
#    (Multi-tenant auth, dashboard, admin & pollar routes live in routers/)
# -----------------------------------------------------------------------------


def _phones_match(a: Optional[str], b: Optional[str]) -> bool:
    """Compare two phone handles ignoring leading '@'/'+' and non-digit formatting."""
    da = re.sub(r"[^0-9]", "", str(a or ""))
    db = re.sub(r"[^0-9]", "", str(b or ""))
    if da and db:
        return da == db
    return str(a or "").strip().lower().lstrip("@") == str(b or "").strip().lower().lstrip("@")


@app.post("/api/merchant/profile/update")
def api_update_profile(req: UpdateProfileRequest, request: Request):
    """Update authenticated merchant full name, payout wallet, or password."""
    ctx = _get_authenticated_context(request)
    merchant = ctx["merchant"]
    ident = (req.identifier or "").strip().lower()
    allowed_idents = {
        (merchant.get("email") or "").strip().lower(),
        (merchant.get("phone") or "").strip().lower(),
    }
    if ident and ident not in allowed_idents and not _phones_match(ident, merchant.get("phone")):
        raise HTTPException(status_code=403, detail="Cannot modify another merchant's profile.")
    mid = int(merchant["id"])
    if req.password is not None:
        if solana_db.merchant_has_password(mid):
            if not req.current_password:
                raise HTTPException(
                    status_code=400,
                    detail="Enter your current password to change your password.",
                )
            if not solana_db.verify_merchant_password(mid, req.current_password):
                raise HTTPException(
                    status_code=400,
                    detail="Current password is incorrect.",
                )
    try:
        updated = solana_db.update_merchant_profile_by_id(
            merchant_id=mid,
            name=req.name,
            password=req.password,
        )
        if req.wallet and solana_engine.is_valid_pubkey(req.wallet.strip()):
            updated = solana_db.update_merchant_wallet_binding(
                merchant_id=int(merchant["id"]),
                wallet_pubkey=req.wallet.strip(),
                wallet_type=merchant.get("wallet_type") or "non_custodial",
                terms_accepted=bool(merchant.get("terms_accepted")),
            )
        return {"success": True, **updated}
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.post("/api/wallet/create-custodial")
def api_create_custodial_wallet(req: CreateCustodialWalletRequest, request: Request):
    """Option 1: Get or generate encrypted custodial Solana wallet for the authenticated merchant."""
    ctx = _get_authenticated_context(request)
    merchant = ctx["merchant"]
    phone = (req.phone or merchant.get("phone") or "").strip()
    if not phone:
        raise HTTPException(status_code=400, detail="Phone handle is required.")
    if not _phones_match(phone, merchant["phone"]):
        raise HTTPException(status_code=403, detail="Cannot create a wallet for another merchant's phone.")
    try:
        user = solana_db.create_custodial_user(phone, overwrite=False)
        return {
            "success": True,
            "pubkey": user["pubkey"],
            "wallet_type": "custodial",
            "disclaimer": command_router.CUSTODIAL_DISCLAIMER,
        }
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.post("/api/wallet/connect-external")
def api_connect_external_wallet(req: ConnectExternalWalletRequest, request: Request):
    """Option 2: Bind a non-custodial external Solana public key for the authenticated merchant."""
    ctx = _get_authenticated_context(request)
    merchant = ctx["merchant"]
    phone = (req.phone or merchant.get("phone") or "").strip()
    cleaned_wallet = (req.solana_wallet or "").strip()
    if not phone:
        raise HTTPException(status_code=400, detail="Phone handle is required.")
    if not _phones_match(phone, merchant["phone"]):
        raise HTTPException(status_code=403, detail="Cannot modify another merchant's wallet.")
    if not solana_engine.is_valid_pubkey(cleaned_wallet):
        raise HTTPException(
            status_code=400,
            detail="Invalid Solana wallet address. Please paste a valid Base58 public key.",
        )
    try:
        user = solana_db.link_non_custodial_wallet(phone, cleaned_wallet)
        return {
            "success": True,
            "pubkey": user["pubkey"],
            "wallet_type": "non_custodial",
        }
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.post("/api/subscription/check")
def api_check_subscription(req: VerifySubscriptionRequest, request: Request):
    """Check if the phone or email already has an active subscription (scoped when authenticated)."""
    sub = None
    if req.phone:
        sub = solana_db.get_subscription(req.phone)
    if (not sub or not sub.get("is_valid")) and req.email:
        sub = solana_db.get_subscription_by_email(req.email)

    target_email = (req.email or "").strip().lower()
    is_target_admin = bool(target_email and target_email in _get_admin_emails())
    has_sub = bool((sub and sub.get("is_valid")) or is_target_admin)
    tok = _extract_auth_token(request)
    ctx = solana_db.get_merchant_by_session_token(tok) if tok else None
    if ctx:
        m = ctx["merchant"]
        same_phone = bool(req.phone and _phones_match(req.phone, m.get("phone")))
        same_email = bool(req.email and req.email.strip().lower() == (m.get("email") or "").lower())
        caller_admin = _is_platform_admin(m)
        if caller_admin and not req.phone and not req.email:
            has_sub = True
            is_target_admin = True
        if same_phone or same_email or caller_admin:
            return {
                "has_active_subscription": has_sub,
                "is_permanent": is_target_admin or (caller_admin and not req.email and not req.phone),
                "subscription": sub,
            }
    return {"has_active_subscription": has_sub, "is_permanent": is_target_admin}


@app.post("/api/token/buy")
def api_buy_token(req: BuyTokenRequest, request: Request):
    """Generate a Paystack checkout link to buy a 7-day or 30-day Bot License Token (payment-gated)."""
    ctx = _get_authenticated_context(request)
    merchant = ctx["merchant"]
    if req.plan_days not in (7, 30):
        raise HTTPException(status_code=400, detail="Invalid plan_days. Choose 7 or 30 days.")

    price_map = {7: 5000.0, 30: 15000.0}
    amount_naira = price_map[req.plan_days]

    clean_phone = re.sub(r"[^0-9]", "", merchant["phone"]) or "merchant"
    token_candidate = f"SOLBOT-{req.plan_days}D-{uuid.uuid4().hex[:6].upper()}"
    ref = f"token_{clean_phone}_{int(time.time())}_{uuid.uuid4().hex[:4]}"
    buyer_email = (merchant.get("email") or f"{clean_phone}@solabort.trade").strip().lower()

    solana_db.create_license_token(
        token_code=token_candidate,
        plan_days=req.plan_days,
        payment_reference=ref,
        payment_verified=False,
    )

    try:
        callback_url = f"{_get_request_origin(request)}/dashboard/license?license_ref={ref}"
        init_res = paystack_engine.initialize_payment(
            email=buyer_email,
            amount_naira=amount_naira,
            reference=ref,
            callback_url=callback_url,
            metadata={
                "buyer_phone": merchant["phone"],
                "buyer_email": buyer_email,
                "token_code": token_candidate,
                "plan_days": req.plan_days,
            },
        )
        return {
            "success": True,
            "checkout_url": init_res.get("authorization_url"),
            "reference": ref,
            "amount_naira": amount_naira,
            "plan_days": req.plan_days,
            "payment_required": True,
        }
    except Exception as exc:
        logger.error("Paystack token purchase failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"Paystack payment initialization error: {exc}")


@app.post("/api/token/redeem")
def api_redeem_token(req: RedeemTokenRequest, request: Request):
    """Burn payment-verified single-use token and bind subscription to the authenticated merchant."""
    ctx = _get_authenticated_context(request)
    merchant = ctx["merchant"]
    cleaned_wallet = (req.solana_wallet or merchant.get("wallet") or "").strip()
    if not req.token_code or not cleaned_wallet:
        raise HTTPException(
            status_code=400,
            detail="Token code (or paid reference) and Solana wallet address are required.",
        )

    if req.phone and not _phones_match(req.phone, merchant["phone"]):
        raise HTTPException(status_code=403, detail="Cannot redeem a license token onto another merchant's phone.")

    if not solana_engine.is_valid_pubkey(cleaned_wallet):
        raise HTTPException(
            status_code=400,
            detail="Invalid Solana wallet address. Please check your pasted address.",
        )

    wallet_type = (req.wallet_type or "non_custodial").strip().lower()
    if wallet_type not in ("custodial", "non_custodial"):
        raise HTTPException(
            status_code=400,
            detail="Invalid wallet_type. Must be 'custodial' or 'non_custodial'.",
        )

    code_or_ref = req.token_code.strip()
    tok_rec = solana_db.get_license_token(code_or_ref)
    if tok_rec is not None and not tok_rec.get("payment_verified"):
        pay_ref = tok_rec.get("payment_reference")
        if not pay_ref:
            raise HTTPException(status_code=402, detail="License payment has not been verified yet.")
        price_map = {7: 5000.0, 30: 15000.0}
        expected_naira = price_map.get(int(tok_rec.get("plan_days") or 30), 15000.0)
        try:
            vres = paystack_engine.verify_payment(pay_ref, expected_naira=expected_naira)
        except paystack_engine.PaystackError as exc:
            raise HTTPException(status_code=402, detail=f"Paystack verification failed: {exc}")
        if not vres.get("verified"):
            raise HTTPException(
                status_code=402,
                detail="Payment has not been confirmed on Paystack yet. Complete checkout before redeeming.",
            )
        solana_db.mark_license_token_paid(pay_ref)

    phone_clean = merchant["phone"]
    email_clean = (merchant.get("email") or "").strip().lower() or None
    try:
        sub = solana_db.redeem_license_token(
            token_code=code_or_ref,
            phone_handle=phone_clean,
            pasted_wallet_pubkey=cleaned_wallet,
            merchant_email=email_clean,
            wallet_type=wallet_type,
        )

        # Keep `users` table synchronized with chosen wallet mode when needed
        existing_user = solana_db.get_user(phone_clean)
        if wallet_type == "non_custodial":
            if (
                existing_user is None
                or existing_user.get("wallet_type") != "non_custodial"
                or existing_user.get("pubkey") != cleaned_wallet
            ):
                solana_db.link_non_custodial_wallet(phone_clean, cleaned_wallet)

        logger.info("🔥 Token %s successfully burned for %s (%s, %s)", code_or_ref, phone_clean, email_clean, wallet_type)
        return {"success": True, "subscription": sub}
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))


# -----------------------------------------------------------------------------
# 3. NON-CUSTODIAL SIGNING & QR ENDPOINTS
# -----------------------------------------------------------------------------
@app.get("/api/tx/{tx_id}")
def api_get_pending_transaction(tx_id: str):
    """Return details and unsigned transaction payload for a pending non-custodial TX."""
    tx = solana_db.get_pending_transaction(tx_id)
    if not tx:
        raise HTTPException(status_code=404, detail=f"Pending transaction '{tx_id}' not found.")

    return {
        "id": tx["id"],
        "sender_handle": tx["sender_handle"],
        "sender_pubkey": tx["sender_pubkey"],
        "recipient_handle": tx["recipient_handle"],
        "recipient_pubkey": tx["recipient_pubkey"],
        "amount_sol": tx["amount_sol"],
        "tx_type": tx["tx_type"],
        "status": tx["status"],
        "unsigned_tx_b64": tx["unsigned_tx_b64"],
        "solana_pay_url": tx["solana_pay_url"],
        "reference_pubkey": tx["reference_pubkey"],
        "confirmed_tx_sig": tx.get("confirmed_tx_sig"),
        "cluster": (os.getenv("SOLANA_CLUSTER", SOLANA_CLUSTER) or "devnet").strip().lower(),
    }


@app.post("/api/tx/{tx_id}/confirm")
def api_confirm_pending_transaction(tx_id: str, req: ConfirmPendingTxRequest):
    """Verify an externally signed transaction signature on-chain and finalize the pending TX."""
    sig = (req.signature or "").strip()
    if not sig:
        raise HTTPException(status_code=400, detail="Transaction signature is required.")

    finalize_fn = getattr(command_router, "finalize_pending_transaction", None)
    if finalize_fn is None:
        raise HTTPException(
            status_code=501,
            detail="Pending transaction finalizer is not available.",
        )

    try:
        result = finalize_fn(tx_id, sig)
        return {"success": True, **result}
    except (solana_db.SolanaDBError, solana_engine.SolanaEngineError, ValueError) as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.get("/sign/{tx_id}", response_class=HTMLResponse)
def signing_page(tx_id: str):
    """Serve the mobile-friendly self-custody signing & Solana Pay QR page."""
    tx = solana_db.get_pending_transaction(tx_id)
    if not tx:
        return HTMLResponse(content=_render_sign_not_found_html(tx_id), status_code=404)
    return HTMLResponse(content=_render_sign_page_html(tx))


# -----------------------------------------------------------------------------
# 3B. SERVICE WORKER (/sw.js) & POLLAR WEB PORTAL SPA BRIDGE
# -----------------------------------------------------------------------------
SW_JS_PATH = Path(BASE_DIR) / "static" / "sw.js"
WEB_PORTAL_DIST_DIR = Path(BASE_DIR) / "web-portal" / "dist"


@app.get("/sw.js")
def service_worker_js():
    """Serve the Web Push Service Worker at root scope `/` for true background Chrome push."""
    if not SW_JS_PATH.is_file():
        raise HTTPException(status_code=404, detail="Service worker not found.")
    return FileResponse(
        path=str(SW_JS_PATH),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@app.get("/env-config.js")
def pollar_env_config_js():
    """Serve runtime environment variables for the embedded Pollar React SPA."""
    from dotenv import dotenv_values
    import config as _cfg

    web_env_path = Path(BASE_DIR) / "web-portal" / ".env"
    web_env = dotenv_values(web_env_path) if web_env_path.is_file() else {}
    pollar_key = (
        os.getenv("VITE_POLLAR_PUBLISHABLE_KEY", "").strip()
        or str(web_env.get("VITE_POLLAR_PUBLISHABLE_KEY") or "").strip()
    )
    payload = {
        "VITE_POLLAR_PUBLISHABLE_KEY": pollar_key,
        "VITE_SUPABASE_URL": os.getenv("VITE_SUPABASE_URL", "").strip()
        or str(web_env.get("VITE_SUPABASE_URL") or "").strip()
        or getattr(_cfg, "SUPABASE_URL", ""),
        "VITE_SUPABASE_PUBLISHABLE_KEY": os.getenv("VITE_SUPABASE_PUBLISHABLE_KEY", "").strip()
        or str(web_env.get("VITE_SUPABASE_PUBLISHABLE_KEY") or "").strip()
        or getattr(_cfg, "SUPABASE_PUBLISHABLE_KEY", ""),
        "VITE_SOLANA_CLUSTER": os.getenv("VITE_SOLANA_CLUSTER", "").strip()
        or str(web_env.get("VITE_SOLANA_CLUSTER") or "").strip()
        or _cfg.get_solana_cluster(),
        "VITE_SOLANA_USDC_MINT": os.getenv("VITE_SOLANA_USDC_MINT", "").strip()
        or str(web_env.get("VITE_SOLANA_USDC_MINT") or "").strip()
        or _cfg.get_solana_usdc_mint(),
        "VITE_BOT_API_URL": "",
    }
    return Response(
        content=f"window.__SOLABORT_ENV__ = window.__HIVEPAY_ENV__ = {json.dumps(payload)};",
        media_type="application/javascript",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/assets/{asset_name}")
def pollar_spa_asset(asset_name: str):
    """Serve compiled Vite JS/CSS bundles from web-portal/dist/assets safely."""
    assets_dir = (WEB_PORTAL_DIST_DIR / "assets").resolve()
    target = (assets_dir / asset_name).resolve()
    if not target.is_relative_to(assets_dir) or not target.is_file():
        raise HTTPException(status_code=404, detail="Portal asset not found.")
    media_type = "application/javascript" if target.suffix == ".js" else (
        "text/css" if target.suffix == ".css" else "application/octet-stream"
    )
    return FileResponse(path=str(target), media_type=media_type, headers={"Cache-Control": "public, max-age=3600"})


def _serve_pollar_spa_html(fallback_title: str) -> HTMLResponse:
    index_file = WEB_PORTAL_DIST_DIR / "index.html"
    if index_file.is_file():
        return HTMLResponse(content=index_file.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})
    safe_title = html.escape(fallback_title)
    return HTMLResponse(
        content=(
            f"<!DOCTYPE html><html><head><meta charset='UTF-8'><title>{safe_title}</title></head>"
            "<body style='font-family:sans-serif;background:#09090b;color:#fafafa;padding:2rem;'>"
            f"<h2>{safe_title}</h2><p>Pollar web bundle not built. <a href='/dashboard' style='color:#10b981;'>Return to Dashboard</a></p>"
            "</body></html>"
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/connect", response_class=HTMLResponse)
def pollar_connect_page():
    """Serve the Pollar wallet connection page directly on the FastAPI host."""
    return _serve_pollar_spa_html("Solabort Pollar Connect")


@app.get("/pay/{tx_id}", response_class=HTMLResponse)
def pollar_pay_page(tx_id: str):
    """Serve the Pollar gasless checkout page directly on the FastAPI host."""
    return _serve_pollar_spa_html(f"Solabort Pollar Checkout {tx_id}")


# -----------------------------------------------------------------------------
# 4. STEP-BY-STEP STEPPER WIZARD UI (TAILWIND + INTERACTIVE JS)
# -----------------------------------------------------------------------------
PORTAL_HTML_PATH = os.path.join(BASE_DIR, "portal.html")


@app.get("/", response_class=HTMLResponse)
@app.get("/portal", response_class=HTMLResponse)
@app.get("/admin", response_class=HTMLResponse)
@app.get("/dashboard", response_class=HTMLResponse)
@app.get("/dashboard/license", response_class=HTMLResponse)
@app.get("/dashboard/account", response_class=HTMLResponse)
@app.get("/dashboard/faq", response_class=HTMLResponse)
@app.get("/dashboard/{subpage}", response_class=HTMLResponse)
def portal_stepper_wizard(subpage: str = ""):
    if os.path.exists(PORTAL_HTML_PATH):
        with open(PORTAL_HTML_PATH, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read(), headers={"Cache-Control": "no-store"})
    return HTMLResponse(content="<h1>Portal file not found</h1>", status_code=404)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)
