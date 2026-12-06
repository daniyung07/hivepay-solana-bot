"""
routers/dashboard_router.py
Authenticated merchant dashboard endpoints: wallet binding, deposits, withdrawals,
settings, profile, settlements, bot playground, isolated WhatsApp workers,
Paystack NUBAN bank resolver, and Server-Sent Events (/api/dashboard/stream).
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sqlite3
import tempfile
import uuid
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

import ai_solana
import command_router
from config import SOLANA_CLUSTER, SOLANA_USDC_MINT, get_solana_cluster, get_solana_usdc_mint
import paystack_engine
import push_engine
from session_manager import SessionLimitError, normalize_wa_pair_phone
import solana_db
import solana_engine
import supabase_bridge
import swap_engine
from swap_engine import SwapEngineError
from routers.deps import (
    extract_auth_token,
    get_authenticated_context,
    get_session_manager,
    looks_like_secret_key_or_seed,
    require_merchant_license,
    resolve_merchant_whatsapp_phone,
)
from routers.rate_limit import enforce_rate_limit

router = APIRouter()

PERSONAL_SETTINGS_FIELDS = frozenset(
    {
        "enable_chrome_notifications",
        "prefer_chrome_over_whatsapp_sign",
        "notify_all_incoming_chats",
    }
)


class DashboardProfileRequest(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    phone_verification_token: Optional[str] = ""
    current_password: Optional[str] = None
    new_password: Optional[str] = None


class PlaygroundCommandRequest(BaseModel):
    message: str
    role: Optional[str] = "buyer"


class DashboardWalletRequest(BaseModel):
    wallet_type: str
    solana_wallet: Optional[str] = ""
    regenerate: bool = False
    terms_accepted: bool = False


class DashboardWithdrawRequest(BaseModel):
    destination_wallet: str
    amount_sol: Optional[float] = None
    withdraw_all: bool = False


class DashboardDepositFaucetRequest(BaseModel):
    amount_sol: float = 0.5


class DashboardDepositPaystackRequest(BaseModel):
    amount_sol: float


class DashboardDepositPaystackVerifyRequest(BaseModel):
    reference: str


class DashboardDepositTransferRequest(BaseModel):
    amount_sol: float
    sender_pubkey: Optional[str] = None
    token: Optional[str] = "SOL"


class DashboardDepositPollarRequest(BaseModel):
    amount_sol: float
    token: Optional[str] = "SOL"


class DashboardSettingsRequest(BaseModel):
    enable_voice_receipts: Optional[bool] = None
    elevenlabs_voice_id: Optional[str] = None
    elevenlabs_api_key: Optional[str] = None
    clear_elevenlabs_key: bool = False
    enable_ai_natural_language: Optional[bool] = None
    enable_receipt_ocr: Optional[bool] = None
    enable_paystack_sales: Optional[bool] = None
    sol_naira_rate: Optional[float] = None
    base_usd_ngn_rate: Optional[float] = None
    merchant_profit_margin_naira: Optional[float] = None
    min_negotiation_margin_naira: Optional[float] = None
    paystack_secret_key: Optional[str] = None
    clear_paystack_key: bool = False
    enable_bounties: Optional[bool] = None
    enable_p2p_requests: Optional[bool] = None
    allow_self_commands: Optional[bool] = None
    enable_welcome_drip: Optional[bool] = None
    allowed_wallet_modes: Optional[str] = None
    bot_display_name: Optional[str] = None
    has_paystack_account: Optional[bool] = None
    payment_routing_mode: Optional[str] = None
    payout_bank_name: Optional[str] = None
    payout_account_number: Optional[str] = None
    payout_account_name: Optional[str] = None
    configured_scope: Optional[str] = None
    whatsapp_engine: Optional[str] = None
    greeting_mode: Optional[str] = None
    ignored_contacts: Optional[str] = None
    enable_chrome_notifications: Optional[bool] = None
    prefer_chrome_over_whatsapp_sign: Optional[bool] = None
    notify_all_incoming_chats: Optional[bool] = None
    negotiation_enabled: Optional[bool] = None


class VerifyPaystackKeyRequest(BaseModel):
    paystack_secret_key: str


class ResolveBankAccountRequest(BaseModel):
    account_number: str
    bank_code: Optional[str] = ""
    bank_name: Optional[str] = ""


@router.post("/api/dashboard/wallet")
def api_dashboard_update_wallet(req: DashboardWalletRequest, request: Request):
    """
    Authenticated Dashboard endpoint to bind or change a user's wallet (Custodial or Non-Custodial).
    Enforces Terms & Conditions acceptance and logs every wallet change.
    """
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    mid = int(merchant["id"])
    wtype = (req.wallet_type or "").strip().lower()

    if wtype not in ("custodial", "non_custodial"):
        raise HTTPException(status_code=400, detail="Invalid wallet_type. Must be 'custodial' or 'non_custodial'.")

    if not (merchant.get("terms_accepted") or req.terms_accepted):
        raise HTTPException(
            status_code=400,
            detail="Please read and accept the Terms & Conditions and Custody Risk Disclosure before binding your wallet.",
        )

    disclaimer: Optional[str] = None
    if wtype == "non_custodial":
        candidate = (req.solana_wallet or "").strip()
        if looks_like_secret_key_or_seed(candidate):
            raise HTTPException(
                status_code=400,
                detail="Security warning: Never paste a seed phrase or private key! Only paste your public Solana address.",
            )
        if not solana_engine.is_valid_pubkey(candidate):
            raise HTTPException(
                status_code=400,
                detail="Invalid Solana wallet address. Please paste a valid 32–44 character Base58 public address.",
            )
        target_pubkey = candidate
    else:
        try:
            cust_user = solana_db.create_custodial_user(
                solana_db._wallet_table_handle(merchant["phone"]),
                overwrite=bool(req.regenerate),
            )
            target_pubkey = cust_user["pubkey"]
            disclaimer = command_router.CUSTODIAL_DISCLAIMER
        except solana_db.SolanaDBError as err:
            raise HTTPException(status_code=400, detail=str(err))

    try:
        updated = solana_db.update_merchant_wallet_binding(
            merchant_id=mid,
            wallet_pubkey=target_pubkey,
            wallet_type=wtype,
            terms_accepted=bool(req.terms_accepted or merchant.get("terms_accepted")),
        )
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))

    wa_sess = get_session_manager().get_status(mid, merchant=updated["merchant"])
    activity = solana_db.list_merchant_activity(mid, updated["merchant"]["phone"], limit=10)
    return {
        "success": True,
        "wallet_type": wtype,
        "pubkey": target_pubkey,
        "disclaimer": disclaimer,
        "merchant": updated["merchant"],
        "subscription": updated["subscription"],
        "whatsapp_session": wa_sess,
        "wallet_changes": activity["wallet_changes"],
    }


@router.get("/api/dashboard/deposit-info")
def api_dashboard_deposit_info(request: Request):
    """Return deposit address, Solana Pay URI, live balance, and withdrawal eligibility."""
    import config as _cfg

    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    mid = int(merchant["id"])
    wallet_addr = (merchant.get("wallet") or "").strip()
    wallet_type = (merchant.get("wallet_type") or "non_custodial").strip()
    cluster = get_solana_cluster()

    balance_sol: Optional[float] = None
    balance_usdc: float = 0.0
    if wallet_addr and solana_engine.is_valid_pubkey(wallet_addr):
        try:
            balance_sol = round(float(solana_engine.get_balance(wallet_addr)), 6)
        except Exception:
            balance_sol = None
        try:
            balance_usdc = round(float(solana_engine.get_usdc_balance(wallet_addr)), 4)
        except Exception:
            balance_usdc = 0.0

    bot_handle = solana_db._wallet_table_handle(merchant["phone"])
    cust_user = solana_db.get_user(bot_handle)
    can_withdraw_directly = bool(
        wallet_type == "custodial" and cust_user is not None and cust_user.get("keypair") is not None
    )

    settings = solana_db.get_merchant_settings(mid, include_secrets=False)
    rate = float(settings.get("sol_naira_rate") or getattr(_cfg, "SOL_NAIRA_RATE", 93500.0))
    platform_rate = float(command_router.get_platform_sol_naira_rate())
    settlement_ledger = solana_db.get_merchant_settlement_ledger(mid, merchant["phone"], limit=25)

    return {
        "success": True,
        "wallet": wallet_addr,
        "wallet_type": wallet_type,
        "balance_sol": balance_sol,
        "wallet_balance_usdc": balance_usdc,
        "solana_uri": f"solana:{wallet_addr}" if wallet_addr else "",
        "explorer_url": solana_engine.build_address_explorer_url(wallet_addr) if wallet_addr else "",
        "cluster": cluster,
        "solana_cluster": cluster,
        "is_devnet": cluster != "mainnet-beta",
        "sol_naira_rate": rate,
        "platform_sol_naira_rate": platform_rate,
        "paystack_enabled": bool(settings.get("enable_paystack_sales", True)),
        "can_withdraw_directly": can_withdraw_directly,
        "settlement_ledger": settlement_ledger,
    }


@router.post("/api/dashboard/deposit/faucet")
def api_dashboard_deposit_faucet(req: DashboardDepositFaucetRequest, request: Request):
    """Credit Devnet test SOL to the authenticated merchant's bound wallet."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    enforce_rate_limit(
        request,
        action="devnet_faucet",
        subject=f"merchant:{merchant['id']}",
        per_subject_limit=3,
        per_ip_limit=6,
        window_seconds=600,
    )
    wallet_addr = (merchant.get("wallet") or "").strip()
    if not wallet_addr or not solana_engine.is_valid_pubkey(wallet_addr):
        raise HTTPException(
            status_code=400,
            detail="Please bind a Custodial or Non-Custodial wallet first.",
        )

    cluster = get_solana_cluster()
    if cluster == "mainnet-beta":
        raise HTTPException(
            status_code=400,
            detail="Testnet faucet drip is only available on Solana Devnet/Testnet.",
        )

    raw_amt = float(req.amount_sol if req.amount_sol is not None else 0.5)
    if not math.isfinite(raw_amt) or raw_amt <= 0:
        raise HTTPException(status_code=400, detail="Enter a finite positive SOL amount for faucet drip.")
    amt = min(max(raw_amt, 0.01), 1.0)
    try:
        res = solana_engine.request_airdrop_or_drip(wallet_addr, drip_sol=amt)
        new_bal = round(float(solana_engine.get_balance(wallet_addr)), 6)
        return {
            "success": True,
            "signature": res["signature"],
            "explorer_url": res["explorer_url"],
            "amount_sol": res["amount_sol"],
            "method": res.get("method", "airdrop"),
            "wallet_balance_sol": new_bal,
        }
    except solana_engine.SolanaEngineError as err:
        raise HTTPException(status_code=400, detail=str(err))


@router.post("/api/dashboard/deposit/paystack")
def api_dashboard_deposit_paystack(req: DashboardDepositPaystackRequest, request: Request):
    """Initialize a central Paystack checkout (OPay / Bank Transfer / Card) for instant SOL top-up."""
    from routers.auth_router import _get_request_origin

    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    mid = int(merchant["id"])
    wallet_addr = (merchant.get("wallet") or "").strip()
    if not wallet_addr or not solana_engine.is_valid_pubkey(wallet_addr):
        raise HTTPException(
            status_code=400,
            detail="Please bind a Custodial or Non-Custodial wallet first.",
        )

    amt = float(req.amount_sol or 0.0)
    if not math.isfinite(amt) or amt < 0.001 or amt > 100.0:
        raise HTTPException(
            status_code=400,
            detail="Deposit SOL amount must be a finite number between 0.001 and 100 SOL.",
        )

    import command_router as _cmd_router

    rate = float(_cmd_router.get_platform_sol_naira_rate())
    amount_naira = round(amt * rate, 2)
    ref = f"DEP-{mid}-{uuid.uuid4().hex[:8].upper()}"
    bot_handle = solana_db._wallet_table_handle(merchant["phone"])
    origin = _get_request_origin(request)
    callback_url = f"{origin}/dashboard/transfers?deposit_ref={ref}"

    try:
        # Wallet SOL top-ups (DEP-*) always use platform Paystack + platform treasury,
        # even if the merchant configured own_paystack for customer store checkouts.
        init_res = paystack_engine.initialize_payment(
            email=merchant["email"],
            amount_naira=amount_naira,
            reference=ref,
            callback_url=callback_url,
            metadata={"merchant_id": mid, "wallet": wallet_addr, "amount_sol": amt, "flow": "dashboard_deposit"},
            secret_key=None,
        )
        solana_db.create_order(
            reference=ref,
            buyer_handle=bot_handle,
            amount_sol=amt,
            amount_naira=amount_naira,
            merchant_id=mid,
            routing_mode="platform_paystack_t1",
        )
        return {
            "success": True,
            "reference": ref,
            "amount_sol": amt,
            "amount_naira": amount_naira,
            "platform_sol_naira_rate": rate,
            "checkout_url": init_res["authorization_url"],
            "callback_url": callback_url,
            "demo_mode": bool(init_res.get("demo_mode")),
        }
    except (paystack_engine.PaystackError, solana_db.SolanaDBError) as err:
        raise HTTPException(status_code=400, detail=str(err))


@router.post("/api/dashboard/deposit/paystack/verify")
def api_dashboard_verify_paystack_deposit(req: DashboardDepositPaystackVerifyRequest, request: Request):
    """Verify a Paystack wallet deposit (DEP-*) in-portal and trigger Master Treasury SOL delivery."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    mid = int(merchant["id"])
    clean_ref = (req.reference or "").strip().upper()
    if not clean_ref or not clean_ref.startswith("DEP-"):
        raise HTTPException(status_code=400, detail="Enter a valid Paystack wallet deposit reference (DEP-...).")

    order = solana_db.get_order_by_reference(clean_ref)
    if not order:
        raise HTTPException(status_code=404, detail=f"Deposit order {clean_ref} was not found.")

    bot_handle = solana_db._wallet_table_handle(merchant["phone"])
    owns_order = (
        (order.get("merchant_id") is not None and int(order["merchant_id"]) == mid)
        or solana_db._normalize_handle(order.get("buyer_handle") or "") == solana_db._normalize_handle(bot_handle)
    )
    if not owns_order:
        raise HTTPException(status_code=403, detail="This deposit reference belongs to another account.")

    wallet_addr = (merchant.get("wallet") or "").strip()
    if order.get("status") == "COMPLETED":
        tx_sig = order.get("solana_tx_sig") or ""
        bal = None
        if wallet_addr and solana_engine.is_valid_pubkey(wallet_addr):
            try:
                bal = round(float(solana_engine.get_balance(wallet_addr)), 6)
            except Exception:
                bal = None
        return {
            "success": True,
            "verified": True,
            "fulfilled": True,
            "already_completed": True,
            "reference": clean_ref,
            "amount_sol": float(order["amount_sol"]),
            "amount_naira": float(order["amount_naira"]),
            "signature": tx_sig,
            "explorer_url": solana_engine.build_tx_explorer_url(tx_sig) if tx_sig else "",
            "wallet_balance_sol": bal,
            "message": f"Deposit {clean_ref} is already completed and credited.",
        }

    expected_naira = float(order["amount_naira"])
    amt_sol = float(order["amount_sol"])
    try:
        verify_res = paystack_engine.verify_payment(
            clean_ref,
            expected_naira=expected_naira,
            secret_key=None,
        )
    except paystack_engine.PaystackError as err:
        raise HTTPException(status_code=400, detail=str(err))

    if not verify_res.get("verified"):
        return {
            "success": True,
            "verified": False,
            "fulfilled": False,
            "reference": clean_ref,
            "status": verify_res.get("status", "pending"),
            "message": verify_res.get("message") or "Payment is not yet confirmed on Paystack. Complete checkout first, then click Verify again.",
        }

    platform_min_naira = round(amt_sol * float(command_router.get_platform_sol_naira_rate()) * 0.95, 2)
    if expected_naira < platform_min_naira:
        raise HTTPException(status_code=400, detail="Order amount is below the platform SOL rate floor.")

    buyer_user = solana_db.get_user(order["buyer_handle"])
    recipient_pubkey = (buyer_user or {}).get("pubkey") or wallet_addr
    if not recipient_pubkey or not solana_engine.is_valid_pubkey(recipient_pubkey):
        raise HTTPException(status_code=400, detail="Bind a valid Solana wallet address before crediting SOL.")

    if not solana_db.claim_order_for_fulfillment(clean_ref):
        refreshed = solana_db.get_order_by_reference(clean_ref) or order
        if refreshed.get("status") == "COMPLETED":
            tx_sig = refreshed.get("solana_tx_sig") or ""
            return {
                "success": True,
                "verified": True,
                "fulfilled": True,
                "already_completed": True,
                "reference": clean_ref,
                "amount_sol": amt_sol,
                "amount_naira": expected_naira,
                "signature": tx_sig,
                "explorer_url": solana_engine.build_tx_explorer_url(tx_sig) if tx_sig else "",
                "message": f"Deposit {clean_ref} was completed.",
            }
        return {
            "success": True,
            "verified": True,
            "fulfilled": False,
            "reason": "already_processing",
            "reference": clean_ref,
            "message": "Your payment is confirmed and SOL delivery is already in progress. Refresh in a few seconds.",
        }

    try:
        fulfill_kp, kp_err = command_router.resolve_order_fulfillment_keypair(order)
        if fulfill_kp is None:
            solana_db.release_order_claim(clean_ref)
            return {
                "success": True,
                "verified": True,
                "fulfilled": False,
                "reason": kp_err or "treasury_unavailable",
                "reference": clean_ref,
                "message": "Your Naira payment is confirmed, but the platform treasury signer is currently unavailable. Support has your reference.",
            }
        treasury_pubkey = str(fulfill_kp.pubkey())
        treasury_bal = float(solana_engine.get_balance(treasury_pubkey))
        if treasury_bal < amt_sol:
            solana_db.release_order_claim(clean_ref)
            return {
                "success": True,
                "verified": True,
                "fulfilled": False,
                "reason": "treasury_underfunded",
                "reference": clean_ref,
                "amount_sol": amt_sol,
                "amount_naira": expected_naira,
                "message": f"Paystack payment of ₦{expected_naira:,.0f} is confirmed, but the platform treasury wallet needs a refill before sending {amt_sol:g} SOL. Keep reference {clean_ref} and retry shortly.",
            }
        tx_res = solana_engine.send_sol(
            sender_keypair=fulfill_kp,
            recipient_pubkey_str=recipient_pubkey,
            amount_sol=amt_sol,
        )
        solana_db.mark_order_completed(clean_ref, tx_res["signature"])
        new_bal = None
        try:
            new_bal = round(float(solana_engine.get_balance(recipient_pubkey)), 6)
        except Exception:
            new_bal = None
        return {
            "success": True,
            "verified": True,
            "fulfilled": True,
            "already_completed": False,
            "reference": clean_ref,
            "amount_sol": amt_sol,
            "amount_naira": expected_naira,
            "signature": tx_res["signature"],
            "explorer_url": tx_res.get("explorer_url") or solana_engine.build_tx_explorer_url(tx_res["signature"]),
            "wallet_balance_sol": new_bal,
            "message": f"Credited {amt_sol:g} SOL to your Solabort wallet.",
        }
    except solana_engine.SolanaEngineError as err:
        solana_db.release_order_claim(clean_ref)
        raise HTTPException(status_code=400, detail=f"Payment confirmed, but Solana transfer failed: {err}")
    except Exception as err:
        solana_db.release_order_claim(clean_ref)
        raise HTTPException(status_code=500, detail=f"Unexpected error delivering SOL: {err}")


@router.post("/api/dashboard/deposit/pollar")
def api_dashboard_deposit_pollar(req: DashboardDepositPollarRequest, request: Request):
    """Create a gasless Pollar deposit checkout link targeting the merchant's bound wallet."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    mid = int(merchant["id"])
    wallet_addr = (merchant.get("wallet") or "").strip()
    if not wallet_addr or not solana_engine.is_valid_pubkey(wallet_addr):
        raise HTTPException(
            status_code=400,
            detail="Please bind a wallet before creating a Pollar deposit.",
        )

    amt = float(req.amount_sol or 0.0)
    if not math.isfinite(amt) or amt < 0.0001 or amt > 100_000.0:
        raise HTTPException(
            status_code=400,
            detail="Deposit amount must be a finite number between 0.0001 and 100,000.",
        )

    tok = (req.token or "SOL").strip().upper()
    if tok not in ("SOL", "USDC"):
        raise HTTPException(status_code=400, detail="Token must be SOL or USDC.")

    wa_phone = resolve_merchant_whatsapp_phone(
        merchant,
        ctx.get("whatsapp_session"),
        allow_account_fallback=True,
    )
    bot_handle = solana_db._wallet_table_handle(wa_phone) if wa_phone else ""
    bot_name = (ctx["settings"].get("bot_display_name") or "Solabort").strip() or "Solabort"
    if bot_name.lower() == "hivepay":
        bot_name = "Solabort"
    ptx = supabase_bridge.create_pollar_transaction(
        sender_phone=bot_handle,
        recipient_address=wallet_addr,
        recipient_phone=bot_handle or None,
        amount=amt,
        token=tok,
        tx_type="SEND",
        memo=f"Fund {bot_name} via Pollar ({amt:g} {tok})",
        merchant_id=mid,
    )
    return {
        "success": True,
        "tx_id": ptx["id"],
        "pollar_url": f"/pay/{ptx['id']}",
        "amount": amt,
        "token": tok,
        "recipient_address": wallet_addr,
        "whatsapp_phone": wa_phone,
    }


@router.post("/api/dashboard/deposit/prepare-transfer")
def api_dashboard_deposit_prepare_transfer(req: DashboardDepositTransferRequest, request: Request):
    """Prepare a direct Solana Pay / unsigned transfer payload so a merchant can fund from their main wallet."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    wallet_addr = (merchant.get("wallet") or "").strip()
    if not wallet_addr or not solana_engine.is_valid_pubkey(wallet_addr):
        raise HTTPException(
            status_code=400,
            detail="Please bind a Custodial or Non-Custodial wallet first.",
        )

    tok = (req.token or "SOL").strip().upper()
    if tok not in ("SOL", "USDC"):
        raise HTTPException(status_code=400, detail="Deposit token must be SOL or USDC.")

    amt = float(req.amount_sol or 0.0)
    if not math.isfinite(amt) or amt < 0.0001 or amt > 100_000.0:
        raise HTTPException(
            status_code=400,
            detail=f"Deposit {tok} amount must be a finite number between 0.0001 and 100,000 {tok}.",
        )

    bot_name = (ctx["settings"].get("bot_display_name") or "Solabort").strip() or "Solabort"
    cluster = get_solana_cluster()
    active_usdc_mint = get_solana_usdc_mint()
    sender = (req.sender_pubkey or "").strip()

    if tok == "USDC":
        pay_url = solana_engine.build_solana_pay_url(
            recipient_pubkey_str=wallet_addr,
            amount_sol=amt,
            spl_token=active_usdc_mint,
            label=f"{bot_name} Deposit",
            message=f"Deposit {amt:g} USDC from Main Wallet",
        )
        return {
            "success": True,
            "tx_id": None,
            "sign_url": None,
            "unsigned_tx_b64": None,
            "solana_pay_url": pay_url,
            "recipient_pubkey": wallet_addr,
            "sender_pubkey": sender or None,
            "amount_sol": amt,
            "token": "USDC",
            "usdc_mint": active_usdc_mint,
            "cluster": cluster,
        }

    if sender:
        if looks_like_secret_key_or_seed(sender):
            raise HTTPException(
                status_code=400,
                detail="Security warning: Never paste a seed phrase or private key! Only share a public Solana address.",
            )
        if not solana_engine.is_valid_pubkey(sender):
            raise HTTPException(status_code=400, detail="Invalid sender Solana wallet address.")
        if sender == wallet_addr:
            raise HTTPException(
                status_code=400,
                detail="Your main wallet cannot be the same address as your bot wallet.",
            )
        memo = f"Deposit to {bot_name} Bot Wallet"
        try:
            tx_bundle = solana_engine.build_unsigned_transfer(
                sender_pubkey_str=sender,
                recipient_pubkey_str=wallet_addr,
                amount_sol=amt,
                memo=memo,
            )
            pending = solana_db.create_pending_transaction(
                sender_handle="Main Wallet",
                sender_pubkey=sender,
                recipient_handle=f"{bot_name} Bot Wallet",
                recipient_pubkey=wallet_addr,
                amount_sol=amt,
                tx_type="SEND",
                unsigned_tx_b64=tx_bundle["unsigned_tx_b64"],
                solana_pay_url=tx_bundle["solana_pay_url"],
                reference_pubkey=tx_bundle["reference_pubkey"],
                memo=memo,
            )
        except (solana_engine.SolanaEngineError, solana_db.SolanaDBError) as err:
            raise HTTPException(status_code=400, detail=str(err))
        return {
            "success": True,
            "tx_id": pending["id"],
            "sign_url": f"/sign/{pending['id']}",
            "unsigned_tx_b64": tx_bundle["unsigned_tx_b64"],
            "solana_pay_url": tx_bundle["solana_pay_url"],
            "recipient_pubkey": wallet_addr,
            "sender_pubkey": sender,
            "amount_sol": amt,
            "cluster": cluster,
        }

    pay_url = solana_engine.build_solana_pay_url(
        recipient_pubkey_str=wallet_addr,
        amount_sol=amt,
        label=f"{bot_name} Deposit",
        message=f"Deposit {amt:g} SOL from Main Wallet",
    )
    return {
        "success": True,
        "tx_id": None,
        "sign_url": None,
        "unsigned_tx_b64": None,
        "solana_pay_url": pay_url,
        "recipient_pubkey": wallet_addr,
        "sender_pubkey": None,
        "amount_sol": amt,
        "cluster": cluster,
    }


@router.post("/api/dashboard/withdraw")
def api_dashboard_withdraw(req: DashboardWithdrawRequest, request: Request):
    """Withdraw SOL from the user's custodial bot wallet to Phantom or any external Solana address."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    if (merchant.get("wallet_type") or "") != "custodial":
        raise HTTPException(
            status_code=400,
            detail="Your account is in Non-Custodial mode, so Solabort does not hold your private key. Transfer directly from your Phantom or Solflare wallet app.",
        )

    bot_handle = solana_db._wallet_table_handle(merchant["phone"])
    cust_user = solana_db.get_user(bot_handle)
    if not cust_user or cust_user.get("keypair") is None:
        raise HTTPException(
            status_code=400,
            detail="Your account is in Non-Custodial mode, so Solabort does not hold your private key. Transfer directly from your Phantom or Solflare wallet app.",
        )

    dest = (req.destination_wallet or "").strip()
    if looks_like_secret_key_or_seed(dest):
        raise HTTPException(
            status_code=400,
            detail="Security warning: Never paste a seed phrase or private key! Only paste your public Solana address.",
        )
    if not solana_engine.is_valid_pubkey(dest):
        raise HTTPException(
            status_code=400,
            detail="Invalid destination Solana address. Please paste a valid Phantom/Solflare public address.",
        )
    if dest == cust_user["pubkey"]:
        raise HTTPException(
            status_code=400,
            detail="Destination wallet cannot be the same as your bot wallet.",
        )

    try:
        if req.withdraw_all:
            tx_res = solana_engine.sweep_sol(cust_user["keypair"], dest)
        else:
            amt = float(req.amount_sol or 0.0)
            if not math.isfinite(amt) or amt <= 0 or amt > 10_000.0:
                raise HTTPException(
                    status_code=400,
                    detail="Enter a finite positive SOL amount (up to 10,000 SOL) or check Withdraw All.",
                )
            tx_res = solana_engine.send_sol(cust_user["keypair"], dest, amt)

        new_bal = round(float(solana_engine.get_balance(cust_user["pubkey"])), 6)
        return {
            "success": True,
            "signature": tx_res["signature"],
            "explorer_url": tx_res["explorer_url"],
            "amount_sol": tx_res["amount_sol"],
            "destination_wallet": dest,
            "wallet_balance_sol": new_bal,
        }
    except solana_engine.SolanaEngineError as err:
        raise HTTPException(status_code=400, detail=str(err))


@router.get("/api/dashboard/settings")
def api_dashboard_get_settings(request: Request):
    """Fetch all per-user configurable feature toggles (secrets masked)."""
    ctx = get_authenticated_context(request)
    return {"success": True, "settings": ctx["settings"]}


@router.post("/api/dashboard/settings")
def api_dashboard_update_settings(req: DashboardSettingsRequest, request: Request):
    """Persist per-user configurable feature toggles, 3-mode fiat routing, and encrypted API keys."""
    ctx = get_authenticated_context(request)
    mid = int(ctx["merchant"]["id"])

    mode: Optional[str] = None
    if req.payment_routing_mode is not None:
        mode = (req.payment_routing_mode or "").strip().lower()
        if mode not in ("own_paystack", "own_opay_manual", "platform_paystack_t1"):
            raise HTTPException(
                status_code=400,
                detail="Invalid payment_routing_mode. Choose own_paystack, own_opay_manual, or platform_paystack_t1.",
            )
    elif req.has_paystack_account is True:
        mode = "own_paystack"
    elif req.has_paystack_account is False or req.clear_paystack_key:
        mode = "own_opay_manual"

    if mode == "own_paystack":
        new_key_clean = (req.paystack_secret_key or "").strip()
        has_new_key = bool(new_key_clean)
        if has_new_key:
            if not re.fullmatch(r"sk_(?:test|live)_[A-Za-z0-9_]{12,}", new_key_clean):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid Paystack Secret Key format. Key must start with sk_test_ or sk_live_.",
                )
            if os.getenv("PAYSTACK_VERIFY_KEY_ON_SAVE", "true").strip().lower() in ("1", "true", "yes"):
                vres = paystack_engine.verify_secret_key(new_key_clean)
                if not vres.get("valid"):
                    raise HTTPException(
                        status_code=400,
                        detail=vres.get("message") or "Invalid Paystack Secret Key: verification failed.",
                    )
        has_existing_key = bool(ctx["settings"].get("has_custom_paystack_key")) and not bool(req.clear_paystack_key)
        if not (has_new_key or has_existing_key):
            raise HTTPException(
                status_code=400,
                detail="Please enter your Paystack Secret Key (sk_test_... or sk_live_...) to enable your own Paystack routing.",
            )
    elif req.paystack_secret_key and not re.fullmatch(
        r"sk_(?:test|live)_[A-Za-z0-9_]{12,}", req.paystack_secret_key.strip()
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid Paystack Secret Key format. Key must start with sk_test_ or sk_live_.",
        )
    elif mode == "platform_paystack_t1":
        eff_acct_num = (
            req.payout_account_number
            if req.payout_account_number is not None
            else (ctx["settings"].get("payout_account_number") or "")
        ).strip()
        eff_acct_name = (
            req.payout_account_name
            if req.payout_account_name is not None
            else (ctx["settings"].get("payout_account_name") or "")
        ).strip()
        if len("".join(ch for ch in eff_acct_num if ch.isdigit())) < 8 or not eff_acct_name:
            raise HTTPException(
                status_code=400,
                detail="Please enter your bank or fintech account number and account name so we can pay out your funds after the 1-day Paystack hold.",
            )

    if req.sol_naira_rate is not None:
        if (
            not math.isfinite(float(req.sol_naira_rate))
            or float(req.sol_naira_rate) < 1.0
            or float(req.sol_naira_rate) > 10_000_000.0
        ):
            raise HTTPException(
                status_code=400,
                detail="SOL/NGN exchange rate must be a finite number between 1 and 10,000,000.",
            )

    if req.base_usd_ngn_rate is not None:
        if (
            not math.isfinite(float(req.base_usd_ngn_rate))
            or float(req.base_usd_ngn_rate) < 1.0
            or float(req.base_usd_ngn_rate) > 100_000.0
        ):
            raise HTTPException(
                status_code=400,
                detail="Base USD/NGN rate must be a finite number between 1 and 100,000.",
            )

    if req.merchant_profit_margin_naira is not None:
        if (
            not math.isfinite(float(req.merchant_profit_margin_naira))
            or float(req.merchant_profit_margin_naira) < 0.0
            or float(req.merchant_profit_margin_naira) > 100_000.0
        ):
            raise HTTPException(
                status_code=400,
                detail="Profit margin must be a finite number between 0 and 100,000 Naira.",
            )

    if req.min_negotiation_margin_naira is not None:
        if (
            not math.isfinite(float(req.min_negotiation_margin_naira))
            or float(req.min_negotiation_margin_naira) < 0.0
            or float(req.min_negotiation_margin_naira) > 100_000.0
        ):
            raise HTTPException(
                status_code=400,
                detail="Minimum negotiation margin must be a finite number between 0 and 100,000 Naira.",
            )

    if req.allowed_wallet_modes is not None:
        wmode_val = str(req.allowed_wallet_modes).strip().lower()
        if wmode_val not in solana_db.VALID_WALLET_MODES:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid allowed_wallet_modes '{wmode_val}'. Choose both, custodial_only, or non_custodial_only.",
            )

    if req.bot_display_name is not None and not str(req.bot_display_name).strip():
        raise HTTPException(status_code=400, detail="Bot display name cannot be empty.")

    if req.whatsapp_engine is not None:
        eng_val = str(req.whatsapp_engine).strip().lower()
        if eng_val not in solana_db.VALID_WHATSAPP_ENGINES:
            raise HTTPException(
                status_code=400,
                detail="Invalid WhatsApp connection engine.",
            )

    if req.greeting_mode is not None:
        g_val = str(req.greeting_mode).strip().lower()
        if g_val not in solana_db.VALID_GREETING_MODES:
            raise HTTPException(
                status_code=400,
                detail="Invalid greeting_mode. Choose smart_welcome, full_bot_menu, or prefix_only.",
            )

    updates = req.model_dump(exclude_none=True)
    if not updates.get("clear_paystack_key"):
        updates.pop("clear_paystack_key", None)
    if not updates.get("clear_elevenlabs_key"):
        updates.pop("clear_elevenlabs_key", None)
    if mode is not None:
        updates["payment_routing_mode"] = mode

    merchant_keys = {k for k in updates.keys() if k not in PERSONAL_SETTINGS_FIELDS}
    if merchant_keys:
        require_merchant_license(ctx, "merchant routing and bot options")

    try:
        new_settings = solana_db.update_merchant_settings(mid, updates)
        return {"success": True, "settings": new_settings}
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))


@router.post("/api/paystack/verify-key")
def api_paystack_verify_key(req: VerifyPaystackKeyRequest, request: Request):
    """Test a Paystack Secret Key live against Paystack's API."""
    ctx = get_authenticated_context(request)
    require_merchant_license(ctx, "Paystack verification")
    res = paystack_engine.verify_secret_key(req.paystack_secret_key)
    if not res.get("valid"):
        raise HTTPException(status_code=400, detail=res.get("message") or "Paystack key validation failed.")
    return {"success": True, **res}


@router.get("/api/paystack/banks")
def api_paystack_banks(request: Request):
    """Return Nigerian bank & fintech list for T+1 payout setup and NUBAN resolution."""
    ctx = get_authenticated_context(request)
    require_merchant_license(ctx, "Paystack bank routing")
    mid = int(ctx["merchant"]["id"])
    settings = solana_db.get_merchant_settings(mid, include_secrets=True)
    custom_key = (settings.get("paystack_secret_key") or "").strip() or None
    return {"success": True, "banks": paystack_engine.list_banks(secret_key=custom_key)}


@router.post("/api/paystack/resolve-account")
def api_paystack_resolve_account(req: ResolveBankAccountRequest, request: Request):
    """Auto-resolve a 10-digit Nigerian NUBAN account name using Paystack /bank/resolve."""
    ctx = get_authenticated_context(request)
    require_merchant_license(ctx, "Paystack account lookup")
    mid = int(ctx["merchant"]["id"])
    settings = solana_db.get_merchant_settings(mid, include_secrets=True)
    custom_key = (settings.get("paystack_secret_key") or "").strip() or None
    try:
        res = paystack_engine.resolve_bank_account(
            account_number=req.account_number,
            bank_code=req.bank_code or "",
            bank_name=req.bank_name or "",
            secret_key=custom_key,
        )
        return {"success": True, **res}
    except paystack_engine.PaystackError as err:
        raise HTTPException(status_code=400, detail=str(err))


@router.post("/api/dashboard/profile")
def api_dashboard_update_profile(req: DashboardProfileRequest, request: Request):
    """Update authenticated user's display name, email, bound phone, or password."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    mid = int(merchant["id"])

    email_changed = (
        req.email is not None
        and req.email.strip().lower() != (merchant.get("email") or "").strip().lower()
    )
    phone_changed = (
        req.phone is not None
        and solana_db._normalize_handle(req.phone) != (merchant.get("phone") or "")
    )
    password_changed = req.new_password is not None and len(req.new_password) > 0

    has_pw = solana_db.merchant_has_password(mid)
    needs_initial_phone_binding = bool(merchant.get("needs_phone_binding")) and merchant.get("auth_provider") in (
        "google",
        "solana_wallet",
    )
    if email_changed or phone_changed or password_changed:
        if has_pw:
            if not req.current_password:
                raise HTTPException(
                    status_code=400,
                    detail="Enter your current password to change email, bound phone, or password.",
                )
            if not solana_db.verify_merchant_password(mid, req.current_password):
                raise HTTPException(
                    status_code=400,
                    detail="Current password is incorrect. Try again or reset below.",
                )
        else:
            if (email_changed or (phone_changed and not needs_initial_phone_binding)) and not password_changed:
                raise HTTPException(
                    status_code=400,
                    detail="Set an account password first before changing your email or bound phone.",
                )

    if req.new_password is not None and len(req.new_password) < 6:
        raise HTTPException(status_code=400, detail="New password must be at least 6 characters long.")

    p_ver: Optional[bool] = None
    if phone_changed and req.phone is not None:
        p_ver = solana_db.consume_phone_verification_token(
            req.phone,
            req.phone_verification_token or "",
        )
    elif req.phone_verification_token:
        p_ver = solana_db.consume_phone_verification_token(
            merchant["phone"],
            req.phone_verification_token or "",
        )

    try:
        updated = solana_db.update_merchant_profile_by_id(
            merchant_id=mid,
            name=req.name,
            email=req.email,
            phone=req.phone,
            password=req.new_password,
            phone_verified=(p_ver if (phone_changed or p_ver) else None),
        )
        return {"success": True, "merchant": updated["merchant"], "subscription": updated["subscription"]}
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))


@router.get("/api/dashboard/settlements")
def api_dashboard_settlements(request: Request):
    """Return this merchant's T+1 settlement ledger and order summary."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    return {
        "success": True,
        **solana_db.get_merchant_settlement_ledger(int(merchant["id"]), merchant["phone"], limit=50),
    }


@router.post("/api/dashboard/playground")
def api_dashboard_playground(req: PlaygroundCommandRequest, request: Request):
    """Run an isolated interactive bot simulation without mutating live merchant orders."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    mid = int(merchant["id"])
    cleaned_msg = (req.message or "").strip()
    if not cleaned_msg:
        raise HTTPException(status_code=400, detail="Message cannot be empty.")
    if len(cleaned_msg) > 1000:
        raise HTTPException(status_code=400, detail="Message is too long (max 1,000 characters).")

    role_norm = (req.role or "").strip().lower()
    raw_handle = merchant["phone"] if role_norm == "merchant" else f"+234800000{mid:04d}"
    sender_handle = command_router._clean_handle(raw_handle) or raw_handle

    reply_text = ""
    with tempfile.TemporaryDirectory() as tmpdir:
        sandbox_db = os.path.join(tmpdir, "playground_sandbox.db")
        src_conn = None
        dst_conn = None
        try:
            src_conn = sqlite3.connect(solana_db.DB_PATH, timeout=10.0)
            dst_conn = sqlite3.connect(sandbox_db, timeout=10.0)
            src_conn.backup(dst_conn)
        finally:
            if dst_conn:
                dst_conn.close()
            if src_conn:
                src_conn.close()

        tok = solana_db._DB_PATH_OVERRIDE.set(sandbox_db)
        try:
            res = command_router.handle_command(sender_handle, cleaned_msg, merchant_id=mid)
            reply_text = (res.get("reply_text") or "").strip()
            if not reply_text and ctx["settings"].get("enable_ai_natural_language", True):
                try:
                    agent = ai_solana.SolanaAIAgent()
                    intent = agent.parse_intent(
                        sender_handle,
                        cleaned_msg,
                        sol_naira_rate=ctx["settings"].get("sol_naira_rate"),
                        merchant_id=mid,
                        settings=ctx["settings"],
                    )
                    if intent:
                        if intent.startswith("!") or intent.startswith("/"):
                            res = command_router.handle_command(sender_handle, intent, merchant_id=mid)
                            reply_text = (res.get("reply_text") or "").strip()
                        else:
                            reply_text = intent.strip()
                except Exception:
                    pass
        finally:
            solana_db._DB_PATH_OVERRIDE.reset(tok)

    solana_db.mark_merchant_playground_tested(mid)
    if reply_text and ("/pay/" in reply_text or "/sign/" in reply_text):
        reply_text += "\n\n_(Sandbox simulation link only. Use Deposit & Withdraw or WhatsApp for live links.)_"
    return {
        "success": True,
        "sender_handle": sender_handle,
        "role": (req.role or "buyer"),
        "reply_text": reply_text or "No bot reply generated. Try Help, Check stock, Buy 0.1 SOL, or 'pay 2 USDC to @friend'.",
    }


@router.get("/api/dashboard/whatsapp/status")
def api_dashboard_wa_status(request: Request):
    """Get isolated WhatsApp session status bound to this authenticated user."""
    ctx = get_authenticated_context(request)
    mid = int(ctx["merchant"]["id"])
    st = get_session_manager().get_status(mid, merchant=ctx["merchant"])
    if st.get("connected") or st.get("status") == "ONLINE":
        solana_db.mark_merchant_wa_connected(mid)
    return st


@router.get("/api/dashboard/whatsapp/qr")
def api_dashboard_wa_qr(request: Request):
    """Serve this authenticated user's personal WhatsApp QR PNG (strictly isolated)."""
    ctx = get_authenticated_context(request)
    mid = int(ctx["merchant"]["id"])
    qr_bytes = get_session_manager().get_qr_bytes(mid)
    if qr_bytes:
        return Response(
            content=qr_bytes,
            media_type="image/png",
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        status_code=404,
        content={"detail": "QR code is not yet ready for your session. Launch session first or refresh shortly."},
    )


class StartWhatsAppRequest(BaseModel):
    engine: Optional[str] = None


class PairCodeRequest(BaseModel):
    phone: Optional[str] = ""


def _resolve_loopback_api_base(request: Request) -> str:
    """Resolve the local Uvicorn loopback base URL for Baileys worker IPC, safe behind HTTPS proxies."""
    env_base = os.getenv("INTERNAL_API_BASE", "").strip()
    if env_base:
        return env_base.rstrip("/")
    server = request.scope.get("server") if isinstance(request.scope, dict) else None
    server_port = server[1] if isinstance(server, (tuple, list)) and len(server) >= 2 else None
    if isinstance(server_port, int) and server_port not in (80, 443):
        port = server_port
    else:
        env_port_raw = (os.getenv("PORT", "") or "").strip()
        if env_port_raw.isdigit():
            port = int(env_port_raw)
        elif request.url.port and request.url.port not in (80, 443):
            port = int(request.url.port)
        else:
            port = 8000
    return f"http://127.0.0.1:{port}"


@router.post("/api/dashboard/whatsapp/start")
def api_dashboard_wa_start(request: Request, req: Optional[StartWhatsAppRequest] = None):
    """Launch this authenticated user's isolated WhatsApp worker."""
    ctx = get_authenticated_context(request)
    require_merchant_license(ctx, "live WhatsApp bot launch")
    merchant = ctx["merchant"]
    if not merchant.get("terms_accepted"):
        raise HTTPException(
            status_code=400,
            detail="Please accept the Terms & Conditions in Step 2 / Wallet & Terms before starting WhatsApp.",
        )
    if not merchant.get("wallet"):
        raise HTTPException(
            status_code=400,
            detail="Please select Custodial or bind an External Solana wallet before launching WhatsApp.",
        )
    if str(merchant.get("phone") or "").startswith(("google:", "wallet:", "email:")):
        raise HTTPException(
            status_code=400,
            detail="Bind your WhatsApp phone number in Account Settings before starting WhatsApp.",
        )
    api_base = _resolve_loopback_api_base(request)
    try:
        wa_status = get_session_manager().start_session(
            merchant,
            engine=(req.engine if req else None),
            api_base=api_base,
        )
        return {"success": True, "whatsapp_session": wa_status}
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    except SessionLimitError as err:
        raise HTTPException(status_code=429, detail=str(err))
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"Failed to start WhatsApp session: {err}")


@router.post("/api/dashboard/whatsapp/pair-code")
def api_dashboard_wa_pair_code(request: Request, req: Optional[PairCodeRequest] = None):
    """Launch/restart WhatsApp bridge worker in 8-digit phone pairing-code mode (for mobile browsers)."""
    ctx = get_authenticated_context(request)
    require_merchant_license(ctx, "WhatsApp phone pairing")
    merchant = ctx["merchant"]
    if not merchant.get("terms_accepted"):
        raise HTTPException(
            status_code=400,
            detail="Please accept the Terms & Conditions in Step 2 / Wallet & Terms before pairing WhatsApp.",
        )
    if not merchant.get("wallet"):
        raise HTTPException(
            status_code=400,
            detail="Please select Custodial or bind an External Solana wallet before pairing WhatsApp.",
        )
    raw_phone = (req.phone if req else "") or merchant.get("phone") or ""
    digits = normalize_wa_pair_phone(raw_phone)
    if not digits:
        raise HTTPException(
            status_code=400,
            detail="Enter a valid WhatsApp phone number with country code (e.g. +2348142397718).",
        )

    api_base = _resolve_loopback_api_base(request)
    mgr = get_session_manager()
    # Always wipe any stale Baileys creds before requesting an 8-digit pairing code
    mgr.stop_session(int(merchant["id"]), merchant=merchant, unlink=True)
    try:
        wa_status = mgr.start_session(
            merchant,
            engine="baileys",
            api_base=api_base,
            pair_phone=digits,
        )
        return {"success": True, "whatsapp_session": wa_status}
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    except SessionLimitError as err:
        raise HTTPException(status_code=429, detail=str(err))
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"Failed to request pairing code: {err}")


@router.post("/api/dashboard/whatsapp/stop")
def api_dashboard_wa_stop(request: Request):
    """Pause/stop this authenticated user's WhatsApp worker (preserving Chrome profile)."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    wa_status = get_session_manager().stop_session(int(merchant["id"]), merchant=merchant, unlink=False)
    return {"success": True, "whatsapp_session": wa_status}


@router.post("/api/dashboard/whatsapp/unlink")
def api_dashboard_wa_unlink(request: Request):
    """Stop worker and wipe Chrome profile so user can re-scan with a different WhatsApp account."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    wa_status = get_session_manager().stop_session(int(merchant["id"]), merchant=merchant, unlink=True)
    return {"success": True, "whatsapp_session": wa_status}


@router.post("/api/dashboard/whatsapp/reverify")
def api_dashboard_wa_reverify(request: Request):
    """Actively probe live WhatsApp worker socket health and reconnect cleanly if dropped."""
    ctx = get_authenticated_context(request)
    require_merchant_license(ctx, "WhatsApp connection verification")
    merchant = ctx["merchant"]
    mid = int(merchant["id"])
    api_base = _resolve_loopback_api_base(request)
    wa_status = get_session_manager().reverify_session(mid, merchant, api_base=api_base)
    if wa_status.get("verified_live") and wa_status.get("connected"):
        solana_db.mark_merchant_wa_connected(mid)
    return {"success": True, "whatsapp_session": wa_status, **wa_status}


@router.get("/api/dashboard/activity")
def api_dashboard_activity(request: Request):
    """Return recent pending transactions, orders, and wallet change log for this user."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    return solana_db.list_merchant_activity(int(merchant["id"]), merchant["phone"], limit=15)


class PushSubscriptionKeys(BaseModel):
    p256dh: str
    auth: str


class PushSubscribeRequest(BaseModel):
    endpoint: str
    keys: PushSubscriptionKeys


class PushUnsubscribeRequest(BaseModel):
    endpoint: Optional[str] = None


@router.get("/api/push/vapid-public-key")
@router.get("/api/dashboard/push/vapid-key")
def api_push_vapid_public_key(request: Request):
    """Return the active VAPID public key and current merchant push subscription count."""
    pub = push_engine.get_vapid_public_key()
    sub_count = 0
    tok = extract_auth_token(request)
    if tok:
        ctx = solana_db.get_merchant_by_session_token(tok)
        if ctx and ctx.get("merchant"):
            sub_count = solana_db.count_push_subscriptions(int(ctx["merchant"]["id"]))
    return {"enabled": True, "public_key": pub, "subscription_count": sub_count}


@router.post("/api/dashboard/push/subscribe")
def api_dashboard_push_subscribe(req: PushSubscribeRequest, request: Request):
    """Save or refresh a browser Web Push subscription for closed-tab Chrome alerts."""
    ctx = get_authenticated_context(request)
    mid = int(ctx["merchant"]["id"])
    ep = (req.endpoint or "").strip()
    p256dh = (req.keys.p256dh or "").strip()
    auth = (req.keys.auth or "").strip()

    is_allowed_ep = ep.startswith("https://") or ep.startswith("http://localhost") or ep.startswith("http://127.0.0.1")
    if not is_allowed_ep or len(ep) > 2048:
        raise HTTPException(status_code=400, detail="Invalid Web Push endpoint URL.")
    if not p256dh or not auth:
        raise HTTPException(status_code=400, detail="Missing Web Push encryption keys (p256dh / auth).")

    ua = (request.headers.get("user-agent") or "")[:240]
    solana_db.upsert_push_subscription(mid, ep, p256dh, auth, user_agent=ua)
    return {"success": True, "subscription_count": solana_db.count_push_subscriptions(mid)}


@router.post("/api/dashboard/push/unsubscribe")
def api_dashboard_push_unsubscribe(request: Request, req: Optional[PushUnsubscribeRequest] = None):
    """Remove a browser Web Push subscription (or all subscriptions for this merchant)."""
    ctx = get_authenticated_context(request)
    mid = int(ctx["merchant"]["id"])
    endpoint = (req.endpoint or "").strip() if req else ""
    removed = solana_db.delete_push_subscription(mid, endpoint=endpoint or None)
    return {
        "success": True,
        "removed": removed,
        "subscription_count": solana_db.count_push_subscriptions(mid),
    }


@router.post("/api/dashboard/push/test")
def api_dashboard_push_test(request: Request):
    """Send a test Web Push alert via VAPID to verify background notifications work."""
    ctx = get_authenticated_context(request)
    mid = int(ctx["merchant"]["id"])
    sub_count = solana_db.count_push_subscriptions(mid)
    if sub_count <= 0:
        raise HTTPException(
            status_code=400,
            detail="No background push subscription registered yet. Enable Chrome Push first.",
        )
    res = push_engine.send_web_push_to_merchant(
        mid,
        {
            "kind": "test",
            "title": "Solabort Background Push",
            "body": "Alerts now pop up even when dashboard tabs are closed.",
            "url": "/dashboard/options",
            "tag": f"solabort-test-{mid}",
            "requireInteraction": False,
        },
        ttl=120,
    )
    return {
        "success": res["sent"] > 0,
        **res,
        "subscription_count": solana_db.count_push_subscriptions(mid),
    }


class SwapQuoteRequest(BaseModel):
    from_token: str = "SOL"
    to_token: str = "USDC"
    amount: float
    slippage_bps: int = 100


class SellSolRequest(BaseModel):
    amount_sol: float
    bank_code: str = ""
    bank_name: str = ""
    account_number: str
    account_name: str = ""


class SellResolveAccountRequest(BaseModel):
    account_number: str
    bank_code: str = ""
    bank_name: str = ""


@router.get("/api/dashboard/convert/meta")
def api_dashboard_convert_meta(request: Request):
    """Return supported swap tokens, Nigerian bank list, and live SOL -> Naira buyback rate."""
    ctx = get_authenticated_context(request)
    mid = int(ctx["merchant"]["id"])
    settings = solana_db.get_merchant_settings(mid, include_secrets=False)
    buyback_rate = command_router._resolve_sell_buyback_rate(settings)
    cluster = (os.getenv("SOLANA_CLUSTER", SOLANA_CLUSTER) or "devnet").strip().lower()
    return {
        "success": True,
        "cluster": cluster,
        "live_swap_ready": cluster in ("mainnet", "mainnet-beta"),
        "buyback_rate": buyback_rate,
        "tokens": swap_engine.list_supported_tokens(),
        "banks": paystack_engine.list_banks(),
    }


@router.post("/api/dashboard/swap/quote")
def api_dashboard_swap_quote(req: SwapQuoteRequest, request: Request):
    """Fetch a live SOL <-> SPL swap quote via Jupiter API."""
    ctx = get_authenticated_context(request)
    mid = int(ctx["merchant"]["id"])
    settings = solana_db.get_merchant_settings(mid, include_secrets=False)
    eff_rate = float(command_router.resolve_merchant_sol_pricing(settings, amount_sol=1.0)["effective_rate"])
    try:
        quote = swap_engine.get_swap_quote(
            from_token=req.from_token,
            to_token=req.to_token,
            amount=req.amount,
            slippage_bps=req.slippage_bps,
            sol_naira_rate=eff_rate,
        )
        safe_quote = {k: v for k, v in quote.items() if k != "raw_quote"}
        return {"success": True, "quote": safe_quote}
    except SwapEngineError as err:
        raise HTTPException(status_code=400, detail=str(err))


@router.post("/api/dashboard/swap/execute")
def api_dashboard_swap_execute(req: SwapQuoteRequest, request: Request):
    """Execute a SOL <-> SPL swap (Jupiter Mainnet on-chain or Devnet sandbox quote record)."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    mid = int(merchant["id"])
    settings = solana_db.get_merchant_settings(mid, include_secrets=False)
    eff_rate = float(command_router.resolve_merchant_sol_pricing(settings, amount_sol=1.0)["effective_rate"])
    wallet_type = (merchant.get("wallet_type") or "custodial").strip()
    bot_handle = solana_db._wallet_table_handle(merchant["phone"])

    try:
        if wallet_type == "custodial":
            cust_user = solana_db.get_user(bot_handle)
            if not cust_user or cust_user.get("keypair") is None:
                raise HTTPException(status_code=400, detail="Bind an Easy Wallet first to swap coins automatically.")
            res = swap_engine.execute_custodial_swap(
                keypair=cust_user["keypair"],
                from_token=req.from_token,
                to_token=req.to_token,
                amount=req.amount,
                slippage_bps=req.slippage_bps,
                sol_naira_rate=eff_rate,
            )
            order = solana_db.create_swap_order(
                user_handle=bot_handle,
                from_token=res["from_token"],
                to_token=res["to_token"],
                in_amount=res["in_amount"],
                out_amount=res["out_amount"],
                rate=res["rate"],
                merchant_id=mid,
                user_pubkey=cust_user["pubkey"],
                route_label=res.get("route_label", ""),
                cluster=res.get("cluster", "devnet"),
                mode=res.get("mode", "devnet_simulated"),
                tx_sig=res.get("tx_sig", ""),
                status="COMPLETED" if res.get("executed_on_chain") else "DEVNET_SIMULATED",
            )
            return {"success": True, "swap_order": order, "result": res, "sign_url": ""}

        # Non-custodial user (Pro Wallet)
        user_pk = (merchant.get("wallet") or "").strip()
        if not solana_engine.is_valid_pubkey(user_pk):
            raise HTTPException(status_code=400, detail="Connect your Phantom/Solflare wallet first.")
        quote = swap_engine.get_swap_quote(
            from_token=req.from_token,
            to_token=req.to_token,
            amount=req.amount,
            slippage_bps=req.slippage_bps,
            sol_naira_rate=eff_rate,
        )
        safe_quote = {k: v for k, v in quote.items() if k != "raw_quote"}
        if quote.get("live_swap_ready") and quote.get("raw_quote"):
            swap_tx_b64 = swap_engine.build_jupiter_swap_transaction(quote["raw_quote"], user_pk)
            order = solana_db.create_swap_order(
                user_handle=bot_handle,
                from_token=quote["from_token"],
                to_token=quote["to_token"],
                in_amount=quote["in_amount"],
                out_amount=quote["out_amount"],
                rate=quote["rate"],
                merchant_id=mid,
                user_pubkey=user_pk,
                route_label=quote.get("route_label", ""),
                cluster=quote.get("cluster", "mainnet-beta"),
                mode="mainnet_jupiter_non_custodial",
                status="AWAITING_SIGNATURE",
            )
            pending = solana_db.create_pending_transaction(
                sender_handle=bot_handle,
                sender_pubkey=user_pk,
                recipient_handle="jupiter",
                recipient_pubkey=user_pk,
                amount_sol=max(0.000001, float(quote["in_amount"])),
                tx_type="SEND",
                reference_id=order["reference"],
                reference_pubkey="",
                unsigned_tx_b64=swap_tx_b64,
                solana_pay_url="",
                memo=f"Jupiter swap {quote['in_amount']:g} {quote['from_token']} -> {quote['to_token']}",
                metadata={"action": "JUPITER_SWAP", "swap_order_id": order["id"], "merchant_id": mid},
            )
            sign_url = f"{command_router._effective_public_base_url()}/sign/{pending['id']}"
            return {
                "success": True,
                "swap_order": order,
                "result": {**safe_quote, "executed_on_chain": False, "mode": "mainnet_jupiter_non_custodial", "message": "Open signing link to approve swap in Phantom."},
                "sign_url": sign_url,
            }

        order = solana_db.create_swap_order(
            user_handle=bot_handle,
            from_token=quote["from_token"],
            to_token=quote["to_token"],
            in_amount=quote["in_amount"],
            out_amount=quote["out_amount"],
            rate=quote["rate"],
            merchant_id=mid,
            user_pubkey=user_pk,
            route_label=quote.get("route_label", ""),
            cluster=quote.get("cluster", "devnet"),
            mode="devnet_simulated",
            status="DEVNET_SIMULATED",
        )
        return {
            "success": True,
            "swap_order": order,
            "result": {
                **safe_quote,
                "executed_on_chain": False,
                "mode": "devnet_simulated",
                "message": "Devnet sandbox swap quote recorded. Live Jupiter swaps execute on Mainnet.",
            },
            "sign_url": "",
        }
    except SwapEngineError as err:
        raise HTTPException(status_code=400, detail=str(err))


@router.post("/api/dashboard/sell/resolve-account")
def api_dashboard_sell_resolve_account(req: SellResolveAccountRequest, request: Request):
    """Resolve a 10-digit Nigerian NUBAN account for SOL -> Naira cashout (available to all users)."""
    get_authenticated_context(request)
    try:
        res = paystack_engine.resolve_bank_account(
            account_number=req.account_number,
            bank_code=req.bank_code or "",
            bank_name=req.bank_name or "",
        )
        return {"success": True, **res}
    except paystack_engine.PaystackError as err:
        raise HTTPException(status_code=400, detail=str(err))


@router.post("/api/dashboard/sell")
def api_dashboard_sell_sol(req: SellSolRequest, request: Request):
    """Cash out SOL to a Nigerian NUBAN bank account (custodial auto-transfer or Phantom /sign)."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    mid = int(merchant["id"])
    amt_sol = float(req.amount_sol or 0.0)
    if not math.isfinite(amt_sol) or amt_sol <= 0 or amt_sol > 10_000.0:
        raise HTTPException(status_code=400, detail="Enter a valid positive SOL amount to sell.")

    settings = solana_db.get_merchant_settings(mid, include_secrets=False)
    buyback_rate = command_router._resolve_sell_buyback_rate(settings)
    amount_naira = round(amt_sol * buyback_rate, 2)

    try:
        resolved = paystack_engine.resolve_bank_account(
            account_number=req.account_number,
            bank_code=req.bank_code or "",
            bank_name=req.bank_name or "",
        )
    except paystack_engine.PaystackError as err:
        raise HTTPException(status_code=400, detail=str(err))

    acct_num = resolved["account_number"]
    bank_code = resolved["bank_code"]
    bank_name = resolved["bank_name"]
    acct_name = (resolved.get("account_name") or req.account_name or merchant.get("name") or merchant["phone"]).strip()

    # Route SOL to platform treasury (or merchant treasury if different from seller wallet)
    bot_handle = solana_db._wallet_table_handle(merchant["phone"])
    wallet_type = (merchant.get("wallet_type") or "custodial").strip()
    treasury_pk = os.getenv("PLATFORM_TREASURY_PUBKEY", "").strip()
    if not (treasury_pk and solana_engine.is_valid_pubkey(treasury_pk)):
        try:
            treasury_pk = str(solana_engine._load_master_keypair().pubkey())
        except Exception:
            treasury_pk = command_router._resolve_merchant_treasury_pubkey(merchant)
    if not treasury_pk or not solana_engine.is_valid_pubkey(treasury_pk):
        raise HTTPException(status_code=400, detail="Platform treasury wallet is not configured for SOL buybacks.")

    if wallet_type == "custodial":
        cust_user = solana_db.get_user(bot_handle)
        if not cust_user or cust_user.get("keypair") is None:
            raise HTTPException(status_code=400, detail="Bind an Easy Wallet first to sell SOL.")
        if cust_user["pubkey"] == treasury_pk:
            raise HTTPException(status_code=400, detail="Treasury wallet cannot sell SOL to itself.")
        try:
            tx_res = solana_engine.send_sol(cust_user["keypair"], treasury_pk, amt_sol)
        except solana_engine.SolanaEngineError as err:
            raise HTTPException(status_code=400, detail=str(err))
        order = solana_db.create_sell_order(
            seller_handle=bot_handle,
            amount_sol=amt_sol,
            rate_naira=buyback_rate,
            amount_naira=amount_naira,
            merchant_id=mid,
            seller_pubkey=cust_user["pubkey"],
            bank_code=bank_code,
            bank_name=bank_name,
            account_number=acct_num,
            account_name=acct_name,
            sol_tx_sig=tx_res["signature"],
            status="SOL_RECEIVED",
        )
        final_order = command_router._finalize_sell_payout_after_sol_received(
            order["id"], sol_tx_sig=tx_res["signature"], merchant_id=mid
        )
        return {
            "success": True,
            "sell_order": final_order,
            "explorer_url": tx_res["explorer_url"],
            "sign_url": "",
            "message": final_order.get("notes") or "SOL sold and bank payout queued.",
        }

    # Non-custodial seller -> create unsigned transfer for Phantom/Solflare signing
    user_pk = (merchant.get("wallet") or "").strip()
    if not solana_engine.is_valid_pubkey(user_pk):
        raise HTTPException(status_code=400, detail="Connect your Phantom/Solflare wallet first.")
    order = solana_db.create_sell_order(
        seller_handle=bot_handle,
        amount_sol=amt_sol,
        rate_naira=buyback_rate,
        amount_naira=amount_naira,
        merchant_id=mid,
        seller_pubkey=user_pk,
        bank_code=bank_code,
        bank_name=bank_name,
        account_number=acct_num,
        account_name=acct_name,
        status="AWAITING_SOL",
    )
    memo_str = f"Solabort Sell #{order['id']} ({order['reference']})"
    unsigned_pkg = solana_engine.build_unsigned_transfer(
        sender_pubkey_str=user_pk,
        recipient_pubkey_str=treasury_pk,
        amount_sol=amt_sol,
        memo=memo_str,
    )
    pending = solana_db.create_pending_transaction(
        sender_handle=bot_handle,
        sender_pubkey=user_pk,
        recipient_handle="treasury",
        recipient_pubkey=treasury_pk,
        amount_sol=amt_sol,
        tx_type="SEND",
        reference_id=order["reference"],
        reference_pubkey=unsigned_pkg["reference_pubkey"],
        unsigned_tx_b64=unsigned_pkg["unsigned_tx_b64"],
        solana_pay_url=unsigned_pkg["solana_pay_url"],
        memo=memo_str,
        metadata={"action": "SELL_OFFRAMP", "sell_order_id": order["id"], "merchant_id": mid},
    )
    order = solana_db.update_sell_order(order["id"], pending_tx_id=pending["id"]) or order
    sign_url = f"{command_router._effective_public_base_url()}/sign/{pending['id']}"
    return {
        "success": True,
        "sell_order": order,
        "explorer_url": "",
        "sign_url": sign_url,
        "message": "Sign the SOL transfer in Phantom to trigger your Naira bank payout.",
    }


@router.get("/api/dashboard/convert/history")
def api_dashboard_convert_history(request: Request):
    """Return recent coin swaps and SOL -> Naira bank cashout orders."""
    ctx = get_authenticated_context(request)
    mid = int(ctx["merchant"]["id"])
    return {
        "success": True,
        "swaps": solana_db.list_swap_orders(merchant_id=mid, limit=15),
        "sells": solana_db.list_sell_orders(merchant_id=mid, limit=15),
    }


@router.post("/api/dashboard/sell/{order_id}/payout")
def api_dashboard_sell_mark_paid_out(order_id: int, request: Request):
    """Merchant confirms manual Naira bank transfer for a SOL_RECEIVED sell order."""
    ctx = get_authenticated_context(request)
    mid = int(ctx["merchant"]["id"])
    order = solana_db.get_sell_order(order_id=order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Sell order not found.")
    if not ctx.get("is_admin") and int(order.get("merchant_id") or 0) != mid:
        raise HTTPException(status_code=403, detail="Not authorized to confirm this payout.")
    updated = solana_db.update_sell_order(
        order_id,
        status="PAID_OUT",
        notes="Manual Naira bank payout confirmed via dashboard.",
    )
    return {"success": True, "sell_order": updated}
