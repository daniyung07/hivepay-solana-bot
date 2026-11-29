"""
whatsapp_bot.py
High-reliability Selenium/Chrome automation engine for WhatsApp Web,
ported directly from AutoBot #1 for Solana Hackathon Bot.
Handles:
- Scanning sidebar for unread chats (get_unread)
- Opening chat and waiting for compose pane (open_chat)
- Batch scraping incoming messages and media (get_chat_details)
- Capturing images & extracting local OCR (extract_ocr)
- Pasting and sending replies (send_msg)
- Sending voice note receipts (send_voice)
- Closing chat and returning to sidebar listener (close_chat)
"""

import base64
import hashlib
import os
import shutil
import sys
import tempfile
import json
import time
import io
import re
import random
import logging
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
from urllib.parse import urlparse

import emoji
try:
    import pyperclip
except Exception:
    pyperclip = None
from PIL import Image

from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    TimeoutException,
    NoSuchElementException,
    StaleElementReferenceException,
    WebDriverException,
)

from config import (
    SELECTORS,
    CHROME_PROFILE_DIR,
    DOWNLOADS_DIR,
    AUDIO_CACHE_DIR,
    HEADLESS_MODE,
    CHROME_BINARY_PATH,
    CHROMEDRIVER_PATH,
    CHROME_USER_AGENT,
    SESSION_STATE_FILE,
    WHATSAPP_QR_FILE,
    LOGIN_TIMEOUT_SECONDS,
    PUBLIC_BASE_URL,
)
from bot_utils import BATCH_SCRAPER_SCRIPT, SCRAPER_SCRIPT
import media_extractor
import solana_db
import voice_engine

logger = logging.getLogger("WhatsAppBot")
logger.setLevel(logging.INFO)


def resolve_chrome_profile_dir(profile_dir: Path) -> Path:
    """Keep Windows Chrome --user-data-dir short enough for CacheStorage (< 260 MAX_PATH)."""
    resolved = Path(profile_dir).resolve()
    if os.name == "nt" and len(str(resolved)) > 110:
        digest = hashlib.sha256(str(resolved).lower().encode("utf-8")).hexdigest()[:12]
        short_dir = Path(tempfile.gettempdir()) / "hp_wa_profiles" / digest
        short_dir.mkdir(parents=True, exist_ok=True)
        return short_dir.resolve()
    return resolved


_LOCAL_URL_HOSTNAMES = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def _effective_public_base_url() -> str:
    """Resolve active public dashboard URL dynamically without leaking .railway.app."""
    env_pub = os.getenv("PUBLIC_BASE_URL")
    env_web = os.getenv("WEB_PORTAL_URL")
    candidates = [
        env_pub if env_pub is not None else PUBLIC_BASE_URL,
        env_web if env_web is not None else "",
    ]
    valid_urls: List[Tuple[str, str]] = []
    for raw in candidates:
        cleaned = (raw or "").strip().rstrip("/")
        if not cleaned:
            continue
        try:
            parsed = urlparse(cleaned)
        except Exception:
            continue
        scheme = (parsed.scheme or "").lower()
        netloc = (parsed.netloc or "").strip()
        hn = (parsed.hostname or "").strip().lower().rstrip(".")
        if scheme not in ("http", "https") or not netloc or not hn:
            continue
        if hn == "railway.app" or hn.endswith(".railway.app"):
            continue
        valid_urls.append((cleaned, hn))

    for url, hn in valid_urls:
        if hn not in _LOCAL_URL_HOSTNAMES:
            return url
    if valid_urls:
        return valid_urls[0][0]
    return "https://solabort.vercel.app"


def kill_stale_profile_processes(profile_dir: Path) -> None:
    """Kills ONLY orphaned Chrome/ChromeDriver processes locked to this specific profile directory."""
    profile_str = str(profile_dir.resolve()).lower()
    if not profile_str:
        return
    try:
        import psutil
        current_pid = os.getpid()
        killed_procs = []
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                if p.info["pid"] == current_pid:
                    continue
                name = (p.info["name"] or "").lower()
                if "chrome" in name or "chromium" in name or "chromedriver" in name:
                    cmd = " ".join(p.info["cmdline"] or []).lower()
                    if profile_str in cmd:
                        logger.info("Terminating stale Chrome process PID %d for profile %s...", p.info["pid"], profile_str)
                        p.kill()
                        killed_procs.append(p)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        if killed_procs:
            _, alive = psutil.wait_procs(killed_procs, timeout=3.0)
            for p in alive:
                try:
                    p.kill()
                except Exception:
                    pass
            time.sleep(1.0)
    except Exception as e:
        logger.debug("Process kill check: %s", e)

    # Clean up stale Chromium lock files (and broken Linux symlinks) that cause Chrome to abort startup
    for lock_name in ("lockfile", "SingletonLock", "SingletonCookie", "SingletonSocket"):
        lock_file = profile_dir / lock_name
        if lock_file.exists() or lock_file.is_symlink():
            try:
                lock_file.unlink()
                logger.info("Removed stale Chromium lock: %s", lock_name)
            except Exception:
                pass


class SolanaWhatsAppBot:
    """
    Automated WhatsApp Web runner built with the battle-tested
    open/read/close lifecycle of AutoBot #1.
    """

    def __init__(
        self,
        profile_dir: Path = CHROME_PROFILE_DIR,
        headless: bool = HEADLESS_MODE,
        state_file: Path = SESSION_STATE_FILE,
        qr_file: Path = WHATSAPP_QR_FILE,
        merchant_id: Optional[int] = None,
        bound_phone: str = "",
        bound_email: str = "",
    ):
        self.profile_dir = resolve_chrome_profile_dir(Path(profile_dir))
        self.headless = bool(headless)
        self.state_file = Path(state_file).resolve()
        self.qr_file = Path(qr_file).resolve()
        self.merchant_id = int(merchant_id) if merchant_id is not None else None
        self.bound_phone = bound_phone or ""
        self.bound_email = bound_email or ""
        self.driver = None
        self.wait = None
        self._last_qr_data = ""
        self._last_written_qr_ref = ""
        self._init_driver()

    def _write_session_state(
        self,
        status: str,
        message: str = "",
        qr_available: bool = False,
        qr_data: Optional[str] = None,
    ) -> None:
        """Atomically persist current WhatsApp Web session state to self.state_file and DB."""
        clean_qr_data = "" if status in ("ONLINE", "STOPPED", "DISCONNECTED", "OFFLINE") else (qr_data or "")
        payload = {
            "status": status,
            "connected": status == "ONLINE",
            "headless": bool(self.headless),
            "qr_available": bool(qr_available),
            "qr_data": clean_qr_data,
            "message": message,
            "pid": os.getpid(),
            "merchant_id": self.merchant_id,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.state_file.with_name(f"{self.state_file.name}.tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp_path, self.state_file)
        except Exception as exc:
            logger.debug("Failed to write session state: %s", exc)

        if self.merchant_id is not None:
            try:
                acc = solana_db.get_merchant_by_id(self.merchant_id)
                merchant = acc.get("merchant") if acc else None
                phone = (merchant or {}).get("phone") or self.bound_phone or "unknown"
                email = (merchant or {}).get("email") or self.bound_email or "unknown@solabort.trade"
                wallet = (merchant or {}).get("wallet") or ""
                wtype = (merchant or {}).get("wallet_type") or "non_custodial"
                solana_db.upsert_whatsapp_session(
                    merchant_id=self.merchant_id,
                    session_key=f"merchant_{self.merchant_id}",
                    profile_dir=str(self.profile_dir),
                    state_file=str(self.state_file),
                    qr_file=str(self.qr_file),
                    bound_phone=phone,
                    bound_email=email,
                    bound_wallet=wallet,
                    wallet_type=wtype,
                    status=status,
                    pid=None if status in ("STOPPED", "OFFLINE", "DISCONNECTED") else os.getpid(),
                    last_error=message if status == "OFFLINE" else None,
                )
            except Exception as db_exc:
                logger.debug("DB WhatsApp session sync skipped: %s", db_exc)

    def _init_driver(self):
        self._write_session_state("STARTING", "Initializing Chrome for WhatsApp Web...", qr_available=False)
        kill_stale_profile_processes(self.profile_dir)
        self.profile_dir.mkdir(parents=True, exist_ok=True)

        logger.info("Launching Chrome (headless=%s) with profile: %s", self.headless, self.profile_dir)

        from selenium.webdriver.chrome.options import Options

        options = Options()
        options.page_load_strategy = "eager"
        if CHROME_BINARY_PATH:
            options.binary_location = CHROME_BINARY_PATH
        options.add_argument(f"--user-data-dir={self.profile_dir}")
        options.add_argument("--profile-directory=Default")
        options.add_argument("--disable-notifications")
        options.add_argument("--disable-popup-blocking")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-setuid-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-gpu")
        options.add_argument("--disable-extensions")
        options.add_argument("--disable-background-networking")
        options.add_argument("--disable-sync")
        options.add_argument("--disable-translate")
        options.add_argument("--disable-default-apps")
        options.add_argument("--disable-component-update")
        options.add_argument("--no-first-run")
        options.add_argument("--mute-audio")
        options.add_argument("--disk-cache-size=10485760")
        options.add_argument("--js-flags=--max-old-space-size=1024")
        options.add_argument("--remote-allow-origins=*")
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_argument("--disable-session-crashed-bubble")
        options.add_argument("--hide-crash-restore-bubble")
        if self.headless:
            options.add_argument("--headless=new")
            options.add_argument("--window-size=1920,1080")
            if CHROME_USER_AGENT:
                options.add_argument(f"--user-agent={CHROME_USER_AGENT}")
        else:
            options.add_argument("--window-size=1440,900")
        options.add_experimental_option("excludeSwitches", ["enable-automation", "enable-logging"])
        options.add_experimental_option("useAutomationExtension", False)

        prefs = {
            "download.default_directory": str(DOWNLOADS_DIR),
            "download.prompt_for_download": False,
            "safebrowsing.enabled": True,
            "profile.exit_type": "Normal",
            "profile.exited_cleanly": True,
        }
        options.add_experimental_option("prefs", prefs)

        for attempt in range(2):
            try:
                if CHROMEDRIVER_PATH:
                    driver_instance = webdriver.Chrome(
                        service=Service(executable_path=CHROMEDRIVER_PATH),
                        options=options,
                    )
                else:
                    driver_instance = webdriver.Chrome(options=options)
                self.driver = driver_instance
                if not self.headless:
                    try:
                        self.driver.maximize_window()
                    except Exception:
                        pass
                try:
                    self.driver.execute_cdp_cmd(
                        "Page.addScriptToEvaluateOnNewDocument",
                        {"source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"},
                    )
                except Exception as cdp_err:
                    logger.debug("CDP stealth override skipped: %s", cdp_err)
                self.wait = WebDriverWait(self.driver, 15)
                self.driver.get("https://web.whatsapp.com")
                logger.info("Navigated to WhatsApp Web.")
                return
            except Exception as e:
                logger.warning("Browser launch attempt %d encountered issue: %s", attempt + 1, e)
                try:
                    if self.driver:
                        self.driver.quit()
                except Exception:
                    pass
                self.driver = None
                kill_stale_profile_processes(self.profile_dir)
                time.sleep(2.0)
                if attempt == 1:
                    self._write_session_state("OFFLINE", f"Browser launch failed: {e}", qr_available=False)
                    raise

    def _maybe_click_qr_reload(self) -> None:
        """Auto-click WhatsApp's expired-QR reload button or 'Log in with QR code' switch."""
        if not self.driver:
            return
        try:
            self.driver.execute_script(
                """
                const btns = Array.from(document.querySelectorAll('button, [role="button"], span'));
                for (const b of btns) {
                    const txt = ((b.innerText || b.getAttribute('aria-label') || '') + '').toLowerCase().trim();
                    if (
                        txt.includes('reload qr') ||
                        txt.includes('click to reload') ||
                        txt.includes('log in with qr') ||
                        txt.includes('link with qr')
                    ) {
                        const rect = b.getBoundingClientRect();
                        if (rect.width > 0 && rect.height > 0) {
                            b.click();
                            return true;
                        }
                    }
                }
                return false;
                """
            )
        except Exception:
            pass

    def _extract_live_qr_ref(self) -> str:
        """Read WhatsApp Web's live `[data-ref]` string from the QR container if present."""
        if not self.driver:
            return ""
        try:
            val = self.driver.execute_script(
                """
                const els = Array.from(document.querySelectorAll('[data-ref]'));
                for (const el of els) {
                    const ref = (el.getAttribute('data-ref') || '').trim();
                    const rect = el.getBoundingClientRect();
                    if (ref.length >= 20 && rect.width > 0 && rect.height > 0) {
                        return ref;
                    }
                }
                const anyEl = document.querySelector('[data-ref]');
                if (anyEl) {
                    const r = (anyEl.getAttribute('data-ref') || '').trim();
                    if (r.length >= 20) return r;
                }
                return '';
                """
            )
            return str(val or "").strip()
        except Exception:
            return ""

    def _write_qr_png(self, png_bytes: bytes) -> bool:
        """Atomically persist PNG bytes to self.qr_file."""
        if not png_bytes or len(png_bytes) < 200:
            return False
        self.qr_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.qr_file.with_name(f"{self.qr_file.name}.tmp")
        with open(tmp_path, "wb") as f:
            f.write(png_bytes)
        os.replace(tmp_path, self.qr_file)
        return True

    def capture_qr_code(self) -> bool:
        """Capture the WhatsApp Web QR canvas PNG and/or live `data-ref` string."""
        if not self.driver:
            return False
        self._maybe_click_qr_reload()
        qr_ref = self._extract_live_qr_ref()
        if qr_ref:
            self._last_qr_data = qr_ref
            if qr_ref == self._last_written_qr_ref and self.qr_file.exists():
                return True

        png_saved = False
        try:
            candidates = list(self.driver.find_elements(By.XPATH, SELECTORS["QR_CANVAS"]))
            for c_el in self.driver.find_elements(By.TAG_NAME, "canvas"):
                if c_el not in candidates:
                    candidates.append(c_el)

            for el in candidates:
                try:
                    if not el.is_displayed():
                        continue
                    size = el.size or {}
                    w = float(size.get("width", 0) or 0)
                    h = float(size.get("height", 0) or 0)
                    if w < 100 or h < 100:
                        continue
                    ratio = w / h if h > 0 else 0
                    if ratio < 0.7 or ratio > 1.45:
                        continue

                    png_bytes = b""
                    try:
                        png_bytes = el.screenshot_as_png or b""
                    except Exception:
                        png_bytes = b""

                    if (not png_bytes) and el.tag_name.lower() == "canvas":
                        try:
                            b64 = self.driver.execute_script(
                                "return arguments[0].toDataURL('image/png').split(',')[1] || '';",
                                el,
                            )
                            if b64:
                                png_bytes = base64.b64decode(b64)
                        except Exception:
                            png_bytes = b""

                    if self._write_qr_png(png_bytes):
                        png_saved = True
                        if qr_ref:
                            self._last_written_qr_ref = qr_ref
                        break
                except StaleElementReferenceException:
                    continue
        except Exception as exc:
            logger.debug("QR capture check failed: %s", exc)

        return bool(png_saved or self._last_qr_data)

    def wait_for_login(self, timeout: int = LOGIN_TIMEOUT_SECONDS) -> bool:
        """Waits for user to scan QR code or for existing session to load."""
        if not self.driver:
            return False
        effective_timeout = max(int(timeout or LOGIN_TIMEOUT_SECONDS), 300)
        logger.info("Waiting for WhatsApp Web session to be ready (up to %ds)...", effective_timeout)
        start_time = time.time()
        deadline = start_time + effective_timeout
        last_qr_capture = 0.0
        logged_dom_diag = False
        recovered_stale_profile = False
        saw_qr = False
        sync_extended = False

        auth_selectors = (
            f"{SELECTORS['CHAT_LIST']} | "
            '//div[@id="side"] | '
            '//div[@aria-label="Search input textbox"] | '
            '//button[@aria-label="New chat"]'
        )

        while time.time() < deadline:
            current_url = ""
            try:
                current_url = self.driver.current_url or ""
            except Exception:
                pass
            if "/login" not in current_url:
                self.check_and_dismiss_popups()
            try:
                # Check if chat list, sidebar, or search bar is visible
                chats = self.driver.find_elements(By.XPATH, auth_selectors)
                if chats and any(el.is_displayed() for el in chats):
                    self._last_qr_data = ""
                    try:
                        if self.qr_file.exists():
                            self.qr_file.unlink()
                    except Exception:
                        pass
                    self._write_session_state(
                        "ONLINE",
                        "WhatsApp Web is authenticated and ready.",
                        qr_available=False,
                        qr_data="",
                    )
                    logger.info("✅ WhatsApp Web is logged in and ready!")
                    return True
            except Exception:
                pass

            now = time.time()
            poll_interval = 1.0 if (now - start_time) < 25.0 else 2.5
            if now - last_qr_capture >= poll_interval:
                last_qr_capture = now
                qr_ok = self.capture_qr_code()
                if qr_ok:
                    saw_qr = True
                    msg = f"Scan QR code in your Dashboard ({_effective_public_base_url()}/dashboard) to link WhatsApp."
                    self._write_session_state("NEEDS_QR", msg, qr_available=True, qr_data=self._last_qr_data)
                else:
                    if not logged_dom_diag and (now - start_time) >= 15.0:
                        logged_dom_diag = True
                        try:
                            diag = self.driver.execute_script(
                                "return {title: document.title, url: location.href, canvases: document.querySelectorAll('canvas').length, refs: document.querySelectorAll('[data-ref]').length};"
                            )
                            logger.info("WhatsApp QR diagnostic after 15s: %s", diag)
                        except Exception:
                            pass
                    if saw_qr:
                        # User scanned the QR code and WhatsApp Web is decrypting/syncing initial chats.
                        if not sync_extended:
                            sync_extended = True
                            deadline = max(deadline, time.time() + 150.0)
                            logger.info("📲 QR scanned! Extending deadline for WhatsApp Web multi-device chat sync...")
                        self._write_session_state(
                            "STARTING",
                            "QR scanned! Syncing your WhatsApp chats (please keep phone nearby)...",
                            qr_available=False,
                            qr_data="",
                        )
                        time.sleep(0.5)
                        continue
                    if (
                        not recovered_stale_profile
                        and (now - start_time) >= 25.0
                        and not self.qr_file.exists()
                        and not self._last_qr_data
                        and "/login" in (self.driver.current_url or "")
                    ):
                        recovered_stale_profile = True
                        logger.info("WhatsApp QR spinner stuck after 25s on /login — resetting stale profile and retrying once...")
                        try:
                            self.driver.quit()
                        except Exception:
                            pass
                        self.driver = None
                        kill_stale_profile_processes(self.profile_dir)
                        shutil.rmtree(self.profile_dir, ignore_errors=True)
                        self.profile_dir.mkdir(parents=True, exist_ok=True)
                        self._last_written_qr_ref = ""
                        self._init_driver()
                        start_time = time.time()
                        deadline = start_time + effective_timeout
                        last_qr_capture = 0.0
                        continue
                    msg = "Waiting for WhatsApp Web QR code or saved session..."
                    self._write_session_state("STARTING", msg, qr_available=False, qr_data="")

            time.sleep(0.5)

        logger.warning("⚠️ Login wait timed out. Please check the browser window or %s/dashboard.", _effective_public_base_url())
        self._write_session_state(
            "OFFLINE",
            "WhatsApp Web login timed out after waiting for QR scan/sync. Click Launch & Generate QR to try again.",
            qr_available=False,
            qr_data="",
        )
        return False

    def check_and_dismiss_popups(self) -> None:
        """
        Detects and handles common WhatsApp Web blocking dialogs:
        1. 'WhatsApp is open on another computer. Click Use Here to use WhatsApp in this window.'
        2. 'Get notified of new messages' (Turn on desktop notifications / Close)
        """
        if not self.driver:
            return
        try:
            # 1. Check for 'Use Here' button
            use_here_candidates = self.driver.find_elements(
                By.XPATH,
                "//div[@role='button'][.//*[contains(translate(text(), 'USE HERE', 'use here'), 'use here')]] | "
                "//button[.//*[contains(translate(text(), 'USE HERE', 'use here'), 'use here')]] | "
                "//*[contains(translate(text(), 'USE HERE', 'use here'), 'use here') and (@role='button' or self::button)] | "
                "//div[@role='button'][contains(., 'Use Here') or contains(., 'use here')]"
            )
            for btn in use_here_candidates:
                if btn.is_displayed():
                    logger.info("⚡ Detected 'Use Here' prompt! Clicking to reclaim WhatsApp session...")
                    self.driver.execute_script("arguments[0].click();", btn)
                    time.sleep(1.0)
                    return
        except Exception:
            pass

        try:
            # 2. Check for notification banner close icon (X on message notification banner)
            close_banners = self.driver.find_elements(By.XPATH, "//span[@data-icon='x']/ancestor::div[@role='button']")
            for cb in close_banners:
                if cb.is_displayed():
                    self.driver.execute_script("arguments[0].click();", cb)
                    break
        except Exception:
            pass

    def get_unread(self) -> List[Tuple[Any, int]]:
        """Scans the left sidebar for unread chat badges and extracts unread counts (exact AutoBot method)."""
        if not self.driver:
            return []
        try:
            self.check_and_dismiss_popups()
            badges = self.driver.find_elements(By.XPATH, SELECTORS["UNREAD_BADGE"])
            results = []
            for b in badges:
                try:
                    if not b.is_displayed():
                        continue
                    unread_count = 1
                    count_el = b.find_elements(By.XPATH, './/*[@data-testid="icon-unread-count"]')
                    if count_el:
                        txt = count_el[0].text.strip()
                        if "+" in txt:
                            unread_count = 5
                        elif txt.isdigit():
                            unread_count = int(txt)
                    results.append((b, unread_count))
                except Exception:
                    continue
            return results
        except WebDriverException as e:
            if not self.is_alive():
                raise
            logger.debug("Error checking unread badges: %s", e)
            return []
        except Exception as e:
            logger.debug("Error checking unread badges: %s", e)
            return []

    def has_open_chat(self) -> bool:
        """Returns True if a WhatsApp conversation pane is currently open."""
        if not self.driver:
            return False
        try:
            headers = self.driver.find_elements(By.XPATH, SELECTORS["HEADER_NAME"])
            if any(h.is_displayed() for h in headers):
                return True
            inputs = self.driver.find_elements(By.XPATH, SELECTORS["INPUT_BOX"])
            return any(inp.is_displayed() for inp in inputs)
        except WebDriverException:
            if not self.is_alive():
                raise
            return False
        except Exception:
            return False

    def is_alive(self) -> bool:
        """Checks whether the underlying ChromeDriver browser session is responsive."""
        if not self.driver:
            return False
        try:
            _ = self.driver.current_url
            return True
        except Exception:
            return False

    def restart(self) -> bool:
        """Cleanly quits the current Chrome session, re-initializes it, and waits for login."""
        logger.warning("🔄 Restarting WhatsApp Web ChromeDriver session...")
        self.quit()
        time.sleep(2.0)
        try:
            self._init_driver()
            return self.wait_for_login(timeout=LOGIN_TIMEOUT_SECONDS)
        except Exception as exc:
            logger.error("ChromeDriver restart failed: %s", exc)
            self._write_session_state("OFFLINE", f"Restart failed: {exc}", qr_available=False)
            return False

    def open_chat(self, element) -> bool:
        """
        Opens a conversation pane by clicking its unread row/badge (exact AutoBot method).
        Dismisses any blocking prompts and waits for INPUT_BOX or #main.
        """
        try:
            # 1. Dismiss any active WhatsApp prompts safely
            self.check_and_dismiss_popups()

            # 2. Scroll into visible area
            try:
                self.driver.execute_script(
                    "arguments[0].scrollIntoView({block:'nearest', inline:'nearest'});", element
                )
            except Exception:
                pass

            time.sleep(0.2)

            # 3. Click the badge/row
            clicked = False
            try:
                element.click()
                clicked = True
            except Exception:
                try:
                    ActionChains(self.driver).move_to_element(element).click().perform()
                    clicked = True
                except Exception:
                    self.driver.execute_script("arguments[0].click();", element)
                    clicked = True

            if not clicked:
                return False

            # 4. Wait for conversation pane / compose box to load
            try:
                self.wait.until(EC.presence_of_element_located((By.XPATH, SELECTORS["INPUT_BOX"])))
                return True
            except TimeoutException:
                # Check if #main header is at least present (read-only chat)
                try:
                    self.driver.find_element(By.XPATH, SELECTORS["HEADER_NAME"])
                    return True
                except Exception:
                    return False

        except WebDriverException as e:
            if not self.is_alive():
                raise
            logger.warning("Error opening chat: %s", e)
            return False
        except Exception as e:
            logger.warning("Error opening chat: %s", e)
            return False

    def open_chat_by_name(self, contact_query: str) -> bool:
        """Open a WhatsApp Web chat by @handle, contact name, or phone number."""
        import re as _re
        import time as _time
        from selenium.webdriver.common.by import By
        from selenium.webdriver.common.keys import Keys

        query = str(contact_query or "").strip().lstrip("@").strip()
        if not query:
            return False

        digits = _re.sub(r"\D", "", query)
        if digits and not any(ch.isalpha() for ch in query) and len(digits) >= 7:
            if self.open_chat(digits):
                return True

        search_xpaths = (
            "//div[@contenteditable='true'][@data-tab='3']",
            "//div[@role='textbox' and (contains(@aria-label,'Search') or contains(@title,'Search'))]",
            "//div[@id='side']//div[@contenteditable='true']",
        )
        try:
            search_box = None
            for xp in search_xpaths:
                matches = self.driver.find_elements(By.XPATH, xp)
                visible = [el for el in matches if el.is_displayed()]
                if visible:
                    search_box = visible[0]
                    break
            if search_box is None:
                return False

            search_box.click()
            _time.sleep(0.2)
            search_box.send_keys(Keys.CONTROL, "a")
            search_box.send_keys(Keys.BACKSPACE)
            search_box.send_keys(query)
            _time.sleep(1.2)
            search_box.send_keys(Keys.ENTER)
            _time.sleep(0.8)

            compose_boxes = self.driver.find_elements(
                By.XPATH, "//footer//div[@contenteditable='true']"
            )
            return any(el.is_displayed() for el in compose_boxes)
        except WebDriverException as e:
            if not self.is_alive():
                raise
            logger.warning("Error opening chat by name (%s): %s", query, e)
            return False
        except Exception as e:
            logger.warning("Error opening chat by name (%s): %s", query, e)
            return False

    def get_chat_details(self, limit: int = 15) -> Dict[str, Any]:
        """
        Retrieves header contact title, scrapes message bubbles using BATCH_SCRAPER_SCRIPT,
        and identifies attached media (exact AutoBot method).
        """
        contact = "Unknown"
        try:
            header_el = self.driver.find_element(By.XPATH, SELECTORS["HEADER_NAME"])
            contact = (header_el.get_attribute("title") or header_el.text or "").strip()
        except Exception:
            pass

        # Settle DOM and check scroll
        time.sleep(0.4)
        try:
            scroll_btns = self.driver.find_elements(By.XPATH, SELECTORS["SCROLL_BOTTOM_BTN"])
            if scroll_btns and scroll_btns[0].is_displayed():
                scroll_btns[0].click()
                time.sleep(0.2)
        except Exception:
            pass

        bubbles = self.driver.find_elements(By.XPATH, SELECTORS["MSG_BUBBLES"])
        if not bubbles:
            time.sleep(0.5)
            bubbles = self.driver.find_elements(By.XPATH, SELECTORS["MSG_BUBBLES"])

        scrape_bubbles = bubbles[-limit:] if len(bubbles) > limit else bubbles

        messages = []
        batch_results = None
        try:
            batch_results = self.driver.execute_script(BATCH_SCRAPER_SCRIPT, scrape_bubbles)
        except Exception as err:
            logger.debug("Batch scraper script failed: %s", err)

        if batch_results and len(batch_results) == len(scrape_bubbles):
            for idx, item in enumerate(batch_results):
                b_el = scrape_bubbles[idx]
                item["element"] = b_el
                # Check for image inside bubble
                if item.get("has_image"):
                    try:
                        imgs = b_el.find_elements(By.TAG_NAME, "img")
                        if imgs:
                            item["image_el"] = imgs[0]
                    except Exception:
                        item["image_el"] = None
                messages.append(item)
        else:
            # Fallback individual bubble scraper
            for b_el in scrape_bubbles:
                try:
                    res = self.driver.execute_script(SCRAPER_SCRIPT, b_el) or {}
                    res["element"] = b_el
                    res["id"] = b_el.get_attribute("data-testid") or ""
                    classes = b_el.get_attribute("class") or ""
                    res["is_outgoing"] = (
                        bool(b_el.find_elements(By.XPATH, ".//span[@data-testid='tail-out']")) or
                        "message-out" in classes or
                        bool(b_el.find_elements(By.XPATH, ".//span[contains(@data-testid, 'msg-check') or contains(@data-testid, 'msg-dblcheck')]"))
                    )
                    res["sender"] = res.get("sender_in_bubble") or contact
                    if (res.get("sender") or "").lower() in ("you", "me"):
                        res["is_outgoing"] = True
                    if res.get("has_image"):
                        try:
                            imgs = b_el.find_elements(By.TAG_NAME, "img")
                            if imgs:
                                res["image_el"] = imgs[0]
                        except Exception:
                            res["image_el"] = None
                    messages.append(res)
                except Exception:
                    continue

        return {"contact": contact, "messages": messages}

    def extract_image_bytes(self, image_el) -> Optional[bytes]:
        """Extracts image bytes directly from <img> element via canvas or screenshot."""
        if not image_el:
            return None
        try:
            # Method 1: JS Canvas extraction
            js = """
            var img = arguments[0];
            var canvas = document.createElement('canvas');
            canvas.width = img.naturalWidth || img.width;
            canvas.height = img.naturalHeight || img.height;
            var ctx = canvas.getContext('2d');
            ctx.drawImage(img, 0, 0);
            return canvas.toDataURL('image/png').split(',')[1];
            """
            b64 = self.driver.execute_script(js, image_el)
            if b64:
                import base64
                return base64.b64decode(b64)
        except Exception:
            pass

        # Method 2: Element screenshot fallback
        try:
            return image_el.screenshot_as_png
        except Exception:
            return None

    def extract_ocr(self, image_el) -> str:
        """Performs zero-token local Windows OCR on the given image element."""
        img_bytes = self.extract_image_bytes(image_el)
        if not img_bytes:
            return ""
        return media_extractor.extract_image_ocr(img_bytes) or ""

    def send_msg(self, text: str) -> bool:
        """
        Inserts formatted text into WhatsApp Web compose box (headless-safe) and sends it.
        Method 1: Synthetic JS ClipboardEvent('paste') with DataTransfer.
        Method 2: Desktop pyperclip + Ctrl+V fallback when not headless.
        Method 3: Universal Shift+Enter line typing fallback (filtering >U+FFFF if BMP-only).
        """
        if not text:
            return False

        try:
            # 1. Locate and focus input box
            input_box = self.wait.until(EC.presence_of_element_located((By.XPATH, SELECTORS["INPUT_BOX"])))
            self.driver.execute_script("arguments[0].focus();", input_box)
            try:
                input_box.click()
            except Exception:
                pass

            time.sleep(0.2)

            # Method 1 (primary cross-platform & headless): Synthetic JS ClipboardEvent paste
            content = ""
            try:
                self.driver.execute_script(
                    """
                    const box = arguments[0];
                    const txt = arguments[1];
                    box.focus();
                    const dt = new DataTransfer();
                    dt.setData('text/plain', txt);
                    const evt = new ClipboardEvent('paste', {
                        clipboardData: dt,
                        bubbles: true,
                        cancelable: true
                    });
                    box.dispatchEvent(evt);
                    """,
                    input_box,
                    text,
                )
                time.sleep(0.25)
                content = (self.driver.execute_script("return arguments[0].textContent || '';", input_box) or "").strip()
            except Exception as paste_err:
                logger.debug("Synthetic ClipboardEvent paste failed: %s", paste_err)

            # Method 2 (desktop fallback): pyperclip + Ctrl+V
            if not content and (not self.headless) and (pyperclip is not None):
                try:
                    pyperclip.copy(text)
                    input_box.send_keys(Keys.CONTROL, "v")
                    time.sleep(0.3)
                    content = (self.driver.execute_script("return arguments[0].textContent || '';", input_box) or "").strip()
                except Exception as clip_err:
                    logger.debug("Desktop clipboard paste fallback failed: %s", clip_err)

            # Method 3 (universal fallback): line-by-line typing with Shift+Enter
            if not content:
                lines = text.split("\n")
                for idx, line in enumerate(lines):
                    if line:
                        try:
                            input_box.send_keys(line)
                        except WebDriverException:
                            bmp_line = "".join(ch for ch in line if ord(ch) <= 0xFFFF)
                            if bmp_line:
                                input_box.send_keys(bmp_line)
                    if idx < len(lines) - 1:
                        input_box.send_keys(Keys.SHIFT, Keys.ENTER)
                time.sleep(0.25)

            # 3. Click send button or press Enter
            sent = False
            try:
                send_btn = WebDriverWait(self.driver, 5).until(
                    EC.element_to_be_clickable((By.XPATH, SELECTORS["SEND_BTN"]))
                )
                send_btn.click()
                sent = True
            except Exception:
                input_box.send_keys(Keys.ENTER)
                sent = True

            time.sleep(0.5)
            logger.info("✅ Sent message reply (%d chars).", len(text))
            return sent

        except WebDriverException as e:
            if not self.is_alive():
                raise
            logger.error("Failed to send message: %s", e)
            return False
        except Exception as e:
            logger.error("Failed to send message: %s", e)
            return False

    def _count_chat_bubbles(self) -> int:
        """Return the number of message bubbles currently mounted in the open chat."""
        try:
            return len(self.driver.find_elements(By.XPATH, SELECTORS["MSG_BUBBLES"]))
        except Exception:
            return 0

    def _find_preview_send_button(self) -> Tuple[Optional[Any], bool]:
        """
        Locate the active Attachment/Media Preview modal's Send button.
        Strictly excludes `#main footer` so it never confuses the normal chat compose
        Send button with the preview overlay's Send button (`aria-label="Send 1 selected"`,
        `<title>ic-send-filled</title>`).

        Returns:
            (element, is_enabled) — `(None, False)` if no visible preview Send button exists.
        """
        preview_send_selectors = (
            '//div[@role="button" and contains(@aria-label, "selected") and not(ancestor::footer)]',
            '//*[local-name()="title" and text()="ic-send-filled"]/ancestor::div[@role="button"][not(ancestor::footer)]',
            '//div[@role="button" and starts-with(@aria-label, "Send") and not(@aria-label="Send message") and not(ancestor::footer)]',
            '//span[@data-icon="send" or @data-icon="wds-ic-send-filled"]/ancestor::div[@role="button"][not(ancestor::footer)]',
            '//*[@data-testid="send" and not(ancestor::footer)]',
            '//div[@role="button" and contains(@aria-label, "selected")]',
        )
        for xp in preview_send_selectors:
            try:
                elements = self.driver.find_elements(By.XPATH, xp)
            except Exception:
                continue
            for el in elements:
                try:
                    if not el.is_displayed():
                        continue
                    rect = el.size or {}
                    if rect.get("width", 0) <= 0 or rect.get("height", 0) <= 0:
                        continue
                    aria_disabled = (el.get_attribute("aria-disabled") or "").strip().lower()
                    disabled_attr = el.get_attribute("disabled")
                    is_enabled = (aria_disabled != "true") and (disabled_attr is None)
                    return el, is_enabled
                except StaleElementReferenceException:
                    continue
                except Exception:
                    continue
        return None, False

    def is_preview_modal_open(self) -> bool:
        """
        Checks whether an attachment/media preview modal is currently open.
        Strictly ignores elements inside `#main footer` and `#pane-side`.
        """
        try:
            btn, _ = self._find_preview_send_button()
            if btn is not None:
                return True

            extra_indicators = (
                '//div[contains(text(), "No preview available") and not(ancestor::div[@id="pane-side"])]',
                '//div[@role="textbox" and @contenteditable="true" and not(ancestor::div[@id="pane-side"]) and not(ancestor::footer)]',
            )
            for xp in extra_indicators:
                elements = self.driver.find_elements(By.XPATH, xp)
                for el in elements:
                    try:
                        if el.is_displayed():
                            return True
                    except StaleElementReferenceException:
                        continue
        except Exception:
            pass
        return False

    def _find_file_input_for_path(self, abs_path: str, allow_fallback: bool = False) -> Optional[Any]:
        """
        Select the right `<input type="file">` inside WhatsApp Web for the given file path.
        - Audio files (.ogg, .mp3, .opus, .wav, .m4a): prefer native Audio input (`accept`
          containing `audio` without image/video), otherwise Document input (`accept="*"` / `"*/*"`).
          Never route audio into the Photos & Videos input (prevents video-editor crashes).
        - Images/videos: prefer `image`/`video` input, otherwise Document input.
        """
        try:
            inputs = self.driver.find_elements(By.XPATH, SELECTORS["ATTACH_INPUT"])
        except Exception:
            return None

        if not inputs:
            return None

        ext = os.path.splitext(abs_path)[1].lower()
        is_image_or_video = ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".mov", ".3gp")

        described = []
        for inp in inputs:
            try:
                accept = (inp.get_attribute("accept") or "").strip().lower()
                described.append((inp, accept))
            except StaleElementReferenceException:
                continue

        if described:
            logger.debug("Discovered file inputs: %s", [acc or "<empty>" for _, acc in described])

        if is_image_or_video:
            for inp, accept in described:
                if "image" in accept or "video" in accept:
                    return inp
            for inp, accept in described:
                if accept in ("*", "*/*"):
                    return inp
            return described[-1][0] if allow_fallback and described else None

        # Audio / Document priority:
        # 1. Dedicated Audio input (if present in this WhatsApp Web build)
        for inp, accept in described:
            if "audio" in accept and "image" not in accept and "video" not in accept:
                logger.info("🎯 Selected WhatsApp Audio file input (accept=%r)", accept)
                return inp

        # 2. Universal Document input (accept="*" or "*/*") — opens "Send 1 selected" safely
        for inp, accept in described:
            if accept in ("*", "*/*"):
                logger.info("🎯 Selected WhatsApp Document file input (accept=%r)", accept)
                return inp

        # 3. Last-resort fallback only after opening the Attach menu: non-image/non-video input
        if allow_fallback:
            for inp, accept in described:
                if accept and "image" not in accept and "video" not in accept:
                    logger.info("🎯 Selected non-media file input fallback (accept=%r)", accept)
                    return inp

        return None

    def _click_attach_button(self) -> bool:
        """Click the chat footer's Attach ('+' / paperclip) button once."""
        try:
            attach_btns = self.driver.find_elements(By.XPATH, SELECTORS["ATTACH_MENU_BTN"])
        except Exception:
            return False

        for ab in attach_btns:
            try:
                if not ab.is_displayed():
                    continue
                try:
                    ab.click()
                    return True
                except Exception:
                    self.driver.execute_script("arguments[0].click();", ab)
                    return True
            except StaleElementReferenceException:
                continue
            except Exception:
                continue
        return False

    def _dismiss_stuck_preview_modal(self) -> None:
        """
        Safely close a stuck preview modal via its own 'Close' (X) button.
        Never sends Keys.ESCAPE, which can unmount WhatsApp Web's React `#main` container.
        """
        close_xpaths = (
            '//div[@role="button" and @aria-label="Close" and not(ancestor::div[@id="pane-side"]) and not(ancestor::footer)]',
            '//button[@aria-label="Close" and not(ancestor::div[@id="pane-side"]) and not(ancestor::footer)]',
            '//span[@data-icon="x" or @data-icon="x-viewer"]/ancestor::*[@role="button" or self::button][not(ancestor::div[@id="pane-side"]) and not(ancestor::footer)]',
            '//*[local-name()="title" and (text()="x" or text()="ic-close")]/ancestor::*[@role="button" or self::button][not(ancestor::div[@id="pane-side"]) and not(ancestor::footer)]',
        )
        for xp in close_xpaths:
            try:
                for btn in self.driver.find_elements(By.XPATH, xp):
                    if btn.is_displayed():
                        try:
                            btn.click()
                        except Exception:
                            self.driver.execute_script("arguments[0].click();", btn)
                        time.sleep(0.5)
                        return
            except Exception:
                continue

    def _wait_for_modal_dismissal(self, timeout: float = 4.0) -> bool:
        """Poll until the attachment preview modal closes cleanly."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.is_preview_modal_open():
                return True
            time.sleep(0.25)
        return not self.is_preview_modal_open()

    def _single_click_preview_send(self, attempt_num: int) -> bool:
        """
        Perform EXACTLY ONE send action per attempt so WhatsApp Web's React preview
        component is never double-triggered (which previously caused a blank white screen).
        """
        btn, is_enabled = self._find_preview_send_button()
        if btn is None:
            return False
        if not is_enabled:
            logger.debug("Preview Send button is currently disabled; waiting...")
            return False

        label = btn.get_attribute("aria-label") or "Send"

        if attempt_num == 1:
            # Primary: real Selenium click (mirrors manual user click)
            logger.info("🖱️ Clicking preview Send button once (attempt 1, label=%r)...", label)
            try:
                self.driver.execute_script(
                    "arguments[0].scrollIntoView({block: 'nearest', inline: 'nearest'});", btn
                )
            except Exception:
                pass
            try:
                btn.click()
                return True
            except Exception as native_err:
                logger.debug("Native click intercepted (%s); falling back to single ActionChains click.", native_err)
                try:
                    ActionChains(self.driver).move_to_element(btn).pause(0.1).click().perform()
                    return True
                except Exception as ac_err:
                    logger.debug("ActionChains click failed: %s", ac_err)
                    return False

        if attempt_num == 2:
            # Second attempt (only if modal stayed open): fresh ActionChains pointer click
            logger.info("🖱️ Retrying preview Send via single ActionChains click (attempt 2, label=%r)...", label)
            try:
                ActionChains(self.driver).move_to_element(btn).pause(0.15).click().perform()
                return True
            except Exception as ac_err:
                logger.debug("Attempt 2 ActionChains click failed: %s", ac_err)
                return False

        # Third attempt (only if modal is STILL open): Enter in preview caption box, or single JS click
        logger.info("⌨️ Retrying preview Send via caption Enter / single JS click (attempt 3)...")
        try:
            caption_boxes = self.driver.find_elements(
                By.XPATH,
                '//div[@role="textbox" and @contenteditable="true" and not(ancestor::div[@id="pane-side"]) and not(ancestor::footer)]',
            )
            for cb in caption_boxes:
                if cb.is_displayed():
                    cb.click()
                    time.sleep(0.1)
                    cb.send_keys(Keys.ENTER)
                    return True
        except Exception:
            pass

        try:
            self.driver.execute_script("arguments[0].click();", btn)
            return True
        except Exception as js_err:
            logger.debug("Attempt 3 JS click failed: %s", js_err)
            return False

    def send_voice(self, mp3_path: str) -> bool:
        """
        Uploads an ElevenLabs audio receipt (.ogg / .mp3) via WhatsApp Web's attachment
        preview drawer and submits it with a single clean click (zero multi-click React crash).
        """
        if not mp3_path or not os.path.exists(mp3_path) or os.path.getsize(mp3_path) == 0:
            logger.warning("Voice file missing or empty: %s", mp3_path)
            return False

        abs_path = os.path.abspath(mp3_path)
        logger.info("📤 Uploading voice note: %s (%d bytes)", os.path.basename(abs_path), os.path.getsize(abs_path))

        attach_menu_opened = False
        sent_ok = False

        try:
            # 1. Ensure a genuine Audio or Document <input type="file"> is mounted
            chosen_input = self._find_file_input_for_path(abs_path, allow_fallback=False)
            if chosen_input is None:
                if not self._click_attach_button():
                    logger.warning("Could not locate WhatsApp Web Attach button in chat footer.")
                    return False
                attach_menu_opened = True

                # Wait up to 3.5s for the Attach menu file inputs to mount in the DOM
                wait_deadline = time.monotonic() + 3.5
                while time.monotonic() < wait_deadline:
                    chosen_input = self._find_file_input_for_path(abs_path, allow_fallback=False)
                    if chosen_input is not None:
                        break
                    time.sleep(0.25)

                if chosen_input is None:
                    chosen_input = self._find_file_input_for_path(abs_path, allow_fallback=True)

            if chosen_input is None:
                logger.warning("Could not locate Audio/Document file input after opening Attach menu.")
                if attach_menu_opened:
                    self._click_attach_button()  # Toggle Attach menu closed cleanly
                return False

            # 2. Record baseline bubble count before injecting the file
            bubbles_before = self._count_chat_bubbles()

            # 3. Inject file path into the hidden file input
            chosen_input.send_keys(abs_path)
            attach_menu_opened = False  # WhatsApp closes Attach menu once a file is selected

            # 4. Wait cleanly for the preview Send button to appear AND become enabled
            preview_ready = False
            auto_sent = False
            ready_deadline = time.monotonic() + 12.0
            while time.monotonic() < ready_deadline:
                btn, is_enabled = self._find_preview_send_button()
                if btn is not None and is_enabled:
                    preview_ready = True
                    break
                # Handle edge case where an audio input dispatches directly without a preview drawer
                if not self.is_preview_modal_open() and self._count_chat_bubbles() > bubbles_before:
                    auto_sent = True
                    break
                time.sleep(0.35)

            if auto_sent:
                time.sleep(1.5)
                logger.info("✅ Voice receipt dispatched directly without preview modal.")
                sent_ok = True
                return True

            if not preview_ready:
                logger.warning("Voice note preview Send button did not become ready within 12s.")
                if self.is_preview_modal_open():
                    self._dismiss_stuck_preview_modal()
                return False

            # Brief stabilization pause so WhatsApp Web finishes decoding/indexing the audio blob
            time.sleep(0.7)

            # 5. Execute AT MOST ONE click per attempt and wait for preview dismissal
            modal_closed = False
            wait_windows = (4.0, 4.0, 5.0)
            for attempt_num, wait_secs in enumerate(wait_windows, start=1):
                if not self.is_preview_modal_open():
                    modal_closed = True
                    break

                clicked = self._single_click_preview_send(attempt_num)
                if not clicked:
                    time.sleep(0.8)
                    continue

                if self._wait_for_modal_dismissal(timeout=wait_secs):
                    modal_closed = True
                    break

                logger.info(
                    "Preview modal still open after attempt %d/%d; checking before retry...",
                    attempt_num,
                    len(wait_windows),
                )

            if not modal_closed:
                logger.warning("Voice note preview modal did not close after 3 attempts; dismissing safely.")
                self._dismiss_stuck_preview_modal()
                return False

            # 6. Verify chat compose pane stayed healthy (guards against blank white-screen crashes)
            pane_healthy = False
            health_deadline = time.monotonic() + 3.0
            while time.monotonic() < health_deadline:
                try:
                    inputs_after = self.driver.find_elements(By.XPATH, SELECTORS["INPUT_BOX"])
                    if any(el.is_displayed() for el in inputs_after):
                        pane_healthy = True
                        break
                except Exception:
                    pass
                time.sleep(0.25)

            if not pane_healthy:
                logger.warning("⚠️ Chat compose box did not reappear after audio send (possible UI unmount).")
                return False

            # Allow WhatsApp Web to commit the outgoing audio bubble before returning
            time.sleep(1.5)
            bubbles_after = self._count_chat_bubbles()
            logger.info(
                "✅ Voice receipt sent successfully (bubbles: %d -> %d).",
                bubbles_before,
                bubbles_after,
            )
            sent_ok = True
            return True

        except WebDriverException as e:
            if not self.is_alive():
                raise
            logger.error("Failed to upload voice note: %s", e)
            return False
        except Exception as e:
            logger.error("Failed to upload voice note: %s", e)
            return False
        finally:
            # Clean up cached audio file once WhatsApp Web has finished reading/uploading it
            if sent_ok or not self.is_preview_modal_open():
                voice_engine.cleanup_audio_file(abs_path)

    def close_chat(self) -> None:
        """
        Safely settles the chat view.
        Preserves the WhatsApp Web view without sending destructive keystrokes that crash modern React containers.
        """
        time.sleep(0.5)
        logger.debug("🚪 Chat session settled cleanly. View preserved.")

    def quit(self, status: str = "STOPPED", message: str = "WhatsApp Web runner stopped."):
        """Clean shutdown."""
        if self.driver:
            try:
                self.driver.quit()
            except Exception:
                pass
            self.driver = None
        try:
            if self.qr_file.exists():
                self.qr_file.unlink()
        except Exception:
            pass
        self._write_session_state(status, message, qr_available=False)
