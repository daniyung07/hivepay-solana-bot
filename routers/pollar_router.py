"""
routers/pollar_router.py
Public configuration and Pollar/Supabase wallet & transaction bridge endpoints.
"""

from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException, Request

import command_router
import config as _cfg
from routers.deps import (
    extract_auth_token,
    is_placeholder_phone,
    is_platform_admin,
    resolve_merchant_whatsapp_phone,
)
import solana_db
import solana_engine
import supabase_bridge

router = APIRouter()


@router.get("/api/pollar/config")
def api_pollar_public_config():
    """Return non-secret public configuration used by the /web-portal SPA."""
    return {
        "supabase_enabled": supabase_bridge.is_supabase_enabled(),
        "supabase_url": getattr(_cfg, "SUPABASE_URL", ""),
        "supabase_publishable_key": getattr(_cfg, "SUPABASE_PUBLISHABLE_KEY", ""),
        "usdc_mint": _cfg.get_solana_usdc_mint(),
        "cluster": _cfg.get_solana_cluster(),
    }


@router.post("/api/pollar/connect")
async def api_pollar_connect(request: Request):
    """Persist a user's Pollar/Phantom Solana wallet link (requires session or signed connect token)."""
    body = await request.json()
    phone = str(body.get("phone") or "").strip()
    wallet = str(body.get("solana_address") or "").strip()
    pollar_user_id = str(body.get("pollar_user_id") or "").strip()
    wallet_type = str(body.get("wallet_type") or "pollar_managed").strip()
    connect_token = str(body.get("connect_token") or request.query_params.get("token") or "").strip()

    if not phone:
        raise HTTPException(status_code=400, detail="WhatsApp phone number is required.")

    authorized = False
    auth_tok = extract_auth_token(request)
    if auth_tok:
        ctx = solana_db.get_merchant_by_session_token(auth_tok)
        if ctx:
            merchant = ctx["merchant"]
            req_key = supabase_bridge.canonical_phone_key(phone)
            acct_key = supabase_bridge.canonical_phone_key(merchant.get("phone") or "")
            conn_wa = resolve_merchant_whatsapp_phone(merchant, allow_account_fallback=False)
            conn_key = supabase_bridge.canonical_phone_key(conn_wa) if conn_wa else ""
            if is_platform_admin(merchant) or req_key == acct_key or (conn_key and req_key == conn_key):
                authorized = True

    if not authorized and command_router.verify_pollar_connect_token(phone, connect_token):
        authorized = True

    if not authorized:
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid authentication / signed Pollar connect link.",
        )

    if not solana_engine.is_valid_pubkey(wallet):
        raise HTTPException(status_code=400, detail="Invalid Solana public address.")

    saved = supabase_bridge.upsert_pollar_user(
        whatsapp_number=phone,
        pollar_user_id=pollar_user_id or None,
        solana_address=wallet,
        wallet_type=wallet_type,
    )
    return {"success": True, "user": saved}


def _find_merchant_for_pollar_tx(tx: dict) -> dict | None:
    """Resolve the owning merchant for a Pollar transaction (by merchant_id or self-deposit phone/wallet)."""
    mid = tx.get("merchant_id")
    if mid is not None:
        try:
            acc = solana_db.get_merchant_by_id(int(mid))
            if acc and acc.get("merchant"):
                return acc["merchant"]
        except Exception:
            pass

    sender_raw = str(tx.get("sender_phone") or "").strip().lstrip("@")
    recip_raw = str(tx.get("recipient_phone") or "").strip().lstrip("@")
    recip_addr = str(tx.get("recipient_address") or "").strip()
    if sender_raw and (not recip_raw or sender_raw.lower() == recip_raw.lower()) and recip_addr:
        conn = None
        try:
            conn = solana_db._get_connection()
            digits = "".join(ch for ch in sender_raw if ch.isdigit())
            candidates = {sender_raw, f"+{digits}"} if digits else {sender_raw}
            placeholders = ", ".join("?" for _ in candidates)
            row = conn.execute(
                f"SELECT id FROM merchant_accounts WHERE phone IN ({placeholders}) LIMIT 1;",
                tuple(candidates),
            ).fetchone()
            if row:
                acc = solana_db.get_merchant_by_id(int(row["id"]))
                if acc and acc.get("merchant"):
                    m = acc["merchant"]
                    if (m.get("wallet") or "").strip() == recip_addr:
                        return m
        except Exception:
            pass
        finally:
            if conn:
                conn.close()
    return None


def _clean_pollar_tx(tx: dict) -> dict:
    if not isinstance(tx, dict):
        return tx
    out = dict(tx)
    memo = str(out.get("memo") or "")
    if "hivepay" in memo.lower():
        out["memo"] = re.sub(r"\bHivePay\b", "Solabort", memo, flags=re.IGNORECASE)

    merchant = _find_merchant_for_pollar_tx(out)
    if merchant:
        live_wa = resolve_merchant_whatsapp_phone(merchant, allow_account_fallback=False)
        acct_key = supabase_bridge.canonical_phone_key(merchant.get("phone") or "")
        sender_key = supabase_bridge.canonical_phone_key(str(out.get("sender_phone") or ""))
        recip_key = supabase_bridge.canonical_phone_key(str(out.get("recipient_phone") or ""))
        is_self_deposit = bool(sender_key and (not recip_key or sender_key == recip_key))
        if live_wa:
            live_handle = solana_db._wallet_table_handle(live_wa)
            if is_self_deposit and (sender_key == acct_key or is_placeholder_phone(sender_key)):
                out["sender_phone"] = live_handle
                if out.get("recipient_phone"):
                    out["recipient_phone"] = live_handle
            elif recip_key and (recip_key == acct_key or is_placeholder_phone(recip_key)):
                out["recipient_phone"] = live_handle

    if is_placeholder_phone(out.get("sender_phone")):
        out["sender_phone"] = ""
    if is_placeholder_phone(out.get("recipient_phone")):
        out["recipient_phone"] = None
    return out


@router.get("/api/pollar/tx/{tx_id}")
def api_pollar_get_tx(tx_id: str):
    """Fetch a pending/confirmed Pollar payment intent (fallback & health bridge)."""
    tx = supabase_bridge.get_pollar_transaction(tx_id)
    if not tx:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    return {"success": True, "transaction": _clean_pollar_tx(tx)}


@router.post("/api/pollar/tx/{tx_id}/confirm")
async def api_pollar_confirm_tx(tx_id: str, request: Request):
    """Verify an on-chain transaction signature and confirm a Pollar payment."""
    body = await request.json()
    sig = str(body.get("tx_signature") or "").strip()
    if not sig:
        raise HTTPException(status_code=400, detail="tx_signature is required.")

    tx = supabase_bridge.get_pollar_transaction(tx_id)
    if not tx:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    if str(tx.get("status") or "").lower() != "pending":
        raise HTTPException(status_code=400, detail="Transaction is already resolved.")

    tok = str(tx.get("token") or "SOL").strip().upper()
    amt = float(tx.get("amount") or 0.0)
    try:
        vres = solana_engine.verify_transaction_signature(
            sig,
            expected_recipient=tx.get("recipient_address"),
            expected_lamports=int(round(amt * solana_engine.LAMPORTS_PER_SOL)) if tok == "SOL" else None,
            expected_token=tok,
            expected_token_amount=amt if tok == "USDC" else None,
        )
    except solana_engine.SolanaEngineError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if not vres.get("verified"):
        raise HTTPException(
            status_code=400,
            detail=vres.get("error") or "On-chain transaction signature could not be verified.",
        )

    try:
        updated = supabase_bridge.confirm_pollar_transaction(
            tx_id=tx_id,
            tx_signature=vres.get("signature") or sig,
        )
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))

    if not updated:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    return {"success": True, "transaction": updated}


@router.post("/api/pollar/tx/{tx_id}/prepare-direct")
async def api_pollar_prepare_direct_tx(tx_id: str, request: Request):
    """Build an unsigned SOL transaction or Solana Pay URI so browser wallets work directly."""
    body = await request.json()
    sender_pubkey = str(body.get("sender_pubkey") or "").strip()
    tx = supabase_bridge.get_pollar_transaction(tx_id)
    if not tx:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    if str(tx.get("status") or "").lower() != "pending":
        raise HTTPException(status_code=400, detail="Transaction is already resolved.")

    recipient = str(tx.get("recipient_address") or "").strip()
    amt = float(tx.get("amount") or 0.0)
    tok = str(tx.get("token") or "SOL").strip().upper()
    raw_memo = str(tx.get("memo") or f"Solabort Pollar Checkout {tx_id}").strip()
    memo = re.sub(r"\bHivePay\b", "Solabort", raw_memo, flags=re.IGNORECASE)

    if not solana_engine.is_valid_pubkey(recipient):
        raise HTTPException(status_code=400, detail="Invalid recipient Solana wallet address.")

    if tok == "SOL" and sender_pubkey:
        if not solana_engine.is_valid_pubkey(sender_pubkey):
            raise HTTPException(status_code=400, detail="Invalid sender Solana wallet address.")
        try:
            bundle = solana_engine.build_unsigned_transfer(
                sender_pubkey_str=sender_pubkey,
                recipient_pubkey_str=recipient,
                amount_sol=amt,
                memo=memo,
            )
            return {
                "success": True,
                "token": tok,
                "unsigned_tx_b64": bundle["unsigned_tx_b64"],
                "solana_pay_url": bundle["solana_pay_url"],
            }
        except solana_engine.SolanaEngineError as err:
            raise HTTPException(status_code=400, detail=str(err))

    usdc_mint = _cfg.get_solana_usdc_mint()
    pay_url = solana_engine.build_solana_pay_url(
        recipient_pubkey_str=recipient,
        amount_sol=amt,
        spl_token=usdc_mint if tok == "USDC" else None,
        label="Solabort Checkout",
        message=memo,
    )
    return {
        "success": True,
        "token": tok,
        "unsigned_tx_b64": None,
        "solana_pay_url": pay_url,
    }
