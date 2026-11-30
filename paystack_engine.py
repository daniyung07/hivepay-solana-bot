"""
paystack_engine.py
Standalone Paystack API engine for the Automated WhatsApp Crypto Merchant & Escrow Bot.
Handles Paystack transaction initialization and verification directly with zero manual steps.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import time
import uuid
from typing import Any, Dict, Optional

import requests
from dotenv import load_dotenv

logger = logging.getLogger("PaystackEngine")

# Load environment
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

PAYSTACK_BASE_URL = "https://api.paystack.co"
PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY", "").strip()


class PaystackError(Exception):
    """Custom exception raised when a Paystack API call fails."""


def _is_demo_mode(secret_key: Optional[str] = None) -> bool:
    """Explicit opt-in demo mode only (never triggered by substring patterns in keys)."""
    return os.getenv("PAYSTACK_DEMO_MODE", "").strip().lower() in ("1", "true", "yes")


def _resolve_lookup_key(secret_key: Optional[str] = None) -> str:
    """Return optional read-only PAYSTACK_RESOLVE_KEY for /bank & /bank/resolve, else merchant/server key."""
    return (
        os.getenv("PAYSTACK_RESOLVE_KEY", "").strip()
        or (secret_key or "").strip()
        or os.getenv("PAYSTACK_SECRET_KEY", "").strip()
        or PAYSTACK_SECRET_KEY
    )


def _get_headers(secret_key: Optional[str] = None) -> Dict[str, str]:
    """Return authorization headers for Paystack REST API."""
    key = (secret_key or "").strip() or os.getenv("PAYSTACK_SECRET_KEY", "").strip() or PAYSTACK_SECRET_KEY
    if (not key or not key.startswith("sk_")) and not _is_demo_mode(secret_key=secret_key):
        raise PaystackError(
            "PAYSTACK_SECRET_KEY is missing or invalid. "
            "Please configure a valid sk_test_... or sk_live_... Paystack Secret Key."
        )
    return {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def initialize_payment(
    email: str,
    amount_naira: float,
    reference: str,
    callback_url: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    secret_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Initialize a Paystack checkout transaction.
    Converts amount_naira to kobo (integer) as required by Paystack.

    Args:
        email: Customer/buyer email.
        amount_naira: Amount in Naira (e.g. 9350.0).
        reference: Unique idempotency reference string.
        callback_url: Optional redirect URL after payment.
        metadata: Optional dictionary of order metadata.
        secret_key: Optional per-user decrypted Paystack secret key.

    Returns:
        dict with:
            - status: bool (True if initialized successfully)
            - authorization_url: str (Paystack payment URL)
            - access_code: str
            - reference: str
    """
    if amount_naira <= 0:
        raise PaystackError(f"Invalid amount_naira: {amount_naira}. Must be positive.")

    if _is_demo_mode(secret_key=secret_key):
        logger.info("Demo mode active: Generating Paystack checkout preview link for ref=%s", reference)
        return {
            "status": True,
            "authorization_url": f"https://checkout.paystack.com/{reference}",
            "access_code": reference,
            "reference": reference,
            "demo_mode": True,
        }

    amount_kobo = int(round(amount_naira * 100))

    # Normalize email: Paystack requires a syntactically valid email
    clean_email = email.strip()
    if not clean_email or "@" not in clean_email:
        clean_email = "customer@solabort.trade"

    payload: Dict[str, Any] = {
        "email": clean_email,
        "amount": amount_kobo,
        "reference": reference,
    }
    if callback_url:
        payload["callback_url"] = callback_url
    if metadata:
        payload["metadata"] = metadata

    url = f"{PAYSTACK_BASE_URL}/transaction/initialize"
    headers = _get_headers(secret_key=secret_key)

    try:
        logger.info(
            "Initializing Paystack payment: ref=%s, amount=₦%.2f (%d kobo), email=%s",
            reference,
            amount_naira,
            amount_kobo,
            clean_email,
        )
        response = requests.post(url, json=payload, headers=headers, timeout=12.0)
        data = response.json()
    except requests.exceptions.RequestException as exc:
        logger.error("Paystack initialize request failed: %s", exc)
        raise PaystackError(f"Network error connecting to Paystack: {exc}") from exc
    except Exception as exc:
        logger.error("Paystack initialize response decoding error: %s", exc)
        raise PaystackError(f"Unexpected error initializing Paystack transaction: {exc}") from exc

    if not data.get("status"):
        msg = data.get("message", "Paystack returned an error during initialization.")
        logger.warning("Paystack initialize rejected: %s", msg)
        raise PaystackError(f"Paystack error: {msg}")

    result_data = data.get("data", {})
    return {
        "status": True,
        "authorization_url": result_data.get("authorization_url", ""),
        "access_code": result_data.get("access_code", ""),
        "reference": result_data.get("reference", reference),
        "demo_mode": False,
    }


def verify_payment(
    reference: str,
    expected_naira: float,
    secret_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Verify payment status with Paystack directly via GET /transaction/verify/{reference}.
    Enforces strict security checks:
      1. Top-level status is True.
      2. Nested data['status'] == 'success'.
      3. Paid amount in Naira (data['amount'] / 100) >= expected_naira.

    Args:
        reference: The Paystack transaction reference string.
        expected_naira: The expected payment amount in Naira.
        secret_key: Optional per-user decrypted Paystack secret key.

    Returns:
        dict with:
            - verified: bool (True only if fully confirmed and amount matches)
            - status: str ('success', 'abandoned', 'failed', 'pending', etc.)
            - amount_paid_naira: float
            - expected_naira: float
            - customer_email: str
            - channel: str (e.g. 'card', 'bank_transfer', 'ussd')
            - paid_at: str
            - message: str
            - raw: dict
    """
    clean_ref = reference.strip()
    if not clean_ref:
        raise PaystackError("Cannot verify an empty Paystack reference.")

    if _is_demo_mode(secret_key=secret_key):
        logger.info("Demo mode active: Auto-verifying Paystack transaction ref=%s", clean_ref)
        return {
            "verified": True,
            "status": "success",
            "reference": clean_ref,
            "amount_paid_naira": expected_naira,
            "expected_naira": expected_naira,
            "customer_email": "demo_customer@solabort.trade",
            "channel": "bank_transfer",
            "paid_at": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "message": "Payment verified successfully (Demo Mode).",
            "raw": {"status": "success"},
        }

    url = f"{PAYSTACK_BASE_URL}/transaction/verify/{requests.utils.quote(clean_ref)}"
    headers = _get_headers(secret_key=secret_key)

    try:
        logger.info("Verifying Paystack transaction: ref=%s (expecting ₦%.2f)", clean_ref, expected_naira)
        response = requests.get(url, headers=headers, timeout=12.0)
        body = response.json()
    except requests.exceptions.RequestException as exc:
        logger.error("Paystack verify request failed for ref=%s: %s", clean_ref, exc)
        raise PaystackError(f"Network error verifying Paystack transaction: {exc}") from exc
    except Exception as exc:
        logger.error("Paystack verify response decoding error for ref=%s: %s", clean_ref, exc)
        raise PaystackError(f"Unexpected error verifying transaction: {exc}") from exc

    top_status = bool(body.get("status", False))
    data = body.get("data") or {}
    tx_status = str(data.get("status", "unknown")).lower()
    paid_kobo = data.get("amount", 0)
    paid_naira = round(paid_kobo / 100.0, 2)
    customer_email = (data.get("customer") or {}).get("email", "")
    channel = data.get("channel", "unknown")
    paid_at = data.get("paid_at", "")

    # Security check 1 & 2: Top status and nested status
    if not top_status or tx_status != "success":
        logger.info(
            "Paystack tx %s not completed: status=%s, message=%s",
            clean_ref,
            tx_status,
            body.get("message", ""),
        )
        return {
            "verified": False,
            "status": tx_status,
            "amount_paid_naira": paid_naira,
            "expected_naira": expected_naira,
            "customer_email": customer_email,
            "channel": channel,
            "paid_at": paid_at,
            "message": body.get("message", f"Payment status is '{tx_status}'"),
            "raw": data,
        }

    # Security check 3: Exact or greater amount paid
    # Allow a tiny float rounding tolerance of 0.5 Naira (50 kobo)
    if paid_naira < (expected_naira - 0.5):
        err_msg = (
            f"Underpayment detected for ref '{clean_ref}': "
            f"Received ₦{paid_naira:,.2f}, expected ₦{expected_naira:,.2f}."
        )
        logger.warning(err_msg)
        return {
            "verified": False,
            "status": "underpaid",
            "amount_paid_naira": paid_naira,
            "expected_naira": expected_naira,
            "customer_email": customer_email,
            "channel": channel,
            "paid_at": paid_at,
            "message": err_msg,
            "raw": data,
        }

    logger.info(
        "✅ Paystack payment VERIFIED! ref=%s, amount=₦%.2f, channel=%s",
        clean_ref,
        paid_naira,
        channel,
    )
    return {
        "verified": True,
        "status": "success",
        "amount_paid_naira": paid_naira,
        "expected_naira": expected_naira,
        "customer_email": customer_email,
        "channel": channel,
        "paid_at": paid_at,
        "message": "Payment verified successfully.",
        "raw": data,
    }


def extract_reference_from_text(text: str) -> Optional[str]:
    """
    Helper to detect Paystack reference strings inside user text or OCR receipts.
    Matches patterns like:
      - sol_buy_...
      - DEP-<merchant_id>-<hex>
      - paystack_...
      - 8-40 character alphanumeric references after Reference:/Ref:
    """
    if not text:
        return None

    # Priority 1: Specific bot / portal wallet deposit formats
    m = re.search(r"\b(sol_buy_[a-zA-Z0-9_\-]+)\b", text, re.IGNORECASE)
    if m:
        return m.group(1)

    m = re.search(r"\b(DEP-\d+-[a-zA-Z0-9_\-]+)\b", text, re.IGNORECASE)
    if m:
        return m.group(1).upper()

    # Priority 2: Generic Paystack reference pattern: "Reference: ABC123XYZ"
    m = re.search(r"(?:reference|ref|txn\s*id|transaction\s*ref)[:\s#]+([a-zA-Z0-9_\-]{8,40})\b", text, re.IGNORECASE)
    if m:
        return m.group(1)

    return None


NIGERIAN_BANKS: list[Dict[str, Any]] = [
    {"name": "OPay", "code": "999992", "popular": True, "aliases": "opay digital services paycom wallet"},
    {"name": "PalmPay", "code": "999991", "popular": True, "aliases": "palmpay palm pay wallet"},
    {"name": "Kuda Bank", "code": "50211", "popular": True, "aliases": "kuda mfb microfinance"},
    {"name": "Moniepoint MFB", "code": "50515", "popular": True, "aliases": "moniepoint monie point teamapt mfb"},
    {"name": "GTBank (Guaranty Trust)", "code": "058", "popular": True, "aliases": "gtb gtbank guaranty trust bank"},
    {"name": "Access Bank", "code": "044", "popular": True, "aliases": "access diamond bank"},
    {"name": "Zenith Bank", "code": "057", "popular": True, "aliases": "zenith"},
    {"name": "First Bank of Nigeria", "code": "011", "popular": True, "aliases": "fbn firstbank first bank"},
    {"name": "United Bank for Africa (UBA)", "code": "033", "popular": True, "aliases": "uba united bank for africa"},
    {"name": "Fidelity Bank", "code": "070", "popular": False, "aliases": "fidelity"},
    {"name": "Stanbic IBTC Bank", "code": "221", "popular": False, "aliases": "stanbic ibtc"},
    {"name": "Sterling Bank", "code": "232", "popular": False, "aliases": "sterling"},
    {"name": "Wema Bank", "code": "035", "popular": False, "aliases": "wema alat"},
    {"name": "Union Bank of Nigeria", "code": "032", "popular": False, "aliases": "union bank"},
    {"name": "FCMB", "code": "214", "popular": False, "aliases": "first city monument bank fcmb"},
    {"name": "Ecobank Nigeria", "code": "050", "popular": False, "aliases": "ecobank eco"},
    {"name": "Polaris Bank", "code": "076", "popular": False, "aliases": "polaris skye"},
    {"name": "Keystone Bank", "code": "082", "popular": False, "aliases": "keystone"},
    {"name": "Providus Bank", "code": "101", "popular": False, "aliases": "providus"},
    {"name": "Jaiz Bank", "code": "301", "popular": False, "aliases": "jaiz"},
    {"name": "VFD Microfinance Bank", "code": "566", "popular": False, "aliases": "vbank vfd mfb"},
]

_CURATED_BY_CODE: Dict[str, Dict[str, Any]] = {str(b["code"]): b for b in NIGERIAN_BANKS}
_POPULAR_CODE_ORDER: Dict[str, int] = {
    str(b["code"]): idx for idx, b in enumerate(NIGERIAN_BANKS) if b.get("popular")
}

_BANK_CACHE: Dict[str, Any] = {"fetched_at": 0.0, "banks": []}


def _merge_and_rank_banks(raw_banks: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    """
    Merge Paystack's full Nigerian bank catalog with our curated top fintech/bank entries,
    deduplicate by bank code, attach search aliases, and pin popular banks at the top.
    """
    by_code: Dict[str, Dict[str, Any]] = {}

    for b in NIGERIAN_BANKS:
        code = str(b["code"]).strip()
        by_code[code] = {
            "name": str(b["name"]).strip(),
            "code": code,
            "popular": bool(b.get("popular", False)),
            "aliases": str(b.get("aliases") or "").strip(),
        }

    for item in raw_banks:
        name = str(item.get("name") or "").strip()
        code = str(item.get("code") or "").strip()
        if not name or not code:
            continue
        curated = _CURATED_BY_CODE.get(code)
        if curated:
            # Keep clean short label (e.g. "OPay") while keeping Paystack's full name searchable via aliases
            extra_alias = name.lower() if name.lower() != curated["name"].lower() else ""
            merged_aliases = " ".join(
                part for part in (curated.get("aliases", ""), extra_alias) if part
            ).strip()
            by_code[code] = {
                "name": curated["name"],
                "code": code,
                "popular": bool(curated.get("popular", False)),
                "aliases": merged_aliases,
            }
        elif code not in by_code:
            by_code[code] = {
                "name": name,
                "code": code,
                "popular": False,
                "aliases": "",
            }

    popular_rows = [
        by_code[code]
        for code in sorted(_POPULAR_CODE_ORDER.keys(), key=lambda c: _POPULAR_CODE_ORDER[c])
        if code in by_code
    ]
    other_rows = sorted(
        [entry for code, entry in by_code.items() if code not in _POPULAR_CODE_ORDER],
        key=lambda entry: entry["name"].lower(),
    )
    return popular_rows + other_rows


def list_banks(secret_key: Optional[str] = None) -> list[Dict[str, Any]]:
    """
    Return the complete searchable list of Nigerian banks and fintechs.
    Pins popular fintechs/banks (OPay, PalmPay, Kuda, Moniepoint, GTBank, Access, Zenith, First Bank, UBA)
    at the top and fetches all pages from Paystack /bank when a key is configured.
    """
    now = time.time()
    if _BANK_CACHE["banks"] and (now - float(_BANK_CACHE["fetched_at"])) < 3600:
        return list(_BANK_CACHE["banks"])

    lookup_key = _resolve_lookup_key(secret_key=secret_key)
    if _is_demo_mode(secret_key=lookup_key) or not lookup_key.startswith("sk_"):
        return _merge_and_rank_banks([])

    try:
        headers = _get_headers(secret_key=lookup_key)
        fetched: list[Dict[str, Any]] = []
        next_cursor: Optional[str] = None
        for page_idx in range(5):
            params: Dict[str, Any] = {"country": "nigeria", "perPage": 200}
            if next_cursor:
                params["use_cursor"] = "true"
                params["next"] = next_cursor
            resp = requests.get(f"{PAYSTACK_BASE_URL}/bank", params=params, headers=headers, timeout=8.0)
            body = resp.json()
            if not (body.get("status") and isinstance(body.get("data"), list)):
                break
            batch = body["data"]
            fetched.extend(batch)
            meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
            cursor = str(meta.get("next") or "").strip()
            if not cursor or cursor == next_cursor or len(batch) < 200:
                break
            next_cursor = cursor

        if fetched:
            merged = _merge_and_rank_banks(fetched)
            _BANK_CACHE["banks"] = merged
            _BANK_CACHE["fetched_at"] = now
            return list(merged)
    except Exception as exc:
        logger.debug("Paystack /bank fetch failed, using curated bank list: %s", exc)

    return _merge_and_rank_banks([])


def resolve_bank_account(
    account_number: str,
    bank_code: str = "",
    bank_name: str = "",
    secret_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Resolve a 10-digit Nigerian NUBAN account name via Paystack GET /bank/resolve.
    Normalizes 11-digit Nigerian wallet numbers starting with '0' (e.g. 0913... -> 913...).
    Falls back cleanly with an honest demo_mode notice when no live Paystack key is configured.
    """
    digits = "".join(ch for ch in (account_number or "") if ch.isdigit())
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if not re.fullmatch(r"\d{10}", digits):
        raise PaystackError("Enter a valid 10-digit NUBAN bank account number.")

    clean_code = (bank_code or "").strip()
    clean_bank_name = (bank_name or "").strip()
    banks_list = list_banks(secret_key=secret_key)
    if not clean_code and clean_bank_name:
        low_target = clean_bank_name.lower()
        for b in banks_list:
            haystack = f"{b.get('name', '')} {b.get('aliases', '')}".lower()
            if b["name"].lower() == low_target or low_target in haystack:
                clean_code = b["code"]
                clean_bank_name = b["name"]
                break
    elif clean_code and not clean_bank_name:
        for b in banks_list:
            if b["code"] == clean_code:
                clean_bank_name = b["name"]
                break

    if not clean_code:
        raise PaystackError("Select a bank or fintech (e.g. OPay, PalmPay, GTBank) to resolve the account.")

    resolve_env_key = os.getenv("PAYSTACK_RESOLVE_KEY", "").strip()
    lookup_key = _resolve_lookup_key(secret_key=secret_key)
    has_live_key = bool(lookup_key.startswith("sk_"))
    if not has_live_key or _is_demo_mode(secret_key=lookup_key):
        return {
            "verified": False,
            "demo_mode": True,
            "account_number": digits,
            "bank_code": clean_code,
            "bank_name": clean_bank_name or clean_code,
            "account_name": "",
            "message": "Demo mode active (no live Paystack key). Enter your account name manually or link a Paystack Secret Key for instant NUBAN lookup.",
        }

    url = f"{PAYSTACK_BASE_URL}/bank/resolve"
    try:
        resp = requests.get(
            url,
            params={"account_number": digits, "bank_code": clean_code},
            headers=_get_headers(secret_key=lookup_key),
            timeout=10.0,
        )
        body = resp.json()
    except requests.exceptions.RequestException as exc:
        raise PaystackError(f"Network error resolving NUBAN account: {exc}") from exc
    except Exception as exc:
        raise PaystackError(f"Unexpected error resolving NUBAN account: {exc}") from exc

    if not body.get("status"):
        msg = str(body.get("message") or "Could not resolve account number with selected bank.")
        low_msg = msg.lower()
        if getattr(resp, "status_code", None) == 429 or "limit" in low_msg or "test mode" in low_msg:
            if not resolve_env_key:
                raise PaystackError(
                    "Paystack test-mode daily NUBAN lookup limit reached. Enter account name manually or set PAYSTACK_RESOLVE_KEY."
                )
            raise PaystackError("Paystack daily NUBAN lookup limit reached. Enter account name manually.")
        raise PaystackError(msg)

    data = body.get("data") or {}
    acct_name = str(data.get("account_name") or "").strip()
    if not acct_name:
        raise PaystackError("Bank did not return an account name for that NUBAN.")

    return {
        "verified": True,
        "demo_mode": False,
        "account_number": str(data.get("account_number") or digits),
        "bank_code": clean_code,
        "bank_name": clean_bank_name or clean_code,
        "account_name": acct_name,
        "message": f"Resolved via Paystack: {acct_name}",
    }


def verify_secret_key(secret_key: str) -> Dict[str, Any]:
    """Validate a Paystack Secret Key live against Paystack's /bank endpoint."""
    key = (secret_key or "").strip()
    if not re.fullmatch(r"sk_(?:test|live)_[A-Za-z0-9_]{12,}", key):
        return {
            "valid": False,
            "message": "Key must start with sk_test_ or sk_live_ with valid alphanumeric characters.",
        }
    try:
        resp = requests.get(
            f"{PAYSTACK_BASE_URL}/bank?country=nigeria&perPage=1",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            timeout=5.0,
        )
        body = resp.json() if resp.content else {}
        if resp.status_code == 200 and body.get("status"):
            return {"valid": True, "message": "Paystack API key verified successfully."}
        msg = body.get("message") or f"Paystack rejected this key (HTTP {resp.status_code})."
        return {"valid": False, "message": str(msg)}
    except requests.exceptions.RequestException as exc:
        return {"valid": False, "message": f"Network error reaching Paystack: {exc}"}
    except Exception as exc:
        return {"valid": False, "message": f"Verification error: {exc}"}


def verify_webhook_signature(
    raw_body: bytes,
    signature: str,
    secret_key: Optional[str] = None,
) -> bool:
    """Verify Paystack HMAC-SHA512 webhook signature (`x-paystack-signature`)."""
    sig = (signature or "").strip().lower()
    if not sig or not raw_body:
        return False
    key = (secret_key or "").strip() or os.getenv("PAYSTACK_SECRET_KEY", "").strip() or PAYSTACK_SECRET_KEY
    if not key:
        return False
    expected = hmac.new(key.encode("utf-8"), raw_body, hashlib.sha512).hexdigest().lower()
    return hmac.compare_digest(expected, sig)


def create_transfer_recipient(
    name: str,
    account_number: str,
    bank_code: str,
    secret_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Create a Paystack NUBAN transfer recipient for Naira bank payouts (SOL -> Naira off-ramp).
    Falls back cleanly in demo mode when no live Paystack key is configured.
    """
    digits = "".join(ch for ch in (account_number or "") if ch.isdigit())
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if not re.fullmatch(r"\d{10}", digits):
        raise PaystackError("Enter a valid 10-digit NUBAN account number.")

    clean_code = (bank_code or "").strip()
    if not clean_code:
        raise PaystackError("Bank code is required to create a payout recipient.")
    clean_name = (name or "").strip() or f"Seller {digits[-4:]}"

    eff_key = (secret_key or "").strip() or os.getenv("PAYSTACK_SECRET_KEY", "").strip() or PAYSTACK_SECRET_KEY
    if not eff_key.startswith("sk_") or _is_demo_mode(secret_key=secret_key):
        return {
            "recipient_code": f"RCP_DEMO_{digits[-6:]}",
            "account_number": digits,
            "bank_code": clean_code,
            "name": clean_name,
            "demo_mode": True,
        }

    url = f"{PAYSTACK_BASE_URL}/transferrecipient"
    payload = {
        "type": "nuban",
        "name": clean_name,
        "account_number": digits,
        "bank_code": clean_code,
        "currency": "NGN",
    }
    try:
        resp = requests.post(url, json=payload, headers=_get_headers(secret_key=secret_key), timeout=12.0)
        body = resp.json()
    except requests.exceptions.RequestException as exc:
        raise PaystackError(f"Network error creating Paystack recipient: {exc}") from exc
    except Exception as exc:
        raise PaystackError(f"Unexpected error creating Paystack recipient: {exc}") from exc

    if not body.get("status"):
        raise PaystackError(str(body.get("message") or "Could not create Paystack payout recipient."))

    data = body.get("data") or {}
    rec_code = str(data.get("recipient_code") or "").strip()
    if not rec_code:
        raise PaystackError("Paystack did not return a recipient_code.")

    return {
        "recipient_code": rec_code,
        "account_number": digits,
        "bank_code": clean_code,
        "name": str(data.get("name") or clean_name),
        "demo_mode": False,
    }


def initiate_transfer(
    amount_naira: float,
    recipient_code: str,
    reason: str = "Solabort SOL off-ramp payout",
    reference: str = "",
    secret_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Initiate a Naira bank payout via Paystack POST /transfer (SOL -> Naira off-ramp).
    Returns `payout_status` (`success`, `pending`, `otp`, or `manual_required`) cleanly.
    """
    try:
        ngn = float(amount_naira)
    except (TypeError, ValueError) as exc:
        raise PaystackError("Payout amount must be a valid number.") from exc
    amount_kobo = int(round(ngn * 100))
    if amount_kobo < 10000:
        raise PaystackError("Minimum Naira bank payout is ₦100.")

    rec = (recipient_code or "").strip()
    if not rec:
        raise PaystackError("Missing Paystack recipient_code.")

    clean_ref = re.sub(r"[^a-zA-Z0-9_\-]", "", (reference or "").strip()).lower()
    if not clean_ref or len(clean_ref) < 16:
        clean_ref = f"sol_payout_{uuid.uuid4().hex[:14]}"

    eff_key = (secret_key or "").strip() or os.getenv("PAYSTACK_SECRET_KEY", "").strip() or PAYSTACK_SECRET_KEY
    if not eff_key.startswith("sk_") or _is_demo_mode(secret_key=secret_key) or rec.startswith("RCP_DEMO_"):
        return {
            "transferred": False,
            "manual_required": True,
            "demo_mode": True,
            "status": "manual_required",
            "transfer_code": "",
            "reference": clean_ref,
            "amount_naira": round(amount_kobo / 100.0, 2),
            "message": "Paystack demo mode active — merchant manual Naira transfer required.",
        }

    url = f"{PAYSTACK_BASE_URL}/transfer"
    payload = {
        "source": "balance",
        "amount": amount_kobo,
        "recipient": rec,
        "reason": (reason or "Solabort SOL cashout")[:100],
        "reference": clean_ref,
    }
    try:
        resp = requests.post(url, json=payload, headers=_get_headers(secret_key=secret_key), timeout=15.0)
        body = resp.json()
    except requests.exceptions.RequestException as exc:
        return {
            "transferred": False,
            "manual_required": True,
            "demo_mode": False,
            "status": "manual_required",
            "transfer_code": "",
            "reference": clean_ref,
            "amount_naira": round(amount_kobo / 100.0, 2),
            "message": f"Paystack transfer network error ({exc}) — merchant manual payout required.",
        }

    if not body.get("status"):
        err_msg = str(body.get("message") or "Paystack transfer could not be initiated.")
        # Starter businesses or insufficient Paystack NGN balance gracefully fall back to manual payout
        return {
            "transferred": False,
            "manual_required": True,
            "demo_mode": False,
            "status": "manual_required",
            "transfer_code": "",
            "reference": clean_ref,
            "amount_naira": round(amount_kobo / 100.0, 2),
            "message": f"Paystack auto-payout unavailable ({err_msg}) — queued for merchant bank payout.",
        }

    data = body.get("data") or {}
    t_status = str(data.get("status") or "pending").lower()
    return {
        "transferred": t_status in ("success", "pending", "otp"),
        "manual_required": False,
        "demo_mode": False,
        "status": t_status,
        "transfer_code": str(data.get("transfer_code") or ""),
        "reference": str(data.get("reference") or clean_ref),
        "amount_naira": round(amount_kobo / 100.0, 2),
        "message": f"Paystack Naira transfer {t_status} ({data.get('transfer_code') or clean_ref}).",
    }
