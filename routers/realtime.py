"""
routers/realtime.py
Authenticated Server-Sent Events (SSE) stream for live WhatsApp status,
gamification readiness, settlement ledger, Chrome pending-signature alerts,
and merchant activity updates.
Supports `?once=1` for clean non-blocking test/snapshot consumption and
`?notif=1` when the connected browser tab has Notification permission granted.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from typing import Any, Dict, List

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from config import SOLANA_CLUSTER
import solana_db
from routers.deps import get_authenticated_context, get_session_manager
from routers.gamification import build_gamification_payload

router = APIRouter()

_STREAMS_LOCK = threading.Lock()
_ACTIVE_STREAMS: Dict[int, List[Dict[str, Any]]] = {}


def _register_stream(merchant_id: int, entry: Dict[str, Any]) -> None:
    mid = int(merchant_id)
    with _STREAMS_LOCK:
        _ACTIVE_STREAMS.setdefault(mid, []).append(entry)


def _unregister_stream(merchant_id: int, entry: Dict[str, Any]) -> None:
    mid = int(merchant_id)
    with _STREAMS_LOCK:
        lst = _ACTIVE_STREAMS.get(mid)
        if not lst:
            return
        try:
            lst.remove(entry)
        except ValueError:
            pass
        if not lst:
            _ACTIVE_STREAMS.pop(mid, None)


def has_chrome_notification_listener(merchant_id: int) -> bool:
    """Return True if at least one active SSE dashboard client has Chrome notifications ready."""
    mid = int(merchant_id)
    with _STREAMS_LOCK:
        entries = list(_ACTIVE_STREAMS.get(mid) or [])
    return any(bool(e.get("notif_ready")) for e in entries)


def notify_merchant_stream(merchant_id: int) -> None:
    """Wake all active SSE listeners for a merchant immediately (e.g. new pending signature)."""
    mid = int(merchant_id)
    with _STREAMS_LOCK:
        entries = list(_ACTIVE_STREAMS.get(mid) or [])
    for entry in entries:
        loop = entry.get("loop")
        evt = entry.get("event")
        if loop is not None and evt is not None:
            try:
                loop.call_soon_threadsafe(evt.set)
            except Exception:
                pass


@router.get("/api/dashboard/stream")
async def api_dashboard_stream(request: Request):
    """Server-Sent Events (SSE) stream for live WhatsApp, gamification, and activity snapshots."""
    ctx = get_authenticated_context(request, allow_query_token=True)
    merchant = ctx["merchant"]
    mid = int(merchant["id"])
    once = (request.query_params.get("once") or "").strip().lower() in ("1", "true", "yes")
    notif_ready = (request.query_params.get("notif") or "").strip().lower() in ("1", "true", "yes")
    cluster = (os.getenv("SOLANA_CLUSTER", SOLANA_CLUSTER) or "devnet").strip().lower()
    is_devnet = cluster != "mainnet-beta"

    def _build_snapshot():
        acc = solana_db.get_merchant_by_id(mid)
        cur_m = (acc or {}).get("merchant") or merchant
        wa = get_session_manager().get_status(mid, merchant=cur_m)
        if wa.get("connected") or str(wa.get("status") or "").upper() == "ONLINE":
            solana_db.mark_merchant_wa_connected(mid)
        act = solana_db.list_merchant_activity(mid, cur_m["phone"], limit=10)
        pending_sigs = [
            {
                **t,
                "sign_url": t.get("sign_url") or f"/sign/{t['id']}",
            }
            for t in (act.get("pending_transactions") or [])
            if str(t.get("status") or "").upper() == "AWAITING_SIGNATURE"
        ]
        ledger = solana_db.get_merchant_settlement_ledger(mid, cur_m["phone"], limit=25)
        prog = solana_db.get_merchant_progression(
            mid,
            cur_m["phone"],
            wa_session=wa,
            is_devnet=is_devnet,
        )
        gam = build_gamification_payload(prog)
        return {
            "whatsapp_session": wa,
            "activity": act,
            "pending_signatures": pending_sigs,
            "incoming_messages": act.get("incoming_messages") or [],
            "settlement_ledger": ledger,
            "progression": prog,
            "gamification": gam,
        }

    async def event_stream():
        last_digest = ""
        ticks = 0
        loop = asyncio.get_running_loop()
        wake_event = asyncio.Event()
        stream_entry = {
            "notif_ready": notif_ready,
            "loop": loop,
            "event": wake_event,
        }
        if not once:
            _register_stream(mid, stream_entry)
        try:
            while True:
                if await request.is_disconnected():
                    break
                snap = _build_snapshot()
                digest = json.dumps(
                    {
                        "wa": [
                            snap["whatsapp_session"].get("engine"),
                            snap["whatsapp_session"].get("status"),
                            snap["whatsapp_session"].get("connected"),
                            snap["whatsapp_session"].get("qr_available"),
                            snap["whatsapp_session"].get("qr_mtime"),
                            snap["whatsapp_session"].get("qr_data"),
                            snap["whatsapp_session"].get("pairing_code"),
                            snap["whatsapp_session"].get("pairing_error"),
                            snap["whatsapp_session"].get("message"),
                        ],
                        "orders": len(snap["activity"].get("orders") or []),
                        "txs": [
                            [t.get("id"), t.get("status")]
                            for t in (snap["activity"].get("pending_transactions") or [])
                        ],
                        "msgs": [
                            m.get("id") for m in (snap.get("incoming_messages") or [])
                        ],
                        "launch": snap["gamification"]["launch_meter"]["percent"],
                        "trust": snap["gamification"]["trust_score"]["score"],
                        "tier": snap["gamification"]["ranks"]["tier"],
                    },
                    sort_keys=True,
                )
                if ticks == 0:
                    yield f"event: snapshot\ndata: {json.dumps(snap)}\n\n"
                    last_digest = digest
                elif digest != last_digest:
                    yield f"event: update\ndata: {json.dumps(snap)}\n\n"
                    last_digest = digest
                elif ticks % 5 == 0:
                    yield ": keepalive\n\n"

                if once:
                    break
                ticks += 1
                wa_st = str(snap["whatsapp_session"].get("status") or "").upper()
                sleep_s = 0.4 if wa_st in ("STARTING", "NEEDS_QR", "RECONNECTING") else 2.0
                try:
                    await asyncio.wait_for(wake_event.wait(), timeout=sleep_s)
                    wake_event.clear()
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            return
        finally:
            if not once:
                _unregister_stream(mid, stream_entry)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
