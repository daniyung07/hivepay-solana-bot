"""
push_engine.py
VAPID Web Push key management and encrypted push delivery via Chrome / Firefox / Edge
Service Workers even when the Solabort dashboard tab is completely closed.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import threading
from typing import Any, Dict, Optional

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

import solana_db

logger = logging.getLogger("SolabortWebPush")
_VAPID_LOCK = threading.Lock()


def _public_key_b64url(vapid: Vapid) -> str:
    raw_pub = vapid.public_key.public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    return base64.urlsafe_b64encode(raw_pub).rstrip(b"=").decode("ascii")


def _load_vapid_from_env() -> Optional[Vapid]:
    env_priv = os.getenv("VAPID_PRIVATE_KEY", "").strip()
    if not env_priv:
        return None
    normalized = env_priv.replace("\\n", "\n").strip()
    if "BEGIN " in normalized:
        return Vapid.from_pem(normalized.encode("utf-8"))
    return Vapid.from_string(normalized)


def get_vapid_claim_sub() -> str:
    """Return a valid VAPID mailto/https subject claim string."""
    raw = (
        os.getenv("VAPID_CLAIM_EMAIL", "").strip()
        or os.getenv("MERCHANT_EMAIL", "").strip()
        or "alerts@solabort.app"
    )
    if raw.startswith("mailto:") or raw.startswith("https://"):
        return raw
    return f"mailto:{raw}"


def get_or_create_vapid_keys(db_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Resolve active VAPID public/private keypair from env vars or persist a newly
    generated NIST P-256 keypair inside SQLite `system_kv` so pushes survive restarts.
    """
    with _VAPID_LOCK:
        env_vapid = _load_vapid_from_env()
        if env_vapid is not None:
            env_pub = os.getenv("VAPID_PUBLIC_KEY", "").strip() or _public_key_b64url(env_vapid)
            pem_raw = env_vapid.private_pem()
            pem_str = pem_raw.decode("utf-8") if isinstance(pem_raw, bytes) else str(pem_raw)
            return {
                "public_key": env_pub,
                "private_pem": pem_str,
                "vapid": env_vapid,
                "subject": get_vapid_claim_sub(),
            }

        saved_pem = solana_db.get_system_kv("vapid_private_key_pem", db_path=db_path)
        saved_pub = solana_db.get_system_kv("vapid_public_key", db_path=db_path)
        if saved_pem and saved_pub:
            try:
                vapid = Vapid.from_pem(saved_pem.encode("utf-8"))
                return {
                    "public_key": saved_pub,
                    "private_pem": saved_pem,
                    "vapid": vapid,
                    "subject": get_vapid_claim_sub(),
                }
            except Exception as exc:
                logger.warning("Stored VAPID PEM invalid (%s); regenerating keys.", exc)

        vapid = Vapid()
        vapid.generate_keys()
        pub_b64 = _public_key_b64url(vapid)
        pem_raw = vapid.private_pem()
        pem_str = pem_raw.decode("utf-8") if isinstance(pem_raw, bytes) else str(pem_raw)
        solana_db.set_system_kv("vapid_public_key", pub_b64, db_path=db_path)
        solana_db.set_system_kv("vapid_private_key_pem", pem_str, db_path=db_path)
        return {
            "public_key": pub_b64,
            "private_pem": pem_str,
            "vapid": vapid,
            "subject": get_vapid_claim_sub(),
        }


def get_vapid_public_key(db_path: Optional[str] = None) -> str:
    """Return the URL-safe Base64 uncompressed P-256 public key for PushManager.subscribe()."""
    return str(get_or_create_vapid_keys(db_path=db_path)["public_key"])


def send_web_push_to_merchant(
    merchant_id: int,
    payload: Dict[str, Any],
    db_path: Optional[str] = None,
    ttl: int = 86400,
) -> Dict[str, int]:
    """
    Send encrypted Web Push notifications to every subscribed browser for a merchant.
    Automatically prunes endpoints returning HTTP 404/410 Gone.
    """
    mid = int(merchant_id)
    settings = solana_db.get_merchant_settings(mid, db_path=db_path) or {}
    if not settings.get("enable_chrome_notifications", True):
        return {"sent": 0, "failed": 0, "pruned": 0}

    subs = solana_db.list_push_subscriptions(mid, db_path=db_path)
    if not subs:
        return {"sent": 0, "failed": 0, "pruned": 0}

    keys_bundle = get_or_create_vapid_keys(db_path=db_path)
    vapid_obj = keys_bundle["vapid"]
    claims = {"sub": keys_bundle["subject"]}
    body_json = json.dumps(payload or {})

    sent = 0
    failed = 0
    pruned = 0
    for sub in subs:
        sub_info = {
            "endpoint": sub["endpoint"],
            "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
        }
        try:
            webpush(
                subscription_info=sub_info,
                data=body_json,
                vapid_private_key=vapid_obj,
                vapid_claims=dict(claims),
                content_encoding="aes128gcm",
                ttl=ttl,
                timeout=10.0,
            )
            sent += 1
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (404, 410):
                solana_db.delete_push_subscription_by_endpoint(sub["endpoint"], db_path=db_path)
                pruned += 1
            else:
                failed += 1
                logger.warning("Web Push failed for merchant #%s (%s): %s", mid, status or "err", exc)
        except Exception as exc:
            failed += 1
            logger.warning("Web Push error for merchant #%s: %s", mid, exc)

    return {"sent": sent, "failed": failed, "pruned": pruned}


def send_web_push_async(
    merchant_id: int,
    payload: Dict[str, Any],
    db_path: Optional[str] = None,
    ttl: int = 86400,
) -> bool:
    """Dispatch background Web Push delivery without blocking command routing or webhooks."""
    mid = int(merchant_id)
    if solana_db._DB_PATH_OVERRIDE.get() is not None and not db_path:
        return False
    if not solana_db.has_push_subscriptions(mid, db_path=db_path):
        return False

    resolved_db = db_path or solana_db._DB_PATH_OVERRIDE.get() or os.getenv("SOLANA_DB_PATH") or solana_db.DB_PATH
    thread = threading.Thread(
        target=send_web_push_to_merchant,
        args=(mid, dict(payload or {})),
        kwargs={"db_path": resolved_db, "ttl": ttl},
        daemon=True,
    )
    thread.start()
    return True
