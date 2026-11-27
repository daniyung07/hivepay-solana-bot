"""
routers/admin_router.py
Private platform founder/admin endpoints for cross-merchant telemetry and T+1 settlement payouts.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import solana_db
from routers.deps import get_authenticated_context, is_platform_admin

router = APIRouter()


class SettleT1OrderRequest(BaseModel):
    payout_reference: str


@router.get("/api/admin/overview")
def api_admin_overview(request: Request):
    """Private platform admin overview across all bot users, merchants, sessions, and T+1 payouts."""
    ctx = get_authenticated_context(request)
    merchant = ctx["merchant"]
    if not is_platform_admin(merchant):
        raise HTTPException(
            status_code=403,
            detail="Admin access restricted to platform founder accounts.",
        )
    return {
        "success": True,
        "admin_email": merchant["email"],
        "stats": solana_db.get_platform_admin_stats(),
    }


@router.post("/api/admin/settlements/{reference}/settle")
def api_admin_settle_t1_order(reference: str, req: SettleT1OrderRequest, request: Request):
    """Mark a completed Platform T+1 order as settled after manual merchant payout."""
    ctx = get_authenticated_context(request)
    if not is_platform_admin(ctx["merchant"]):
        raise HTTPException(
            status_code=403,
            detail="Admin access restricted to platform founder accounts.",
        )
    try:
        updated_order = solana_db.mark_t1_order_settled(reference, req.payout_reference)
        return {
            "success": True,
            "order": updated_order,
            "stats": solana_db.get_platform_admin_stats(),
        }
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))
