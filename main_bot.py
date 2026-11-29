"""
main_bot.py
Standalone Selenium WhatsApp Web runner for the Solana Tip, Escrow, and Bounty Bot.
Scans active group chat messages, deduplicates DOM events, routes '!' commands
through `command_router.py`, sends formatted text replies, and uploads ElevenLabs
MP3 voice receipts via WhatsApp Web's hidden file input.

Controls:
  - Type 'p' (or press 'p' in console) to PAUSE / RESUME message scanning.
  - Type 'q' (or press 'q' in console) for a CLEAN SHUTDOWN.
"""

import collections
import logging
import os
import re
import subprocess
import sys
import threading
import time
from typing import Deque, Optional, Set, Tuple

from dotenv import load_dotenv
from selenium import webdriver
from selenium.common.exceptions import (
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

# Windows native non-blocking keystroke check (works in standard cmd/PowerShell)
try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore

import command_router
import voice_engine

# Load environment variables from .env
load_dotenv()

# Bridge MASTER_TREASURY_SECRET_KEY and MASTER_SECRET_JSON so either variable name
# in .env works seamlessly with solana_engine.py
if os.getenv("MASTER_TREASURY_SECRET_KEY") and not os.getenv("MASTER_SECRET_JSON"):
    os.environ["MASTER_SECRET_JSON"] = os.environ["MASTER_TREASURY_SECRET_KEY"]
elif os.getenv("MASTER_SECRET_JSON") and not os.getenv("MASTER_TREASURY_SECRET_KEY"):
    os.environ["MASTER_TREASURY_SECRET_KEY"] = os.environ["MASTER_SECRET_JSON"]

# Configure console logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("SolanaHackathonBot")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Chrome profile directory linked directly to AutoBotCopy
AUTOBOT_PROFILE_DIR = r"D:\PycharmProjects\autobot - Copy\chrome-data"
CHROME_PROFILE_DIR = os.getenv("CHROME_USER_DATA_DIR", AUTOBOT_PROFILE_DIR)

WHATSAPP_WEB_URL = "https://web.whatsapp.com"
POLL_INTERVAL_SECONDS = 0.8
MAX_DEDUP_CACHE = 2000


class BotState:
    """Thread-safe controller for pause ('p') and quit ('q') states."""

    def __init__(self) -> None:
        self.paused: bool = False
        self.running: bool = True
        self._lock = threading.Lock()

    def toggle_pause(self) -> bool:
        with self._lock:
            self.paused = not self.paused
            return self.paused

    def request_stop(self) -> None:
        with self._lock:
            self.running = False


def _start_keyboard_listener(state: BotState) -> None:
    """
    Listen for 'p' (pause/resume) and 'q' (quit) in both:
    1. PyCharm's Run Console (via non-blocking daemon stdin line reader)
    2. Native Windows Terminal / CMD (via msvcrt.kbhit single-key press)
    """

    def _stdin_loop() -> None:
        while state.running:
            try:
                line = sys.stdin.readline()
                if not line:
                    time.sleep(0.2)
                    continue
                cmd = line.strip().lower()
                if cmd == "p":
                    is_paused = state.toggle_pause()
                    status = "PAUSED ⏸️" if is_paused else "RESUMED ▶️"
                    logger.info("Bot state changed via console -> %s", status)
                elif cmd == "q":
                    logger.info("Shutdown ('q') received via console. Stopping bot...")
                    state.request_stop()
                    break
            except Exception:
                break

    stdin_thread = threading.Thread(target=_stdin_loop, daemon=True)
    stdin_thread.start()


def _check_msvcrt_keys(state: BotState) -> None:
    """Poll single-key presses in native Windows consoles without requiring Enter."""
    if msvcrt is None:
        return
    try:
        while msvcrt.kbhit():
            ch = msvcrt.getwch().lower()
            if ch == "p":
                is_paused = state.toggle_pause()
                status = "PAUSED ⏸️" if is_paused else "RESUMED ▶️"
                logger.info("Bot state changed via keypress -> %s", status)
            elif ch == "q":
                logger.info("Shutdown ('q') keypress detected. Stopping bot...")
                state.request_stop()
    except Exception:
        pass


def kill_zombies() -> None:
    """Kills old Chrome processes using this profile to prevent profile lock errors."""
    try:
        subprocess.call('wmic process where "name=\'chrome.exe\' and commandline like \'%chrome-data%\'" call terminate >nul 2>&1', shell=True)
        time.sleep(1)
    except Exception:
        pass


def create_driver(profile_dir: str = CHROME_PROFILE_DIR) -> webdriver.Chrome:
    """Initialize Chrome WebDriver with a persistent WhatsApp Web user profile."""
    kill_zombies()
    os.makedirs(profile_dir, exist_ok=True)

    options = Options()
    options.add_argument(f"--user-data-dir={profile_dir}")
    options.add_argument("--profile-directory=Default")
    options.add_argument("--disable-notifications")
    options.add_argument("--disable-popup-blocking")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-infobars")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-automation", "enable-logging"])
    options.add_experimental_option("useAutomationExtension", False)

    driver = webdriver.Chrome(options=options)
    driver.set_window_size(1200, 900)
    return driver


def wait_for_whatsapp_login(driver: webdriver.Chrome, timeout: int = 180) -> bool:
    """Wait until WhatsApp Web loads the chat list (after QR scan if needed)."""
    logger.info("Opening WhatsApp Web. Scan the QR code if not already logged in...")
    driver.get(WHATSAPP_WEB_URL)

    try:
        WebDriverWait(driver, timeout).until(
            EC.presence_of_element_located(
                (By.CSS_SELECTOR, "#pane-side, div[aria-label='Chat list']")
            )
        )
        logger.info("WhatsApp Web login verified! Open your target group chat to begin.")
        return True
    except TimeoutException:
        logger.error("Timed out waiting for WhatsApp Web login after %s seconds.", timeout)
        return False


def _sanitize_sender_to_handle(raw_sender: str) -> str:
    """
    Convert a WhatsApp display name or phone number into a clean, single-token
    @handle (e.g., '+234 801 234 5678' -> '@2348012345678', 'Francis UNN' -> '@francis_unn').
    """
    cleaned = (raw_sender or "").strip().lower()
    cleaned = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f]", "", cleaned)
    # Replace spaces and hyphens with underscores, strip other punctuation
    cleaned = re.sub(r"[\s\-]+", "_", cleaned)
    cleaned = re.sub(r"[^a-z0-9_]", "", cleaned).strip("_")
    if not cleaned:
        return "@user"
    return f"@{cleaned}"


def _extract_message_details(msg_row) -> Optional[Tuple[str, str, str]]:
    """
    Extract (message_id, sender_handle, message_text) from a WhatsApp Web
    message row element. Returns None if the row is a system notification
    or has no text content.
    """
    try:
        # 1. Unique DOM message ID for deduplication
        msg_id = msg_row.get_attribute("data-id") or ""

        # 2. Extract message body text
        text_spans = msg_row.find_elements(
            By.CSS_SELECTOR,
            "span.selectable-text.copyable-text span, span.selectable-text, div.copyable-text span, span._ao3e, span[dir='ltr']",
        )
        message_text = ""
        for span in text_spans:
            candidate = (span.text or "").strip()
            if candidate:
                message_text = candidate
                break

        if not message_text:
            return None

        # 3. Extract sender name/phone from `data-pre-plain-text`
        # Format example: "[11:40 AM, 11/18/2026] Francis: "
        sender_raw = ""
        copyable_divs = msg_row.find_elements(By.CSS_SELECTOR, "div.copyable-text[data-pre-plain-text]")
        if copyable_divs:
            pre_plain = copyable_divs[0].get_attribute("data-pre-plain-text") or ""
            match = re.search(r"\]\s*(.+?):\s*$", pre_plain)
            if match:
                sender_raw = match.group(1).strip()

        # Fallback: check author header span inside group message bubble
        if not sender_raw:
            author_spans = msg_row.find_elements(By.CSS_SELECTOR, "span[dir='auto']")
            if author_spans:
                first_span_text = (author_spans[0].text or "").strip()
                if first_span_text and first_span_text != message_text:
                    sender_raw = first_span_text

        sender_handle = _sanitize_sender_to_handle(sender_raw or "group_member")

        if not msg_id:
            msg_id = f"{sender_handle}:{message_text}"

        return msg_id, sender_handle, message_text

    except StaleElementReferenceException:
        return None
    except Exception:
        return None


def _get_active_chat_title(driver: webdriver.Chrome) -> str:
    """Return the title of the currently open WhatsApp chat so we detect chat switches."""
    try:
        main_elements = driver.find_elements(
            By.CSS_SELECTOR, "#main, div[data-testid='conversation-panel-wrapper']"
        )
        if not main_elements:
            return ""

        selectors = [
            "#main header span[dir='auto']",
            "#main header span[title]",
            "#main header div[title]",
            "header span[dir='auto']",
            "header span[title]",
            "div[data-testid='conversation-header'] span[dir='auto']",
            "div[data-testid='conversation-header'] span[title]",
        ]
        for sel in selectors:
            try:
                for span in driver.find_elements(By.CSS_SELECTOR, sel):
                    txt = (span.get_attribute("title") or span.text or "").strip()
                    if txt:
                        return txt
            except Exception:
                continue

        # If conversation panel exists, a chat is open even if title couldn't be parsed
        return "active_chat"
    except Exception:
        pass
    return ""


def _scan_visible_messages(driver: webdriver.Chrome):
    """Return all visible message container rows inside the active `#main` chat panel."""
    try:
        rows = driver.find_elements(By.CSS_SELECTOR, "#main div[data-id]")
        if rows:
            return rows
        rows = driver.find_elements(By.CSS_SELECTOR, "#main div[role='row']")
        if rows:
            return rows
        return driver.find_elements(By.CSS_SELECTOR, "#main div.message-in, #main div.message-out")
    except WebDriverException:
        return []


def send_text_reply(driver: webdriver.Chrome, text: str) -> bool:
    """
    Type and send a multiline reply into the active WhatsApp Web chat input box.
    Uses JavaScript clipboard/insertText injection so emojis and multiline formatting
    never trigger ChromeDriver's non-BMP character error or premature Enter sends.
    """
    if not text or not text.strip():
        return False

    try:
        input_box = WebDriverWait(driver, 10).until(
            EC.presence_of_element_located(
                (
                    By.CSS_SELECTOR,
                    "#main footer div[contenteditable='true'][data-tab='10'], "
                    "#main footer div[contenteditable='true'], "
                    "footer div[contenteditable='true'], "
                    "div[data-testid='conversation-compose-box-input']",
                )
            )
        )
        input_box.click()
        time.sleep(0.1)

        # Split lines and insert with Shift+Enter so WhatsApp doesn't submit early
        lines = text.split("\n")
        for idx, line in enumerate(lines):
            if line:
                driver.execute_script(
                    """
                    const el = arguments[0];
                    const txt = arguments[1];
                    el.focus();
                    document.execCommand('insertText', false, txt);
                    """,
                    input_box,
                    line,
                )
            if idx < len(lines) - 1:
                ActionChains(driver).key_down(Keys.SHIFT).send_keys(Keys.ENTER).key_up(
                    Keys.SHIFT
                ).perform()

        time.sleep(0.15)
        input_box.send_keys(Keys.ENTER)
        return True

    except Exception as exc:
        logger.error("Failed to send WhatsApp text reply: %s", exc)
        return False


def send_voice_file(driver: webdriver.Chrome, mp3_path: str) -> bool:
    """
    Attach and upload an ElevenLabs `.ogg`/`.mp3` voice receipt into the active WhatsApp chat
    using WhatsApp Web's Audio/Document `input[type='file']` element, click Send once cleanly,
    and remove the temporary cached file after WhatsApp finishes committing it.
    """
    if not mp3_path or not os.path.isfile(mp3_path) or os.path.getsize(mp3_path) == 0:
        return False

    abs_mp3_path = os.path.abspath(mp3_path)

    try:
        # 1. Click the '+' / Attach button inside #main footer
        attach_selectors = (
            "#main footer button[aria-label='Attach']",
            "#main footer div[role='button'][aria-label='Attach']",
            "#main footer span[data-icon='plus']",
            "#main footer span[data-icon='plus-rounded']",
            "#main footer span[data-icon='attach-menu-plus']",
            "#main footer span[data-icon='clip']",
            "#main footer div[title='Attach']",
        )
        attach_btn = None
        for sel in attach_selectors:
            elems = driver.find_elements(By.CSS_SELECTOR, sel)
            if elems and elems[0].is_displayed():
                attach_btn = elems[0]
                break

        if attach_btn is None:
            logger.warning("Could not locate WhatsApp Web Attach button for audio upload.")
            return False

        attach_btn.click()
        time.sleep(0.6)

        # 2. Find dedicated Audio (`accept="audio/*"`) or Document (`accept="*"`) input; NEVER video input
        file_inputs = driver.find_elements(By.CSS_SELECTOR, "input[type='file']")
        if not file_inputs:
            logger.warning("No input[type='file'] elements found after clicking Attach.")
            return False

        target_input = None
        for inp in file_inputs:
            accept_attr = (inp.get_attribute("accept") or "").strip().lower()
            if "audio" in accept_attr and "image" not in accept_attr and "video" not in accept_attr:
                target_input = inp
                break
        if target_input is None:
            for inp in file_inputs:
                accept_attr = (inp.get_attribute("accept") or "").strip().lower()
                if accept_attr in ("*", "*/*"):
                    target_input = inp
                    break
        if target_input is None:
            logger.warning("No Audio/Document file input found after clicking Attach.")
            return False

        target_input.send_keys(abs_mp3_path)

        # 3. Wait for preview Send button outside #main footer (supports "Send 1 selected" / ic-send-filled)
        preview_send_xpath = (
            '//div[@role="button" and contains(@aria-label, "selected") and not(ancestor::footer)] | '
            '//*[local-name()="title" and text()="ic-send-filled"]/ancestor::div[@role="button"][not(ancestor::footer)] | '
            '//div[@role="button" and starts-with(@aria-label, "Send") and not(ancestor::footer)] | '
            '//span[@data-icon="send" or @data-icon="wds-ic-send-filled"]/ancestor::div[@role="button"][not(ancestor::footer)]'
        )
        send_btn = WebDriverWait(driver, 12).until(
            EC.element_to_be_clickable((By.XPATH, preview_send_xpath))
        )
        time.sleep(0.7)
        send_btn.click()
        # Wait for preview button to disappear cleanly
        WebDriverWait(driver, 10).until(
            EC.invisibility_of_element_located((By.XPATH, preview_send_xpath))
        )
        time.sleep(1.5)
        logger.info("Uploaded ElevenLabs voice receipt: %s", os.path.basename(abs_mp3_path))
        return True

    except (TimeoutException, NoSuchElementException, WebDriverException) as exc:
        logger.error("Failed to upload voice note '%s': %s", abs_mp3_path, exc)
        return False
    finally:
        # Always remove the temporary audio file after upload completes
        voice_engine.cleanup_audio_file(abs_mp3_path)


def _check_and_open_unread_chat(driver: webdriver.Chrome) -> Optional[str]:
    """
    Hands-free autonomous unread chat watcher:
    Continuously inspects WhatsApp Web's left-hand sidebar (#pane-side) for any
    conversations with an unread message badge (from friends or customers).
    If found, automatically clicks into the chat so the bot can process the incoming
    command and reply without requiring manual clicks.
    """
    try:
        unread_title = driver.execute_script(
            """
            const pane = document.querySelector("#pane-side");
            if (!pane) return null;

            // 1. Look for unread badge spans (e.g., aria-label containing 'unread')
            let badges = Array.from(pane.querySelectorAll("span[aria-label]"))
                .filter(el => /unread/i.test(el.getAttribute("aria-label") || ""));

            // 2. Fallback: badge counter elements with numeric digits
            if (badges.length === 0) {
                badges = Array.from(pane.querySelectorAll(
                    "span[data-testid='icon-unread-count'], span.x17r0ag7, span._ak8q, span._ao3e, span.x1rg5ohu"
                )).filter(el => /^\\d+$/.test((el.innerText || "").trim()));
            }

            if (badges.length === 0) return null;

            const targetBadge = badges[0];
            const chatRow = targetBadge.closest("div[role='listitem']") ||
                            targetBadge.closest("div[data-testid='cell-frame-container']") ||
                            targetBadge.closest("div._ak8l") ||
                            targetBadge.parentElement.parentElement.parentElement;

            let title = "";
            if (chatRow) {
                const titleSpan = chatRow.querySelector("span[title], span[dir='auto']");
                if (titleSpan) {
                    title = titleSpan.getAttribute("title") || titleSpan.innerText || "";
                }
                chatRow.click();
            } else {
                targetBadge.click();
            }

            return title || "unread_chat";
            """
        )

        if unread_title:
            logger.info("⚡ Unread message detected from '%s'! Auto-opening conversation...", unread_title)
            time.sleep(0.8)
            return str(unread_title)
    except Exception as exc:
        logger.debug("Sidebar scan error: %s", exc)
    return None


def _seed_existing_messages(
    driver: webdriver.Chrome,
    seen_set: Set[str],
    seen_queue: Deque[str],
    leave_recent_unseeded: int = 0,
) -> int:
    """
    Record older messages visible in the chat so past history isn't repeated,
    while leaving the most recent `leave_recent_unseeded` messages available
    so newly arrived customer/friend commands are immediately executed!
    """
    rows = _scan_visible_messages(driver)
    if not rows:
        return 0

    target_rows = (
        rows[:-leave_recent_unseeded]
        if (leave_recent_unseeded > 0 and len(rows) > leave_recent_unseeded)
        else rows
    )
    seeded = 0
    for row in target_rows:
        details = _extract_message_details(row)
        if not details:
            continue
        msg_id, _, _ = details
        if msg_id not in seen_set:
            if len(seen_queue) >= MAX_DEDUP_CACHE:
                oldest = seen_queue.popleft()
                seen_set.discard(oldest)
            seen_queue.append(msg_id)
            seen_set.add(msg_id)
            seeded += 1
    return seeded


def run_bot() -> None:
    """Main entrypoint loop for the standalone Solana WhatsApp Hackathon Bot."""
    state = BotState()
    _start_keyboard_listener(state)

    driver: Optional[webdriver.Chrome] = None
    seen_ids_set: Set[str] = set()
    seen_ids_queue: Deque[str] = collections.deque(maxlen=MAX_DEDUP_CACHE)
    active_chat_title: str = ""

    logger.info("============================================================")
    logger.info("🚀 Starting Solabort Solana Tip, Escrow & Bounty WhatsApp Bot")
    logger.info("Controls: [p] Pause/Resume scanning | [q] Clean Shutdown")
    logger.info("Listening for: !balance, !send, !bounty, !done, !bounties, !help")
    logger.info("============================================================")

    try:
        driver = create_driver()
        if not wait_for_whatsapp_login(driver):
            return

        while state.running:
            _check_msvcrt_keys(state)

            if state.paused:
                time.sleep(0.5)
                continue

            # 1. Hands-free watcher: Auto-detect and open any unread chats from friends/customers
            _check_and_open_unread_chat(driver)

            current_title = _get_active_chat_title(driver)
            if not current_title:
                time.sleep(0.8)
                continue

            # If switching into a chat, leave the recent messages unseeded so customer commands are processed!
            if current_title != active_chat_title:
                active_chat_title = current_title
                seeded_count = _seed_existing_messages(
                    driver, seen_ids_set, seen_ids_queue, leave_recent_unseeded=3
                )
                logger.info(
                    "Monitoring chat '%s' (seeded %d older messages).",
                    active_chat_title,
                    seeded_count,
                )

            rows = _scan_visible_messages(driver)
            for row in rows:
                if not state.running or state.paused:
                    break

                details = _extract_message_details(row)
                if not details:
                    continue

                msg_id, sender_handle, message_text = details

                # Deduplication check
                if msg_id in seen_ids_set:
                    continue

                if len(seen_ids_queue) >= MAX_DEDUP_CACHE:
                    oldest_id = seen_ids_queue.popleft()
                    seen_ids_set.discard(oldest_id)
                seen_ids_queue.append(msg_id)
                seen_ids_set.add(msg_id)

                # Ignore bot's own formatted replies (which start with emojis like 🎉, 💳, ✅, 🎯, 🏆, ⚡, ⚠️)
                if not command_router.is_solana_command(message_text):
                    continue

                logger.info("Command from %s -> %s", sender_handle, message_text)

                result = command_router.handle_command(sender_handle, message_text)
                reply_text = result.get("reply_text") or ""
                voice_file = result.get("voice_file")

                if reply_text:
                    send_text_reply(driver, reply_text)

                if voice_file:
                    send_voice_file(driver, voice_file)

                # Re-seed right after sending so the bot's own outgoing bubble is registered
                _seed_existing_messages(driver, seen_ids_set, seen_ids_queue)

            time.sleep(POLL_INTERVAL_SECONDS)

    except KeyboardInterrupt:
        logger.info("Ctrl+C detected. Initiating clean shutdown...")
    except Exception as exc:
        logger.exception("Fatal error in main_bot loop: %s", exc)
    finally:
        state.request_stop()
        voice_engine.cleanup_old_receipts(max_age_seconds=0)
        if driver is not None:
            try:
                logger.info("Closing Chrome WebDriver...")
                driver.quit()
            except Exception:
                pass
        logger.info("Bot shut down cleanly.")


if __name__ == "__main__":
    run_bot()
