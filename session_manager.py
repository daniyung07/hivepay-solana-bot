"""
session_manager.py
Per-user WhatsApp worker supervisor for Solabort Dashboard.
Manages isolated Solabort Cloud Bridge workers and legacy headless browser workers.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

try:
    import psutil
except Exception:
    psutil = None

from config import HEADLESS_MODE, MAX_CONCURRENT_SESSIONS, SESSIONS_DIR
import config as _cfg
import solana_db

logger = logging.getLogger("SessionManager")
BASE_DIR = Path(__file__).resolve().parent
_DEFAULT_INTERNAL_SECRET = secrets.token_urlsafe(24)
VALID_ENGINES = ("baileys", "selenium")


def get_internal_secret() -> str:
    """Return shared loopback secret authenticating internal WhatsApp bridge worker HTTP calls."""
    env_sec = os.getenv("BAILEYS_INTERNAL_SECRET", "").strip()
    return env_sec or _DEFAULT_INTERNAL_SECRET


def normalize_wa_pair_phone(raw_phone: Optional[str]) -> str:
    """Normalize a phone input into strict WhatsApp E.164 digits without leading '+' or trunk '0'."""
    digits = "".join(ch for ch in str(raw_phone or "") if ch.isdigit())
    if not digits:
        return ""
    if digits.startswith("00") and len(digits) > 4:
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith("0") and digits[1] in "789":
        digits = "234" + digits[1:]
    elif len(digits) == 10 and digits[0] in "789":
        digits = "234" + digits
    elif len(digits) == 14 and digits.startswith("2340"):
        digits = "234" + digits[4:]
    if digits.startswith("0") or len(digits) < 10 or len(digits) > 15:
        return ""
    return digits


class SessionLimitError(Exception):
    """Raised when MAX_CONCURRENT_SESSIONS would be exceeded."""


def _is_pid_alive(pid: Optional[int]) -> bool:
    """Return True if an OS process with the given PID is currently running."""
    if not pid or int(pid) <= 0:
        return False
    if psutil is not None:
        try:
            proc = psutil.Process(int(pid))
            return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def _is_expected_worker_pid(pid: Optional[int], merchant_id: int) -> bool:
    """Ensure a persisted PID actually belongs to this merchant's WhatsApp worker (prevents PID reuse)."""
    if not _is_pid_alive(pid):
        return False
    if psutil is not None:
        try:
            proc = psutil.Process(int(pid))
            cmdline = " ".join(proc.cmdline() or []).lower()
            if not cmdline:
                return False
            mid_marker = f"merchant_{int(merchant_id)}"
            has_worker = ("worker.mjs" in cmdline) or ("main.py" in cmdline)
            has_merchant = (mid_marker in cmdline) or (f"--merchant-id {int(merchant_id)}" in cmdline)
            return has_worker and has_merchant
        except Exception:
            return False
    return True


def _resolve_chrome_profile_dir(profile_dir: Path) -> Path:
    """Keep Windows Chrome --user-data-dir short enough for CacheStorage (< 260 MAX_PATH)."""
    resolved = Path(profile_dir).resolve()
    if os.name == "nt" and len(str(resolved)) > 110:
        digest = hashlib.sha256(str(resolved).lower().encode("utf-8")).hexdigest()[:12]
        short_dir = Path(tempfile.gettempdir()) / "hp_wa_profiles" / digest
        short_dir.mkdir(parents=True, exist_ok=True)
        return short_dir.resolve()
    return resolved


def _kill_process_tree(
    pid: Optional[int],
    profile_dir: Optional[Path] = None,
    auth_dir: Optional[Path] = None,
) -> None:
    """Terminate a worker PID tree and any Chrome/ChromeDriver/Node process referencing its dirs."""
    chrome_targets: set[str] = set()
    profile_dirs: list[Path] = []
    if profile_dir is not None:
        raw_dir = Path(profile_dir).resolve()
        effective_dir = _resolve_chrome_profile_dir(raw_dir)
        for pdir in (raw_dir, effective_dir):
            if pdir not in profile_dirs:
                profile_dirs.append(pdir)
            chrome_targets.add(str(pdir).lower())

    node_target = str(Path(auth_dir).resolve()).lower() if auth_dir is not None else ""

    if psutil is not None:
        victims = []
        if pid and int(pid) > 0:
            try:
                parent = psutil.Process(int(pid))
                victims.extend(parent.children(recursive=True))
                victims.append(parent)
            except Exception:
                pass

        for proc in victims:
            try:
                proc.terminate()
            except Exception:
                pass
        if victims:
            _, alive = psutil.wait_procs(victims, timeout=3.0)
            for proc in alive:
                try:
                    proc.kill()
                except Exception:
                    pass

        if chrome_targets or node_target:
            current_pid = os.getpid()
            orphan_victims = []
            for p in psutil.process_iter(["pid", "name", "cmdline"]):
                try:
                    if p.info["pid"] == current_pid:
                        continue
                    name = (p.info["name"] or "").lower()
                    cmd = " ".join(p.info["cmdline"] or []).lower()
                    matched_chrome = chrome_targets and (
                        "chrome" in name or "chromium" in name or "chromedriver" in name
                    ) and any(t in cmd for t in chrome_targets)
                    matched_node = node_target and ("node" in name) and (node_target in cmd)
                    matched_py = chrome_targets and ("python" in name) and ("main.py" in cmd) and any(
                        t in cmd for t in chrome_targets
                    )
                    if matched_chrome or matched_node or matched_py:
                        p.kill()
                        orphan_victims.append(p)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            if orphan_victims:
                _, alive = psutil.wait_procs(orphan_victims, timeout=3.0)
                for p in alive:
                    try:
                        p.kill()
                    except Exception:
                        pass

    for pdir in profile_dirs:
        for lock_name in ("lockfile", "SingletonLock", "SingletonCookie", "SingletonSocket"):
            lock_file = pdir / lock_name
            if lock_file.exists() or lock_file.is_symlink():
                try:
                    lock_file.unlink()
                except Exception:
                    pass


class WhatsAppSessionManager:
    """Thread-safe lifecycle supervisor for per-merchant WhatsApp workers."""

    def __init__(self, sessions_root: Optional[Path] = None):
        self.sessions_root = Path(sessions_root or SESSIONS_DIR).resolve()
        self.sessions_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._procs: Dict[int, subprocess.Popen] = {}
        self._proc_engines: Dict[int, str] = {}
        self._reverify_until: Dict[int, float] = {}

    def get_session_paths(self, merchant_id: int) -> Dict[str, Path]:
        """Return isolated directory, browser profile, auth dir, state JSON, and QR PNG paths."""
        mid = int(merchant_id)
        base = self.sessions_root / f"merchant_{mid}"
        profile_dir = base / "chrome_profile"
        auth_dir = base / "baileys_auth"
        state_file = base / "session_state.json"
        qr_file = base / "whatsapp_qr.png"
        return {
            "base_dir": base,
            "profile_dir": profile_dir,
            "auth_dir": auth_dir,
            "state_file": state_file,
            "qr_file": qr_file,
        }

    def _read_state_file(self, state_file: Path) -> Optional[Dict[str, Any]]:
        if not state_file.exists():
            return None
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _write_initial_state(
        self,
        state_file: Path,
        status: str,
        message: str,
        pid: Optional[int],
        headless: Optional[bool] = None,
        engine: str = "baileys",
        pairing_code: str = "",
    ) -> None:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "status": status,
            "connected": False,
            "engine": engine if engine in VALID_ENGINES else "baileys",
            "headless": bool(HEADLESS_MODE if headless is None else headless),
            "qr_available": False,
            "qr_data": "",
            "pairing_code": pairing_code,
            "pairing_error": "",
            "message": message,
            "pid": pid,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        tmp = state_file.with_name(f"{state_file.name}.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, state_file)

    def _prune_dead_procs(self) -> int:
        """Remove finished worker handles and return count of live processes."""
        dead_ids = []
        for mid, proc in self._procs.items():
            if proc is None or proc.poll() is not None:
                dead_ids.append(mid)
        for mid in dead_ids:
            self._procs.pop(mid, None)
            self._proc_engines.pop(mid, None)
        return len(self._procs)

    def count_running_sessions(self) -> int:
        with self._lock:
            return self._prune_dead_procs()

    def start_session(
        self,
        merchant: Dict[str, Any],
        engine: Optional[str] = None,
        api_base: Optional[str] = None,
        pair_phone: Optional[str] = None,
        initial_status: str = "STARTING",
    ) -> Dict[str, Any]:
        """Spawn an isolated WhatsApp worker for the authenticated merchant."""
        mid = int(merchant["id"])
        paths = self.get_session_paths(mid)
        paths["base_dir"].mkdir(parents=True, exist_ok=True)
        paths["profile_dir"].mkdir(parents=True, exist_ok=True)
        paths["auth_dir"].mkdir(parents=True, exist_ok=True)
        session_key = f"merchant_{mid}"

        raw_pair_phone = str(pair_phone or "").strip()
        clean_pair_phone = normalize_wa_pair_phone(raw_pair_phone) if raw_pair_phone else ""
        if raw_pair_phone and not clean_pair_phone:
            raise ValueError(
                "Enter a valid WhatsApp phone number with country code (e.g. +2348142397718)."
            )
        saved_settings = solana_db.get_merchant_settings(mid, include_secrets=False) or {}
        saved_engine = str(saved_settings.get("whatsapp_engine") or "baileys").strip().lower()
        if saved_engine not in VALID_ENGINES:
            saved_engine = "baileys"

        raw_engine = (engine or "").strip().lower()
        if raw_engine and raw_engine not in VALID_ENGINES:
            raise ValueError("Invalid WhatsApp connection engine.")

        chosen_engine = "baileys" if clean_pair_phone else (raw_engine or saved_engine or "baileys")
        selenium_enabled = (
            os.getenv("ENABLE_SELENIUM_ENGINE", "true" if _cfg.ENABLE_SELENIUM_ENGINE else "false")
            .strip()
            .lower()
            in ("1", "true", "yes")
        )
        if not selenium_enabled:
            chosen_engine = "baileys"
        if chosen_engine != saved_engine:
            try:
                solana_db.update_merchant_settings(mid, {"whatsapp_engine": chosen_engine})
            except Exception:
                pass

        with self._lock:
            existing = self._procs.get(mid)
            existing_eng = self._proc_engines.get(mid)
            if existing is not None and existing.poll() is None:
                if existing_eng == chosen_engine and not clean_pair_phone:
                    return self.get_status(mid, merchant=merchant)
                self.stop_session(mid, merchant=merchant, unlink=bool(clean_pair_phone))

            alive_count = self._prune_dead_procs()
            if alive_count >= MAX_CONCURRENT_SESSIONS:
                raise SessionLimitError(
                    f"Maximum concurrent WhatsApp sessions ({MAX_CONCURRENT_SESSIONS}) reached. "
                    "Stop another idle session before starting a new one."
                )

            db_row = solana_db.get_whatsapp_session(mid)
            prev_state = self._read_state_file(paths["state_file"]) or {}
            prev_state_eng = str(prev_state.get("engine") or "").strip().lower()
            is_unlinked = (
                bool(clean_pair_phone)
                or (not db_row)
                or (not db_row.get("connected_at"))
                or (prev_state_eng and prev_state_eng != chosen_engine)
            )

            if chosen_engine == "baileys":
                if is_unlinked:
                    _kill_process_tree(None, auth_dir=paths["auth_dir"])
                    shutil.rmtree(paths["auth_dir"], ignore_errors=True)
                    paths["auth_dir"].mkdir(parents=True, exist_ok=True)
                    try:
                        if paths["qr_file"].exists():
                            paths["qr_file"].unlink()
                    except Exception:
                        pass

                resolved_api_base = (
                    api_base
                    or os.getenv("INTERNAL_API_BASE", "").strip()
                    or f"http://127.0.0.1:{os.getenv('PORT', '8000').strip() or '8000'}"
                ).rstrip("/")
                internal_secret = get_internal_secret()

                env = os.environ.copy()
                env["SESSION_MERCHANT_ID"] = str(mid)
                env["SESSION_MERCHANT_EMAIL"] = merchant["email"]
                env["BAILEYS_AUTH_DIR"] = str(paths["auth_dir"])
                env["SESSION_STATE_FILE"] = str(paths["state_file"])
                env["WHATSAPP_QR_FILE"] = str(paths["qr_file"])
                env["INTERNAL_API_BASE"] = resolved_api_base
                env["BAILEYS_INTERNAL_SECRET"] = internal_secret
                if clean_pair_phone:
                    env["BAILEYS_PAIR_PHONE"] = clean_pair_phone
                else:
                    env.pop("BAILEYS_PAIR_PHONE", None)

                worker_script = BASE_DIR / "baileys_worker" / "worker.mjs"
                cmd = [
                    "node",
                    str(worker_script),
                    "--merchant-id",
                    str(mid),
                    "--merchant-email",
                    merchant["email"],
                    "--auth-dir",
                    str(paths["auth_dir"]),
                    "--state-file",
                    str(paths["state_file"]),
                    "--qr-file",
                    str(paths["qr_file"]),
                    "--api-base",
                    resolved_api_base,
                ]
                if clean_pair_phone:
                    cmd.extend(["--pair-phone", clean_pair_phone])

                logger.info("Starting isolated Solabort Cloud Bridge worker for merchant #%d (%s)", mid, merchant["email"])
                proc = subprocess.Popen(cmd, cwd=str(BASE_DIR), env=env, stdin=subprocess.DEVNULL)
                use_headless = True
                active_dir_str = str(paths["auth_dir"])
                start_msg = (
                    f"Connecting to WhatsApp to request 8-digit code for +{clean_pair_phone}..."
                    if clean_pair_phone
                    else "Connecting via Solabort Cloud Bridge (instant QR)..."
                )
            else:
                effective_profile = _resolve_chrome_profile_dir(paths["profile_dir"])
                effective_profile.mkdir(parents=True, exist_ok=True)
                if is_unlinked:
                    _kill_process_tree(None, profile_dir=paths["profile_dir"])
                    shutil.rmtree(effective_profile, ignore_errors=True)
                    effective_profile.mkdir(parents=True, exist_ok=True)
                    if paths["profile_dir"].resolve() != effective_profile:
                        shutil.rmtree(paths["profile_dir"], ignore_errors=True)
                        paths["profile_dir"].mkdir(parents=True, exist_ok=True)
                    try:
                        if paths["qr_file"].exists():
                            paths["qr_file"].unlink()
                    except Exception:
                        pass

                visible_chrome = os.getenv("DASHBOARD_VISIBLE_CHROME", "").strip().lower() in ("1", "true", "yes")
                use_headless = not visible_chrome
                env = os.environ.copy()
                env["SESSION_MERCHANT_ID"] = str(mid)
                env["SESSION_MERCHANT_EMAIL"] = merchant["email"]
                env["CHROME_PROFILE_DIR"] = str(paths["profile_dir"])
                env["SESSION_STATE_FILE"] = str(paths["state_file"])
                env["WHATSAPP_QR_FILE"] = str(paths["qr_file"])
                env["HEADLESS_MODE"] = "false" if visible_chrome else "true"
                env["PYTHONUNBUFFERED"] = "1"

                cmd = [
                    sys.executable,
                    str(BASE_DIR / "main.py"),
                    "--merchant-id",
                    str(mid),
                    "--merchant-email",
                    merchant["email"],
                    "--profile-dir",
                    str(paths["profile_dir"]),
                    "--state-file",
                    str(paths["state_file"]),
                    "--qr-file",
                    str(paths["qr_file"]),
                ]
                logger.info("Starting isolated browser worker for merchant #%d (%s)", mid, merchant["email"])
                proc = subprocess.Popen(cmd, cwd=str(BASE_DIR), env=env, stdin=subprocess.DEVNULL)
                active_dir_str = str(paths["profile_dir"])
                start_msg = "Launching isolated WhatsApp session and waiting for QR..."

            self._procs[mid] = proc
            self._proc_engines[mid] = chosen_engine
            init_st = str(initial_status or "STARTING").strip().upper()
            if init_st not in ("STARTING", "RECONNECTING"):
                init_st = "STARTING"
            if init_st == "RECONNECTING":
                self._reverify_until[mid] = time.monotonic() + 5.0
                init_msg = "RECONNECTING - Re-establishing WhatsApp protocol socket..."
            else:
                self._reverify_until.pop(mid, None)
                init_msg = start_msg

            self._write_initial_state(
                paths["state_file"],
                status=init_st,
                message=init_msg,
                pid=proc.pid,
                headless=use_headless,
                engine=chosen_engine,
            )

            solana_db.upsert_whatsapp_session(
                merchant_id=mid,
                session_key=session_key,
                profile_dir=active_dir_str,
                state_file=str(paths["state_file"]),
                qr_file=str(paths["qr_file"]),
                bound_phone=merchant["phone"],
                bound_email=merchant["email"],
                bound_wallet=merchant.get("wallet") or "",
                wallet_type=merchant.get("wallet_type") or "non_custodial",
                status=init_st,
                pid=proc.pid,
                last_error=None,
            )
            return self.get_status(mid, merchant=merchant)

    def stop_session(
        self,
        merchant_id: int,
        merchant: Optional[Dict[str, Any]] = None,
        unlink: bool = False,
    ) -> Dict[str, Any]:
        """Gracefully terminate a merchant's worker and optionally wipe its WhatsApp session dirs."""
        mid = int(merchant_id)
        paths = self.get_session_paths(mid)
        session_key = f"merchant_{mid}"

        with self._lock:
            state = self._read_state_file(paths["state_file"])
            db_row = solana_db.get_whatsapp_session(mid)
            proc = self._procs.pop(mid, None)
            prev_eng = self._proc_engines.pop(mid, None)
            self._reverify_until.pop(mid, None)
            target_pid = proc.pid if proc is not None else ((state or {}).get("pid") or (db_row or {}).get("pid"))
            effective_profile = _resolve_chrome_profile_dir(paths["profile_dir"])

            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=6.0)
                except subprocess.TimeoutExpired:
                    logger.warning("Worker for merchant #%d did not exit in 6s; forcing kill.", mid)
                    try:
                        proc.kill()
                        proc.wait(timeout=3.0)
                    except Exception:
                        pass
                except Exception as exc:
                    logger.warning("Error stopping worker for merchant #%d: %s", mid, exc)

            _kill_process_tree(target_pid, profile_dir=paths["profile_dir"], auth_dir=paths["auth_dir"])

            try:
                if paths["qr_file"].exists():
                    paths["qr_file"].unlink()
            except Exception:
                pass

            if unlink:
                for dpath in (paths["profile_dir"], effective_profile, paths["auth_dir"]):
                    try:
                        shutil.rmtree(dpath, ignore_errors=True)
                    except Exception as exc:
                        logger.warning("Failed removing dir %s for merchant #%d: %s", dpath, mid, exc)
                try:
                    if paths["state_file"].exists():
                        paths["state_file"].unlink()
                except Exception:
                    pass

            saved_settings = solana_db.get_merchant_settings(mid, include_secrets=False) or {}
            pref_eng = str(saved_settings.get("whatsapp_engine") or prev_eng or (state or {}).get("engine") or "baileys").lower()
            if pref_eng not in VALID_ENGINES:
                pref_eng = "baileys"

            phone = (merchant or {}).get("phone") or (db_row or {}).get("bound_phone") or "unknown"
            email = (merchant or {}).get("email") or (db_row or {}).get("bound_email") or "unknown@solabort.trade"
            wallet = (merchant or {}).get("wallet") or (db_row or {}).get("bound_wallet") or ""
            wtype = (merchant or {}).get("wallet_type") or (db_row or {}).get("wallet_type") or "non_custodial"
            new_status = "DISCONNECTED" if unlink else "STOPPED"
            msg = (
                "WhatsApp session unlinked. Click Launch to pair again."
                if unlink
                else "WhatsApp worker is stopped. Click Launch to resume or scan QR."
            )

            self._write_initial_state(
                paths["state_file"],
                status=new_status,
                message=msg,
                pid=None,
                engine=pref_eng,
            )
            solana_db.upsert_whatsapp_session(
                merchant_id=mid,
                session_key=session_key,
                profile_dir=str(paths["auth_dir"] if pref_eng == "baileys" else paths["profile_dir"]),
                state_file=str(paths["state_file"]),
                qr_file=str(paths["qr_file"]),
                bound_phone=phone,
                bound_email=email,
                bound_wallet=wallet,
                wallet_type=wtype,
                status=new_status,
                pid=None,
                last_error=None,
                connected_phone="" if unlink else None,
            )

        return self.get_status(mid, merchant=merchant)

    def get_status(
        self,
        merchant_id: int,
        merchant: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build accurate live status combining process handle, engine setting, state file, QR file, and DB."""
        mid = int(merchant_id)
        paths = self.get_session_paths(mid)
        db_row = solana_db.get_whatsapp_session(mid)
        state = self._read_state_file(paths["state_file"])
        qr_file_exists = paths["qr_file"].exists() and paths["qr_file"].is_file()
        qr_data = str((state or {}).get("qr_data") or "").strip()
        pairing_code = str((state or {}).get("pairing_code") or "").strip()
        pairing_error = str((state or {}).get("pairing_error") or "").strip()

        with self._lock:
            proc = self._procs.get(mid)
            proc_eng = self._proc_engines.get(mid)
            if proc is not None:
                rc = proc.poll()
                if rc is None:
                    running = True
                    active_pid = proc.pid
                else:
                    running = False
                    active_pid = None
                    self._procs.pop(mid, None)
                    self._proc_engines.pop(mid, None)
                    proc_eng = None
            else:
                state_pid = (state or {}).get("pid") or (db_row or {}).get("pid")
                running = _is_expected_worker_pid(state_pid, mid)
                active_pid = int(state_pid) if running and state_pid else None

        saved_settings = solana_db.get_merchant_settings(mid, include_secrets=False) or {}
        saved_engine = str(saved_settings.get("whatsapp_engine") or "baileys").strip().lower()
        if saved_engine not in VALID_ENGINES:
            saved_engine = "baileys"

        state_engine = str((state or {}).get("engine") or "").strip().lower()
        active_engine = proc_eng or (state_engine if running and state_engine in VALID_ENGINES else saved_engine)
        if active_engine not in VALID_ENGINES:
            active_engine = "baileys"

        status = (state or {}).get("status") or (db_row or {}).get("status") or "STOPPED"
        raw_connected = bool((state or {}).get("connected", False))

        if not running:
            connected = False
            self._reverify_until.pop(mid, None)
            if status in ("ONLINE", "NEEDS_QR", "STARTING", "RECONNECTING"):
                status = "STOPPED"
            qr_available = False
            qr_data = ""
            pairing_code = ""
        elif active_engine == "baileys":
            if state is None:
                connected = False
                if status == "ONLINE":
                    status = "STARTING"
            else:
                ws_open = state.get("ws_open")
                hb_fresh = self._is_heartbeat_fresh(state, max_age_s=45.0)
                if status == "ONLINE" and (not raw_connected or ws_open is False or not hb_fresh):
                    connected = False
                    status = "RECONNECTING"
                else:
                    connected = raw_connected and (ws_open is not False) and hb_fresh
                    if connected:
                        status = "ONLINE"
                    elif status == "ONLINE":
                        status = "RECONNECTING"
        else:
            connected = raw_connected
            if connected:
                status = "ONLINE"

        qr_available = bool(running and not connected and (qr_file_exists or bool(qr_data)))
        qr_mtime = 0
        if qr_file_exists and running and not connected:
            try:
                qr_mtime = int(paths["qr_file"].stat().st_mtime)
            except Exception:
                qr_mtime = 0

        if connected:
            qr_data = ""
            pairing_code = ""
            pairing_error = ""
            status = "ONLINE"
            self._reverify_until.pop(mid, None)
        elif running and status not in ("RECONNECTING",) and (qr_available or pairing_code):
            status = "NEEDS_QR"
            self._reverify_until.pop(mid, None)
        elif running and status == "STARTING" and time.monotonic() < self._reverify_until.get(mid, 0.0):
            status = "RECONNECTING"

        message = str((state or {}).get("message") or "").strip()
        if status == "RECONNECTING" and (not message or "actively listening" in message.lower() or "initializing" in message.lower() or "connecting to whatsapp" in message.lower()):
            message = "RECONNECTING - Re-establishing WhatsApp protocol socket..."
        elif not message or (not running and status == "STOPPED" and "active" in message.lower()):
            if connected:
                message = "Online - WhatsApp Live and bound to your account."
            elif status == "NEEDS_QR" and pairing_code:
                message = f"Scan QR or enter pairing code {pairing_code} in WhatsApp Linked Devices."
            elif status == "NEEDS_QR" and qr_available:
                message = "Scan the QR code below with WhatsApp Linked Devices to bind your number."
            elif status == "RECONNECTING":
                message = "RECONNECTING - Re-establishing WhatsApp protocol socket..."
            elif status == "STARTING":
                message = "Launching isolated worker and loading WhatsApp pairing..."
            elif status == "DISCONNECTED":
                message = "WhatsApp session unlinked. Click Launch anytime to pair again."
            else:
                message = "Your WhatsApp worker is stopped. Click Launch to start."

        conn_phone = (
            ""
            if status == "DISCONNECTED"
            else str(
                (state or {}).get("connected_phone")
                or (state or {}).get("bot_phone")
                or (db_row or {}).get("connected_phone")
                or ""
            ).strip()
        )
        return {
            "merchant_id": mid,
            "session_key": (db_row or {}).get("session_key") or f"merchant_{mid}",
            "engine": active_engine,
            "connected": connected,
            "verified_live": bool(connected),
            "ws_open": (state or {}).get("ws_open"),
            "heartbeat_at": (state or {}).get("heartbeat_at") or (state or {}).get("updated_at"),
            "running": running,
            "status": status,
            "pid": active_pid,
            "qr_available": qr_available,
            "qr_data": qr_data,
            "qr_mtime": qr_mtime,
            "pairing_code": pairing_code,
            "pairing_error": pairing_error,
            "headless": True if active_engine == "baileys" else bool((state or {}).get("headless", HEADLESS_MODE)),
            "message": message,
            "bound_phone": (merchant or {}).get("phone") or (db_row or {}).get("bound_phone") or "",
            "connected_phone": conn_phone,
            "bot_phone": conn_phone,
            "bound_email": (merchant or {}).get("email") or (db_row or {}).get("bound_email") or "",
            "bound_wallet": (merchant or {}).get("wallet") or (db_row or {}).get("bound_wallet") or "",
            "wallet_type": (merchant or {}).get("wallet_type") or (db_row or {}).get("wallet_type") or "non_custodial",
            "connected_at": (db_row or {}).get("connected_at"),
            "updated_at": (state or {}).get("updated_at") or (db_row or {}).get("updated_at"),
        }

    @staticmethod
    def _is_heartbeat_fresh(state: Optional[Dict[str, Any]], max_age_s: float = 45.0) -> bool:
        """Return True if state contains a recent ISO heartbeat_at or updated_at timestamp."""
        if not isinstance(state, dict):
            return False
        raw_ts = str(state.get("heartbeat_at") or state.get("updated_at") or "").strip()
        if not raw_ts:
            return False
        try:
            iso = raw_ts[:-1] + "+00:00" if raw_ts.endswith("Z") else raw_ts
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - dt).total_seconds()
            return -5.0 <= age <= max_age_s
        except Exception:
            return False

    def reverify_session(
        self,
        merchant_id: int,
        merchant: Dict[str, Any],
        api_base: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Actively probe the WhatsApp bridge worker socket health and reconnect cleanly if dropped."""
        mid = int(merchant_id)
        paths = self.get_session_paths(mid)
        fresh = self.get_status(mid, merchant=merchant)
        state = self._read_state_file(paths["state_file"]) or {}

        if fresh.get("running") and fresh.get("engine") == "baileys":
            health_url = str(state.get("health_url") or "").strip().rstrip("/")
            if health_url:
                try:
                    headers = {}
                    sec = get_internal_secret()
                    if sec:
                        headers["X-Baileys-Secret"] = sec
                    res = httpx.get(f"{health_url}/probe", headers=headers, timeout=4.0)
                    if res.status_code == 200:
                        pdata = res.json() or {}
                        if pdata.get("ok") is True and pdata.get("ws_open") is True:
                            return {
                                **fresh,
                                "connected": True,
                                "verified_live": True,
                                "restarted": False,
                                "status": "ONLINE",
                                "connection_label": "CONNECTED - Verified live",
                                "message": "CONNECTED - Verified live (WhatsApp socket responsive).",
                            }
                except Exception:
                    pass

                # Probe failed or socket closed: cleanly restart worker
                self.stop_session(mid, merchant=merchant, unlink=False)
                if merchant.get("wallet") and merchant.get("terms_accepted"):
                    restarted = self.start_session(
                        merchant,
                        engine="baileys",
                        api_base=api_base,
                        initial_status="RECONNECTING",
                    )
                    time.sleep(0.4)
                    latest = self.get_status(mid, merchant=merchant)
                    return {
                        **latest,
                        "connected": False,
                        "verified_live": False,
                        "restarted": True,
                        "status": "RECONNECTING" if latest.get("status") != "NEEDS_QR" else "NEEDS_QR",
                        "connection_label": "RECONNECTING",
                        "message": "RECONNECTING - Socket dropped, restarting WhatsApp worker.",
                    }
                disc_msg = "DISCONNECTED - Bind a wallet and accept terms to relaunch WhatsApp."
                self._reverify_until.pop(mid, None)
                self._write_initial_state(
                    paths["state_file"],
                    status="DISCONNECTED",
                    message=disc_msg,
                    pid=None,
                    engine=fresh.get("engine") or "baileys",
                )
                return {
                    **fresh,
                    "connected": False,
                    "verified_live": False,
                    "restarted": False,
                    "status": "DISCONNECTED",
                    "connection_label": "DISCONNECTED",
                    "message": disc_msg,
                }

            if fresh.get("status") in ("NEEDS_QR", "STARTING"):
                return {
                    **fresh,
                    "verified_live": False,
                    "restarted": False,
                    "connection_label": str(fresh.get("status")),
                    "message": str(fresh.get("message") or "WhatsApp worker starting."),
                }

        if fresh.get("running") and fresh.get("connected"):
            self._reverify_until.pop(mid, None)
            return {
                **fresh,
                "verified_live": True,
                "restarted": False,
                "connection_label": "CONNECTED - Verified live",
                "message": "CONNECTED - Verified live.",
            }

        has_saved_auth = (paths["auth_dir"] / "creds.json").is_file() or (paths["profile_dir"] / "Default").exists()
        if has_saved_auth and merchant.get("wallet") and merchant.get("terms_accepted"):
            self.start_session(
                merchant,
                engine=fresh.get("engine") or "baileys",
                api_base=api_base,
                initial_status="RECONNECTING",
            )
            time.sleep(0.4)
            latest = self.get_status(mid, merchant=merchant)
            return {
                **latest,
                "connected": False,
                "verified_live": False,
                "restarted": True,
                "status": "RECONNECTING" if latest.get("status") != "NEEDS_QR" else "NEEDS_QR",
                "connection_label": "RECONNECTING",
                "message": "RECONNECTING - Restarting WhatsApp worker with saved session.",
            }

        disc_msg = "DISCONNECTED - WhatsApp worker is offline. Click Launch to pair."
        self._reverify_until.pop(mid, None)
        self._write_initial_state(
            paths["state_file"],
            status="DISCONNECTED",
            message=disc_msg,
            pid=None,
            engine=fresh.get("engine") or "baileys",
        )
        return {
            **fresh,
            "connected": False,
            "verified_live": False,
            "restarted": False,
            "status": "DISCONNECTED",
            "connection_label": "DISCONNECTED",
            "message": disc_msg,
        }

    def get_qr_bytes(self, merchant_id: int) -> Optional[bytes]:
        """Return PNG bytes for this merchant's active WhatsApp login QR code, if available."""
        paths = self.get_session_paths(int(merchant_id))
        qr_path = paths["qr_file"]
        if qr_path.exists() and qr_path.is_file():
            try:
                return qr_path.read_bytes()
            except Exception as exc:
                logger.warning("Failed reading QR bytes for merchant #%d: %s", merchant_id, exc)
        return None

    def resume_active_sessions(self) -> None:
        """Auto-resume previously active sessions on server startup when configured."""
        from routers.deps import has_active_merchant_license

        try:
            rows = solana_db.list_whatsapp_sessions()
        except Exception as exc:
            logger.warning("Failed listing whatsapp_sessions on startup: %s", exc)
            return

        resumed = 0
        for row in rows:
            if row.get("status") not in ("ONLINE", "NEEDS_QR", "STARTING"):
                continue
            if resumed >= MAX_CONCURRENT_SESSIONS:
                break
            mid = int(row["merchant_id"])
            acc = solana_db.get_merchant_by_id(mid)
            if not acc or not acc.get("merchant"):
                continue
            merchant = acc["merchant"]
            if not merchant.get("wallet") or not merchant.get("terms_accepted"):
                continue
            if not has_active_merchant_license(merchant, acc.get("subscription")):
                logger.info("Skipping WhatsApp auto-resume for unlicensed/expired merchant #%d.", mid)
                continue
            try:
                self.start_session(merchant)
                resumed += 1
            except Exception as exc:
                logger.warning("Could not resume WhatsApp session for merchant #%d: %s", mid, exc)

    def shutdown_all(self) -> None:
        """Cleanly terminate all active worker processes during server shutdown."""
        with self._lock:
            mids = list(self._procs.keys())
        for mid in mids:
            try:
                self.stop_session(mid, unlink=False)
            except Exception as exc:
                logger.warning("Error stopping worker #%d on shutdown: %s", mid, exc)
