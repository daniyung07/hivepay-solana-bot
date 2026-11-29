"""
routers/pollar_router.py
Public configuration and Pollar/Supabase wallet & transaction bridge endpoints.
"""

from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException, Request

import command_router
import config as _cfg
from routers.deps import extract_auth_token, is_platform_admin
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
        "usdc_mint": getattr(_cfg, "SOLANA_USDC_MINT", ""),
        "cluster": getattr(_cfg, "SOLANA_CLUSTER", "devnet"),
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
            if is_platform_admin(merchant) or (
                supabase_bridge.canonical_phone_key(phone)
                == supabase_bridge.canonical_phone_key(merchant.get("phone") or "")
            ):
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


def _clean_pollar_tx(tx: dict) -> dict:
    if not isinstance(tx, dict):
        return tx
    memo = str(tx.get("memo") or "")
    if "hivepay" in memo.lower():
        cleaned = re.sub(r"\bHivePay\b", "Solabort", memo, flags=re.IGNORECASE)
        return {**tx, "memo": cleaned}
    return tx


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

    pay_url = solana_engine.build_solana_pay_url(
        recipient_pubkey_str=recipient,
        amount_sol=amt if tok == "SOL" else None,
        label="Solabort Checkout",
        message=memo,
    )
    if tok == "USDC":
        usdc_mint = getattr(_cfg, "SOLANA_USDC_MINT", "4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU")
        sep = "&" if "?" in pay_url else "?"
        pay_url = f"{pay_url}{sep}amount={amt:g}&spl-token={usdc_mint}"
    return {
        "success": True,
        "token": tok,
        "unsigned_tx_b64": None,
        "solana_pay_url": pay_url,
    }
