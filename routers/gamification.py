"""
routers/gamification.py
Gamified Merchant Readiness endpoints:
- 4-Step Shop Launch Meter (0% -> 100%, 25% each) + dynamic funding mode label
- Post-Setup Merchant Ranks & Achievements (Volume Tiers + Badges)
- 100-Pt Trust Score (5 x +20pt checkpoints)
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

from fastapi import APIRouter, Request

from config import SOLANA_CLUSTER
import solana_db
import solana_engine
from routers.deps import get_authenticated_context

router = APIRouter()


def build_gamification_payload(progression: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize a progression dict from solana_db into the public `gamification` schema."""
    launch_meter = dict(progression.get("launch_meter") or {})
    ranks = dict(progression.get("ranks") or progression.get("merchant_ranks") or {})
    trust_score = dict(progression.get("trust_score") or {})
    funding_label = str(
        progression.get("funding_mode_label")
        or launch_meter.get("funding_mode_label")
        or (launch_meter.get("funding_step") or {}).get("title")
        or "Claim +0.5 Practice SOL"
    )
    launch_meter.setdefault("funding_mode_label", funding_label)
    return {
        "funding_mode_label": funding_label,
        "launch_meter": launch_meter,
        "ranks": ranks,
        "trust_score": trust_score,
    }


def compute_merchant_gamification(
    merchant: Dict[str, Any],
    wa_session: Optional[Dict[str, Any]] = None,
    wallet_balance_sol: Optional[float] = None,
    wallet_balance_usdc: Optional[float] = None,
    is_devnet: Optional[bool] = None,
) -> Dict[str, Any]:
    """Compute live gamification state for an authenticated merchant."""
    mid = int(merchant["id"])
    if is_devnet is None:
        cluster = (os.getenv("SOLANA_CLUSTER", SOLANA_CLUSTER) or "devnet").strip().lower()
        is_devnet = cluster != "mainnet-beta"

    bal_sol = wallet_balance_sol
    bal_usdc = float(wallet_balance_usdc or 0.0)
    wallet = (merchant.get("wallet") or "").strip()

    if bal_sol is None and wallet and solana_engine.is_valid_pubkey(wallet):
        try:
            bal_sol = round(float(solana_engine.get_balance(wallet)), 4)
        except Exception:
            bal_sol = None
    if wallet_balance_usdc is None and wallet and solana_engine.is_valid_pubkey(wallet):
        try:
            bal_usdc = round(float(solana_engine.get_usdc_balance(wallet)), 4)
        except Exception:
            bal_usdc = 0.0

    progression = solana_db.get_merchant_progression(
        mid,
        merchant["phone"],
        wallet_balance_sol=bal_sol,
        wallet_balance_usdc=bal_usdc,
        wa_session=wa_session,
        is_devnet=bool(is_devnet),
    )
    return {
        "wallet_balance_sol": bal_sol,
        "wallet_balance_usdc": bal_usdc,
        "is_devnet": bool(is_devnet),
        "progression": progression,
        "gamification": build_gamification_payload(progression),
    }


@router.get("/api/dashboard/gamification")
def api_dashboard_gamification(request: Request):
    """Return the authenticated merchant's 4-step Launch Meter, Ranks, and 100-pt Trust Score."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    cluster = (os.getenv("SOLANA_CLUSTER", SOLANA_CLUSTER) or "devnet").strip().lower()
    is_devnet = cluster != "mainnet-beta"
    computed = compute_merchant_gamification(
        merchant=merchant,
        wa_session=ctx["whatsapp_session"],
        is_devnet=is_devnet,
    )
    gam = computed["gamification"]
    return {
        "success": True,
        "solana_cluster": cluster,
        "is_devnet": is_devnet,
        "wallet_balance_sol": computed["wallet_balance_sol"],
        "wallet_balance_usdc": computed["wallet_balance_usdc"],
        "funding_mode_label": gam["funding_mode_label"],
        "launch_meter": gam["launch_meter"],
        "ranks": gam["ranks"],
        "trust_score": gam["trust_score"],
        "gamification": gam,
    }
