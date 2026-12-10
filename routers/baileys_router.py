"""
routers/baileys_router.py
Loopback-only internal HTTP bridge between Node.js WhatsApp bridge workers
and Solabort's Python commerce, OCR receipt, Pollar, Supabase, and ElevenLabs pipeline.
"""

from __future__ import annotations

import base64
from collections import deque
import hmac
import os
import random
import re
import time
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import ai_solana
import command_router
import media_extractor
from routers.deps import get_session_manager, is_local_loopback_request
from session_manager import get_internal_secret
import solana_db
import solana_engine
import supabase_bridge

router = APIRouter()

BOT_REPLY_PREFIXES = (
    "⚡", "💰", "💳", "✅", "❌", "🤖", "🔥", "🏦", "📦", "🔐",
    "🎉", "⚠️", "🛍️", "✍️", "⏳", "🎯", "🏆", "📭", "📋", "🛒",
    "🚫", "⛔", "📸", "❓", "📬", "👋", "🚨", "🔔",
)

_EXTERNAL_BOT_ALERT_RE = re.compile(
    r"(?i)(?:system\s+alert|queued\s+to\s+send|delivered\s+message\s+to|auto[\-\s]?reply|\[\s*bot\s*\]|automated\s+message)"
)

_RECENT_BOT_REPLIES = deque(maxlen=80)
_RECENT_GREETING_AT: dict[str, float] = {}
_AI_AGENT: Optional[ai_solana.SolanaAIAgent] = None

_CASUAL_GREETING_PHRASES = frozenset({
    "hi", "hello", "hey", "yo", "sup", "hola", "hii", "heyy",
    "good morning", "good afternoon", "good evening", "good day", "morning", "evening",
    "how far", "howfar", "how you doing", "how are you", "what's up", "whats up",
    "wetin dey", "wetin dey sup", "boss", "chief", "oga", "bro", "bros", "guy",
    "menu",
})


def _is_casual_greeting(text: str) -> bool:
    """Return True for conversational greetings that do not include an explicit '!' or '/' command."""
    cleaned = re.sub(r"[!.,?]+$", "", (text or "").strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned in _CASUAL_GREETING_PHRASES


def _sender_is_ignored(ignored_raw: str, sender_phone: str, sender_jid: str, push_name: str) -> bool:
    """Return True if the incoming sender matches a personal Do-Not-Reply entry in ignored_contacts."""
    if not ignored_raw:
        return False
    tokens = [t.strip().lower() for t in re.split(r"[,;\n\r]+", ignored_raw) if t.strip()]
    if not tokens:
        return False
    sp_clean = (sender_phone or "").strip().lower().lstrip("@")
    sj_clean = (sender_jid or "").strip().lower()
    is_lid_jid = "@lid" in sj_clean
    base_lid_jid = re.sub(r":\d+@lid$", "@lid", sj_clean) if is_lid_jid else ""
    lid_digits = re.sub(r"\D", "", sj_clean.split("@", 1)[0].split(":", 1)[0]) if is_lid_jid else ""
    is_lid_only = is_lid_jid and (not sp_clean or sp_clean.startswith("lid_"))
    s_digits = re.sub(r"\D", "", sender_phone or sender_jid or "")
    s_name = (push_name or "").strip().lower()
    for tok in tokens:
        if sj_clean and (tok == sj_clean or (base_lid_jid and tok == base_lid_jid)):
            return True
        if sp_clean and tok.lstrip("@") == sp_clean:
            return True
        if is_lid_jid and lid_digits and tok.lstrip("@") == f"lid_{lid_digits}":
            return True
        t_digits = re.sub(r"\D", "", tok)
        if t_digits and len(t_digits) >= 7:
            if is_lid_jid and lid_digits and t_digits == lid_digits:
                return True
            if is_lid_only:
                if t_digits == s_digits:
                    return True
            elif s_digits.endswith(t_digits[-10:]):
                return True
        if s_name and tok == s_name:
            return True
    return False


def _get_ai_agent() -> ai_solana.SolanaAIAgent:
    global _AI_AGENT
    if _AI_AGENT is None:
        _AI_AGENT = ai_solana.SolanaAIAgent()
    return _AI_AGENT


def _is_bot_reply(text: str) -> bool:
    """Return True if a message matches known bot outputs, external bot alerts, or recent replies."""
    if not text:
        return False
    stripped = text.strip()
    if stripped.startswith(BOT_REPLY_PREFIXES):
        return True
    for prefix in BOT_REPLY_PREFIXES:
        if "\ufe0f" in prefix and stripped.startswith(prefix.replace("\ufe0f", "")):
            return True
    if _EXTERNAL_BOT_ALERT_RE.search(stripped):
        return True
    normalized = " ".join(stripped.split())[:80]
    if normalized and normalized in _RECENT_BOT_REPLIES:
        return True
    for recent in _RECENT_BOT_REPLIES:
        if len(recent) >= 18 and recent in stripped:
            return True
    return False


def _require_internal_secret(request: Request) -> None:
    """Allow only authenticated loopback calls from spawned WhatsApp bridge worker processes."""
    if not is_local_loopback_request(request):
        raise HTTPException(status_code=403, detail="Internal WhatsApp bridge is loopback-only.")
    provided = (request.headers.get("X-Baileys-Secret") or "").strip()
    expected = get_internal_secret()
    if not provided or not expected or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Invalid internal WhatsApp bridge secret.")


class BaileysEventRequest(BaseModel):
    merchant_id: int
    status: str
    message: str = ""
    pid: Optional[int] = None
    pairing_code: Optional[str] = ""
    phone_jid: Optional[str] = ""
    connected_phone: Optional[str] = ""
    bot_phone: Optional[str] = ""
    ws_open: Optional[bool] = None
    ws_ready_state: Optional[int] = None
    heartbeat_at: Optional[str] = ""
    health_url: Optional[str] = ""


class BaileysInboundRequest(BaseModel):
    merchant_id: int
    remote_jid: str
    sender_jid: str = ""
    sender_phone: str = ""
    push_name: str = ""
    from_me: bool = False
    is_self_chat: bool = False
    is_group: bool = False
    text: str = ""
    image_base64: str = ""


class BaileysPollarNotifiedRequest(BaseModel):
    tx_id: str


def _extract_connected_phone(raw_phone: str, phone_jid: str) -> str:
    cand = (raw_phone or "").strip()
    if cand:
        digits = "".join(ch for ch in cand if ch.isdigit())
        return f"+{digits}" if digits else ""
    if phone_jid:
        bare = str(phone_jid).split("@")[0].split(":")[0]
        digits = "".join(ch for ch in bare if ch.isdigit())
        return f"+{digits}" if digits else ""
    return ""


@router.post("/api/internal/baileys/event")
def api_baileys_event(req: BaileysEventRequest, request: Request):
    """Sync Baileys connection lifecycle events into SQLite/Supabase session state."""
    _require_internal_secret(request)
    mid = int(req.merchant_id)
    st = (req.status or "STARTING").strip().upper()
    acc = solana_db.get_merchant_by_id(mid)
    merchant = (acc or {}).get("merchant") or {}
    paths = get_session_manager().get_session_paths(mid)
    extracted_phone = _extract_connected_phone(req.connected_phone or req.bot_phone or "", req.phone_jid or "")
    conn_phone_arg: Optional[str] = "" if st == "DISCONNECTED" else (extracted_phone or None)

    solana_db.upsert_whatsapp_session(
        merchant_id=mid,
        session_key=f"merchant_{mid}",
        profile_dir=str(paths["auth_dir"]),
        state_file=str(paths["state_file"]),
        qr_file=str(paths["qr_file"]),
        bound_phone=merchant.get("phone") or "unknown",
        bound_email=merchant.get("email") or "unknown@solabort.trade",
        bound_wallet=merchant.get("wallet") or "",
        wallet_type=merchant.get("wallet_type") or "non_custodial",
        status=st,
        pid=req.pid,
        last_error=req.message if st in ("OFFLINE", "RECONNECTING") else None,
        connected_phone=conn_phone_arg,
    )
    if st == "ONLINE" and (req.ws_open is not False):
        solana_db.mark_merchant_wa_connected(mid)
    return {"ok": True, "status": st, "connected_phone": extracted_phone if st != "DISCONNECTED" else ""}


@router.post("/api/internal/baileys/inbound")
def api_baileys_inbound(req: BaileysInboundRequest, request: Request):
    """Route inbound WhatsApp bridge messages/receipts through OCR, commands, AI, and ElevenLabs TTS."""
    _require_internal_secret(request)
    mid = int(req.merchant_id)
    _, live_settings = command_router._resolve_active_merchant_context(mid)
    allow_self = bool(live_settings.get("allow_self_commands", True))
    allow_ocr = bool(live_settings.get("enable_receipt_ocr", True))
    allow_ai = bool(live_settings.get("enable_ai_natural_language", True))
    allow_voice = bool(live_settings.get("enable_voice_receipts", False))

    raw_text = (req.text or "").strip()
    if _is_bot_reply(raw_text):
        return {"reply_text": None}

    is_explicit_cmd = raw_text.startswith("!") or raw_text.startswith("/")
    effective_self_chat = bool(req.is_self_chat)
    if req.from_me:
        if not allow_self:
            return {"reply_text": None}
        # Server-side safeguard: never treat a DM to another contact's phone as self-chat
        if effective_self_chat and req.remote_jid and req.sender_jid:
            rem_bare = req.remote_jid.split("@")[0].split(":")[0]
            snd_bare = req.sender_jid.split("@")[0].split(":")[0]
            if (
                "@s.whatsapp.net" in req.remote_jid.lower()
                and "@s.whatsapp.net" in req.sender_jid.lower()
                and rem_bare
                and snd_bare
                and rem_bare != snd_bare
            ):
                effective_self_chat = False
        if not effective_self_chat and not is_explicit_cmd:
            return {"reply_text": None}

    # Build canonical sender handle (+234... or @lid_<digits> prefixed with @ when needed)
    raw_phone = (req.sender_phone or "").strip()
    jid_src = (req.sender_jid or req.remote_jid or "").strip()
    if not raw_phone:
        bare = jid_src.split("@")[0].split(":")[0]
        digits = "".join(ch for ch in bare if ch.isdigit())
        if "@lid" in jid_src.lower() and digits:
            raw_phone = f"lid_{digits}"
        elif digits:
            raw_phone = f"+{digits}"
        else:
            raw_phone = (req.push_name or "User").strip()
    sender_handle = raw_phone if raw_phone.startswith("@") else f"@{raw_phone}"

    ignored_raw = str(live_settings.get("ignored_contacts") or "").strip()
    if ignored_raw and not effective_self_chat and not req.from_me:
        if _sender_is_ignored(ignored_raw, req.sender_phone or raw_phone, jid_src, req.push_name):
            return {"reply_text": None, "ignored": True}

    reply_result = None

    # 1. Receipt Image OCR + Gemini Vision Fallback
    if req.image_base64 and allow_ocr:
        try:
            img_bytes = base64.b64decode(req.image_base64)
        except Exception:
            img_bytes = b""

        if img_bytes:
            ocr_text = media_extractor.extract_image_ocr(img_bytes)
            if ocr_text:
                reply_result = command_router.handle_image_receipt(
                    sender_handle,
                    ocr_text,
                    merchant_id=mid,
                )

            if (not reply_result or not reply_result.get("reply_text")) and allow_ai:
                try:
                    vision_ref = _get_ai_agent().analyze_receipt_image(img_bytes, sender_handle)
                    if vision_ref:
                        if vision_ref.startswith("sol_buy_"):
                            reply_result = command_router.handle_command(
                                sender_handle, f"!paid {vision_ref}", merchant_id=mid
                            )
                        elif vision_ref == "PAID_CONFIRMED":
                            reply_result = command_router.handle_command(
                                sender_handle, "!paid", merchant_id=mid
                            )
                except Exception:
                    pass

    # 2. Onboarding State -> Explicit Commands (! / /) -> Natural English AI Intent
    if (not reply_result or not reply_result.get("reply_text")) and raw_text:
        clean_sender = command_router._clean_handle(sender_handle)
        onboarding_state = None
        try:
            onboarding_state = solana_db.get_onboarding_state(clean_sender or sender_handle)
        except Exception:
            onboarding_state = None

        if onboarding_state:
            reply_result = command_router.handle_onboarding_reply(
                sender_handle, raw_text, merchant_id=mid
            )

        if not reply_result or not reply_result.get("reply_text"):
            greeting_mode = str(live_settings.get("greeting_mode") or "smart_welcome").strip().lower()
            bot_name = (live_settings.get("bot_display_name") or "Solabort").strip() or "Solabort"
            handled_smart_welcome = False

            # Strict Shortcuts Only (prefix_only): ignore ALL non-!/ non-/ messages from other chats
            if greeting_mode == "prefix_only" and not is_explicit_cmd and not effective_self_chat:
                handled_smart_welcome = True

            if not handled_smart_welcome and not is_explicit_cmd and _is_casual_greeting(raw_text) and not effective_self_chat:
                if req.is_group and greeting_mode != "full_bot_menu":
                    handled_smart_welcome = True
                elif greeting_mode == "smart_welcome":
                    handled_smart_welcome = True
                    known_user = None
                    try:
                        known_user = solana_db.get_user(clean_sender or sender_handle)
                    except Exception:
                        known_user = None
                    if not known_user:
                        c_key = f"{mid}:{clean_sender or sender_handle}"
                        now_ts = time.time()
                        last_ts = _RECENT_GREETING_AT.get(c_key, 0.0)
                        if (now_ts - last_ts) >= 6 * 3600:
                            if len(_RECENT_GREETING_AT) > 2000:
                                _RECENT_GREETING_AT.clear()
                            _RECENT_GREETING_AT[c_key] = now_ts
                            hybrid_msg = (
                                f"👋 Hi! Thanks for messaging *{bot_name}*.\n\n"
                                "• If you're here for Solana orders or crypto, say *\"Buy 0.1 SOL\"* or *\"Help\"*.\n"
                                "• Otherwise, just send your message and I'll reply personally shortly!"
                            )
                            _RECENT_BOT_REPLIES.append(" ".join(hybrid_msg.split())[:80])
                            reply_result = {
                                "reply_text": hybrid_msg,
                                "voice_file": None,
                                "is_casual_greeting": True,
                                "typing_delay_ms": random.randint(900, 1500),
                            }

            if not handled_smart_welcome and not (req.is_group and not is_explicit_cmd and _is_casual_greeting(raw_text)):
                if raw_text.startswith("!") or raw_text.startswith("/"):
                    cmd = raw_text
                elif _is_casual_greeting(raw_text) and (effective_self_chat or greeting_mode == "full_bot_menu"):
                    cmd = "!start"
                elif allow_ai:
                    cmd = _get_ai_agent().parse_intent(
                        sender_handle,
                        raw_text,
                        sol_naira_rate=live_settings.get("sol_naira_rate"),
                        merchant_id=mid,
                        settings=live_settings,
                    )
                else:
                    cmd = None

                if cmd:
                    if cmd.startswith("!") or cmd.startswith("/"):
                        reply_result = command_router.handle_command(
                            sender_handle, cmd, merchant_id=mid
                        )
                    else:
                        reply_result = {"reply_text": cmd, "voice_file": None}

    is_casual = bool(reply_result and reply_result.get("is_casual_greeting"))
    is_commerce_or_bot = bool(
        req.image_base64
        or is_explicit_cmd
        or (
            not is_casual
            and reply_result
            and (reply_result.get("reply_text") or reply_result.get("chrome_notified"))
        )
    )
    notify_all_chats = bool(live_settings.get("notify_all_incoming_chats", False))
    allow_order_alerts = bool(live_settings.get("enable_chrome_notifications", True))

    if raw_text and not req.from_me and (is_commerce_or_bot or notify_all_chats):
        try:
            solana_db.add_chat_turn(sender_handle, "user", raw_text, merchant_id=mid)
            from routers import realtime
            import push_engine

            realtime.notify_merchant_stream(mid)
            if (is_commerce_or_bot and allow_order_alerts) or notify_all_chats:
                push_engine.send_web_push_async(
                    mid,
                    {
                        "kind": "incoming_message",
                        "title": f"WhatsApp: {raw_phone}",
                        "body": raw_text[:180],
                        "url": "/dashboard/transfers",
                        "tag": f"solabort-msg-{mid}",
                        "requireInteraction": False,
                    },
                )
        except Exception:
            pass

    if not reply_result or not reply_result.get("reply_text"):
        return {"reply_text": None}

    reply_text = str(reply_result["reply_text"]).strip()
    if not reply_text:
        return {"reply_text": None}

    _RECENT_BOT_REPLIES.append(" ".join(reply_text.split())[:80])
    try:
        solana_db.add_chat_turn(sender_handle, "bot", reply_text, merchant_id=mid)
    except Exception:
        pass

    voice_file = reply_result.get("voice_file")
    voice_path = voice_file if (allow_voice and voice_file and os.path.isfile(voice_file)) else None

    return {
        "reply_text": reply_text,
        "voice_file_path": voice_path,
        "typing_delay_ms": int(reply_result.get("typing_delay_ms") or random.randint(1100, 1900)),
    }


@router.get("/api/internal/baileys/pollar-pending")
def api_baileys_pollar_pending(request: Request, merchant_id: Optional[int] = None):
    """Return confirmed unnotified Pollar transactions formatted for Baileys delivery."""
    _require_internal_secret(request)
    rows = supabase_bridge.list_confirmed_unnotified_transactions(limit=10, merchant_id=merchant_id)
    merchant_rec, cfg = command_router._resolve_active_merchant_context(merchant_id)
    allow_voice = bool(cfg.get("enable_voice_receipts", False))

    from routers.deps import is_placeholder_phone, resolve_merchant_whatsapp_phone

    live_wa = resolve_merchant_whatsapp_phone(merchant_rec, allow_account_fallback=False) if merchant_rec else ""
    acct_key = supabase_bridge.canonical_phone_key((merchant_rec or {}).get("phone") or "")

    items = []
    for tx in rows:
        tx_id = str(tx.get("id") or "")
        sender_phone = str(tx.get("sender_phone") or "").strip()
        if not tx_id:
            continue
        sender_key = supabase_bridge.canonical_phone_key(sender_phone)
        if live_wa and (is_placeholder_phone(sender_phone) or (acct_key and sender_key == acct_key)):
            sender_phone = solana_db._wallet_table_handle(live_wa)
        if not sender_phone or is_placeholder_phone(sender_phone):
            continue
        if not any(ch.isdigit() for ch in sender_phone):
            continue
        amount_val = float(tx.get("amount") or 0.0)
        token_name = str(tx.get("token") or "SOL").upper()
        tx_sig = str(tx.get("tx_signature") or "").strip()
        recipient_addr = str(tx.get("recipient_address") or "").strip()
        explorer_url = solana_engine.build_tx_explorer_url(tx_sig) if tx_sig else ""

        lines = [
            "✅ *Pollar Payment Confirmed On-Chain!*",
            f"• *Amount:* *{amount_val:g} {token_name}*",
            f"• *To:* `{recipient_addr}`",
            f"• *Checkout ID:* `{tx_id}`",
        ]
        if tx_sig:
            lines.append(f"• *Signature:* `{tx_sig[:12]}...`")
        if explorer_url:
            lines.append(f"🔗 *Solana Explorer:* {explorer_url}")
        reply_text = "\n".join(lines)
        _RECENT_BOT_REPLIES.append(" ".join(reply_text.split())[:80])

        voice_path = None
        if allow_voice:
            spoken_summary = f"Payment confirmed! {amount_val:g} {token_name} has been sent on Solana."
            candidate = command_router._maybe_generate_voice(
                spoken_summary,
                f"pollar_{tx_id[:8]}",
                settings=cfg,
            )
            if candidate and os.path.isfile(candidate):
                voice_path = candidate

        items.append(
            {
                "id": tx_id,
                "recipient_phone": sender_phone,
                "reply_text": reply_text,
                "voice_file_path": voice_path,
            }
        )

    return {"items": items}


@router.post("/api/internal/baileys/pollar-notified")
def api_baileys_pollar_notified(req: BaileysPollarNotifiedRequest, request: Request):
    """Mark a Pollar transaction as notified after Baileys confirms delivery."""
    _require_internal_secret(request)
    ok = supabase_bridge.mark_transaction_notified(req.tx_id)
    return {"ok": bool(ok), "tx_id": req.tx_id}
