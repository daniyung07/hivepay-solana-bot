"""
command_router.py
Business logic router and command parser for the WhatsApp Solana Tip, Escrow,
and Bounty Bot. Connects `solana_db`, `solana_engine`, and `voice_engine`
to handle !balance, !send, !bounty, !done, !bounties, and !help.
"""

import hashlib
import hmac
import logging
import math
import os
import re
import time
import uuid
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

from solders.keypair import Keypair

from config import MERCHANT_EMAIL, PUBLIC_BASE_URL, SOLANA_CLUSTER, SOLANA_USDC_MINT, SOL_NAIRA_RATE, WALLET_ENCRYPTION_KEY, WEB_PORTAL_URL
import paystack_engine
from paystack_engine import PaystackError
import solana_db
from solana_db import SolanaDBError
import solana_engine
from solana_engine import (
    BlockhashExpiredError,
    InsufficientFundsError,
    NetworkTimeoutError,
    SolanaEngineError,
)
import supabase_bridge
import voice_engine

logger = logging.getLogger(__name__)

SUPPORTED_COMMANDS = (
    "!help",
    "!balance",
    "!send",
    "!pollar",
    "!usdc",
    "!deposit",
    "!fund",
    "!withdraw",
    "!bounty",
    "!done",
    "!bounties",
    "!buy",
    "!paid",
    "!request",
    "!confirm",
    "!pay",
    "!accept",
    "!requests",
    "!orders",
    "!cancel",
    "!wallet",
    "!connect",
    "!verify",
    "!stock",
)


def _effective_web_portal_url() -> str:
    """Resolve the active Pollar React portal URL or fallback to server PUBLIC_BASE_URL."""
    raw = os.getenv("WEB_PORTAL_URL", WEB_PORTAL_URL or "").strip().rstrip("/")
    if raw:
        return raw
    return os.getenv("PUBLIC_BASE_URL", PUBLIC_BASE_URL or "http://localhost:8000").strip().rstrip("/")


def _sync_sender_from_supabase(norm_sender: str) -> Optional[Dict[str, Any]]:
    """
    If `norm_sender` completed Pollar /connect in Supabase from the web portal,
    mirror their Solana address into local SQLite so WhatsApp routes without re-onboarding.
    """
    existing = solana_db.get_user(norm_sender)
    if existing is not None:
        return existing
    try:
        pollar_rec = supabase_bridge.get_pollar_user(norm_sender)
    except Exception as exc:
        logger.debug("Supabase user check skipped for %s: %s", norm_sender, exc)
        return None
    if pollar_rec and pollar_rec.get("solana_address") and solana_engine.is_valid_pubkey(pollar_rec["solana_address"]):
        return solana_db.link_non_custodial_wallet(norm_sender, pollar_rec["solana_address"])
    return None

def _pollar_connect_hmac_key() -> bytes:
    raw = (
        os.getenv("POLLAR_CONNECT_SECRET", "").strip()
        or os.getenv("WALLET_ENCRYPTION_KEY", "").strip()
        or WALLET_ENCRYPTION_KEY
        or os.getenv("MASTER_SECRET_JSON", "").strip()
        or "hivepay-dev-pollar-secret"
    )
    return hashlib.sha256(raw.encode("utf-8")).digest()


def generate_pollar_connect_token(phone: str, ttl_seconds: int = 3600) -> str:
    """Create a short-lived signed token authorizing /api/pollar/connect for a specific WhatsApp handle."""
    norm = solana_db._normalize_handle(phone)
    exp = int(time.time()) + max(60, int(ttl_seconds))
    msg = f"{norm}:{exp}".encode("utf-8")
    sig = hmac.new(_pollar_connect_hmac_key(), msg, hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_pollar_connect_token(phone: str, token: str) -> bool:
    """Verify a signed Pollar connect token for `phone` using constant-time HMAC comparison."""
    clean_tok = (token or "").strip()
    if "." not in clean_tok:
        return False
    try:
        norm = solana_db._normalize_handle(phone)
        bare = norm.lstrip("@")
        exp_str, provided_sig = clean_tok.split(".", 1)
        exp = int(exp_str)
    except Exception:
        return False
    if exp < int(time.time()):
        return False
    for candidate in (norm, bare, f"@{bare}"):
        expected_sig = hmac.new(
            _pollar_connect_hmac_key(),
            f"{candidate}:{exp}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if hmac.compare_digest(provided_sig, expected_sig):
            return True
    return False


def _build_pollar_connect_url(phone_handle: str) -> str:
    portal_url = _effective_web_portal_url()
    clean_phone = (phone_handle or "").strip().lstrip("@")
    tok = generate_pollar_connect_token(phone_handle)
    return f"{portal_url}/connect?phone={quote(clean_phone, safe='')}&token={quote(tok, safe='')}"


DEFAULT_WELCOME_DRIP_SOL = 0.5
MIN_BOUNTY_SOL = 0.002
DEFAULT_SOL_NAIRA_RATE = SOL_NAIRA_RATE
_WHATSAPP_FAUCET_COOLDOWNS: Dict[str, float] = {}

CUSTODIAL_DISCLAIMER = (
    "⚠️ *Custodial Wallet Disclaimer:*\n"
    "The bot generated this wallet and stores its *encrypted private key* in SQLite so it "
    "can sign transfers, lock bounties, and deliver Paystack purchases instantly without manual approval.\n"
    "🔐 Want full self-custody instead? Switch anytime with `!connect <your_phantom_or_solflare_address>`."
)


def _wallet_mode_label(wallet_type: str) -> str:
    if wallet_type == "non_custodial":
        return "🔐 Non-Custodial (Self-Custody)"
    return "🤖 Custodial (Bot-Managed)"


def _default_merchant_settings() -> Dict[str, Any]:
    """Return baseline feature settings from environment/config when no merchant record is active."""
    try:
        env_rate = float(os.getenv("SOL_NAIRA_RATE", str(DEFAULT_SOL_NAIRA_RATE)).strip())
    except Exception:
        env_rate = DEFAULT_SOL_NAIRA_RATE
    return {
        "merchant_id": None,
        "enable_voice_receipts": os.getenv("ENABLE_VOICE_RECEIPTS", "false").strip().lower() in ("1", "true", "yes"),
        "elevenlabs_voice_id": voice_engine.DEFAULT_VOICE_ID,
        "has_custom_elevenlabs_key": False,
        "elevenlabs_api_key": "",
        "enable_ai_natural_language": True,
        "enable_receipt_ocr": True,
        "enable_paystack_sales": True,
        "sol_naira_rate": env_rate,
        "has_custom_paystack_key": False,
        "paystack_secret_key": "",
        "enable_bounties": True,
        "enable_p2p_requests": True,
        "allow_self_commands": os.getenv("ALLOW_SELF_COMMANDS", "true").strip().lower() in ("1", "true", "yes"),
        "enable_welcome_drip": True,
        "allowed_wallet_modes": "both",
        "bot_display_name": "HivePay",
        "has_paystack_account": False,
        "payment_routing_mode": "own_opay_manual",
        "payout_bank_name": "",
        "payout_account_number": "",
        "payout_account_name": "",
        "greeting_mode": "smart_welcome",
        "ignored_contacts": "",
    }


def _get_merchant_payment_mode(
    merchant_rec: Optional[Dict[str, Any]],
    settings: Optional[Dict[str, Any]],
) -> str:
    """
    Resolve effective fiat checkout mode:
    - "own_paystack": Merchant linked their own Paystack secret key (instant checkout & verify).
    - "platform_paystack_t1": Merchant chose HivePay's platform Paystack key (instant verify; T+1 payout to merchant OPay).
    - "own_opay_manual": Merchant receives OPay / direct bank transfer via DM with strict manual !confirm lock.
    """
    if merchant_rec is None:
        return "platform_paystack_t1"
    if not settings:
        return "own_opay_manual"
    mode = str(settings.get("payment_routing_mode") or "").strip().lower()
    if mode == "own_paystack" or (not mode and settings.get("has_paystack_account")):
        if settings.get("has_custom_paystack_key") or settings.get("paystack_secret_key"):
            return "own_paystack"
        return "own_opay_manual"
    if mode == "platform_paystack_t1":
        return "platform_paystack_t1"
    return "own_opay_manual"


def _merchant_has_linked_paystack(
    merchant_rec: Optional[Dict[str, Any]],
    settings: Optional[Dict[str, Any]],
) -> bool:
    """Return True when automated Paystack API checkout & verification is active."""
    return _get_merchant_payment_mode(merchant_rec, settings) in (
        "own_paystack",
        "platform_paystack_t1",
    )


def _resolve_active_merchant_context(
    merchant_id: Optional[int] = None,
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """
    Resolve active merchant account & per-user settings by explicit merchant_id,
    SESSION_MERCHANT_ID, SESSION_MERCHANT_EMAIL, or fallback MERCHANT_EMAIL.
    """
    acc: Optional[Dict[str, Any]] = None
    try:
        mid = merchant_id
        if mid is None:
            env_mid = os.getenv("SESSION_MERCHANT_ID", "").strip()
            if env_mid.isdigit():
                mid = int(env_mid)
        if mid is not None:
            acc = solana_db.get_merchant_by_id(mid)

        if acc is None:
            env_email = os.getenv("SESSION_MERCHANT_EMAIL", "").strip().lower()
            if env_email:
                acc = solana_db.get_merchant_account(env_email)

        if acc is None and MERCHANT_EMAIL:
            acc = solana_db.get_merchant_account(MERCHANT_EMAIL)

        if acc and acc.get("merchant"):
            merchant = acc["merchant"]
            settings = solana_db.get_merchant_settings(merchant["id"], include_secrets=True)
            return merchant, settings
    except Exception as exc:
        logger.debug("Merchant context resolution fell back to defaults: %s", exc)

    return None, _default_merchant_settings()


def _maybe_generate_voice(
    text_summary: str,
    filename_prefix: str,
    settings: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Generate an ElevenLabs voice receipt obeying per-user dashboard toggles & API key."""
    cfg = settings or _default_merchant_settings()
    enabled = bool(cfg.get("enable_voice_receipts", False))
    if not enabled:
        return None
    voice_id = (cfg.get("elevenlabs_voice_id") or voice_engine.DEFAULT_VOICE_ID).strip()
    api_key_override = (cfg.get("elevenlabs_api_key") or "").strip() or None
    return voice_engine.generate_voice_receipt(
        text_summary=text_summary,
        filename_prefix=filename_prefix,
        voice_id=voice_id,
        enabled_override=True,
        api_key_override=api_key_override,
    )


def build_onboarding_menu(
    sender_handle: str,
    merchant_id: Optional[int] = None,
) -> str:
    """Build the clear dual-wallet onboarding prompt respecting per-user allowed wallet modes."""
    _, settings = _resolve_active_merchant_context(merchant_id)
    bot_name = settings.get("bot_display_name") or "HivePay"
    allowed = settings.get("allowed_wallet_modes", "both")

    lines = [
        f"👋 *Welcome to {bot_name} Solana Bot, {sender_handle}!*",
        "",
        "Before you start trading or sending SOL, please choose how you want to manage your Solana wallet:",
        "",
    ]

    if allowed in ("both", "custodial_only"):
        lines.extend(
            [
                "1️⃣ *Option 1 — Auto-Generated Bot Wallet (Custodial / Instant)*",
                "   • Bot creates and manages an encrypted wallet for you automatically.",
                "   • Instant `!send`, `!bounty`, and Paystack SOL delivery with zero manual signing.",
                "   • _Disclaimer: The bot manages the encrypted private key on the server for automation convenience._",
                "",
            ]
        )

    if allowed in ("both", "non_custodial_only"):
        lines.extend(
            [
                "2️⃣ *Option 2 — Connect External Wallet (Non-Custodial / Self-Custody)*",
                "   • Link your own Phantom, Solflare, or external Solana public address.",
                "   • *Zero private keys stored by the bot.* You hold 100% control of your funds.",
                "   • Outgoing transfers generate an unsigned transaction payload + QR / deep link for manual approval.",
                "",
            ]
        )

    if allowed == "custodial_only":
        lines.append("👉 *Reply `1` to create your Auto-Generated Bot Wallet.*")
    elif allowed == "non_custodial_only":
        lines.append("👉 *Reply `2` (or paste your Solana public address) to connect your External Wallet.*")
    else:
        connect_link = _build_pollar_connect_url(sender_handle)
        lines.extend(
            [
                f"🌐 *Option 3 — One-Tap Pollar Web Wallet (Google / Email / Phantom — Gasless):*",
                f"   • Open: {connect_link}",
                "",
                "👉 *Reply `1` for Bot Wallet, `2` to paste your External Address, or tap the Pollar link above.*",
            ]
        )

    return "\n".join(lines)


def _looks_like_secret_leak(text: str) -> bool:
    """Detect accidental pasting of seed phrases or JSON secret key arrays."""
    stripped = (text or "").strip()
    if stripped.startswith("[") and "," in stripped:
        return True
    words = stripped.split()
    return len(words) >= 10


def is_solana_command(message: str) -> bool:
    """
    Check if a raw WhatsApp message starts with one of the supported
    Solana bot commands, common greetings, or natural buy queries.
    """
    if not message or not isinstance(message, str):
        return False
    cleaned = message.strip()
    if not cleaned:
        return False

    # Ignore negations in natural buy detection
    has_negation = bool(
        re.search(r"(?i)\b(?:don'?t|do\s+not|did\s+not|didn'?t|never|not|haven'?t|have\s+not|stop|avoid)\b", cleaned)
    )
    if not has_negation and re.search(r"(?i)\b(?:i want to buy|buy|request)\s+\d+(?:\.\d+)?\s*(?:sol)?\b", cleaned):
        return True

    first_word = cleaned.split()[0].lower()
    norm = first_word.lstrip("!/")
    cmd = f"!{norm}"
    if cmd in SUPPORTED_COMMANDS:
        return True
    if norm in (
        "help",
        "balance",
        "bounties",
        "buy",
        "paid",
        "request",
        "confirm",
        "pay",
        "accept",
        "orders",
        "requests",
        "cancel",
        "wallet",
        "connect",
        "verify",
        "stock",
        "hi",
        "hello",
        "hey",
        "yo",
        "start",
        "menu",
        "1",
        "2",
    ):
        return True
    return False


def _clean_handle(raw_handle: str) -> str:
    """
    Normalize a WhatsApp username or phone tag into a clean handle.
    Ensures handles start with '@' for friendly display and consistent DB keys.
    """
    cleaned = (raw_handle or "").strip().lower()
    # Remove invisible Unicode directional marks that WhatsApp Web sometimes injects on @mentions
    cleaned = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f]", "", cleaned)
    cleaned = cleaned.strip(",.:;!?()[]{}\"'")
    if not cleaned:
        return ""
    if not cleaned.startswith("@"):
        cleaned = f"@{cleaned}"
    return cleaned


def _parse_positive_amount(raw_amount: str) -> Optional[float]:
    """Parse a positive SOL float from user text (strips trailing 'SOL' if attached)."""
    cleaned = re.sub(r"(?i)sol$", "", raw_amount.strip()).strip()
    try:
        value = float(cleaned)
        if not math.isfinite(value) or value <= 0 or value > 1_000_000.0:
            return None
        return round(value, 6)
    except ValueError:
        return None


def _parse_bounty_id(raw_id: str) -> Optional[int]:
    """Parse a bounty ID integer, tolerating a leading '#' (e.g., '#1' or '1')."""
    cleaned = raw_id.strip().lstrip("#")
    if not cleaned.isdigit():
        return None
    val = int(cleaned)
    return val if val > 0 else None


_OPTION_1_TRIGGERS = {
    "1",
    "1️⃣",
    "option 1",
    "option1",
    "a",
    "option a",
    "custodial",
    "auto",
    "instant",
    "bot wallet",
}

_OPTION_2_TRIGGERS = {
    "2",
    "2️⃣",
    "option 2",
    "option2",
    "b",
    "option b",
    "non-custodial",
    "non custodial",
    "self-custody",
    "self custody",
    "external",
    "phantom",
    "solflare",
    "connect",
}

_GREETING_WORDS = {"hi", "hello", "hey", "yo", "start", "menu"}
_RECOGNIZED_ALIASES = set(SUPPORTED_COMMANDS) | {"!limit", "!available"}

_SECRET_SECURITY_WARNING = (
    "⛔ *SECURITY WARNING — NEVER SHARE YOUR SEED PHRASE OR PRIVATE KEY!*\n"
    "Do *NOT* paste your 12/24-word recovery phrase, `[...]` secret key array, or private key here.\n"
    "Self-custody ONLY requires your *public* Solana address (32–44 Base58 characters).\n\n"
    "👉 Paste your *public* Phantom/Solflare address, reply `1` for an auto-generated custodial wallet, "
    "or reply `cancel`."
)


def _extract_pubkey_from_text(text: str) -> Optional[str]:
    """Extract the first valid Base58 Solana public key token from text."""
    for raw_tok in (text or "").split():
        candidate = raw_tok.strip(" \t\n\r`\"'.,;:!?()[]{}")
        if solana_engine.is_valid_pubkey(candidate):
            return candidate
    return None


def _looks_like_base58_secret(text: str) -> bool:
    """Detect raw 64+ character Base58 strings that look like private keys."""
    for raw_tok in (text or "").split():
        candidate = raw_tok.strip(" \t\n\r`\"'.,;:!?()[]{}")
        if len(candidate) >= 64 and re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]+", candidate):
            return True
    return False


def _is_option_1_choice(text: str) -> bool:
    """Return True if the user selected Option 1 (Custodial Bot Wallet)."""
    lower = (text or "").strip().lower()
    if lower in ("!wallet custodial", "/wallet custodial", "wallet custodial"):
        return True
    norm = re.sub(r"\s+", " ", lower.lstrip("!/")).strip(" .!:")
    return norm in _OPTION_1_TRIGGERS


def _is_option_2_choice(text: str) -> bool:
    """Return True if the user selected Option 2 (External Non-Custodial Wallet)."""
    lower = (text or "").strip().lower()
    if lower.startswith(("!wallet connect", "/wallet connect", "!wallet external", "/wallet external")):
        return True
    norm = re.sub(r"\s+", " ", lower.lstrip("!/")).strip(" .!:")
    if norm in _OPTION_2_TRIGGERS:
        return True
    first_tok = lower.split()[0].lstrip("!/").strip(".,:;") if lower.split() else ""
    if first_tok in ("2", "2️⃣", "b", "connect"):
        return True
    return any(
        phrase in lower
        for phrase in (
            "option 2",
            "option2",
            "option b",
            "non-custodial",
            "non custodial",
            "self-custody",
            "self custody",
            "external",
            "phantom",
            "solflare",
        )
    )


def _build_awaiting_address_prompt() -> str:
    """Return the prompt asking the user for their public Phantom/Solflare address."""
    return (
        "🔐 *Connect Your External Wallet (Self-Custody)*\n\n"
        "Please reply with your *public* Solana wallet address (e.g. from Phantom or Solflare).\n"
        "Example: `9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM`\n\n"
        "⛔ *Security Warning:* NEVER paste a seed phrase or private key! "
        "Only share your public address.\n\n"
        "💡 _Changed your mind? Reply `1` for an auto-generated custodial wallet, or `cancel` to abort._"
    )


def _resume_pending_command(
    norm_sender: str,
    pending_cmd: str,
    banner_text: str,
    merchant_id: Optional[int] = None,
) -> Dict[str, Optional[str]]:
    """Execute a saved pending command after onboarding and append it below the welcome banner."""
    cleaned_pending = (pending_cmd or "").strip()
    if cleaned_pending:
        parsed = _parse_routed_command(cleaned_pending)
        if parsed is not None:
            cmd, args_text = parsed
            if cmd not in ("!wallet", "!connect"):
                resumed = _execute_routed_command(norm_sender, cmd, args_text, merchant_id=merchant_id)
                resumed_text = (resumed.get("reply_text") or "").strip()
                if resumed_text:
                    return {
                        "reply_text": f"{banner_text}\n\n---\n▶️ *Resuming:* `{cleaned_pending}`\n\n{resumed_text}",
                        "voice_file": resumed.get("voice_file"),
                    }
    return {"reply_text": banner_text, "voice_file": None}


def _complete_custodial_onboarding(
    norm_sender: str,
    pending_command: str = "",
    overwrite: bool = False,
    attempt_drip: bool = True,
    merchant_id: Optional[int] = None,
) -> Dict[str, Optional[str]]:
    """Create (or switch to) an encrypted custodial wallet, drip welcome SOL, and resume pending work."""
    _, settings = _resolve_active_merchant_context(merchant_id)
    effective_drip = attempt_drip and bool(settings.get("enable_welcome_drip", True))
    user = solana_db.create_custodial_user(norm_sender, overwrite=overwrite)
    explorer_url = solana_engine.build_address_explorer_url(user["pubkey"])

    drip_line = ""
    if effective_drip:
        try:
            drip_res = solana_engine.request_airdrop_or_drip(
                user["pubkey"],
                drip_sol=DEFAULT_WELCOME_DRIP_SOL,
            )
            drip_line = (
                f"• *Welcome Drip:* *{drip_res['amount_sol']} SOL* funded on Devnet!\n"
                f"🔗 *Funding TX:* {drip_res['explorer_url']}\n"
            )
        except SolanaEngineError as exc:
            logger.warning("Auto-funding failed for custodial user %s: %s", user["handle"], exc)
            drip_line = (
                f"• *Devnet Faucet:* _(Auto-drip busy; fund `{user['pubkey']}` on Devnet to send SOL.)_\n"
            )

    banner = (
        f"🎉 *Custodial Wallet Ready ({user['handle']})!*\n"
        f"• *Mode:* {_wallet_mode_label(user['wallet_type'])}\n"
        f"• *Address:* `{user['pubkey']}`\n"
        f"{drip_line}"
        f"🔎 *Explorer:* {explorer_url}\n\n"
        f"{CUSTODIAL_DISCLAIMER}"
    )
    return _resume_pending_command(norm_sender, pending_command, banner, merchant_id=merchant_id)


def _complete_non_custodial_linking(
    norm_sender: str,
    pubkey_str: str,
    pending_command: str = "",
    merchant_id: Optional[int] = None,
) -> Dict[str, Optional[str]]:
    """Link an external self-custody Solana address, fetch balance safely, and resume pending work."""
    user = solana_db.link_non_custodial_wallet(norm_sender, pubkey_str)
    try:
        balance_sol = solana_engine.get_balance(user["pubkey"])
    except Exception as exc:
        logger.warning("Balance check failed for non-custodial wallet %s: %s", user["pubkey"], exc)
        balance_sol = 0.0

    explorer_url = solana_engine.build_address_explorer_url(user["pubkey"])
    banner = (
        f"🔐 *External Wallet Connected (Self-Custody)!*\n"
        f"• *Account:* {user['handle']}\n"
        f"• *Mode:* {_wallet_mode_label(user['wallet_type'])}\n"
        f"• *Address:* `{user['pubkey']}`\n"
        f"• *Balance:* *{balance_sol:.4f} SOL*\n"
        f"🔎 *Explorer:* {explorer_url}\n\n"
        f"🛡️ *Zero Private Keys Stored:* This bot never holds your private key or seed phrase. "
        f"Outgoing transfers (`!send`, `!bounty`, `!confirm`) generate unsigned transaction payloads "
        f"+ QR / Solana Pay links for manual approval in your wallet."
    )
    return _resume_pending_command(norm_sender, pending_command, banner, merchant_id=merchant_id)


def handle_onboarding_reply(
    sender_handle: str,
    raw_text: str,
    merchant_id: Optional[int] = None,
) -> Optional[Dict[str, Optional[str]]]:
    """
    Process interactive dual-wallet onboarding steps (`CHOOSE_MODE`, `AWAITING_EXTERNAL_ADDRESS`).
    Returns None if `sender_handle` has no active onboarding state.
    """
    norm_sender = _clean_handle(sender_handle)
    if not norm_sender:
        return None

    state = solana_db.get_onboarding_state(norm_sender)
    if state is None:
        return None

    cleaned = (raw_text or "").strip()
    if not cleaned:
        return None

    lower_cleaned = cleaned.lower()
    if lower_cleaned in ("cancel", "!cancel", "/cancel"):
        solana_db.clear_onboarding_state(norm_sender)
        return {
            "reply_text": (
                "❌ *Wallet setup cancelled.*\n"
                "Send `!help`, `!wallet`, or any command anytime to start again."
            ),
            "voice_file": None,
        }
    if cleaned.startswith(("!", "/")) and lower_cleaned.split()[0].lstrip("!/") in (
        "help",
        "stock",
        "limit",
        "available",
        "wallet",
        "connect",
        "bounties",
        "orders",
        "requests",
    ):
        return None

    _, settings = _resolve_active_merchant_context(merchant_id)
    allowed_modes = settings.get("allowed_wallet_modes", "both")
    step = state["step"]
    pending_cmd = (state.get("pending_command") or "").strip()

    if step == "CHOOSE_MODE":
        if _is_option_1_choice(cleaned):
            if allowed_modes == "non_custodial_only":
                return {
                    "reply_text": (
                        "🔐 This shop enforces *Non-Custodial (Self-Custody)* wallets only.\n"
                        "Please reply `2` or paste your Phantom/Solflare public address."
                    ),
                    "voice_file": None,
                }
            return _complete_custodial_onboarding(
                norm_sender,
                pending_command=pending_cmd,
                overwrite=False,
                attempt_drip=bool(settings.get("enable_welcome_drip", True)),
                merchant_id=merchant_id,
            )

        if _looks_like_secret_leak(cleaned) or _looks_like_base58_secret(cleaned):
            return {"reply_text": _SECRET_SECURITY_WARNING, "voice_file": None}

        pubkey_tok = _extract_pubkey_from_text(cleaned)
        if pubkey_tok:
            if allowed_modes == "custodial_only":
                return {
                    "reply_text": "🤖 This shop enforces *Custodial* wallets only. Reply `1` to generate your wallet.",
                    "voice_file": None,
                }
            return _complete_non_custodial_linking(
                norm_sender,
                pubkey_tok,
                pending_command=pending_cmd,
                merchant_id=merchant_id,
            )

        if _is_option_2_choice(cleaned):
            if allowed_modes == "custodial_only":
                return {
                    "reply_text": "🤖 This shop enforces *Custodial* wallets only. Reply `1` to generate your wallet.",
                    "voice_file": None,
                }
            solana_db.set_onboarding_state(
                norm_sender,
                "AWAITING_EXTERNAL_ADDRESS",
                pending_command=pending_cmd,
            )
            return {
                "reply_text": _build_awaiting_address_prompt(),
                "voice_file": None,
            }

        return {
            "reply_text": (
                "⚠️ *Please choose your wallet mode:*\n"
                "Reply `1` for an *Auto-Generated Bot Wallet (Custodial)*, "
                "`2` to *Connect Your External Wallet (Self-Custody)*, or `cancel`."
            ),
            "voice_file": None,
        }

    if step == "AWAITING_EXTERNAL_ADDRESS":
        if _is_option_1_choice(cleaned) and allowed_modes != "non_custodial_only":
            return _complete_custodial_onboarding(
                norm_sender,
                pending_command=pending_cmd,
                overwrite=False,
                attempt_drip=bool(settings.get("enable_welcome_drip", True)),
                merchant_id=merchant_id,
            )

        if _looks_like_secret_leak(cleaned) or _looks_like_base58_secret(cleaned):
            return {"reply_text": _SECRET_SECURITY_WARNING, "voice_file": None}

        pubkey_tok = _extract_pubkey_from_text(cleaned)
        if pubkey_tok:
            return _complete_non_custodial_linking(
                norm_sender,
                pubkey_tok,
                pending_command=pending_cmd,
                merchant_id=merchant_id,
            )

        return {
            "reply_text": (
                "⚠️ *Invalid Solana Public Address*\n"
                "Please paste a valid 32–44 character Base58 public address (e.g. from Phantom or Solflare), "
                "never a seed phrase or private key.\n\n"
                "💡 _Reply `1` to switch to an Auto-Generated Custodial Wallet, or `cancel`._"
            ),
            "voice_file": None,
        }

    return None


def _ensure_sender_wallet(
    sender_handle: str,
    settings: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], str]:
    """
    Fetch or create the sender's Solana Devnet wallet.
    If the wallet is brand-new, automatically trigger a 0.5 SOL Devnet airdrop
    or Master Treasury drip when enabled in settings.
    """
    user = solana_db.get_or_create_user(sender_handle)
    onboarding_banner = ""
    allow_drip = True if settings is None else bool(settings.get("enable_welcome_drip", True))

    if user["is_new"] and allow_drip:
        try:
            drip_res = solana_engine.request_airdrop_or_drip(
                user["pubkey"],
                drip_sol=DEFAULT_WELCOME_DRIP_SOL,
            )
            onboarding_banner = (
                f"🎉 *Welcome {user['handle']}!* A new Solana Devnet wallet was created for you "
                f"and auto-funded with *{drip_res['amount_sol']} SOL*.\n"
                f"🔗 Funding TX: {drip_res['explorer_url']}\n\n"
            )
        except SolanaEngineError as exc:
            logger.warning("Auto-funding failed for new user %s: %s", user["handle"], exc)
            onboarding_banner = (
                f"🎉 *Welcome {user['handle']}!* Your Solana Devnet wallet has been created.\n"
                f"⚠️ _(Auto-drip busy; fund `{user['pubkey']}` on Devnet to send SOL.)_\n\n"
            )
    elif user["is_new"]:
        onboarding_banner = (
            f"🎉 *Welcome {user['handle']}!* Your Solana Devnet wallet `{user['pubkey']}` is ready.\n\n"
        )

    return user, onboarding_banner


def _digits_tail_match(handle_a: Optional[str], handle_b: Optional[str]) -> bool:
    """Compare two phone/WhatsApp handles resiliently across '+', '@', and country formatting."""
    a_clean = (handle_a or "").strip().lower().lstrip("@")
    b_clean = (handle_b or "").strip().lower().lstrip("@")
    if not a_clean or not b_clean:
        return False
    a_digits = "".join(ch for ch in a_clean if ch.isdigit())
    b_digits = "".join(ch for ch in b_clean if ch.isdigit())
    if len(a_digits) >= 7 and len(b_digits) >= 7:
        return a_digits[-10:] == b_digits[-10:]
    return a_clean == b_clean


def _should_deliver_sign_via_chrome_only(
    pending_tx: Dict[str, Any],
    merchant_rec: Optional[Dict[str, Any]],
    settings: Optional[Dict[str, Any]],
) -> bool:
    """
    Wake any open Chrome dashboard SSE stream for this merchant when they trigger a
    non-custodial Option 2 signing request, and return True only when we should
    suppress the redundant WhatsApp signing chat message in favor of the Chrome pop-up.
    """
    if not merchant_rec or not merchant_rec.get("id"):
        return False
    if solana_db._DB_PATH_OVERRIDE.get() is not None:
        return False
    if not _digits_tail_match(pending_tx.get("sender_handle"), merchant_rec.get("phone")):
        return False

    mid = int(merchant_rec["id"])
    cfg = settings or {}
    try:
        from routers import realtime
        import push_engine

        realtime.notify_merchant_stream(mid)
        if not cfg.get("enable_chrome_notifications", True):
            return False

        tx_id = str(pending_tx.get("id") or "")
        amt = float(pending_tx.get("amount_sol") or 0)
        kind = str(pending_tx.get("tx_type") or "SEND").upper()
        recip = str(pending_tx.get("recipient_handle") or pending_tx.get("recipient_pubkey") or "recipient")
        memo_part = f"{pending_tx['memo']} · " if pending_tx.get("memo") else ""
        title_txt = (
            f"Approve Bounty Escrow ({amt:g} SOL)"
            if kind == "BOUNTY_LOCK"
            else (f"Approve P2P Release ({amt:g} SOL)" if kind == "P2P_CONFIRM" else f"Approve Solana Transfer ({amt:g} SOL)")
        )
        push_engine.send_web_push_async(
            mid,
            {
                "kind": "pending_signature",
                "tx_id": tx_id,
                "title": title_txt,
                "body": f"{memo_part}To: {recip}. Tap to review and sign.",
                "url": f"/sign/{tx_id}" if tx_id else "/dashboard/transfers",
                "tag": f"hivepay-sign-{tx_id}" if tx_id else f"hivepay-sign-{mid}",
                "requireInteraction": True,
            },
        )
        if not cfg.get("prefer_chrome_over_whatsapp_sign", True):
            return False
        return bool(realtime.has_chrome_notification_listener(mid) or solana_db.has_push_subscriptions(mid))
    except Exception:
        return False


def _build_non_custodial_signing_reply(
    pending_tx: Dict[str, Any],
    unsigned_pkg: Dict[str, Any],
    title: str,
    extra_note: str = "",
) -> str:
    """Format a WhatsApp signing prompt for non-custodial (self-custody) transactions."""
    tx_id = pending_tx["id"]
    from_pk = pending_tx.get("sender_pubkey") or unsigned_pkg.get("sender_pubkey", "")
    to_pk = pending_tx.get("recipient_pubkey") or unsigned_pkg.get("recipient_pubkey", "")
    amount_sol = float(pending_tx.get("amount_sol") or unsigned_pkg.get("amount_sol") or 0.0)
    cluster = unsigned_pkg.get("cluster") or SOLANA_CLUSTER or "devnet"
    sign_url = f"{PUBLIC_BASE_URL}/sign/{tx_id}"
    solana_pay_url = pending_tx.get("solana_pay_url") or unsigned_pkg.get("solana_pay_url", "")
    unsigned_tx_b64 = pending_tx.get("unsigned_tx_b64") or unsigned_pkg.get("unsigned_tx_b64", "")

    lines = [
        "✍️ *Manual Wallet Approval Required (Self-Custody)*",
        f"📌 *{title}*",
        f"• *TX ID:* `{tx_id}`",
        f"• *From:* `{from_pk}`",
        f"• *To:* `{to_pk}`",
        f"• *Amount:* *{amount_sol:g} SOL*",
        f"• *Cluster:* `{cluster}`",
    ]
    if extra_note:
        lines.append(f"• *Note:* {extra_note}")
    lines.extend(
        [
            "",
            f"🌐 *Approve & Sign (QR / Phantom / Solflare):*\n{sign_url}",
            "",
            f"📱 *Direct Solana Pay Link:*\n{solana_pay_url}",
            "",
            f"📦 *Unsigned TX Payload (Base64):*\n`{unsigned_tx_b64}`",
            "",
            f"✅ *After signing, confirm on-chain by replying:*\n`!verify {tx_id}` _(or `!verify {tx_id} <tx_signature>`)_",
        ]
    )
    return "\n".join(lines)


def _handle_connect(
    sender_handle: str,
    args_text: str,
    merchant_id: Optional[int] = None,
) -> Dict[str, Optional[str]]:
    """Handle `!connect <pubkey> [confirm]` to link an external non-custodial Solana wallet."""
    _, settings = _resolve_active_merchant_context(merchant_id)
    if settings.get("allowed_wallet_modes") == "custodial_only":
        return {
            "reply_text": "🤖 This bot instance is configured for *Custodial wallets only*. Use `!wallet custodial`.",
            "voice_file": None,
        }
    norm_sender = _clean_handle(sender_handle)
    cleaned_args = (args_text or "").strip()

    if not cleaned_args:
        portal_url = _effective_web_portal_url()
        connect_link = f"{portal_url}/connect?phone={quote(norm_sender.lstrip('@'), safe='')}"
        return {
            "reply_text": (
                "🔐 *Connect External Wallet (Self-Custody or Pollar)*\n"
                f"🌐 *One-Tap Google / Email / Phantom Connect:*\n{connect_link}\n\n"
                "Or paste your address directly:\n"
                "Usage: `!connect <your_solana_public_address>`\n"
                "Example: `!connect 9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM`\n\n"
                "⛔ _Security Note: ONLY paste your public wallet address (32–44 Base58 characters). "
                "NEVER share a seed phrase or private key!_"
            ),
            "voice_file": None,
        }

    if _looks_like_secret_leak(cleaned_args) or _looks_like_base58_secret(cleaned_args):
        return {"reply_text": _SECRET_SECURITY_WARNING, "voice_file": None}

    tokens = cleaned_args.split()
    has_confirm = any(tok.lower().strip(",.") == "confirm" for tok in tokens)
    addr_text = " ".join(tok for tok in tokens if tok.lower().strip(",.") != "confirm")
    pubkey_tok = _extract_pubkey_from_text(addr_text)

    if not pubkey_tok:
        return {
            "reply_text": (
                "⚠️ *Invalid Solana Public Address*\n"
                "Please provide a valid 32–44 character Base58 Solana public address.\n"
                "Example: `!connect 9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM`"
            ),
            "voice_file": None,
        }

    existing_user = solana_db.get_user(norm_sender)
    if existing_user and existing_user.get("wallet_type") == "custodial" and not has_confirm:
        try:
            current_bal = solana_engine.get_balance(existing_user["pubkey"])
        except Exception as exc:
            logger.warning("Failed checking existing custodial balance for %s: %s", norm_sender, exc)
            current_bal = 0.0

        if current_bal > 0.001:
            return {
                "reply_text": (
                    f"⚠️ *Your Current Custodial Wallet Still Holds {current_bal:.4f} SOL!*\n"
                    f"• *Current Address:* `{existing_user['pubkey']}`\n"
                    f"• *New External Address:* `{pubkey_tok}`\n\n"
                    f"Switching replaces the active wallet for {norm_sender}. "
                    f"You can transfer your balance out first with:\n"
                    f"`!send {max(0.0, current_bal - 0.001):.4f} {pubkey_tok}`\n\n"
                    f"👉 To switch anyway, reply:\n"
                    f"`!connect {pubkey_tok} confirm`"
                ),
                "voice_file": None,
            }

    return _complete_non_custodial_linking(norm_sender, pubkey_tok, pending_command="")


def _handle_wallet(
    sender_handle: str,
    args_text: str,
    merchant_id: Optional[int] = None,
) -> Dict[str, Optional[str]]:
    """Handle `!wallet`, `!wallet custodial`, and `!wallet connect <addr>`."""
    norm_sender = _clean_handle(sender_handle)
    tokens = (args_text or "").strip().split()
    _, settings = _resolve_active_merchant_context(merchant_id)

    if not tokens:
        user = _sync_sender_from_supabase(norm_sender)
        if user is None:
            solana_db.set_onboarding_state(norm_sender, "CHOOSE_MODE", pending_command="")
            return {"reply_text": build_onboarding_menu(norm_sender, merchant_id=merchant_id), "voice_file": None}

        pubkey = user["pubkey"]
        try:
            balance_sol = solana_engine.get_balance(pubkey)
            balance_str = f"*{balance_sol:.4f} SOL*"
        except Exception as exc:
            logger.warning("Balance lookup failed in !wallet for %s: %s", pubkey, exc)
            balance_str = "_Unavailable (RPC busy)_"

        explorer_url = solana_engine.build_address_explorer_url(pubkey)
        pollar_rec = supabase_bridge.get_pollar_user(norm_sender)
        mode_label = (
            "⚡ Pollar Gasless Wallet"
            if pollar_rec
            else _wallet_mode_label(user.get("wallet_type", "custodial"))
        )

        extra_section = (
            CUSTODIAL_DISCLAIMER
            if user.get("wallet_type") == "custodial" and not pollar_rec
            else "🛡️ _Zero private keys stored. Outgoing transfers use Pollar gasless links / unsigned Solana Pay payloads._"
        )
        connect_link = _build_pollar_connect_url(user["handle"])
        allowed_modes = settings.get("allowed_wallet_modes", "both")
        switch_lines = ["🔄 *Switch Wallet Mode Anytime:*"]
        if allowed_modes != "non_custodial_only":
            switch_lines.append("• `!wallet custodial` — Create/use an encrypted bot-managed wallet")
        if allowed_modes != "custodial_only":
            switch_lines.append("• `!connect <your_pubkey>` — Link your own Phantom/Solflare public address")
        switch_lines.append(f"• *Pollar Web Portal (Google / Email / Phantom):* {connect_link}")
        reply_text = (
            f"💳 *Your Active Solana Wallet ({user['handle']})*\n"
            f"• *Mode:* {mode_label}\n"
            f"• *Address:* `{pubkey}`\n"
            f"• *Balance:* {balance_str}\n"
            f"🔎 *Explorer:* {explorer_url}\n\n"
            + "\n".join(switch_lines)
            + f"\n\n{extra_section}"
        )
        return {"reply_text": reply_text, "voice_file": None}

    sub = tokens[0].lower()
    if sub == "custodial":
        if settings.get("allowed_wallet_modes") == "non_custodial_only":
            return {
                "reply_text": "🔐 This bot instance enforces *Non-Custodial wallets only*. Use `!connect <your_pubkey>`.",
                "voice_file": None,
            }
        existing = solana_db.get_user(norm_sender)
        force_confirm = any(t.lower() in ("confirm", "regenerate", "yes") for t in tokens[1:])
        if existing is not None and existing.get("wallet_type") == "custodial" and not force_confirm:
            cur_bal = 0.0
            try:
                cur_bal = solana_engine.get_balance(existing["pubkey"])
            except Exception:
                pass
            return {
                "reply_text": (
                    f"⚠️ *You Already Have an Active Custodial Wallet*\n"
                    f"• *Address:* `{existing['pubkey']}`\n"
                    f"• *Balance:* *{cur_bal:.4f} SOL*\n\n"
                    f"Rotating your custodial keypair will replace this wallet. Please withdraw your funds first (`!withdraw all <phantom_address>`), or reply `!wallet custodial confirm` to generate a new keypair."
                ),
                "voice_file": None,
            }
        return _complete_custodial_onboarding(
            norm_sender,
            pending_command="",
            overwrite=force_confirm,
            attempt_drip=(existing is None) and bool(settings.get("enable_welcome_drip", True)),
            merchant_id=merchant_id,
        )

    if sub in ("connect", "external", "link"):
        return _handle_connect(norm_sender, " ".join(tokens[1:]).strip(), merchant_id=merchant_id)

    unknown_lines = ["⚠️ *Unknown `!wallet` option*", "• `!wallet` — View wallet address, balance & custody mode"]
    if settings.get("allowed_wallet_modes") != "non_custodial_only":
        unknown_lines.append("• `!wallet custodial` — Switch to auto-generated custodial wallet")
    if settings.get("allowed_wallet_modes") != "custodial_only":
        unknown_lines.append("• `!connect <your_pubkey>` — Link external Phantom/Solflare wallet")
    return {
        "reply_text": "\n".join(unknown_lines),
        "voice_file": None,
    }


def _handle_help(settings: Optional[Dict[str, Any]] = None) -> Dict[str, Optional[str]]:
    """Return the interactive WhatsApp command menu reflecting per-user active modules."""
    cfg = settings or _default_merchant_settings()
    bot_name = cfg.get("bot_display_name") or "HivePay"
    voice_tag = "On" if cfg.get("enable_voice_receipts") else "Off"
    ocr_tag = "On" if cfg.get("enable_receipt_ocr", True) else "Off"
    allowed_modes = cfg.get("allowed_wallet_modes", "both")

    lines = [
        f"⚡ *{bot_name} Solana Crypto Merchant & Escrow Bot* ⚡",
        "",
        "🔐 *WALLET & SELF-CUSTODY COMMANDS:*",
        "• *!wallet* — View your active wallet address, balance & custody mode.",
    ]
    if allowed_modes != "non_custodial_only":
        lines.append("• *!wallet custodial* — Switch to an encrypted bot-managed wallet.")
    if allowed_modes != "custodial_only":
        lines.append("• *!connect <pubkey>* — Connect your external Phantom/Solflare address.")
    lines.extend(
        [
            "• *!verify [tx_id] [sig]* — Verify a signed self-custody transaction on-chain.",
            "• *!balance* — View your wallet address, mode, and live SOL balance.",
            "• *!deposit [faucet]* — View your deposit address/QR, buy via Paystack/OPay (`!buy`), or get Devnet SOL.",
            "• *!withdraw <amount|all> <phantom_address>* — Withdraw SOL from your bot wallet to Phantom anytime.",
            "",
        ]
    )

    if cfg.get("enable_paystack_sales", True):
        lines.extend(
            [
                "🛍️ *BUYER COMMANDS (Paystack SOL Sales):*",
                "• *!buy <amount_sol>* — Buy SOL with Naira (e.g. `!buy 0.1`)",
                "• *!paid [reference]* — Verify your payment & receive SOL on-chain!",
                "• *!stock* — Check available SOL liquidity & current Naira rate.",
                "",
            ]
        )

    lines.extend(
        [
            "💸 *TRANSFERS & P2P:*",
            "• *!send <amount> <@user|pubkey>* — Send SOL to any handle or address.",
        ]
    )
    if cfg.get("enable_p2p_requests", True):
        lines.extend(
            [
                "• *!orders* — View pending P2P customer buy requests.",
                "• *!confirm <request_id>* — Release SOL for a P2P buy request.",
            ]
        )

    if cfg.get("enable_bounties", True):
        lines.extend(
            [
                "",
                "🎯 *ESCROW BOUNTIES:*",
                "• *!bounty <amount> <task>* — Lock SOL in an on-chain escrow bounty.",
                "• *!done <bounty_id> <@winner>* — Release escrow bounty to winner.",
                "• *!bounties* — View open escrow bounties.",
            ]
        )

    lines.extend(
        [
            "",
            f"⚙️ *Active Options:* Voice Receipts `{voice_tag}` • Receipt OCR `{ocr_tag}`",
            "🔊 _Powered by Solana Devnet & Paystack_",
        ]
    )
    return {"reply_text": "\n".join(lines), "voice_file": None}


def _handle_balance(
    sender_handle: str,
    settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[str]]:
    """Handle the !balance command."""
    user, banner = _ensure_sender_wallet(sender_handle, settings=settings)
    pubkey = user["pubkey"]
    balance_sol = solana_engine.get_balance(pubkey)
    explorer_url = solana_engine.build_address_explorer_url(pubkey)
    mode_label = _wallet_mode_label(user.get("wallet_type", "custodial"))

    reply_text = (
        f"{banner}"
        f"💳 *Solana Wallet ({user['handle']})*\n"
        f"• *Mode:* {mode_label}\n"
        f"• *Address:* `{pubkey}`\n"
        f"• *Balance:* *{balance_sol:.4f} SOL*\n"
        f"🔎 *Explorer:* {explorer_url}"
    )

    spoken_summary = f"Your balance is {balance_sol:g} Solana."
    voice_path = _maybe_generate_voice(spoken_summary, "balance", settings=settings)

    return {"reply_text": reply_text, "voice_file": voice_path}


def _handle_deposit(
    sender_handle: str,
    args_text: str,
    settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[str]]:
    """Handle `!deposit` / `!fund` (shows wallet address, Paystack Naira top-up, and Devnet faucet)."""
    user, banner = _ensure_sender_wallet(sender_handle, settings=settings)
    pubkey = user["pubkey"]
    mode_label = _wallet_mode_label(user.get("wallet_type", "custodial"))
    arg = (args_text or "").strip().lower()
    cluster = (os.getenv("SOLANA_CLUSTER", SOLANA_CLUSTER) or "devnet").strip().lower()

    if arg in ("faucet", "airdrop", "drip"):
        if cluster == "mainnet-beta":
            return {
                "reply_text": (
                    f"{banner}"
                    f"⚠️ *Devnet Faucet Unavailable on Mainnet*\n"
                    f"Deposit SOL directly to `{pubkey}` or reply `!buy 0.1` to top up with Naira."
                ),
                "voice_file": None,
            }
        now_m = time.monotonic()
        last_drip = _WHATSAPP_FAUCET_COOLDOWNS.get(pubkey, 0.0)
        if now_m - last_drip < 120.0:
            wait_s = max(1, int(round(120.0 - (now_m - last_drip))))
            return {
                "reply_text": (
                    f"{banner}"
                    f"⏳ *Faucet Cooldown Active:* Please wait *{wait_s}s* before requesting another Devnet airdrop for `{pubkey}`."
                ),
                "voice_file": None,
            }
        _WHATSAPP_FAUCET_COOLDOWNS[pubkey] = now_m
        drip_res = solana_engine.request_airdrop_or_drip(pubkey, drip_sol=DEFAULT_WELCOME_DRIP_SOL)
        new_bal = solana_engine.get_balance(pubkey)
        reply_text = (
            f"{banner}"
            f"💧 *Devnet Top-Up Confirmed!*\n"
            f"• *Credited:* *{drip_res['amount_sol']:g} SOL* ({drip_res.get('method', 'faucet')})\n"
            f"• *Wallet:* `{pubkey}`\n"
            f"• *New Balance:* *{new_bal:.4f} SOL*\n"
            f"🔗 *TX Receipt:* {drip_res['explorer_url']}"
        )
        return {"reply_text": reply_text, "voice_file": None}

    bal_text = "---"
    try:
        bal_text = f"{solana_engine.get_balance(pubkey):.4f} SOL"
    except Exception:
        pass
    explorer_url = solana_engine.build_address_explorer_url(pubkey)
    faucet_line = (
        f"\n3️⃣ *Free Devnet Test SOL:*\n"
        f"   • Reply `!deposit faucet` to credit *0.5 Devnet SOL* immediately."
        if cluster != "mainnet-beta"
        else ""
    )

    reply_text = (
        f"{banner}"
        f"💰 *Add Funds / Deposit to Your Wallet ({mode_label})*\n"
        f"• *Your Address:* `{pubkey}`\n"
        f"• *Current Balance:* *{bal_text}*\n\n"
        f"1️⃣ *Transfer from Phantom / Any Exchange:*\n"
        f"   • Send SOL or Devnet USDC directly to `{pubkey}` anytime.\n"
        f"   • Wallet link: `solana:{pubkey}`\n\n"
        f"2️⃣ *Instant Naira Top-Up (OPay / Bank / Card via Paystack):*\n"
        f"   • Reply `!buy <amount>` _(e.g. `!buy 0.1`)_ to pay with OPay or card and receive SOL instantly."
        f"{faucet_line}\n\n"
        f"🔎 *Explorer:* {explorer_url}"
    )
    return {"reply_text": reply_text, "voice_file": None}


def _handle_withdraw(
    sender_handle: str,
    args_text: str,
    settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[str]]:
    """Handle `!withdraw <amount|all> <phantom_address>` to cash out to an external wallet anytime."""
    user, banner = _ensure_sender_wallet(sender_handle, settings=settings)
    pubkey = user["pubkey"]
    mode_label = _wallet_mode_label(user.get("wallet_type", "custodial"))
    tokens = (args_text or "").strip().split()

    if len(tokens) < 2:
        bal_line = ""
        try:
            bal_line = f"\n• *Available Balance:* *{solana_engine.get_balance(pubkey):.4f} SOL*"
        except Exception:
            pass
        return {
            "reply_text": (
                f"{banner}"
                f"📤 *Withdraw SOL to Phantom / External Wallet*\n"
                f"• *Active Wallet:* `{pubkey}` ({mode_label}){bal_line}\n\n"
                f"*Usage:*\n"
                f"• `!withdraw 0.25 <phantom_address>` — Withdraw exact SOL\n"
                f"• `!withdraw all <phantom_address>` — Sweep full balance (minus 0.000005 SOL fee)\n\n"
                f"🔐 _You can withdraw to any Solana public address anytime._"
            ),
            "voice_file": None,
        }

    first_tok = tokens[0].strip().lower()
    withdraw_all = first_tok in ("all", "max", "everything")
    amount_sol: Optional[float] = None
    if not withdraw_all:
        amount_sol = _parse_positive_amount(tokens[0])
        if amount_sol is None:
            return {
                "reply_text": (
                    f"{banner}"
                    f"⚠️ *Invalid Withdraw Amount:* `{tokens[0]}`\n"
                    f"Use a positive amount or `all` (e.g. `!withdraw 0.2 <phantom_address>` or `!withdraw all <phantom_address>`)."
                ),
                "voice_file": None,
            }

    idx = 1
    if idx < len(tokens) and tokens[idx].lower() == "sol":
        idx += 1
    if idx < len(tokens) and tokens[idx].lower() == "to":
        idx += 1

    raw_dest = " ".join(tokens[idx:]).strip()
    dest_pubkey = raw_dest.strip(" \t\n\r`\"'.,;:!?()[]{}")

    if _looks_like_secret_leak(raw_dest) or _looks_like_base58_secret(dest_pubkey):
        return {"reply_text": _SECRET_SECURITY_WARNING, "voice_file": None}

    if not solana_engine.is_valid_pubkey(dest_pubkey):
        return {
            "reply_text": (
                f"{banner}"
                f"⚠️ *Invalid Destination Solana Address:* `{dest_pubkey}`\n"
                f"Please paste a valid 32–44 character Phantom/Solflare public address."
            ),
            "voice_file": None,
        }

    if dest_pubkey == pubkey:
        return {
            "reply_text": f"{banner}⚠️ Destination address cannot be the same as your active wallet address.",
            "voice_file": None,
        }

    if user.get("wallet_type") == "non_custodial" or user.get("keypair") is None:
        portal_url = _effective_web_portal_url()
        extra_pay = ""
        if not withdraw_all and amount_sol is not None:
            pollar_tx = supabase_bridge.create_pollar_transaction(
                sender_phone=user["handle"],
                recipient_address=dest_pubkey,
                amount=amount_sol,
                token="SOL",
                tx_type="SEND",
                memo=f"Self-custody transfer {amount_sol:g} SOL to {dest_pubkey[:8]}",
            )
            extra_pay = (
                f"\n\n🌐 *Or tap here if using Pollar Web Wallet:*\n"
                f"{portal_url}/pay/{pollar_tx['id']}"
            )
        return {
            "reply_text": (
                f"{banner}"
                f"🔐 *You Are in Non-Custodial Mode*\n"
                f"We do *not* hold your private key—your funds already sit inside your own wallet (`{pubkey}`). "
                f"Open Phantom/Solflare directly to transfer anytime.{extra_pay}"
            ),
            "voice_file": None,
        }

    if withdraw_all:
        tx_res = solana_engine.sweep_sol(user["keypair"], dest_pubkey)
    else:
        tx_res = solana_engine.send_sol(user["keypair"], dest_pubkey, float(amount_sol))

    remaining = solana_engine.get_balance(pubkey)
    sent_amt = float(tx_res["amount_sol"])
    sent_str = f"{sent_amt:.6f}".rstrip("0").rstrip(".")
    reply_text = (
        f"{banner}"
        f"✅ *Withdrawal Confirmed to External Wallet!*\n"
        f"• *Sent:* *{sent_str} SOL*\n"
        f"• *Destination:* `{dest_pubkey}`\n"
        f"• *Remaining Bot Balance:* {remaining:.4f} SOL\n"
        f"🔗 *TX Receipt:* {tx_res['explorer_url']}"
    )
    spoken_summary = f"Withdrawal confirmed! {sent_str} Solana sent to your external wallet."
    voice_path = _maybe_generate_voice(spoken_summary, "withdraw", settings=settings)
    return {"reply_text": reply_text, "voice_file": voice_path}


def _handle_send(
    sender_handle: str,
    args_text: str,
    settings: Optional[Dict[str, Any]] = None,
    force_pollar: bool = False,
    default_token: str = "SOL",
    merchant_rec: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[str]]:
    """
    Handle `!send <amount> [SOL|USDC] [to] <@recipient|pubkey>` (and `!pollar` / `!usdc`).
    Supports custodial SOL sends, non-custodial Solana Pay payloads, and gasless Pollar checkouts via Supabase.
    """
    tokens = args_text.split()
    if len(tokens) < 2:
        return {
            "reply_text": (
                "⚠️ *Invalid Syntax for !send*\n"
                "Usage: `!send <amount> [SOL|USDC] <@recipient|solana_address>`\n"
                "Examples:\n"
                "• `!send 0.1 @francis`\n"
                "• `!send 5 USDC @francis`\n"
                "• `!pollar 0.1 @francis`"
            ),
            "voice_file": None,
        }

    amount_sol = _parse_positive_amount(tokens[0])
    if amount_sol is None:
        return {
            "reply_text": (
                f"⚠️ *Invalid Amount:* `{tokens[0]}`\n"
                "Please enter a positive amount (e.g., `!send 0.1 @francis` or `!send 5 USDC @francis`)."
            ),
            "voice_file": None,
        }

    idx = 1
    token_name = default_token.upper() if default_token.upper() in ("SOL", "USDC") else "SOL"
    if idx < len(tokens) and tokens[idx].upper() in ("SOL", "USDC"):
        token_name = tokens[idx].upper()
        idx += 1

    if idx < len(tokens) and tokens[idx].lower() == "to":
        idx += 1

    raw_recipient = " ".join(tokens[idx:]).strip()
    if not raw_recipient:
        return {
            "reply_text": "⚠️ Please specify a `@recipient` handle or Solana public address.",
            "voice_file": None,
        }

    candidate_pubkey = raw_recipient.strip(" \t\n\r`\"'.,;:!?()[]{}")
    is_direct_pubkey = solana_engine.is_valid_pubkey(candidate_pubkey)

    sender_user, banner = _ensure_sender_wallet(sender_handle, settings=settings)

    if is_direct_pubkey:
        recipient_pubkey = candidate_pubkey
        recipient_handle = candidate_pubkey
        recipient_display = f"`{recipient_pubkey[:8]}...`"
        if recipient_pubkey == sender_user["pubkey"]:
            return {
                "reply_text": "⚠️ You cannot send SOL to your own wallet address.",
                "voice_file": None,
            }
    else:
        recipient_handle = _clean_handle(raw_recipient)
        if not recipient_handle or len(recipient_handle) < 2:
            return {
                "reply_text": (
                    "⚠️ Please specify a valid `@recipient` handle or Solana public address "
                    "(e.g., `!send 0.1 @francis`)."
                ),
                "voice_file": None,
            }
        if sender_user["handle"] == recipient_handle:
            return {
                "reply_text": "⚠️ You cannot send SOL to yourself.",
                "voice_file": None,
            }
        pollar_recip = supabase_bridge.get_pollar_user(recipient_handle)
        if pollar_recip and pollar_recip.get("solana_address"):
            recipient_pubkey = pollar_recip["solana_address"]
            recipient_handle = pollar_recip.get("whatsapp_number") or recipient_handle
        else:
            recipient_user = solana_db.get_user(recipient_handle) or solana_db.get_or_create_user(recipient_handle)
            recipient_pubkey = recipient_user["pubkey"]
            recipient_handle = recipient_user["handle"]
        recipient_display = f"{recipient_handle} (`{recipient_pubkey[:8]}...`)"
        if recipient_pubkey == sender_user["pubkey"]:
            return {
                "reply_text": "⚠️ You cannot send SOL to your own wallet address.",
                "voice_file": None,
            }

    sender_pollar = supabase_bridge.get_pollar_user(sender_user["handle"])
    portal_url = _effective_web_portal_url()

    # Route Pollar-linked users, explicit !pollar/!usdc, or USDC transfers through Supabase + Pollar checkout
    eff_mid = int(merchant_rec["id"]) if merchant_rec and merchant_rec.get("id") else None
    if force_pollar or token_name == "USDC" or sender_pollar is not None:
        pollar_tx = supabase_bridge.create_pollar_transaction(
            sender_phone=sender_user["handle"],
            recipient_address=recipient_pubkey,
            recipient_phone=None if is_direct_pubkey else recipient_handle,
            amount=amount_sol,
            token=token_name,
            tx_type="SEND",
            memo=f"Send {amount_sol:g} {token_name} to {recipient_handle}",
            merchant_id=eff_mid,
        )
        pay_link = f"{portal_url}/pay/{pollar_tx['id']}"
        connect_tip = ""
        if sender_pollar is None:
            connect_tip = f"\n🔗 *First time?* Connect your wallet first: {_build_pollar_connect_url(sender_user['handle'])}"

        reply_text = (
            f"{banner}"
            f"⚡ *Gasless Pollar Payment Ready ({amount_sol:g} {token_name})*\n"
            f"• *To:* {recipient_display}\n"
            f"• *Destination:* `{recipient_pubkey}`\n"
            f"• *Token:* `{token_name}` _(Solana Devnet — Sponsored Gas)_\n"
            f"• *Checkout ID:* `{pollar_tx['id']}`\n\n"
            f"💳 *Tap to Approve & Pay (Google / Email / Phantom):*\n"
            f"{pay_link}"
            f"{connect_tip}\n\n"
            f"🔊 _You will automatically receive a WhatsApp + ElevenLabs voice receipt once confirmed!_"
        )
        return {"reply_text": reply_text, "voice_file": None}

    if sender_user.get("wallet_type") == "non_custodial" or sender_user.get("keypair") is None:
        unsigned_pkg = solana_engine.build_unsigned_transfer(
            sender_pubkey_str=sender_user["pubkey"],
            recipient_pubkey_str=recipient_pubkey,
            amount_sol=amount_sol,
            memo=f"Send {amount_sol:g} SOL to {recipient_handle}",
        )
        pending_tx = solana_db.create_pending_transaction(
            sender_handle=sender_user["handle"],
            sender_pubkey=sender_user["pubkey"],
            recipient_handle=recipient_handle,
            recipient_pubkey=recipient_pubkey,
            amount_sol=amount_sol,
            tx_type="SEND",
            unsigned_tx_b64=unsigned_pkg["unsigned_tx_b64"],
            solana_pay_url=unsigned_pkg["solana_pay_url"],
            reference_pubkey=unsigned_pkg["reference_pubkey"],
            memo=f"Send {amount_sol:g} SOL",
            metadata={"recipient_display": recipient_display},
        )
        pollar_tx = supabase_bridge.create_pollar_transaction(
            sender_phone=sender_user["handle"],
            recipient_address=recipient_pubkey,
            recipient_phone=None if is_direct_pubkey else recipient_handle,
            amount=amount_sol,
            token="SOL",
            tx_type="SEND",
            reference_id=pending_tx["id"],
            memo=f"Send {amount_sol:g} SOL to {recipient_handle}",
            merchant_id=eff_mid,
        )
        if _should_deliver_sign_via_chrome_only(pending_tx, merchant_rec, settings):
            return {
                "reply_text": None,
                "voice_file": None,
                "chrome_notified": True,
                "pending_tx_id": pending_tx["id"],
            }
        reply_text = banner + _build_non_custodial_signing_reply(
            pending_tx=pending_tx,
            unsigned_pkg=unsigned_pkg,
            title=f"Send {amount_sol:g} SOL to {recipient_display}",
            extra_note=f"Gasless Pollar link: {portal_url}/pay/{pollar_tx['id']}",
        )
        return {"reply_text": reply_text, "voice_file": None}

    tx_res = solana_engine.send_sol(
        sender_keypair=sender_user["keypair"],
        recipient_pubkey_str=recipient_pubkey,
        amount_sol=amount_sol,
    )

    new_balance = solana_engine.get_balance(sender_user["pubkey"])

    reply_text = (
        f"{banner}"
        f"✅ *Transfer Confirmed on Solana Devnet!*\n"
        f"• *From:* {sender_user['handle']}\n"
        f"• *To:* {recipient_display}\n"
        f"• *Amount:* *{amount_sol:g} SOL*\n"
        f"• *Remaining Balance:* {new_balance:.4f} SOL\n"
        f"🔗 *TX Receipt:* {tx_res['explorer_url']}"
    )

    spoken_summary = (
        f"Transfer confirmed! {sender_user['handle']} sent {amount_sol:g} SOL "
        f"to {recipient_handle}."
    )
    voice_path = _maybe_generate_voice(spoken_summary, "send", settings=settings)

    return {"reply_text": reply_text, "voice_file": voice_path}


def _handle_bounty(
    sender_handle: str,
    args_text: str,
    settings: Optional[Dict[str, Any]] = None,
    merchant_rec: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[str]]:
    """Handle `!bounty <amount> <task description>` (supports custodial and non-custodial creators)."""
    if settings is not None and not settings.get("enable_bounties", True):
        return {
            "reply_text": "⛔ *Escrow Bounties Disabled*\nThe shop owner has turned off `!bounty` in dashboard settings.",
            "voice_file": None,
        }
    tokens = args_text.split(maxsplit=1)
    if len(tokens) < 2:
        return {
            "reply_text": (
                "⚠️ *Invalid Syntax for !bounty*\n"
                "Usage: `!bounty <amount> <task description>`\n"
                "Example: `!bounty 0.2 Bring a laptop charger to The Block Hive`"
            ),
            "voice_file": None,
        }

    amount_sol = _parse_positive_amount(tokens[0])
    if amount_sol is None:
        return {
            "reply_text": (
                f"⚠️ *Invalid Bounty Amount:* `{tokens[0]}`\n"
                "Please enter a positive number of SOL (e.g., `!bounty 0.2 Fix CSS bug`)."
            ),
            "voice_file": None,
        }

    if amount_sol < MIN_BOUNTY_SOL:
        return {
            "reply_text": (
                f"⚠️ Minimum bounty amount is *{MIN_BOUNTY_SOL} SOL* so the temporary "
                "escrow account remains rent-exempt on Solana."
            ),
            "voice_file": None,
        }

    task_description = tokens[1].strip()
    if not task_description:
        return {
            "reply_text": "⚠️ Please include a task description for the bounty.",
            "voice_file": None,
        }

    creator_user, banner = _ensure_sender_wallet(sender_handle, settings=settings)
    escrow_kp = Keypair()
    escrow_pubkey = str(escrow_kp.pubkey())

    if creator_user.get("wallet_type") == "non_custodial" or creator_user.get("keypair") is None:
        enc_secret = solana_db._encrypt_secret(solana_db._serialize_keypair(escrow_kp))
        unsigned_pkg = solana_engine.build_unsigned_transfer(
            sender_pubkey_str=creator_user["pubkey"],
            recipient_pubkey_str=escrow_pubkey,
            amount_sol=amount_sol,
            memo=f"Bounty Escrow: {task_description[:60]}",
        )
        pending_tx = solana_db.create_pending_transaction(
            sender_handle=creator_user["handle"],
            sender_pubkey=creator_user["pubkey"],
            recipient_handle="@escrow",
            recipient_pubkey=escrow_pubkey,
            amount_sol=amount_sol,
            tx_type="BOUNTY_LOCK",
            unsigned_tx_b64=unsigned_pkg["unsigned_tx_b64"],
            solana_pay_url=unsigned_pkg["solana_pay_url"],
            reference_pubkey=unsigned_pkg["reference_pubkey"],
            memo=f"Bounty Escrow: {task_description[:60]}",
            metadata={
                "task_description": task_description,
                "escrow_pubkey": escrow_pubkey,
                "escrow_secret_enc": enc_secret,
                "merchant_id": int(merchant_rec["id"]) if merchant_rec and merchant_rec.get("id") else None,
            },
        )
        if _should_deliver_sign_via_chrome_only(pending_tx, merchant_rec, settings):
            return {
                "reply_text": None,
                "voice_file": None,
                "chrome_notified": True,
                "pending_tx_id": pending_tx["id"],
            }
        reply_text = banner + _build_non_custodial_signing_reply(
            pending_tx=pending_tx,
            unsigned_pkg=unsigned_pkg,
            title=f"Lock Bounty Escrow ({amount_sol:g} SOL)",
            extra_note=f"Task: {task_description} (Escrow: `{escrow_pubkey}`)",
        )
        return {"reply_text": reply_text, "voice_file": None}

    # 1. Custodial creator: lock funds directly from server-managed Keypair
    lock_tx = solana_engine.fund_escrow(
        creator_keypair=creator_user["keypair"],
        escrow_keypair=escrow_kp,
        amount_sol=amount_sol,
    )

    # 2. Record OPEN bounty in SQLite with the confirmed lock TX signature
    bounty_record = solana_db.create_bounty(
        creator_handle=creator_user["handle"],
        amount_sol=amount_sol,
        task_description=task_description,
        escrow_kp=escrow_kp,
        lock_tx_sig=lock_tx["signature"],
        merchant_id=int(merchant_rec["id"]) if merchant_rec and merchant_rec.get("id") else None,
    )
    bounty_id = bounty_record["id"]

    reply_text = (
        f"{banner}"
        f"🎯 *Bounty #{bounty_id} Locked in Escrow!*\n"
        f"• *Creator:* {creator_user['handle']}\n"
        f"• *Reward:* *{amount_sol:g} SOL*\n"
        f"• *Task:* {task_description}\n"
        f"• *Escrow Wallet:* `{bounty_record['escrow_pubkey']}`\n"
        f"🔗 *Escrow Proof:* {lock_tx['explorer_url']}\n\n"
        f"💡 _When completed, {creator_user['handle']} can release payment by replying:_\n"
        f"`!done {bounty_id} @winner`"
    )

    spoken_summary = (
        f"Bounty #{bounty_id} is now open! {amount_sol:g} SOL has been locked in escrow "
        f"by {creator_user['handle']} for: {task_description}."
    )
    voice_path = _maybe_generate_voice(spoken_summary, f"bounty_{bounty_id}", settings=settings)

    return {"reply_text": reply_text, "voice_file": voice_path}


def _handle_done(
    sender_handle: str,
    args_text: str,
    settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[str]]:
    """Handle `!done <bounty_id> <@winner>`."""
    if settings is not None and not settings.get("enable_bounties", True):
        return {
            "reply_text": "⛔ *Escrow Bounties Disabled*\nThe shop owner has turned off `!done` in dashboard settings.",
            "voice_file": None,
        }
    tokens = args_text.split(maxsplit=1)
    if len(tokens) < 2:
        return {
            "reply_text": (
                "⚠️ *Invalid Syntax for !done*\n"
                "Usage: `!done <bounty_id> <@winner>`\n"
                "Example: `!done 1 @helper`"
            ),
            "voice_file": None,
        }

    bounty_id = _parse_bounty_id(tokens[0])
    if bounty_id is None:
        return {
            "reply_text": (
                f"⚠️ *Invalid Bounty ID:* `{tokens[0]}`\n"
                "Use the bounty number shown when it was created (e.g., `!done 1 @helper`)."
            ),
            "voice_file": None,
        }

    winner_handle = _clean_handle(tokens[1])
    if not winner_handle or len(winner_handle) < 2:
        return {
            "reply_text": "⚠️ Please specify the `@winner` handle to receive the bounty payout.",
            "voice_file": None,
        }

    bounty = solana_db.get_bounty(bounty_id)
    if bounty is None:
        return {
            "reply_text": f"⚠️ Bounty *#{bounty_id}* does not exist. Type `!bounties` to see open tasks.",
            "voice_file": None,
        }

    if bounty["status"] != "OPEN":
        return {
            "reply_text": (
                f"⚠️ Bounty *#{bounty_id}* is already *{bounty['status']}* "
                f"(winner: {bounty['winner_handle'] or 'N/A'})."
            ),
            "voice_file": None,
        }

    if bounty["creator_handle"] != sender_handle:
        return {
            "reply_text": (
                f"⛔ *Permission Denied:* Only the bounty creator ({bounty['creator_handle']}) "
                f"can release funds for Bounty #{bounty_id}."
            ),
            "voice_file": None,
        }

    # Ensure winner has a mapped Solana wallet
    winner_user = solana_db.get_or_create_user(winner_handle)

    claimed = solana_db.claim_bounty_for_release(bounty_id, sender_handle)
    if claimed is None:
        return {
            "reply_text": f"⚠️ Bounty *#{bounty_id}* is already being released or has been paid.",
            "voice_file": None,
        }

    try:
        # 1. Drain escrow wallet to winner on Solana Devnet (minus network gas fee)
        release_tx = solana_engine.release_escrow(
            escrow_keypair=claimed["escrow_keypair"],
            winner_pubkey_str=winner_user["pubkey"],
        )
        payout_sol = release_tx["amount_sol"]

        # 2. Mark bounty PAID in SQLite
        solana_db.resolve_bounty(
            bounty_id=bounty_id,
            winner_handle=winner_user["handle"],
            release_tx_sig=release_tx["signature"],
            status="PAID",
        )
    except Exception:
        solana_db.release_bounty_claim(bounty_id)
        raise

    reply_text = (
        f"🏆 *Bounty #{bounty_id} Completed & Paid!*\n"
        f"• *Task:* {bounty['task_description']}\n"
        f"• *Approved By:* {sender_handle}\n"
        f"• *Winner:* {winner_user['handle']} (`{winner_user['pubkey'][:8]}...`)\n"
        f"• *Payout Released:* *{payout_sol:.5f} SOL* _(net of gas)_\n"
        f"🔗 *Payout Receipt:* {release_tx['explorer_url']}"
    )

    spoken_summary = (
        f"Bounty #{bounty_id} confirmed! {bounty['amount_sol']:g} SOL released to {winner_user['handle']}."
    )
    voice_path = _maybe_generate_voice(spoken_summary, f"done_{bounty_id}", settings=settings)

    return {"reply_text": reply_text, "voice_file": voice_path}


def _handle_bounties(
    settings: Optional[Dict[str, Any]] = None,
    merchant_rec: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[str]]:
    """Handle `!bounties` to list OPEN group bounties for the active shop."""
    if settings is not None and not settings.get("enable_bounties", True):
        return {
            "reply_text": "⛔ *Escrow Bounties Disabled*\nThe shop owner has turned off `!bounties` in dashboard settings.",
            "voice_file": None,
        }
    eff_mid = int(merchant_rec["id"]) if merchant_rec and merchant_rec.get("id") else None
    open_bounties = solana_db.list_open_bounties(merchant_id=eff_mid)
    if not open_bounties:
        return {
            "reply_text": (
                "📭 *No Open Bounties Right Now*\n"
                "Create one anytime with:\n"
                "`!bounty <amount> <task description>`"
            ),
            "voice_file": None,
        }

    lines = [f"📋 *Active Group Bounties ({len(open_bounties)} Open)*\n"]
    display_bounties = open_bounties[:10]
    for b in display_bounties:
        lines.append(
            f"🔹 *#{b['id']}* — *{b['amount_sol']:g} SOL* (by {b['creator_handle']})\n"
            f"   📝 _{b['task_description']}_\n"
            f"   🔓 Claim: `{b['creator_handle']}` replies `!done {b['id']} @winner`"
        )

    if len(open_bounties) > 10:
        lines.append(
            f"\n_ℹ️ Showing 10 of {len(open_bounties)} open bounties. Release winners with `!done <id> @winner`._"
        )

    return {"reply_text": "\n\n".join(lines), "voice_file": None}


def _get_available_merchant_inventory(merchant_rec: Optional[Dict[str, Any]] = None) -> float:
    """Check max SOL liquidity across Master Treasury and registered Merchant wallet."""
    treasury_balance = 0.0
    merchant_balance = 0.0

    try:
        master_kp = solana_engine._load_master_keypair()
        treasury_balance = solana_engine.get_balance(str(master_kp.pubkey()))
    except Exception as exc:
        logger.warning("Treasury balance check warning: %s", exc)

    try:
        merchant_pubkey = (merchant_rec or {}).get("wallet") if merchant_rec else None
        if not merchant_pubkey:
            merchant_acc = solana_db.get_merchant_account(MERCHANT_EMAIL)
            merchant_pubkey = (merchant_acc.get("merchant") or {}).get("wallet") if merchant_acc else None
        if merchant_pubkey:
            merchant_balance = solana_engine.get_balance(merchant_pubkey)
    except Exception as exc:
        logger.warning("Merchant wallet balance check warning: %s", exc)

    return max(treasury_balance, merchant_balance)


def _handle_buy_or_request(
    sender_handle: str,
    raw_text: str,
    merchant_rec: Optional[Dict[str, Any]] = None,
    settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[str]]:
    """
    Handle buy queries from a buyer:
    1. Automated Merchant Mode (Default): `!buy <amount>` (e.g. `!buy 0.1` or `i want to buy 0.2 sol`)
       Generates a secure Paystack checkout link in Naira, records an atomic order in SQLite,
       and instructs the buyer to reply `!paid` once transferred.
    2. Peer Request Mode: `!buy <amount> <@seller>` (e.g. `!buy 100 @daniyung`)
       Creates a P2P escrow request that the seller confirms with `!confirm <id>`.
    """
    text = (raw_text or "").strip()

    non_sol_buy_tok = re.search(r"(?i)\b\d+(?:\.\d+)?\s*(usdc|usdt|btc|eth|bnb|matic)\b", text)
    if non_sol_buy_tok:
        tok_name = non_sol_buy_tok.group(1).upper()
        return {
            "reply_text": (
                f"ℹ️ *SOL Checkout Only:* `!buy` currently sells *SOL* via Naira/Paystack, not *{tok_name}*.\n"
                "• To send Devnet USDC, use `!usdc <amount> <@user>` (e.g. `!usdc 5 @friend`)."
            ),
            "voice_file": None,
        }

    # Pattern 1: Natural regex "i want to buy 100 sol from @user"
    match = re.search(
        r"(?i)(?:i want to buy|buy|request)\s+(\d+(?:\.\d+)?)\s*(?:sol)?\s*(?:from\s+)?(@\w+)?(?:\s+(.*))?$",
        text,
    )
    amount_sol = None
    seller_raw = ""
    note = ""

    if match:
        amount_sol = _parse_positive_amount(match.group(1))
        seller_raw = match.group(2) or ""
        note = (match.group(3) or "").strip()

    # Pattern 2: Tokens fallback "!buy <amount> [@seller] [note...]"
    if amount_sol is None:
        tokens = text.split()
        if len(tokens) >= 1:
            amount_sol = _parse_positive_amount(tokens[0])
            if len(tokens) >= 2:
                if tokens[1].lower() == "from" and len(tokens) >= 3:
                    seller_raw = tokens[2]
                    note = " ".join(tokens[3:]).strip()
                elif tokens[1].startswith("@"):
                    seller_raw = tokens[1]
                    note = " ".join(tokens[2:]).strip()
                elif tokens[1].lower() != "sol":
                    seller_raw = tokens[1]
                    note = " ".join(tokens[2:]).strip()

    if amount_sol is None:
        return {
            "reply_text": (
                "⚠️ *Invalid Amount for Buy Request*\n"
                "Please specify a positive SOL amount.\n"
                "• *Automated Merchant:* `!buy 0.1`  _(generates Paystack checkout link)_\n"
                "• *P2P Peer Request:* `!buy 0.1 @seller`"
            ),
            "voice_file": None,
        }

    if amount_sol > 1000.0:
        return {
            "reply_text": "⚠️ *Order Limit Exceeded*\nMaximum single order size is *1,000 SOL*.",
            "voice_file": None,
        }

    buyer_user, banner = _ensure_sender_wallet(sender_handle, settings=settings)
    buyer_handle = buyer_user["handle"]
    buyer_mode_label = _wallet_mode_label(buyer_user.get("wallet_type", "custodial"))

    # ------------------------------------------------------------------
    # MODE A: Automated Crypto Merchant via Paystack / Manual Lock (No @seller specified)
    # ------------------------------------------------------------------
    seller_handle = _clean_handle(seller_raw)
    if not seller_handle or len(seller_handle) < 2 or seller_handle == "@sol":
        if settings is not None and not settings.get("enable_paystack_sales", True):
            return {
                "reply_text": "⛔ *Automated Paystack SOL Sales Paused*\nThe merchant has turned off Paystack checkout in dashboard settings.",
                "voice_file": None,
            }
        rate = float(settings.get("sol_naira_rate", DEFAULT_SOL_NAIRA_RATE)) if settings else float(
            os.getenv("SOL_NAIRA_RATE", str(DEFAULT_SOL_NAIRA_RATE)).strip()
        )
        amount_naira = round(amount_sol * rate, 2)

        total_inventory = _get_available_merchant_inventory(merchant_rec=merchant_rec)
        if total_inventory < amount_sol:
            available_limit = max(0.0, total_inventory - 0.005)
            if available_limit > 0.001:
                limit_text = (
                    f"💡 *Available for Instant Delivery:* You can purchase up to *{available_limit:.3f} SOL* right now.\n\n"
                )
                spoken_summary = (
                    f"Sorry, this amount is out of stock. You can purchase up to {available_limit:.3f} Solana right now."
                )
            else:
                limit_text = "💡 *Stock Status:* Merchant inventory is currently 0 SOL.\n\n"
                spoken_summary = "Sorry, our automated shop is temporarily out of stock. Please check back shortly."

            voice_path = _maybe_generate_voice(spoken_summary, "out_of_stock", settings=settings)
            return {
                "reply_text": (
                    f"{banner}"
                    f"⚠️ *Order Unavailable*\n"
                    f"We currently do not have enough SOL in stock to fulfill *{amount_sol:g} SOL*.\n\n"
                    f"{limit_text}"
                    f"🛡️ _Order blocked to prevent unbacked trades._\n"
                    f"Please try ordering a smaller amount or check back shortly."
                ),
                "voice_file": voice_path,
            }

        pay_mode = _get_merchant_payment_mode(merchant_rec, settings)
        if pay_mode == "own_opay_manual":
            merchant_handle = solana_db._wallet_table_handle(merchant_rec["phone"])
            if solana_db.get_user(merchant_handle) is None:
                if merchant_rec.get("wallet") and merchant_rec.get("wallet_type") == "non_custodial":
                    solana_db.link_non_custodial_wallet(merchant_handle, merchant_rec["wallet"])
                else:
                    solana_db.get_or_create_user(merchant_handle)

            bank_name = str((settings or {}).get("payout_bank_name") or "").strip()
            acct_num = str((settings or {}).get("payout_account_number") or "").strip()
            acct_name = str((settings or {}).get("payout_account_name") or "").strip()
            if bank_name or acct_num:
                bank_block = (
                    f"\n🏦 *Pay to Merchant Bank / OPay:*\n"
                    f"• *Bank / App:* {bank_name or 'OPay / Bank Transfer'}\n"
                    + (f"• *Account No:* `{acct_num}`\n" if acct_num else "")
                    + (f"• *Account Name:* {acct_name}\n" if acct_name else "")
                )
            else:
                bank_block = "\n🏦 *Pay to Merchant:* Request the merchant's OPay / bank transfer details directly in WhatsApp DM.\n"

            req = solana_db.create_payment_request(
                buyer_handle=buyer_handle,
                seller_handle=merchant_handle,
                amount_sol=amount_sol,
                note=f"OPay / direct bank transfer (~₦{amount_naira:,.2f})",
                merchant_id=int(merchant_rec["id"]) if merchant_rec and merchant_rec.get("id") else None,
            )
            reply_text = (
                f"{banner}"
                f"🟡 *OPay / Manual Order #{req['id']} Created*\n"
                f"• *Buyer:* {buyer_handle} (`{buyer_user['pubkey'][:8]}...`)\n"
                f"• *Merchant:* {merchant_handle}\n"
                f"• *Amount:* *{amount_sol:g} SOL*\n"
                f"• *Total (NGN):* *₦{amount_naira:,.2f}* (@ ₦{rate:,.0f}/SOL)\n"
                f"• *Status:* 🔒 *AWAITING MERCHANT CONFIRMATION*\n"
                f"{bank_block}\n"
                f"🛡️ *Anti-Fraud Lock:* This merchant has *not* linked Paystack, so the bot will strictly *NOT* auto-confirm screenshots or `!paid`.\n"
                f"👉 *{merchant_handle}* must check their OPay/bank alert first and reply:\n"
                f"`!confirm {req['id']}`  _(Tip: link Paystack or use HivePay T+1 Paystack in the dashboard for automated checkout!)_"
            )
            return {"reply_text": reply_text, "voice_file": None}

        custom_ps_key = (
            None
            if pay_mode == "platform_paystack_t1"
            else ((settings or {}).get("paystack_secret_key") or None)
        )

        clean_tag = re.sub(r"[^a-zA-Z0-9]", "", buyer_handle).lower() or "user"
        ref = f"sol_buy_{clean_tag}_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        email = f"{clean_tag}@solanabot.trade"

        try:
            ps_meta: Dict[str, Any] = {
                "buyer_handle": buyer_handle,
                "amount_sol": amount_sol,
                "amount_naira": amount_naira,
                "solana_pubkey": buyer_user["pubkey"],
                "routing_mode": pay_mode,
            }
            if merchant_rec and merchant_rec.get("id"):
                ps_meta["merchant_id"] = int(merchant_rec["id"])
            init_res = paystack_engine.initialize_payment(
                email=email,
                amount_naira=amount_naira,
                reference=ref,
                metadata=ps_meta,
                secret_key=custom_ps_key,
            )
            auth_url = init_res.get("authorization_url", "")
        except PaystackError as exc:
            logger.error("Paystack initialization failed: %s", exc)
            return {
                "reply_text": (
                    f"{banner}"
                    f"⚠️ *Paystack Checkout Error*\n"
                    f"{exc}\n"
                    f"Please verify PAYSTACK_SECRET_KEY in your .env file."
                ),
                "voice_file": None,
            }

        # Record atomic order in SQLite
        solana_db.create_order(
            reference=ref,
            buyer_handle=buyer_handle,
            amount_sol=amount_sol,
            amount_naira=amount_naira,
            merchant_id=int(merchant_rec["id"]) if merchant_rec and merchant_rec.get("id") else None,
            routing_mode=pay_mode,
        )

        managed_note = (
            "\n🏦 _Managed via HivePay Paystack (instant verification; T+1 settlement to merchant)._"
            if pay_mode == "platform_paystack_t1"
            else ""
        )
        reply_text = (
            f"{banner}"
            f"🛍️ *Solana Purchase Order Generated!*\n"
            f"• *Buyer:* {buyer_handle} (`{buyer_user['pubkey'][:8]}...`)\n"
            f"• *Wallet Mode:* {buyer_mode_label}\n"
            f"• *Amount:* *{amount_sol:g} SOL*\n"
            f"• *Total (NGN):* *₦{amount_naira:,.2f}* (@ ₦{rate:,.0f}/SOL)\n"
            f"• *Reference:* `{ref}`{managed_note}\n\n"
            f"💳 *Click to Pay via Paystack (Cards, Bank Transfer, USSD):*\n"
            f"{auth_url}\n\n"
            f"👉 *Once you transfer, reply with:*\n"
            f"`!paid`  _(or `!paid {ref}`)_\n"
            f"_(The bot will automatically verify and deliver your SOL on-chain!)_"
        )

        spoken_summary = (
            f"Solana purchase order generated for {amount_sol:g} Solana. "
            f"Checkout details have been sent to your chat."
        )
        voice_path = _maybe_generate_voice(spoken_summary, "buy_order", settings=settings)

        return {"reply_text": reply_text, "voice_file": voice_path}

    # ------------------------------------------------------------------
    # MODE B: Peer-to-Peer Request (when a specific @seller is mentioned)
    # ------------------------------------------------------------------
    if settings is not None and not settings.get("enable_p2p_requests", True):
        return {
            "reply_text": "⛔ *P2P Buy Requests Disabled*\nThe shop owner has turned off P2P buy requests in dashboard settings.",
            "voice_file": None,
        }
    if buyer_handle == seller_handle:
        return {
            "reply_text": "⚠️ You cannot create a buy request to yourself.",
            "voice_file": None,
        }

    # Ensure seller also has a mapped wallet
    solana_db.get_or_create_user(seller_handle)

    req = solana_db.create_payment_request(
        buyer_handle=buyer_handle,
        seller_handle=seller_handle,
        amount_sol=amount_sol,
        note=note or "Buy request",
        merchant_id=int(merchant_rec["id"]) if merchant_rec and merchant_rec.get("id") else None,
    )

    reply_text = (
        f"{banner}"
        f"🛍️ *Solana Buy Request #{req['id']} Created!*\n"
        f"• *Buyer:* {buyer_handle} ({buyer_mode_label})\n"
        f"• *Seller / Fulfiller:* {seller_handle}\n"
        f"• *Amount:* *{amount_sol:g} SOL*\n"
        f"• *Status:* 🟡 *PENDING PAYMENT CONFIRMATION*\n\n"
        f"👉 *{seller_handle}*: Once you receive external payment, release the SOL on-chain by replying:\n"
        f"`!confirm {req['id']}`  _(or `!pay {req['id']}`)_\n\n"
        f"💡 _{buyer_handle} does not need to be active when you confirm._"
    )

    spoken_summary = f"{buyer_handle} requested to buy {amount_sol:g} Solana from {seller_handle}."
    voice_path = _maybe_generate_voice(spoken_summary, "buy_request", settings=settings)

    return {"reply_text": reply_text, "voice_file": voice_path}


def resolve_order_fulfillment_keypair(
    order: Dict[str, Any],
    merchant_rec: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Any], Optional[str]]:
    """
    Determine which Solana Keypair pays out an order:
    - `own_paystack`: Uses ONLY the merchant's own custodial keypair (never drains platform treasury).
    - `platform_paystack_t1` (or legacy unset): Uses platform Master Treasury Keypair.
    """
    routing = str(order.get("routing_mode") or "").strip().lower()
    if routing == "own_paystack" and order.get("merchant_id"):
        m_rec = merchant_rec
        if m_rec is None:
            acc = solana_db.get_merchant_by_id(int(order["merchant_id"]))
            m_rec = (acc or {}).get("merchant")
        if not m_rec or not m_rec.get("phone"):
            return None, "Merchant wallet could not be resolved for this Own Paystack order."
        m_handle = solana_db._wallet_table_handle(m_rec["phone"])
        m_user = solana_db.get_user(m_handle)
        if m_user and m_user.get("wallet_type") == "custodial" and m_user.get("keypair") is not None:
            return m_user["keypair"], None
        return (
            None,
            "Merchant uses Own Paystack with a Self-Custody (non-custodial) wallet. Merchant must send SOL manually from their wallet.",
        )
    return solana_engine._load_master_keypair(), None


def _handle_paid(
    sender_handle: str,
    args_text: str,
    settings: Optional[Dict[str, Any]] = None,
    merchant_rec: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[str]]:
    """
    Handle `!paid` or `!paid <reference>`.
    Verifies the payment with Paystack directly, and if confirmed:
    Transfers the purchased SOL from the shop's master wallet to the buyer,
    marks the order completed in SQLite, and sends a Solana Explorer link + voice receipt.
    """
    if not _merchant_has_linked_paystack(merchant_rec, settings):
        return {
            "reply_text": (
                "🔒 *Manual Merchant Confirmation Required*\n"
                "This merchant uses OPay / direct bank transfer and has *not* linked a Paystack account.\n\n"
                "⛔ To prevent fake receipts, the bot will strictly *NOT* auto-confirm payments via `!paid` or screenshots.\n"
                "👉 Please wait until the merchant verifies the credit alert in their OPay/bank app and sends `!confirm <request_id>`."
            ),
            "voice_file": None,
        }
    if settings is not None and not settings.get("enable_paystack_sales", True):
        return {
            "reply_text": "⛔ *Automated Paystack SOL Sales Paused*\nThe merchant has turned off Paystack verification in dashboard settings.",
            "voice_file": None,
        }
    buyer_user, banner = _ensure_sender_wallet(sender_handle, settings=settings)
    buyer_handle = buyer_user["handle"]
    buyer_mode_label = _wallet_mode_label(buyer_user.get("wallet_type", "custodial"))

    clean_ref = args_text.strip()
    order = None

    if clean_ref:
        extracted = paystack_engine.extract_reference_from_text(clean_ref)
        if extracted:
            clean_ref = extracted
        order = solana_db.get_order_by_reference(clean_ref)
        if not order:
            return {
                "reply_text": (
                    f"{banner}"
                    f"⚠️ Order reference `{clean_ref}` was not found.\n"
                    f"Type `!buy <amount>` to create a new purchase."
                ),
                "voice_file": None,
            }
    else:
        order = solana_db.get_latest_pending_order(buyer_handle)
        if not order:
            return {
                "reply_text": (
                    f"{banner}"
                    f"⚠️ *No Pending Orders Found for {buyer_handle}*\n"
                    f"To buy SOL, start a purchase order with:\n"
                    f"`!buy <amount>`  _(e.g. `!buy 0.1`)_"
                ),
                "voice_file": None,
            }

    ref = order["reference"]
    amount_sol = order["amount_sol"]
    amount_naira = order["amount_naira"]

    # Enforce strict buyer ownership & merchant scope (prevent cross-buyer order theft)
    if solana_db._normalize_handle(order["buyer_handle"]) != solana_db._normalize_handle(buyer_handle):
        return {
            "reply_text": (
                f"🚫 *Unauthorized:* Order `{ref}` belongs to another buyer and cannot be claimed by your account."
            ),
            "voice_file": None,
        }
    if merchant_rec and order.get("merchant_id") and int(order["merchant_id"]) != int(merchant_rec["id"]):
        return {
            "reply_text": (
                f"🚫 *Unauthorized:* Order `{ref}` does not belong to this merchant storefront."
            ),
            "voice_file": None,
        }

    recipient_user = solana_db.get_user(order["buyer_handle"]) or buyer_user

    # 1. Anti-double-fulfillment check
    if order["status"] == "COMPLETED":
        tx_sig = order.get("solana_tx_sig", "")
        explorer_url = (
            solana_engine.build_tx_explorer_url(tx_sig)
            if tx_sig
            else "https://explorer.solana.com/?cluster=devnet"
        )
        return {
            "reply_text": (
                f"{banner}"
                f"✅ *Order `{ref}` is Already Completed!*\n"
                f"• *Amount:* *{amount_sol:g} SOL*\n"
                f"• *Recipient:* {buyer_handle} ({buyer_mode_label})\n"
                f"🔗 *TX Receipt:* {explorer_url}\n\n"
                f"Need more? Start a new purchase anytime with `!buy <amount>`."
            ),
            "voice_file": None,
        }

    if order["status"] == "FAILED":
        return {
            "reply_text": (
                f"{banner}"
                f"⚠️ *Order `{ref}` is Marked as Failed*\n"
                f"Please initiate a fresh purchase with `!buy <amount>`."
            ),
            "voice_file": None,
        }

    # 2. Query Paystack directly
    pay_mode = _get_merchant_payment_mode(merchant_rec, settings)
    custom_ps_key = (
        None
        if pay_mode == "platform_paystack_t1"
        else ((settings or {}).get("paystack_secret_key") or None)
    )
    try:
        verify_res = paystack_engine.verify_payment(
            ref,
            expected_naira=amount_naira,
            secret_key=custom_ps_key,
        )
    except PaystackError as exc:
        logger.error("Paystack verification error for ref=%s: %s", ref, exc)
        return {
            "reply_text": (
                f"{banner}"
                f"⚠️ *Paystack Verification Error:*\n"
                f"{exc}\n"
                f"Please try again in a few moments."
            ),
            "voice_file": None,
        }

    if not verify_res.get("verified"):
        status_desc = verify_res.get("status", "unknown").upper()
        msg = verify_res.get("message", "Payment has not been confirmed yet.")
        return {
            "reply_text": (
                f"{banner}"
                f"⏳ *Payment Not Yet Confirmed on Paystack*\n"
                f"• *Order:* `{ref}`\n"
                f"• *Status:* 🟡 *{status_desc}*\n"
                f"• *Expected:* *₦{amount_naira:,.2f}* for *{amount_sol:g} SOL*\n\n"
                f"💡 _{msg}_\n"
                f"Please ensure you have completed the bank transfer or card payment, then reply `!paid` again."
            ),
            "voice_file": None,
        }

    # 3. Payment is VERIFIED! Acquire exclusive lock before on-chain SOL delivery
    if not solana_db.claim_order_for_fulfillment(ref):
        return {
            "reply_text": (
                f"{banner}"
                f"⏳ *Order `{ref}` is Already Being Processed or Completed*\n"
                f"Please wait a few seconds or check `!orders`."
            ),
            "voice_file": None,
        }

    try:
        master_kp, kp_err = resolve_order_fulfillment_keypair(order, merchant_rec=merchant_rec)
        if master_kp is None:
            solana_db.release_order_claim(ref)
            return {
                "reply_text": (
                    f"{banner}"
                    f"ℹ️ *Payment Verified — Manual Merchant Release Required*\n"
                    f"• *Order:* `{ref}`\n"
                    f"• *Reason:* {kp_err}"
                ),
                "voice_file": None,
            }
        treasury_pubkey = str(master_kp.pubkey())
        treasury_balance = solana_engine.get_balance(treasury_pubkey)

        if treasury_balance < amount_sol:
            solana_db.release_order_claim(ref)
            logger.error(
                "CRITICAL: Shop Treasury underfunded! Has %f SOL, requires %f SOL.",
                treasury_balance,
                amount_sol,
            )
            spoken_summary = (
                f"Payment verified. Your order for {amount_sol:g} Solana has been "
                f"recorded for priority fulfillment."
            )
            voice_path = _maybe_generate_voice(spoken_summary, "paid_queued", settings=settings)
            return {
                "reply_text": (
                    f"{banner}"
                    f"⚠️ *Payment Confirmed, but Merchant Treasury is Busy*\n"
                    f"We verified your payment of ₦{amount_naira:,.2f}, but the shop treasury is currently "
                    f"waiting on a Devnet liquidity refill. An admin has been alerted to deliver your "
                    f"*{amount_sol:g} SOL* immediately.\n"
                    f"Order Ref: `{ref}`"
                ),
                "voice_file": voice_path,
            }

        logger.info(
            "Fulfilling order %s: Sending %f SOL from treasury %s to buyer %s (%s)",
            ref,
            amount_sol,
            treasury_pubkey,
            order["buyer_handle"],
            recipient_user["pubkey"],
        )

        tx_res = solana_engine.send_sol(
            sender_keypair=master_kp,
            recipient_pubkey_str=recipient_user["pubkey"],
            amount_sol=amount_sol,
        )

        marked = solana_db.mark_order_completed(ref, tx_res["signature"])
        if not marked:
            logger.warning("Order %s was already marked completed concurrently!", ref)

        new_buyer_bal = solana_engine.get_balance(recipient_user["pubkey"])
        channel = str(verify_res.get("channel", "online")).upper()

        reply_text = (
            f"{banner}"
            f"🎉 *Payment Verified & SOL Delivered Instantly!*\n"
            f"• *Order:* `{ref}`\n"
            f"• *Buyer:* {order['buyer_handle']} (`{recipient_user['pubkey'][:8]}...`)\n"
            f"• *Wallet Mode:* {buyer_mode_label}\n"
            f"• *Naira Paid:* *₦{amount_naira:,.2f}* via {channel}\n"
            f"• *SOL Delivered:* *{amount_sol:g} SOL*\n"
            f"• *Your New Balance:* *{new_buyer_bal:.4f} SOL*\n"
            f"🔗 *Solana Explorer TX:* {tx_res['explorer_url']}\n\n"
            f"🚀 _Automated WhatsApp Merchant: Zero waiting, zero manual intervention._"
        )

        spoken_summary = (
            f"Payment confirmed. {amount_sol:g} Solana has been "
            f"transferred to your wallet on Devnet."
        )
        voice_path = _maybe_generate_voice(spoken_summary, "buy_delivered", settings=settings)

        return {"reply_text": reply_text, "voice_file": voice_path}

    except Exception as exc:
        solana_db.release_order_claim(ref)
        logger.exception("Failed to execute on-chain transfer for order %s: %s", ref, exc)
        return {
            "reply_text": (
                f"{banner}"
                f"⚠️ *Payment Verified, but On-Chain Transfer Failed*\n"
                f"Error: {exc}\n"
                f"Order Ref: `{ref}`. Please contact admin or reply `!paid` to retry delivery."
            ),
            "voice_file": None,
        }


def handle_image_receipt(
    sender_handle: str,
    ocr_text: str,
    merchant_id: Optional[int] = None,
) -> Dict[str, Optional[str]]:
    """
    Called when the WhatsApp scanner extracts OCR text from an image sent by a user.
    If a Paystack reference is detected, automatically triggers `_handle_paid`.
    """
    merchant_rec, settings = _resolve_active_merchant_context(merchant_id)
    if not settings.get("enable_receipt_ocr", True):
        return {"reply_text": "", "voice_file": None}
    if not _merchant_has_linked_paystack(merchant_rec, settings):
        return {
            "reply_text": (
                "🔒 *Receipt Received — Manual Verification Required*\n"
                "This merchant has *not* linked Paystack, so screenshots cannot be auto-confirmed.\n"
                "👉 The merchant must verify their real OPay/bank alert and reply `!confirm <request_id>` to release SOL."
            ),
            "voice_file": None,
        }
    if not ocr_text:
        return {"reply_text": "", "voice_file": None}

    extracted_ref = paystack_engine.extract_reference_from_text(ocr_text)
    if extracted_ref:
        logger.info("📸 Found Paystack reference '%s' in image OCR text!", extracted_ref)
        res = _handle_paid(sender_handle, extracted_ref, settings=settings, merchant_rec=merchant_rec)
        if res.get("reply_text"):
            res["reply_text"] = (
                f"📸 *Receipt Scanned via Local OCR (0 tokens)!*\n"
                f"Found Reference: `{extracted_ref}`\n\n" + res["reply_text"]
            )
        return res

    receipt_keywords = [
        "successful",
        "transaction receipt",
        "transfer details",
        "session id",
        "narration",
        "bank",
        "paystack",
        "completed",
    ]
    if any(k in ocr_text.lower() for k in receipt_keywords):
        pending = solana_db.get_latest_pending_order(sender_handle)
        if pending:
            logger.info(
                "📸 Bank receipt detected and user has pending order %s. Verifying...",
                pending["reference"],
            )
            res = _handle_paid(sender_handle, pending["reference"], settings=settings, merchant_rec=merchant_rec)
            if res.get("reply_text"):
                res["reply_text"] = (
                    "📸 *Payment Receipt Screenshot Detected!*\n"
                    "Verifying your pending order directly with Paystack...\n\n"
                    + res["reply_text"]
                )
            return res

    return {
        "reply_text": (
            "📸 *Image Analyzed (0 API tokens)*: Receipt scanned, but no active order reference found.\n"
            "Type `!paid <reference>` or `!buy <amount>` to proceed."
        ),
        "voice_file": None,
    }


def _handle_confirm_payment(
    sender_handle: str,
    args_text: str,
    settings: Optional[Dict[str, Any]] = None,
    merchant_rec: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[str]]:
    """
    Handle `!confirm <request_id>` or `!pay <request_id>`.
    Supports both custodial automated release and non-custodial unsigned payload generation.
    """
    if settings is not None and not settings.get("enable_p2p_requests", True):
        return {
            "reply_text": "⛔ *P2P Confirmations Disabled*\nThe shop owner has turned off P2P trades in dashboard settings.",
            "voice_file": None,
        }
    tokens = args_text.split()
    if not tokens:
        return {
            "reply_text": (
                "⚠️ *Missing Request ID*\n"
                "Usage: `!confirm <request_id>`\n"
                "Example: `!confirm 1`"
            ),
            "voice_file": None,
        }

    req_id = _parse_bounty_id(tokens[0])
    if req_id is None:
        return {
            "reply_text": f"⚠️ Invalid request ID `{tokens[0]}`. Must be an integer (e.g. `!confirm 1`).",
            "voice_file": None,
        }

    req = solana_db.get_payment_request(req_id)
    if not req:
        return {
            "reply_text": f"⚠️ Payment request `#{req_id}` was not found.",
            "voice_file": None,
        }

    if req["status"] != "PENDING":
        return {
            "reply_text": f"⚠️ Request `#{req_id}` is already *{req['status']}*.",
            "voice_file": None,
        }

    seller_user, banner = _ensure_sender_wallet(sender_handle, settings=settings)
    if seller_user["handle"] != req["seller_handle"]:
        return {
            "reply_text": (
                f"🚫 *Unauthorized:* Only the designated seller ({req['seller_handle']}) "
                f"can confirm and release SOL for Request `#{req_id}`."
            ),
            "voice_file": None,
        }

    buyer_user = solana_db.get_user(req["buyer_handle"]) or solana_db.get_or_create_user(req["buyer_handle"])

    if seller_user.get("wallet_type") == "non_custodial" or seller_user.get("keypair") is None:
        unsigned_pkg = solana_engine.build_unsigned_transfer(
            sender_pubkey_str=seller_user["pubkey"],
            recipient_pubkey_str=buyer_user["pubkey"],
            amount_sol=req["amount_sol"],
            memo=f"P2P Order #{req_id} to {buyer_user['handle']}",
        )
        pending_tx = solana_db.create_pending_transaction(
            sender_handle=seller_user["handle"],
            sender_pubkey=seller_user["pubkey"],
            recipient_handle=buyer_user["handle"],
            recipient_pubkey=buyer_user["pubkey"],
            amount_sol=req["amount_sol"],
            tx_type="P2P_CONFIRM",
            reference_id=str(req_id),
            unsigned_tx_b64=unsigned_pkg["unsigned_tx_b64"],
            solana_pay_url=unsigned_pkg["solana_pay_url"],
            reference_pubkey=unsigned_pkg["reference_pubkey"],
            memo=f"P2P Order #{req_id}",
            metadata={"request_id": req_id, "buyer_handle": buyer_user["handle"]},
        )
        if _should_deliver_sign_via_chrome_only(pending_tx, merchant_rec, settings):
            return {
                "reply_text": None,
                "voice_file": None,
                "chrome_notified": True,
                "pending_tx_id": pending_tx["id"],
            }
        reply_text = banner + _build_non_custodial_signing_reply(
            pending_tx=pending_tx,
            unsigned_pkg=unsigned_pkg,
            title=f"Release P2P Request #{req_id} to {buyer_user['handle']}",
        )
        return {"reply_text": reply_text, "voice_file": None}

    # Custodial seller: acquire exclusive lock then execute automated on-chain transfer to buyer
    claimed = solana_db.claim_payment_request_for_confirm(req_id, seller_user["handle"])
    if claimed is None:
        return {
            "reply_text": f"⚠️ Request `#{req_id}` is already being processed or confirmed.",
            "voice_file": None,
        }

    try:
        tx_res = solana_engine.send_sol(
            sender_keypair=seller_user["keypair"],
            recipient_pubkey_str=buyer_user["pubkey"],
            amount_sol=claimed["amount_sol"],
        )

        solana_db.confirm_payment_request(
            request_id=req_id,
            seller_handle=seller_user["handle"],
            tx_sig=tx_res["signature"],
        )
    except Exception:
        solana_db.release_payment_request_claim(req_id)
        raise

    reply_text = (
        f"{banner}"
        f"✅ *Payment Confirmed & SOL Released!*\n"
        f"• *Order:* `#{req_id}`\n"
        f"• *Seller / Payer:* {seller_user['handle']}\n"
        f"• *Buyer / Recipient:* {buyer_user['handle']}\n"
        f"• *Amount Delivered:* *{req['amount_sol']:g} SOL*\n"
        f"🔗 *Solana Explorer:* {tx_res['explorer_url']}\n\n"
        f"🎉 *{req['amount_sol']:g} SOL* has been transferred on-chain to {buyer_user['handle']}!"
    )

    spoken_summary = f"Payment confirmed. {req['amount_sol']:g} Solana released to {buyer_user['handle']}."
    voice_path = _maybe_generate_voice(spoken_summary, "buy_confirmed", settings=settings)

    return {"reply_text": reply_text, "voice_file": voice_path}


def finalize_pending_transaction(tx_id: str, tx_sig: str = "") -> Dict[str, Any]:
    """
    Verify an externally signed Solana transaction on-chain and atomically finalize
    the pending_transactions row (creating bounties or confirming P2P requests as needed).
    Raises SolanaDBError or SolanaEngineError on validation or verification failure.
    """
    clean_tx_id = (tx_id or "").strip().lower()
    if not clean_tx_id:
        raise SolanaDBError("Transaction ID is required.")

    pending = solana_db.get_pending_transaction(clean_tx_id)
    if pending is None:
        raise SolanaDBError(f"Pending transaction '{clean_tx_id}' was not found.")

    if pending["status"] != "AWAITING_SIGNATURE":
        raise SolanaDBError(
            f"Transaction '{pending['id']}' is already {pending['status']}."
        )

    candidate_sig = (tx_sig or "").strip()
    if not candidate_sig:
        ref_pk = pending.get("reference_pubkey", "")
        candidate_sig = solana_engine.find_transaction_by_reference(ref_pk) or ""
        if not candidate_sig:
            raise SolanaEngineError(
                f"No on-chain transaction found yet for '{pending['id']}'. "
                "Please sign first or pass the transaction signature."
            )

    expected_lamports = int(round(float(pending["amount_sol"]) * solana_engine.LAMPORTS_PER_SOL))
    try:
        verify_res = solana_engine.verify_transaction_signature(
            candidate_sig,
            expected_sender=pending.get("sender_pubkey"),
            expected_recipient=pending.get("recipient_pubkey"),
            expected_lamports=expected_lamports,
        )
    except TypeError:
        verify_res = solana_engine.verify_transaction_signature(candidate_sig)
    if not verify_res.get("verified"):
        raise SolanaEngineError(
            verify_res.get("error") or "Transaction signature could not be verified on Solana."
        )

    verified_sig = verify_res["signature"]
    explorer_url = verify_res.get("explorer_url") or solana_engine.build_tx_explorer_url(verified_sig)

    confirmed = solana_db.mark_pending_transaction_confirmed(pending["id"], verified_sig)
    if not confirmed:
        raise SolanaDBError(
            f"Transaction '{pending['id']}' was already confirmed or is no longer awaiting signature."
        )

    updated_pending = solana_db.get_pending_transaction(pending["id"]) or {
        **pending,
        "status": "CONFIRMED",
        "confirmed_tx_sig": verified_sig,
    }
    safe_meta = {
        k: v for k, v in (updated_pending.get("metadata") or {}).items() if k != "escrow_secret_enc"
    }
    safe_pending = {**updated_pending, "metadata": safe_meta}

    safe_bounty: Optional[Dict[str, Any]] = None
    payment_req: Optional[Dict[str, Any]] = None

    if pending["tx_type"] == "BOUNTY_LOCK":
        meta = pending.get("metadata") or {}
        escrow_secret_enc = meta.get("escrow_secret_enc")
        if not escrow_secret_enc:
            raise SolanaDBError("Missing encrypted escrow key in pending bounty metadata.")
        escrow_kp = solana_db._deserialize_keypair(escrow_secret_enc)
        if escrow_kp is None:
            raise SolanaDBError("Failed to restore bounty escrow keypair.")

        task_description = (meta.get("task_description") or pending.get("memo") or "Escrow Bounty").strip()
        bounty_record = solana_db.create_bounty(
            creator_handle=pending["sender_handle"],
            amount_sol=pending["amount_sol"],
            task_description=task_description,
            escrow_kp=escrow_kp,
            lock_tx_sig=verified_sig,
            merchant_id=meta.get("merchant_id"),
        )
        safe_bounty = {k: v for k, v in bounty_record.items() if k != "escrow_keypair"}

    elif pending["tx_type"] == "P2P_CONFIRM":
        raw_req_id = pending.get("reference_id") or (pending.get("metadata") or {}).get("request_id")
        try:
            req_id_int = int(raw_req_id)
        except (TypeError, ValueError) as exc:
            raise SolanaDBError(f"Invalid P2P request reference_id on '{pending['id']}'.") from exc
        payment_req = solana_db.confirm_payment_request(
            request_id=req_id_int,
            seller_handle=pending["sender_handle"],
            tx_sig=verified_sig,
        )

    return {
        "pending_tx": safe_pending,
        "explorer_url": explorer_url,
        "bounty": safe_bounty,
        "payment_request": payment_req,
    }


def _handle_verify(sender_handle: str, args_text: str) -> Dict[str, Optional[str]]:
    """Handle `!verify [tx_id] [tx_signature]` for self-custody transaction confirmation."""
    norm_sender = _clean_handle(sender_handle)
    tokens = (args_text or "").strip().split()

    tx_id = ""
    tx_sig = ""
    if len(tokens) == 1:
        tok = tokens[0].strip("`\"' ")
        if tok.lower().startswith("tx_"):
            tx_id = tok.lower()
        else:
            existing_by_id = solana_db.get_pending_transaction(tok.lower())
            if existing_by_id:
                tx_id = tok.lower()
            else:
                tx_sig = tok
    elif len(tokens) >= 2:
        tx_id = tokens[0].strip("`\"' ").lower()
        tx_sig = tokens[1].strip("`\"' ")

    if tx_id:
        pending = solana_db.get_pending_transaction(tx_id)
    else:
        pending = solana_db.get_latest_pending_transaction(norm_sender)

    if pending is None:
        return {
            "reply_text": (
                "📭 *No Pending Transaction Found*\n"
                "You do not have an unsigned transaction awaiting verification "
                "(or that TX ID does not exist)."
            ),
            "voice_file": None,
        }

    if pending["sender_handle"] != norm_sender:
        return {
            "reply_text": (
                f"⛔ *Unauthorized:* Only {pending['sender_handle']} can verify transaction `{pending['id']}`."
            ),
            "voice_file": None,
        }

    if pending["status"] == "CONFIRMED":
        exp = (
            solana_engine.build_tx_explorer_url(pending["confirmed_tx_sig"])
            if pending.get("confirmed_tx_sig")
            else ""
        )
        return {
            "reply_text": (
                f"✅ *Transaction `{pending['id']}` is Already Confirmed!*\n"
                + (f"🔗 *Explorer:* {exp}" if exp else "")
            ),
            "voice_file": None,
        }

    if pending["status"] != "AWAITING_SIGNATURE":
        return {
            "reply_text": (
                f"⚠️ Transaction `{pending['id']}` is marked *{pending['status']}* and cannot be verified."
            ),
            "voice_file": None,
        }

    if not tx_sig:
        try:
            found_sig = solana_engine.find_transaction_by_reference(pending.get("reference_pubkey", ""))
        except SolanaEngineError as exc:
            return {
                "reply_text": f"⚠️ *Solana RPC Lookup Error:* {exc}",
                "voice_file": None,
            }
        if not found_sig:
            return {
                "reply_text": (
                    f"⏳ *Transaction `{pending['id']}` Not Found On-Chain Yet*\n"
                    f"If you approved via Phantom/Solflare or Base64 payload, paste your TX signature:\n"
                    f"`!verify {pending['id']} <tx_signature>`"
                ),
                "voice_file": None,
            }
        tx_sig = found_sig

    try:
        res = finalize_pending_transaction(pending["id"], tx_sig)
    except (SolanaDBError, SolanaEngineError) as exc:
        return {
            "reply_text": f"⚠️ *Verification Failed:* {exc}",
            "voice_file": None,
        }

    explorer_url = res["explorer_url"]
    if res.get("bounty"):
        b = res["bounty"]
        return {
            "reply_text": (
                f"🎯 *Bounty #{b['id']} Verified & Locked in Escrow!*\n"
                f"• *TX ID:* `{pending['id']}`\n"
                f"• *Creator:* {b['creator_handle']}\n"
                f"• *Reward:* *{b['amount_sol']:g} SOL*\n"
                f"• *Task:* {b['task_description']}\n"
                f"• *Escrow Wallet:* `{b['escrow_pubkey']}`\n"
                f"🔗 *Escrow Proof:* {explorer_url}\n\n"
                f"💡 _When completed, release payment by replying:_\n"
                f"`!done {b['id']} @winner`"
            ),
            "voice_file": None,
        }

    if res.get("payment_request"):
        pr = res["payment_request"]
        return {
            "reply_text": (
                f"✅ *P2P Request #{pr['id']} Verified & Released!*\n"
                f"• *TX ID:* `{pending['id']}`\n"
                f"• *Seller:* {pr['seller_handle']}\n"
                f"• *Buyer:* {pr['buyer_handle']}\n"
                f"• *Amount:* *{pr['amount_sol']:g} SOL*\n"
                f"🔗 *Solana Explorer:* {explorer_url}"
            ),
            "voice_file": None,
        }

    confirmed_tx = res["pending_tx"]
    return {
        "reply_text": (
            f"✅ *Self-Custody Transfer Verified on Solana!*\n"
            f"• *TX ID:* `{confirmed_tx['id']}`\n"
            f"• *From:* `{confirmed_tx['sender_pubkey']}`\n"
            f"• *To:* `{confirmed_tx['recipient_pubkey']}`\n"
            f"• *Amount:* *{confirmed_tx['amount_sol']:g} SOL*\n"
            f"🔗 *Solana Explorer:* {explorer_url}"
        ),
        "voice_file": None,
    }


def _handle_list_requests(
    sender_handle: str,
    merchant_rec: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[str]]:
    """Handle `!requests` or `!orders` to show pending buy/payment requests scoped to the caller/merchant."""
    user, banner = _ensure_sender_wallet(sender_handle)
    eff_mid = int(merchant_rec["id"]) if merchant_rec and merchant_rec.get("id") else None
    is_merchant_self = False
    if merchant_rec and merchant_rec.get("phone"):
        m_handle = solana_db._wallet_table_handle(merchant_rec["phone"])
        is_merchant_self = solana_db._normalize_handle(user["handle"]) == solana_db._normalize_handle(m_handle)
    pending = solana_db.list_pending_payment_requests(
        for_handle=None if (is_merchant_self and eff_mid is not None) else user["handle"],
        merchant_id=eff_mid,
    )

    if not pending:
        return {
            "reply_text": (
                f"{banner}"
                "📬 *No Pending Buy Requests Right Now*\n"
                "Create one anytime with:\n"
                "`!buy <amount> <@seller>` (e.g. `!buy 100 @daniyung`)"
            ),
            "voice_file": None,
        }

    lines = [f"{banner}📋 *Active Pending Buy Requests ({len(pending)} open)*\n"]
    for r in pending:
        lines.append(
            f"• *#{r['id']}*: {r['buyer_handle']} buying *{r['amount_sol']:g} SOL* from {r['seller_handle']}\n"
            f"  👉 {r['seller_handle']} can release by sending: `!confirm {r['id']}`\n"
        )

    return {"reply_text": "\n".join(lines), "voice_file": None}


def _handle_stock(
    sender_handle: str,
    merchant_rec: Optional[Dict[str, Any]] = None,
    settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[str]]:
    """Handle `!stock` or `!limit` to show safe purchasing limits across treasury & merchant stock."""
    if settings is not None and not settings.get("enable_paystack_sales", True):
        return {
            "reply_text": "⛔ *Automated Paystack SOL Sales Paused*\nThe merchant has turned off Paystack sales in dashboard settings.",
            "voice_file": None,
        }
    _, banner = _ensure_sender_wallet(sender_handle, settings=settings)
    total_inventory = _get_available_merchant_inventory(merchant_rec=merchant_rec)
    available = max(0.0, total_inventory - 0.005)
    rate = float(settings.get("sol_naira_rate", DEFAULT_SOL_NAIRA_RATE)) if settings else float(
        os.getenv("SOL_NAIRA_RATE", str(DEFAULT_SOL_NAIRA_RATE)).strip()
    )

    if available > 0.001:
        reply_text = (
            f"{banner}"
            f"🛒 *Available Purchasing Limit*\n"
            f"• *Max Available Now:* *{available:.3f} SOL*\n"
            f"• *Current Rate:* *₦{rate:,.0f} / SOL*\n\n"
            f"👉 Reply with the amount you want to buy (e.g. `!buy 0.1` or `i want 0.5 sol`)."
        )
        spoken = f"You can purchase up to {available:.3f} Solana right now at {int(rate)} Naira per SOL."
    else:
        reply_text = (
            f"{banner}"
            f"🛒 *Available Purchasing Limit*\n"
            f"• *Status:* Restocking Devnet inventory shortly.\n"
            f"• *Current Rate:* *₦{rate:,.0f} / SOL*\n\n"
            f"👉 Check back in a few minutes to purchase SOL!"
        )
        spoken = "Our automated inventory is currently restocking. Please check back in a few minutes."

    voice_path = _maybe_generate_voice(spoken, "stock_info", settings=settings)
    return {"reply_text": reply_text, "voice_file": voice_path}


def _handle_cancel_request(sender_handle: str, args_text: str) -> Dict[str, Optional[str]]:
    """Handle `!cancel <request_id|tx_id>` to cancel a pending P2P request or unsigned TX."""
    tokens = args_text.split()
    if not tokens:
        return {
            "reply_text": "⚠️ Usage: `!cancel <request_id>` or `!cancel <tx_id>`",
            "voice_file": None,
        }

    first_tok = tokens[0].strip("`\"' ")
    if first_tok.lower().startswith("tx_"):
        user, banner = _ensure_sender_wallet(sender_handle)
        cancelled = solana_db.cancel_pending_transaction(first_tok.lower(), user["handle"])
        if cancelled:
            return {
                "reply_text": (
                    f"{banner}"
                    f"❌ *Pending Transaction `{first_tok.lower()}` Cancelled*\n"
                    f"Status: CANCELLED"
                ),
                "voice_file": None,
            }
        return {
            "reply_text": (
                f"⚠️ Could not cancel `{first_tok.lower()}`. It may not exist, belong to another user, "
                f"or is already resolved."
            ),
            "voice_file": None,
        }

    req_id = _parse_bounty_id(first_tok)
    if req_id is None:
        return {
            "reply_text": f"⚠️ Invalid request ID `{tokens[0]}`.",
            "voice_file": None,
        }

    user, banner = _ensure_sender_wallet(sender_handle)
    try:
        req = solana_db.cancel_payment_request(req_id, user["handle"])
        return {
            "reply_text": (
                f"{banner}"
                f"❌ *Buy Request #{req_id} Cancelled*\n"
                f"Buyer: {req['buyer_handle']} | Seller: {req['seller_handle']}\n"
                f"Status: CANCELLED"
            ),
            "voice_file": None,
        }
    except SolanaDBError as exc:
        return {
            "reply_text": f"⚠️ Cannot cancel request #{req_id}: {exc}",
            "voice_file": None,
        }


def _parse_routed_command(message: str) -> Optional[Tuple[str, str]]:
    """
    Parse a raw WhatsApp message into `(cmd, args_text)`, or return None for casual chat.
    Greetings map to `("!help", "")`; natural transfers/buy queries map cleanly before ID fallbacks.
    """
    cleaned_msg = (message or "").strip()
    if not cleaned_msg:
        return None

    if not cleaned_msg.startswith(("!", "/")):
        transfer_match = re.match(
            r"(?i)^(?:pay|send|tip|transfer)\s+(\d+(?:\.\d+)?)\s*(usdc|sol)\s+(?:to\s+)?(\S+)\s*$",
            cleaned_msg,
        )
        if transfer_match:
            amt, tok, target = transfer_match.groups()
            cmd_tok = "!usdc" if tok.lower() == "usdc" else "!send"
            return cmd_tok, f"{amt} {target}"

    if re.search(r"(?i)\b(?:i want to buy|buy|request)\s+\d+(?:\.\d+)?\s*(?:sol)?\b", cleaned_msg):
        return "!buy", cleaned_msg

    parts = cleaned_msg.split(maxsplit=1)
    raw_cmd = parts[0].lower().lstrip("!/")
    cmd = f"!{raw_cmd}"
    if raw_cmd in _GREETING_WORDS:
        return "!help", ""

    args_text = parts[1].strip() if len(parts) > 1 else ""

    if not cleaned_msg.startswith(("!", "/")):
        if raw_cmd in ("pay", "confirm", "accept") and not re.fullmatch(r"#?\d+", args_text):
            return None
        if cmd not in _RECOGNIZED_ALIASES and raw_cmd not in _GREETING_WORDS:
            return None

    return cmd, args_text


def _execute_routed_command(
    norm_sender: str,
    cmd: str,
    args_text: str,
    merchant_id: Optional[int] = None,
) -> Dict[str, Optional[str]]:
    """Dispatch a parsed `(cmd, args_text)` command with centralized Solana error handling."""
    merchant_rec, settings = _resolve_active_merchant_context(merchant_id)
    try:
        if cmd == "!help":
            return _handle_help(settings=settings)

        if cmd == "!wallet":
            return _handle_wallet(norm_sender, args_text, merchant_id=merchant_id)

        if cmd == "!connect":
            return _handle_connect(norm_sender, args_text, merchant_id=merchant_id)

        if cmd == "!verify":
            return _handle_verify(norm_sender, args_text)

        if cmd == "!balance":
            return _handle_balance(norm_sender, settings=settings)

        if cmd in ("!deposit", "!fund"):
            return _handle_deposit(norm_sender, args_text, settings=settings)

        if cmd == "!withdraw":
            return _handle_withdraw(norm_sender, args_text, settings=settings)

        if cmd == "!send":
            return _handle_send(norm_sender, args_text, settings=settings, merchant_rec=merchant_rec)

        if cmd == "!pollar":
            return _handle_send(norm_sender, args_text, settings=settings, force_pollar=True, merchant_rec=merchant_rec)

        if cmd == "!usdc":
            return _handle_send(
                norm_sender,
                args_text,
                settings=settings,
                force_pollar=True,
                default_token="USDC",
                merchant_rec=merchant_rec,
            )

        if cmd in ("!buy", "!request"):
            return _handle_buy_or_request(norm_sender, args_text, merchant_rec=merchant_rec, settings=settings)

        if cmd == "!paid":
            return _handle_paid(norm_sender, args_text, settings=settings, merchant_rec=merchant_rec)

        if cmd in ("!confirm", "!pay", "!accept"):
            return _handle_confirm_payment(norm_sender, args_text, settings=settings, merchant_rec=merchant_rec)

        if cmd in ("!requests", "!orders"):
            return _handle_list_requests(norm_sender, merchant_rec=merchant_rec)

        if cmd == "!cancel":
            return _handle_cancel_request(norm_sender, args_text)

        if cmd == "!bounty":
            return _handle_bounty(norm_sender, args_text, settings=settings, merchant_rec=merchant_rec)

        if cmd == "!done":
            return _handle_done(norm_sender, args_text, settings=settings)

        if cmd == "!bounties":
            return _handle_bounties(settings=settings, merchant_rec=merchant_rec)

        if cmd in ("!stock", "!limit", "!available"):
            return _handle_stock(norm_sender, merchant_rec=merchant_rec, settings=settings)

        return {
            "reply_text": (
                f"❓ Unknown command `{cmd}`.\n"
                "Type `!help` to view available Solana Tip & Bounty commands."
            ),
            "voice_file": None,
        }

    except InsufficientFundsError as exc:
        return {
            "reply_text": f"💸 *Insufficient Solana Balance*\n{exc}",
            "voice_file": None,
        }
    except NetworkTimeoutError as exc:
        logger.error("Solana RPC timeout for %s on '%s': %s", norm_sender, cmd, exc)
        return {
            "reply_text": (
                "⏳ *Solana Devnet RPC Busy*\n"
                "The network took too long to respond. Please retry your command in a few seconds."
            ),
            "voice_file": None,
        }
    except BlockhashExpiredError as exc:
        logger.error("Blockhash expired for %s on '%s': %s", norm_sender, cmd, exc)
        return {
            "reply_text": (
                "🔄 *Transaction Blockhash Expired*\n"
                "Solana Devnet was congested while confirming your transaction. Please try again."
            ),
            "voice_file": None,
        }
    except (SolanaDBError, SolanaEngineError) as exc:
        logger.error("Solana command error for %s on '%s': %s", norm_sender, cmd, exc)
        return {
            "reply_text": f"⚠️ *Transaction Error:* {exc}",
            "voice_file": None,
        }
    except Exception as exc:
        logger.exception("Unexpected error in command_router for '%s': %s", cmd, exc)
        return {
            "reply_text": "⚠️ An unexpected error occurred while processing your command. Type `!help` for usage.",
            "voice_file": None,
        }


def handle_command(
    sender_handle: str,
    message: str,
    merchant_id: Optional[int] = None,
) -> Dict[str, Optional[str]]:
    """
    Main entry point for parsing and executing WhatsApp Solana commands.
    Checks active dual-wallet onboarding state first, allows `!wallet`/`!connect` directly,
    and routes unrecognized-yet-new users through the Option 1 / Option 2 onboarding menu.
    """
    if not message or not isinstance(message, str):
        return {"reply_text": "", "voice_file": None}

    cleaned_msg = message.strip()
    if not cleaned_msg:
        return {"reply_text": "", "voice_file": None}

    norm_sender = _clean_handle(sender_handle)
    if not norm_sender:
        return {
            "reply_text": "⚠️ Unable to identify your WhatsApp sender handle.",
            "voice_file": None,
        }

    try:
        onboarding_reply = handle_onboarding_reply(norm_sender, cleaned_msg, merchant_id=merchant_id)
        if onboarding_reply is not None:
            return onboarding_reply

        parsed = _parse_routed_command(cleaned_msg)
        if parsed is None:
            return {"reply_text": "", "voice_file": None}

        cmd, args_text = parsed
        is_recognized = cmd in _RECOGNIZED_ALIASES
        skip_onboarding_cmds = {"!wallet", "!connect"}
        if cleaned_msg.startswith(("!", "/")) and cmd in ("!help", "!stock", "!limit", "!available", "!bounties"):
            skip_onboarding_cmds.add(cmd)

        if is_recognized and cmd not in skip_onboarding_cmds:
            if _sync_sender_from_supabase(norm_sender) is None:
                first_word = cleaned_msg.split()[0].lower().lstrip("!/")
                pending_to_save = "" if first_word in _GREETING_WORDS else cleaned_msg
                solana_db.set_onboarding_state(
                    norm_sender,
                    "CHOOSE_MODE",
                    pending_command=pending_to_save,
                )
                return {
                    "reply_text": build_onboarding_menu(norm_sender, merchant_id=merchant_id),
                    "voice_file": None,
                }

        return _execute_routed_command(norm_sender, cmd, args_text, merchant_id=merchant_id)

    except (SolanaDBError, SolanaEngineError) as exc:
        logger.error("Solana routing error for %s on '%s': %s", norm_sender, cleaned_msg, exc)
        return {
            "reply_text": f"⚠️ *Transaction Error:* {exc}",
            "voice_file": None,
        }
    except Exception as exc:
        logger.exception("Unexpected error in handle_command for '%s': %s", cleaned_msg, exc)
        return {
            "reply_text": "⚠️ An unexpected error occurred while processing your command. Type `!help` for usage.",
            "voice_file": None,
        }
