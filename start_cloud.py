"""
start_cloud.py
Lightweight 24/7 cloud supervisor for running the FastAPI web portal (`server:app`)
and the headless WhatsApp Web Solana runner (`main.py`) in a single container/process group.
Forwards SIGINT/SIGTERM cleanly to both children and restarts crashed processes with
exponential backoff up to a 30-second cap.
"""

import logging
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
    format="%(asctime)s [%(levelname)s] [Supervisor] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True,
)
logger = logging.getLogger("CloudSupervisor")

MAX_BACKOFF_SECONDS = 30.0
INITIAL_BACKOFF_SECONDS = 2.0
HEALTHY_UPTIME_RESET_SECONDS = 60.0


@dataclass
class SupervisedProcess:
    """Tracks lifecycle, uptime, and restart backoff for one supervised child process."""

    name: str
    cmd: List[str]
    proc: Optional[subprocess.Popen] = None
    started_at: float = 0.0
    backoff_seconds: float = INITIAL_BACKOFF_SECONDS
    next_restart_at: float = 0.0
    env: Dict[str, str] = field(default_factory=dict)

    def start(self) -> None:
        merged_env = os.environ.copy()
        merged_env.update(self.env)
        logger.info("Starting '%s': %s", self.name, " ".join(self.cmd))
        self.proc = subprocess.Popen(
            self.cmd,
            cwd=str(BASE_DIR),
            env=merged_env,
        )
        self.started_at = time.monotonic()
        self.next_restart_at = 0.0

    def terminate(self, sig: int = signal.SIGTERM) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                self.proc.terminate()
            else:
                self.proc.send_signal(sig)
        except Exception as exc:
            logger.warning("Failed to forward signal %s to '%s': %s", sig, self.name, exc)

    def wait_or_kill(self, timeout: float = 10.0) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is not None:
            return
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            logger.warning("'%s' did not exit within %.1fs; forcing kill.", self.name, timeout)
            try:
                self.proc.kill()
                self.proc.wait(timeout=3.0)
            except Exception as exc:
                logger.warning("Force kill error for '%s': %s", self.name, exc)


def main() -> int:
    port = os.getenv("PORT", "8000").strip() or "8000"
    legacy_single_bot = os.getenv("LEGACY_SINGLE_BOT", "false").strip().lower() in ("1", "true", "yes")

    workers = [
        SupervisedProcess(
            name="web",
            cmd=[
                sys.executable,
                "-m",
                "uvicorn",
                "server:app",
                "--host",
                "0.0.0.0",
                "--port",
                port,
                "--proxy-headers",
                "--forwarded-allow-ips",
                "*",
            ],
        ),
    ]
    if legacy_single_bot:
        workers.append(
            SupervisedProcess(
                name="bot",
                cmd=[sys.executable, "main.py"],
            )
        )

    state = {"running": True, "shutdown_signal": signal.SIGTERM}

    def _handle_shutdown(signum, _frame) -> None:
        sig_name = signal.Signals(signum).name if signum in signal.Signals._value2member_map_ else str(signum)
        if state["running"]:
            logger.info("Received %s — shutting down child processes...", sig_name)
        state["running"] = False
        state["shutdown_signal"] = signum
        for w in workers:
            w.terminate(signum)

    signal.signal(signal.SIGINT, _handle_shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_shutdown)

    for w in workers:
        w.start()

    try:
        while state["running"]:
            now = time.monotonic()
            for w in workers:
                if not state["running"]:
                    break

                if w.proc is not None:
                    rc = w.proc.poll()
                    if rc is not None:
                        uptime = now - w.started_at
                        if uptime >= HEALTHY_UPTIME_RESET_SECONDS:
                            w.backoff_seconds = INITIAL_BACKOFF_SECONDS
                        delay = min(w.backoff_seconds, MAX_BACKOFF_SECONDS)
                        logger.warning(
                            "'%s' exited unexpectedly with code %s after %.1fs. Restarting in %.1fs...",
                            w.name,
                            rc,
                            uptime,
                            delay,
                        )
                        w.proc = None
                        w.next_restart_at = now + delay
                        w.backoff_seconds = min(w.backoff_seconds * 2.0, MAX_BACKOFF_SECONDS)
                elif w.next_restart_at and now >= w.next_restart_at:
                    w.start()

            time.sleep(0.5)
    finally:
        logger.info("Waiting for supervised processes to terminate cleanly...")
        sig = state.get("shutdown_signal", signal.SIGTERM)
        for w in workers:
            w.terminate(sig)
        for w in workers:
            w.wait_or_kill(timeout=10.0)
        logger.info("Supervisor exited cleanly.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
