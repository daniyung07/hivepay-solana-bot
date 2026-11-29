"""
main.py
Autonomous WhatsApp Web runner for Solana Tip, Escrow, Bounty & Paystack Merchant Bot.
Built using the AutoBot #1 lifecycle architecture (24/7 Cloud & Headless Ready):
  1. Scan sidebar for unread badges (get_unread) or poll open active chat (has_open_chat)
  2. Open conversation pane and wait for compose box (open_chat)
  3. Extract incoming messages and media (get_chat_details)
  4. Zero-token local Windows OCR / AI receipt verification (handle_image_receipt)
  5. Route active onboarding replies, '!' commands, or normal English via lean AI agent
  6. Send formatted reply + optional ElevenLabs MP3 voice receipts (ENABLE_VOICE_RECEIPTS)
  7. Settle conversation pane safely (close_chat) without Escape-key React crashes
"""

import os
import sys
import time
import signal
import argparse
import threading
import logging
from pathlib import Path
from collections import deque
from dotenv import load_dotenv
from selenium.common.exceptions import WebDriverException, StaleElementReferenceException

# Windows non-blocking console keystroke check
try:
    import msvcrt
except ImportError:
    msvcrt = None

load_dotenv()

from config import (
    CHROME_PROFILE_DIR,
    SESSION_STATE_FILE,
    WHATSAPP_QR_FILE,
    HEADLESS_MODE,
    ALLOW_SELF_COMMANDS,
    LOGIN_TIMEOUT_SECONDS,
    POLL_INTERVAL_SECONDS,
    POLLAR_TX_POLL_INTERVAL,
    MAX_DRIVER_RESTARTS,
    LOG_LEVEL,
    BOT_NICKNAMES,
    ENABLE_VOICE_RECEIPTS,
)
from whatsapp_bot import SolanaWhatsAppBot
import command_router
import solana_db
import solana_engine
import supabase_bridge

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass

_log_level = getattr(logging, LOG_LEVEL, logging.INFO)
logging.basicConfig(
    level=_log_level,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True,
)
logger = logging.getLogger("SolanaRunner")
logger.setLevel(_log_level)

BOT_REPLY_PREFIXES = (
    "⚡", "💰", "💳", "✅", "❌", "🤖", "🔥", "🏦", "📦", "🔐",
    "🎉", "⚠️", "🛍️", "✍️", "⏳", "🎯", "🏆", "📭", "📋", "🛒",
    "🚫", "⛔", "📸", "❓", "📬", "👋",
)

_RECENT_BOT_REPLIES = deque(maxlen=50)


def _is_bot_reply(text: str) -> bool:
    """Return True if a scraped bubble matches any known bot output prefix, voice receipt, or recent reply."""
    if not text:
        return False
    stripped = text.strip()
    if stripped.startswith(BOT_REPLY_PREFIXES):
        return True
    for prefix in BOT_REPLY_PREFIXES:
        if "\ufe0f" in prefix and stripped.startswith(prefix.replace("\ufe0f", "")):
            return True
    lower = stripped.lower()
    if "solana_voice_receipt_" in lower or stripped == "[Voice Note]":
        return True
    normalized = " ".join(stripped.split())[:80]
    return bool(normalized and normalized in _RECENT_BOT_REPLIES)


class BotController:
    """Thread-safe controller for pausing and clean shutdown."""

    def __init__(self):
        self._running = True
        self._paused = False
        self._lock = threading.Lock()

    def stop(self):
        with self._lock:
            self._running = False

    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def toggle_pause(self) -> bool:
        with self._lock:
            self._paused = not self._paused
            return self._paused

    def is_paused(self) -> bool:
        with self._lock:
            return self._paused


def start_console_listener(controller: BotController):
    """Listens for 'p' (pause) and 'q' (quit) in the console."""
    def _reader():
        while controller.is_running():
            try:
                line = sys.stdin.readline()
                if not line:
                    break
                char = line.strip().lower()
                if char == "q":
                    logger.info("Shutdown requested ('q')...")
                    controller.stop()
                    break
                elif char == "p":
                    paused = controller.toggle_pause()
                    logger.info("Bot %s.", "PAUSED" if paused else "RESUMED")
            except Exception:
                break

    t = threading.Thread(target=_reader, daemon=True)
    t.start()


def poll_windows_keypress(controller: BotController):
    """Non-blocking Windows keystroke poll for immediate responsive control."""
    if not msvcrt:
        return
    try:
        while msvcrt.kbhit():
            key = msvcrt.getch()
            try:
                char = key.decode("utf-8", errors="ignore").lower()
            except Exception:
                continue
            if char == "q":
                logger.info("Shutdown requested ('q')...")
                controller.stop()
                break
            elif char == "p":
                paused = controller.toggle_pause()
                logger.info("Bot %s.", "PAUSED" if paused else "RESUMED")
    except Exception:
        pass


def sync_baseline(bot, get_bubble_key, mark_seen) -> None:
    """Ingest existing unread chats (and any open chat) without replying to old messages."""
    logger.info("⏳ [Startup Sync] Baselining existing chats (ignoring pre-existing messages)...")
    try:
        if bot.has_open_chat():
            c_info = bot.get_chat_details(limit=25)
            c_contact = c_info.get("contact", "User")
            for bm in c_info.get("messages", []):
                mark_seen(get_bubble_key(c_contact, bm))

        startup_badges = bot.get_unread()
        for b_el, _ in startup_badges:
            if bot.open_chat(b_el):
                time.sleep(0.5)
                c_info = bot.get_chat_details(limit=25)
                c_contact = c_info.get("contact", "User")
                for bm in c_info.get("messages", []):
                    mark_seen(get_bubble_key(c_contact, bm))
                bot.close_chat()
                time.sleep(0.3)
        logger.info("✅ [Startup Sync] Complete! Listening ONLY for new incoming messages...")
    except Exception as sync_err:
        logger.debug("Startup sync notice: %s", sync_err)


def process_open_chat(
    bot,
    ai,
    unread_count,
    seen_messages,
    get_bubble_key,
    mark_seen,
    is_already_open: bool = False,
    merchant_id: int | None = None,
    settings_loader=None,
):
    """
    Scrape and process incoming messages/media in the currently open chat.
    Handles both newly opened unread badges and silent polling of an already-open chat.
    """
    if not is_already_open:
        time.sleep(0.8)  # Settle pause for DOM bubbles

    live_settings = settings_loader() if callable(settings_loader) else {}
    allow_self = bool(live_settings.get("allow_self_commands", ALLOW_SELF_COMMANDS))
    allow_ocr = bool(live_settings.get("enable_receipt_ocr", True))
    allow_ai = bool(live_settings.get("enable_ai_natural_language", True))
    allow_voice = bool(live_settings.get("enable_voice_receipts", ENABLE_VOICE_RECEIPTS))

    # --- 🔄 AUTOBOT IN-CHAT RESCAN LOOP ---
    # Keeps the chat open to process immediate follow-up user bursts before settling
    max_chat_loops = 5
    chat_loop = 0
    contact = "User"
    bot_names_lower = {b.lower() for b in BOT_NICKNAMES}

    while chat_loop < max_chat_loops:
        chat_loop += 1

        # Refresh live dashboard settings between bursts if available
        if callable(settings_loader):
            live_settings = settings_loader()
            allow_self = bool(live_settings.get("allow_self_commands", ALLOW_SELF_COMMANDS))
            allow_ocr = bool(live_settings.get("enable_receipt_ocr", True))
            allow_ai = bool(live_settings.get("enable_ai_natural_language", True))
            allow_voice = bool(live_settings.get("enable_voice_receipts", ENABLE_VOICE_RECEIPTS))

        # STEP 3: Read messages in the conversation (AutoBot logic)
        chat_info = bot.get_chat_details(limit=15)
        contact = chat_info.get("contact", "User")
        messages = chat_info.get("messages", [])

        if chat_loop == 1 and not is_already_open:
            logger.info(
                "📂 Opened Chat: '%s' (Loaded %d bubbles, unread: %d)",
                contact,
                len(messages),
                unread_count,
            )

        if not messages:
            break

        # 🛡️ REVERSE BOUNDARY GUARD & FRESH MESSAGE EXTRACTION:
        # 1. Stop if we hit an outgoing message from the bot (everything before was replied to).
        # 2. Stop if we hit a message already seen/processed in seen_messages.
        # 3. Limit collection strictly to unread_count on initial open (never bundle historical messages).
        unreplied = []
        is_self_chat = (
            contact.strip().lower() in ("you", "me")
            or "(you)" in contact.lower()
            or "daniyung" in contact.lower()
        )

        for m in reversed(messages):
            m_sender = (m.get("sender") or "").strip().lower()
            b_key = get_bubble_key(contact, m)
            if b_key in seen_messages:
                # Reached messages that were already processed previously!
                break

            # Check if this message was sent by the bot itself
            text = (m.get("reply") or "").strip()
            is_bot_reply = _is_bot_reply(text)

            if is_self_chat and allow_self:
                # In self-chat: allow user commands (e.g. !balance, !buy, !help), skip bot replies
                if is_bot_reply:
                    break
                unreplied.append(m)
            else:
                # Normal chat from external contact
                if m.get("is_outgoing") or m_sender in bot_names_lower or m_sender in ("me", "you") or is_bot_reply:
                    # Hit our own outgoing reply: everything prior is historical!
                    break
                unreplied.append(m)

            if chat_loop == 1 and len(unreplied) >= unread_count:
                break

        unreplied.reverse()

        # Mark all currently loaded bubbles in this chat as seen so they are NEVER re-processed
        for m in messages:
            mark_seen(get_bubble_key(contact, m))

        if not unreplied:
            break

        # 📦 BURST AGGREGATION (AutoBot Logic):
        # If user sent multiple rapid messages (e.g. "Yo" + "buy 0.1 sol"),
        # collapse them into ONE unified prompt so we reply ONCE!
        raw_sender = (unreplied[-1].get("sender") or "").strip()
        sender_name = raw_sender if (raw_sender and raw_sender.lower() != "unknown") else contact
        sender_handle = f"@{sender_name}" if not sender_name.startswith("@") else sender_name

        # Check if any bubble in the burst contains an image
        image_el = next((m.get("image_el") for m in unreplied if m.get("image_el")), None)

        # Combine incoming text lines
        text_lines = []
        has_voice_note = False
        for m in unreplied:
            t = (m.get("reply") or "").strip()
            if t == "[Voice Note]":
                has_voice_note = True
            elif t and t not in ("[Sticker]", "[Video Attached]", "[Image Attached]"):
                text_lines.append(t)

        raw_text = "\n".join(text_lines).strip()
        logger.info(
            "📥 Processing incoming from %s (loop %d/%d): '%s' (image=%s)",
            sender_handle,
            chat_loop,
            max_chat_loops,
            raw_text,
            bool(image_el),
        )

        reply_result = None

        # STEP 4: Image Analysis & Payment Receipt Verification (respects enable_receipt_ocr)
        if image_el and allow_ocr:
            logger.info("📸 Image detected from %s. Extracting OCR...", sender_handle)
            ocr_text = bot.extract_ocr(image_el)
            if ocr_text:
                logger.info("Local OCR extracted: %s", ocr_text[:80].replace("\n", " "))
                reply_result = command_router.handle_image_receipt(
                    sender_handle,
                    ocr_text,
                    merchant_id=merchant_id,
                )

            # Multimodal fallback if OCR missed or user asked to verify
            if (not reply_result or not reply_result.get("reply_text")) and allow_ai:
                img_bytes = bot.extract_image_bytes(image_el)
                if img_bytes:
                    logger.info("Running Gemini vision fallback on receipt image...")
                    vision_ref = ai.analyze_receipt_image(img_bytes, sender_handle)
                    if vision_ref:
                        if vision_ref.startswith("sol_buy_"):
                            reply_result = command_router.handle_command(
                                sender_handle, f"!paid {vision_ref}", merchant_id=merchant_id
                            )
                        elif vision_ref == "PAID_CONFIRMED":
                            reply_result = command_router.handle_command(
                                sender_handle, "!paid", merchant_id=merchant_id
                            )

        # STEP 5: Onboarding State Routing OR Keyword Commands OR Normal English AI Processing
        if not reply_result or not reply_result.get("reply_text"):
            if raw_text:
                logger.info("💬 %s: '%s'", sender_handle, raw_text)

                clean_sender = (
                    command_router._clean_handle(sender_handle)
                    if hasattr(command_router, "_clean_handle")
                    else sender_handle.strip().lower()
                )
                onboarding_state = None
                try:
                    onboarding_state = solana_db.get_onboarding_state(clean_sender or sender_handle)
                except Exception as ob_err:
                    logger.debug("Onboarding state lookup error: %s", ob_err)

                if onboarding_state and hasattr(command_router, "handle_onboarding_reply"):
                    logger.info(
                        "🧭 Active onboarding (%s) for %s — routing directly.",
                        onboarding_state.get("step"),
                        sender_handle,
                    )
                    reply_result = command_router.handle_onboarding_reply(
                        sender_handle, raw_text, merchant_id=merchant_id
                    )

                if not reply_result or not reply_result.get("reply_text"):
                    # If message explicitly starts with command prefix ('!' or '/')
                    if raw_text.startswith("!") or raw_text.startswith("/"):
                        cmd = raw_text
                    elif allow_ai:
                        # Process normal English into exact command
                        cmd = ai.parse_intent(sender_handle, raw_text)
                    else:
                        cmd = None

                    if cmd:
                        if cmd.startswith("!") or cmd.startswith("/"):
                            logger.info("⚡ Executing Solana Command '%s' for %s", cmd, sender_handle)
                            reply_result = command_router.handle_command(
                                sender_handle, cmd, merchant_id=merchant_id
                            )
                        else:
                            logger.info("💬 AI Trader question to %s: '%s'", sender_handle, cmd)
                            reply_result = {"reply_text": cmd, "voice_file": None}
                    else:
                        logger.info("🤫 No crypto command matched for: '%s'", raw_text[:40])

        # STEP 6: Send Formatted Reply & Optional Voice Receipts
        if reply_result and reply_result.get("reply_text"):
            reply_text = reply_result["reply_text"].strip()
            voice_file = reply_result.get("voice_file")

            _RECENT_BOT_REPLIES.append(" ".join(reply_text.split())[:80])
            bot.send_msg(reply_text)
            if voice_file and allow_voice:
                time.sleep(0.6)  # Let text bubble settle before opening Attach drawer
                voice_ok = bot.send_voice(voice_file)
                if not voice_ok:
                    logger.warning("⚠️ Text reply sent, but voice receipt delivery failed for %s.", sender_handle)

            # Record bot response in persistent chat memory
            try:
                solana_db.add_chat_turn(sender_handle, "bot", reply_text)
            except Exception as mem_err:
                logger.debug("Memory record error: %s", mem_err)

        # --- 🔄 POST-REPLY IN-CHAT RESCAN PAUSE ---
        # Settle DOM so our own outgoing message bubble is committed to the page
        time.sleep(2.0)
        continue


def process_confirmed_pollar_transactions(bot, settings_loader=None) -> int:
    """
    Poll Supabase / SQLite fallback for Pollar transactions marked `confirmed`
    that have not yet delivered a WhatsApp + ElevenLabs voice receipt.
    Returns the number of confirmations delivered in this pass.
    """
    delivered = 0
    try:
        rows = supabase_bridge.list_confirmed_unnotified_transactions(limit=10)
    except Exception as exc:
        logger.debug("Pollar TX poller warning: %s", exc)
        return 0

    if not rows:
        return 0

    cfg = settings_loader() if callable(settings_loader) else command_router._default_merchant_settings()
    for tx in rows:
        tx_id = str(tx.get("id") or "")
        sender_phone = str(tx.get("sender_phone") or "").strip()
        if not tx_id or not sender_phone:
            continue
        if not bot.open_chat_by_name(sender_phone):
            logger.debug("Could not focus WhatsApp chat for confirmed Pollar TX %s (%s).", tx_id, sender_phone)
            continue

        amount_val = float(tx.get("amount") or 0.0)
        token_name = str(tx.get("token") or "SOL").upper()
        tx_sig = str(tx.get("tx_signature") or "").strip()
        recipient_addr = str(tx.get("recipient_address") or "").strip()
        explorer_url = solana_engine.build_tx_explorer_url(tx_sig) if tx_sig else ""

        lines = [
            f"✅ *Pollar Payment Confirmed On-Chain!*",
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
        if bot.send_msg(reply_text):
            spoken_summary = f"Payment confirmed! {amount_val:g} {token_name} has been sent on Solana."
            voice_path = command_router._maybe_generate_voice(
                spoken_summary,
                f"pollar_{tx_id[:8]}",
                settings=cfg,
            )
            if voice_path and cfg.get("enable_voice_receipts", False):
                time.sleep(0.6)
                bot.send_voice(voice_path)
            supabase_bridge.mark_transaction_notified(tx_id)
            delivered += 1
            time.sleep(0.5)
            bot.close_chat()

    return delivered


def main():
    parser = argparse.ArgumentParser(description="Solabort Solana WhatsApp Runner")
    parser.add_argument("--merchant-id", type=int, default=None)
    parser.add_argument("--merchant-email", type=str, default=None)
    parser.add_argument("--profile-dir", type=str, default=None)
    parser.add_argument("--state-file", type=str, default=None)
    parser.add_argument("--qr-file", type=str, default=None)
    args, _ = parser.parse_known_args()

    env_mid = os.getenv("SESSION_MERCHANT_ID", "").strip()
    merchant_id = args.merchant_id if args.merchant_id is not None else (int(env_mid) if env_mid.isdigit() else None)
    if merchant_id is not None:
        os.environ["SESSION_MERCHANT_ID"] = str(merchant_id)
    if args.merchant_email:
        os.environ["SESSION_MERCHANT_EMAIL"] = args.merchant_email.strip().lower()

    profile_dir = Path(args.profile_dir or CHROME_PROFILE_DIR).resolve()
    state_file = Path(args.state_file or SESSION_STATE_FILE).resolve()
    qr_file = Path(args.qr_file or WHATSAPP_QR_FILE).resolve()

    bound_phone = ""
    bound_email = (args.merchant_email or os.getenv("SESSION_MERCHANT_EMAIL", "")).strip().lower()
    if merchant_id is not None:
        acc = solana_db.get_merchant_by_id(merchant_id)
        if acc and acc.get("merchant"):
            bound_phone = acc["merchant"].get("phone", "")
            bound_email = acc["merchant"].get("email", bound_email)

    settings_cache = {"at": 0.0, "data": None}

    def get_live_settings():
        now_t = time.monotonic()
        if settings_cache["data"] is not None and (now_t - settings_cache["at"]) < 5.0:
            return settings_cache["data"]
        _, cfg = command_router._resolve_active_merchant_context(merchant_id)
        settings_cache["data"] = cfg
        settings_cache["at"] = now_t
        return cfg

    logger.info(
        "Solana runner started (%s)",
        f"Merchant #{merchant_id} ({bound_email})" if merchant_id else "Global Default",
    )

    controller = BotController()
    if sys.stdin and sys.stdin.isatty():
        start_console_listener(controller)
    else:
        logger.info("Non-interactive stdin detected; console key listener disabled.")

    def _sig_handler(_sig, _frame):
        logger.info("Shutdown signal (%s) caught. Stopping bot...", _sig)
        controller.stop()

    signal.signal(signal.SIGINT, _sig_handler)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _sig_handler)

    # Initialize Bot (defer AI client setup until after WhatsApp Web login succeeds)
    bot = SolanaWhatsAppBot(
        profile_dir=profile_dir,
        headless=HEADLESS_MODE,
        state_file=state_file,
        qr_file=qr_file,
        merchant_id=merchant_id,
        bound_phone=bound_phone,
        bound_email=bound_email,
    )

    if not bot.wait_for_login(timeout=LOGIN_TIMEOUT_SECONDS):
        logger.error("❌ Login failed or timed out. Exiting...")
        bot.quit(
            status="OFFLINE",
            message="WhatsApp Web login timed out after waiting for QR scan/sync. Click Launch & Generate QR to try again.",
        )
        return

    from ai_solana import SolanaAIAgent
    ai = SolanaAIAgent()

    logger.info("🚀 Solana Bot is ONLINE and actively listening for unread chats!")

    # FIFO deduplication set to avoid processing the same bubble twice
    seen_messages = set()
    seen_queue = deque(maxlen=2000)

    def get_bubble_key(contact_name: str, m: dict) -> str:
        m_id = m.get("id") or ""
        if m_id and not m_id.startswith("msg-container"):
            return f"{contact_name}_{m_id}"
        return f"{contact_name}_{m.get('sender')}_{m.get('time')}_{m.get('reply', '')[:40]}"

    def mark_seen(key: str) -> bool:
        if key in seen_messages:
            return True
        seen_messages.add(key)
        seen_queue.append(key)
        if len(seen_queue) == seen_queue.maxlen:
            oldest = seen_queue.popleft()
            seen_messages.discard(oldest)
        return False

    # ⏳ STARTUP BASELINE SYNC
    sync_baseline(bot, get_bubble_key, mark_seen)

    restart_count = 0
    last_healthy_restart = time.time()
    last_pollar_poll = 0.0

    try:
        while controller.is_running():
            try:
                poll_windows_keypress(controller)
                if controller.is_paused():
                    time.sleep(0.5)
                    continue

                if not bot.is_alive():
                    raise WebDriverException("ChromeDriver browser session became unresponsive.")

                if restart_count > 0 and (time.time() - last_healthy_restart) > 600:
                    restart_count = 0

                if (time.time() - last_pollar_poll) >= POLLAR_TX_POLL_INTERVAL:
                    last_pollar_poll = time.time()
                    process_confirmed_pollar_transactions(bot, settings_loader=get_live_settings)

                # STEP 1: Scan sidebar for unread chat badges (AutoBot logic)
                unread_badges = bot.get_unread()
                if not unread_badges:
                    # Also poll currently open active chat so onboarding/follow-up replies work
                    # immediately without needing Escape-key close_chat().
                    if bot.has_open_chat():
                        process_open_chat(
                            bot,
                            ai,
                            unread_count=5,
                            seen_messages=seen_messages,
                            get_bubble_key=get_bubble_key,
                            mark_seen=mark_seen,
                            is_already_open=True,
                            merchant_id=merchant_id,
                            settings_loader=get_live_settings,
                        )
                    time.sleep(POLL_INTERVAL_SECONDS)
                    continue

                logger.info("🔔 Unread badge detected! (%d unread chat(s))", len(unread_badges))

                for badge, unread_count in unread_badges:
                    if not controller.is_running() or controller.is_paused():
                        break

                    # STEP 2: Open chat and wait for conversation pane (AutoBot logic)
                    if not bot.open_chat(badge):
                        logger.debug("Could not open chat for badge.")
                        continue

                    process_open_chat(
                        bot,
                        ai,
                        unread_count=unread_count,
                        seen_messages=seen_messages,
                        get_bubble_key=get_bubble_key,
                        mark_seen=mark_seen,
                        is_already_open=False,
                        merchant_id=merchant_id,
                        settings_loader=get_live_settings,
                    )

                    # 🛡️ ANTI-BAN HUMANIZATION: Natural linger before settling chat
                    time.sleep(1.2)
                    # STEP 7: Safely settle conversation pane without Keys.ESCAPE
                    bot.close_chat()
                    time.sleep(0.8)

            except WebDriverException as wd_err:
                if isinstance(wd_err, StaleElementReferenceException) and bot.is_alive():
                    logger.debug("Transient stale DOM element during poll; retrying: %s", wd_err)
                    time.sleep(1.0)
                    continue

                logger.error("💥 WebDriverException in main polling loop: %s", wd_err)
                while controller.is_running():
                    restart_count += 1
                    if restart_count > MAX_DRIVER_RESTARTS:
                        logger.error(
                            "❌ Exceeded MAX_DRIVER_RESTARTS (%d). Stopping runner.",
                            MAX_DRIVER_RESTARTS,
                        )
                        controller.stop()
                        break

                    backoff = min(30.0, 3.0 * restart_count)
                    logger.warning(
                        "🔄 Self-healing ChromeDriver restart %d/%d in %.1fs...",
                        restart_count,
                        MAX_DRIVER_RESTARTS,
                        backoff,
                    )
                    slept = 0.0
                    while slept < backoff and controller.is_running():
                        step = min(0.5, backoff - slept)
                        time.sleep(step)
                        slept += step
                    if not controller.is_running():
                        break

                    if bot.restart():
                        logger.info("✅ ChromeDriver restarted and logged in! Re-syncing baseline...")
                        sync_baseline(bot, get_bubble_key, mark_seen)
                        last_healthy_restart = time.time()
                        break
                    logger.warning(
                        "⚠️ Driver restart %d/%d failed to reach logged-in state.",
                        restart_count,
                        MAX_DRIVER_RESTARTS,
                    )

    except KeyboardInterrupt:
        logger.info("Keyboard interrupt received.")
    finally:
        logger.info("Shutting down WhatsApp Web runner...")
        bot.quit()
        logger.info("Runner stopped cleanly.")


if __name__ == "__main__":
    main()
