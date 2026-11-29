"""
supabase_bridge.py
Cloud Supabase (Postgres) persistence bridge for Solabort Pollar wallet bindings
and pending/confirmed SOL & USDC transfers, with automatic local SQLite fallback
when SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY is unset.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

try:
    from supabase import Client, create_client
except Exception:
    Client = Any  # type: ignore[misc,assignment]
    create_client = None  # type: ignore[assignment]

import solana_db

logger = logging.getLogger("SupabaseBridge")

_CLIENT_LOCK = threading.RLock()
_CACHED_KEY: tuple[str, str] = ("", "")
_CACHED_CLIENT: Optional[Client] = None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_phone_key(raw_phone: str) -> str:
    """
    Standardize a WhatsApp phone/handle so URL query params (?phone=...) and
    WhatsApp scraper handles resolve cleanly to the same identifier.
    """
    cleaned = (raw_phone or "").strip().lower()
    cleaned = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f]", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if cleaned.startswith("@"):
        return cleaned
    return f"@{cleaned}" if cleaned else ""


def phone_lookup_candidates(raw_phone: str) -> List[str]:
    """Return ordered lookup variants (`@+234...`, `+234...`, spaceless phone digits)."""
    cleaned = (raw_phone or "").strip().lower()
    cleaned = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f]", "", cleaned)
    if not cleaned:
        return []

    bare = cleaned.lstrip("@").strip()
    compact_bare = re.sub(r"\s+", "", bare)
    raw_candidates = [
        f"@{bare}",
        bare,
        f"@{compact_bare}",
        compact_bare,
    ]
    seen: List[str] = []
    for item in raw_candidates:
        if item and item not in seen:
            seen.append(item)
    return seen


def is_supabase_enabled() -> bool:
    """Return True when valid Supabase URL and service_role key are available and not disabled."""
    if os.getenv("FORCE_SQLITE_FALLBACK", "false").strip().lower() in ("1", "true", "yes"):
        return False
    url = os.getenv("SUPABASE_URL", "").strip()
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not url or not key or create_client is None:
        return False
    low = key.lower()
    if "your_" in low or "placeholder" in low or "xxxx" in low:
        return False
    return True


def get_supabase_client() -> Optional[Client]:
    """Return a cached Supabase service-role client, or None when running in SQLite fallback."""
    global _CACHED_KEY, _CACHED_CLIENT
    if not is_supabase_enabled():
        return None
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    with _CLIENT_LOCK:
        if _CACHED_CLIENT is not None and _CACHED_KEY == (url, key):
            return _CACHED_CLIENT
        _CACHED_CLIENT = create_client(url, key)
        _CACHED_KEY = (url, key)
        return _CACHED_CLIENT


def _mirror_pollar_user_to_sqlite(
    whatsapp_number: str,
    solana_address: str,
    wallet_type: str,
    pollar_user_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Persist Pollar user link in SQLite `pollar_users` and sync `users` table."""
    key = canonical_phone_key(whatsapp_number)
    now_iso = _utc_now_iso()
    clean_wtype = wallet_type if wallet_type in ("pollar_managed", "external") else "pollar_managed"

    conn = None
    try:
        conn = solana_db._get_connection(db_path)
        conn.execute("BEGIN IMMEDIATE;")
        uid = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO pollar_users (
                id, whatsapp_number, pollar_user_id, solana_address, wallet_type, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(whatsapp_number) DO UPDATE SET
                pollar_user_id = COALESCE(excluded.pollar_user_id, pollar_users.pollar_user_id),
                solana_address = excluded.solana_address,
                wallet_type = excluded.wallet_type,
                updated_at = excluded.updated_at;
            """,
            (uid, key, pollar_user_id, solana_address.strip(), clean_wtype, now_iso, now_iso),
        )
        conn.execute("COMMIT;")
        row = conn.execute(
            "SELECT * FROM pollar_users WHERE whatsapp_number = ?;",
            (key,),
        ).fetchone()
    except Exception:
        if conn:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()

    # Sync local bot `users` table (zero private key stored) so bot routes without re-onboarding
    try:
        solana_db.link_non_custodial_wallet(key, solana_address.strip(), db_path=db_path)
    except Exception as exc:
        logger.debug("SQLite user sync skipped during Pollar upsert: %s", exc)

    return dict(row) if row else {
        "whatsapp_number": key,
        "pollar_user_id": pollar_user_id,
        "solana_address": solana_address.strip(),
        "wallet_type": clean_wtype,
    }


def upsert_pollar_user(
    whatsapp_number: str,
    solana_address: str,
    wallet_type: str = "pollar_managed",
    pollar_user_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Save or update a Pollar/external Solana wallet mapping in Supabase (with SQLite fallback)."""
    key = canonical_phone_key(whatsapp_number)
    if not key:
        raise ValueError("whatsapp_number is required.")
    clean_addr = (solana_address or "").strip()
    if not clean_addr:
        raise ValueError("solana_address is required.")
    clean_wtype = wallet_type if wallet_type in ("pollar_managed", "external") else "pollar_managed"

    client = get_supabase_client()
    if client is not None:
        try:
            payload = {
                "whatsapp_number": key,
                "pollar_user_id": pollar_user_id,
                "solana_address": clean_addr,
                "wallet_type": clean_wtype,
                "updated_at": _utc_now_iso(),
            }
            res = (
                client.table("users")
                .upsert(payload, on_conflict="whatsapp_number")
                .execute()
            )
            data = res.data or []
            _mirror_pollar_user_to_sqlite(key, clean_addr, clean_wtype, pollar_user_id, db_path=db_path)
            if data:
                return data[0]
            return payload
        except Exception as exc:
            logger.warning("Supabase upsert_pollar_user failed; falling back to SQLite: %s", exc)

    return _mirror_pollar_user_to_sqlite(key, clean_addr, clean_wtype, pollar_user_id, db_path=db_path)


def get_pollar_user(
    whatsapp_number: str,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Lookup a user's linked Pollar/external Solana wallet from Supabase or SQLite fallback."""
    candidates = phone_lookup_candidates(whatsapp_number)
    if not candidates:
        return None

    client = get_supabase_client()
    if client is not None:
        try:
            res = (
                client.table("users")
                .select("*")
                .in_("whatsapp_number", candidates)
                .limit(1)
                .execute()
            )
            rows = res.data or []
            if rows:
                return rows[0]
        except Exception as exc:
            logger.warning("Supabase get_pollar_user failed; checking SQLite fallback: %s", exc)

    conn = None
    try:
        conn = solana_db._get_connection(db_path)
        placeholders = ", ".join("?" for _ in candidates)
        row = conn.execute(
            f"SELECT * FROM pollar_users WHERE whatsapp_number IN ({placeholders}) LIMIT 1;",
            tuple(candidates),
        ).fetchone()
        return dict(row) if row else None
    finally:
        if conn:
            conn.close()


def create_pollar_transaction(
    sender_phone: str,
    recipient_address: str,
    amount: float,
    token: str = "SOL",
    recipient_phone: Optional[str] = None,
    tx_type: str = "SEND",
    reference_id: Optional[str] = None,
    memo: Optional[str] = None,
    merchant_id: Optional[int] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a `pending` Pollar transfer row and return it with its UUID `id`."""
    sender_key = canonical_phone_key(sender_phone)
    recip_phone_key = canonical_phone_key(recipient_phone) if recipient_phone else None
    clean_token = token.strip().upper()
    if clean_token not in ("SOL", "USDC"):
        clean_token = "SOL"
    clean_addr = (recipient_address or "").strip()
    if not clean_addr:
        raise ValueError("recipient_address is required.")
    eff_merchant_id = int(merchant_id) if merchant_id is not None else None
    tx_id = str(uuid.uuid4())
    now_iso = _utc_now_iso()

    row_payload = {
        "id": tx_id,
        "sender_phone": sender_key,
        "recipient_phone": recip_phone_key,
        "recipient_address": clean_addr,
        "amount": float(amount),
        "token": clean_token,
        "tx_type": tx_type,
        "reference_id": reference_id,
        "memo": memo or "",
        "status": "pending",
        "tx_signature": None,
        "confirmed_at": None,
        "notified_at": None,
        "created_at": now_iso,
        "merchant_id": eff_merchant_id,
    }

    client = get_supabase_client()
    if client is not None:
        try:
            sb_payload = {k: v for k, v in row_payload.items() if k != "merchant_id"}
            res = client.table("transactions").insert(sb_payload).execute()
            if res.data:
                return res.data[0]
            return row_payload
        except Exception as exc:
            logger.warning("Supabase create_pollar_transaction failed; falling back to SQLite: %s", exc)

    conn = None
    try:
        conn = solana_db._get_connection(db_path)
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            """
            INSERT INTO pollar_transactions (
                id, sender_phone, recipient_phone, recipient_address, amount, token,
                tx_type, reference_id, memo, status, tx_signature, confirmed_at, notified_at, created_at, merchant_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, NULL, ?, ?);
            """,
            (
                tx_id,
                sender_key,
                recip_phone_key,
                clean_addr,
                float(amount),
                clean_token,
                tx_type,
                reference_id,
                memo or "",
                now_iso,
                eff_merchant_id,
            ),
        )
        conn.execute("COMMIT;")
        return row_payload
    except Exception:
        if conn:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def get_pollar_transaction(tx_id: str, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch a single Pollar transaction by UUID."""
    clean_id = (tx_id or "").strip()
    if not clean_id:
        return None

    client = get_supabase_client()
    if client is not None:
        try:
            res = client.table("transactions").select("*").eq("id", clean_id).limit(1).execute()
            if res.data:
                return res.data[0]
        except Exception as exc:
            logger.warning("Supabase get_pollar_transaction failed; checking SQLite: %s", exc)

    conn = None
    try:
        conn = solana_db._get_connection(db_path)
        row = conn.execute("SELECT * FROM pollar_transactions WHERE id = ?;", (clean_id,)).fetchone()
        return dict(row) if row else None
    finally:
        if conn:
            conn.close()


def confirm_pollar_transaction(
    tx_id: str,
    tx_signature: str,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Mark a `pending` Pollar transaction `confirmed` with its on-chain signature."""
    clean_id = (tx_id or "").strip()
    clean_sig = (tx_signature or "").strip()
    if not clean_id or not clean_sig:
        raise ValueError("tx_id and tx_signature are required.")
    now_iso = _utc_now_iso()

    client = get_supabase_client()
    if client is not None:
        try:
            res = (
                client.table("transactions")
                .update(
                    {
                        "status": "confirmed",
                        "tx_signature": clean_sig,
                        "confirmed_at": now_iso,
                    }
                )
                .eq("id", clean_id)
                .eq("status", "pending")
                .execute()
            )
            if res.data:
                return res.data[0]
            return get_pollar_transaction(clean_id, db_path=db_path)
        except Exception as exc:
            logger.warning("Supabase confirm_pollar_transaction failed; updating SQLite: %s", exc)

    conn = None
    try:
        conn = solana_db._get_connection(db_path)
        conn.execute("BEGIN IMMEDIATE;")
        dup = conn.execute(
            "SELECT id FROM pollar_transactions WHERE tx_signature = ? AND id != ?;",
            (clean_sig, clean_id),
        ).fetchone()
        if dup is not None:
            raise ValueError("Transaction signature already used for another payment.")
        conn.execute(
            """
            UPDATE pollar_transactions
            SET status = 'confirmed', tx_signature = ?, confirmed_at = ?
            WHERE id = ? AND status = 'pending';
            """,
            (clean_sig, now_iso, clean_id),
        )
        conn.execute("COMMIT;")
        row = conn.execute("SELECT * FROM pollar_transactions WHERE id = ?;", (clean_id,)).fetchone()
        return dict(row) if row else None
    except Exception:
        if conn:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def list_confirmed_unnotified_transactions(
    limit: int = 20,
    merchant_id: Optional[int] = None,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Poll transactions marked `confirmed` that haven't triggered WhatsApp/ElevenLabs notifications yet."""
    safe_limit = max(1, min(int(limit), 50))
    client = get_supabase_client()
    if client is not None:
        try:
            res = (
                client.table("transactions")
                .select("*")
                .eq("status", "confirmed")
                .is_("notified_at", "null")
                .order("confirmed_at", desc=False)
                .limit(safe_limit)
                .execute()
            )
            return list(res.data or [])
        except Exception as exc:
            logger.warning("Supabase list_confirmed_unnotified failed; checking SQLite: %s", exc)

    conn = None
    try:
        conn = solana_db._get_connection(db_path)
        if merchant_id is not None:
            rows = conn.execute(
                """
                SELECT * FROM pollar_transactions
                WHERE status = 'confirmed' AND notified_at IS NULL AND merchant_id = ?
                ORDER BY confirmed_at ASC
                LIMIT ?;
                """,
                (int(merchant_id), safe_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM pollar_transactions
                WHERE status = 'confirmed' AND notified_at IS NULL
                ORDER BY confirmed_at ASC
                LIMIT ?;
                """,
                (safe_limit,),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        if conn:
            conn.close()


def mark_transaction_notified(tx_id: str, db_path: Optional[str] = None) -> bool:
    """Atomically stamp `notified_at` so each confirmed Pollar TX triggers exactly one WhatsApp receipt."""
    clean_id = (tx_id or "").strip()
    if not clean_id:
        return False
    now_iso = _utc_now_iso()

    client = get_supabase_client()
    if client is not None:
        try:
            res = (
                client.table("transactions")
                .update({"notified_at": now_iso})
                .eq("id", clean_id)
                .is_("notified_at", "null")
                .execute()
            )
            return bool(res.data)
        except Exception as exc:
            logger.warning("Supabase mark_transaction_notified failed; updating SQLite: %s", exc)

    conn = None
    try:
        conn = solana_db._get_connection(db_path)
        conn.execute("BEGIN IMMEDIATE;")
        cur = conn.execute(
            """
            UPDATE pollar_transactions
            SET notified_at = ?
            WHERE id = ? AND notified_at IS NULL;
            """,
            (now_iso, clean_id),
        )
        conn.execute("COMMIT;")
        return cur.rowcount > 0
    except Exception:
        if conn:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()
