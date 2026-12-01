"""
routers/admin_router.py
Private platform founder/admin endpoints for cross-merchant telemetry and T+1 settlement payouts.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import solana_db
from routers.deps import get_authenticated_context, is_platform_admin

router = APIRouter()


class SettleT1OrderRequest(BaseModel):
    payout_reference: str


class CreateTrialKeysRequest(BaseModel):
    count: int = 1
    plan_days: int = 1


def _require_admin(request: Request) -> dict:
    ctx = get_authenticated_context(request)
    if not is_platform_admin(ctx["merchant"]):
        raise HTTPException(
            status_code=403,
            detail="Admin access restricted to platform founder accounts.",
        )
    return ctx


@router.get("/api/admin/trial-keys")
@router.get("/api/dashboard/admin/trial-keys")
def api_admin_list_trial_keys(request: Request):
    """List admin-issued custom free license keys (founder/admin only)."""
    _require_admin(request)
    return {"success": True, **solana_db.list_admin_trial_keys()}


@router.post("/api/admin/trial-keys")
@router.post("/api/dashboard/admin/trial-keys")
def api_admin_create_trial_keys(request: Request, req: Optional[CreateTrialKeysRequest] = None):
    """Issue single-use custom-duration free license keys (1 to 3650 days / Lifetime)."""
    _require_admin(request)
    count = int(req.count) if req and req.count is not None else 1
    plan_days = int(req.plan_days) if req and req.plan_days is not None else 1
    try:
        res = solana_db.create_admin_trial_keys(
            count=count,
            plan_days=plan_days,
            max_total_keys=solana_db.MAX_ADMIN_TRIAL_KEYS,
        )
        return {"success": True, **res}
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))


@router.delete("/api/admin/trial-keys/{token_code}")
@router.delete("/api/dashboard/admin/trial-keys/{token_code}")
def api_admin_revoke_trial_key(token_code: str, request: Request):
    """Revoke an unused 1-day tester trial key to free its slot."""
    _require_admin(request)
    try:
        res = solana_db.revoke_unused_trial_key(token_code)
        return {"success": True, **res}
    except solana_db.SolanaDBError as err:
        raise HTTPException(status_code=400, detail=str(err))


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
