"""
config.py
Centralized configuration, cloud environment parsing, and DOM selectors
for the Solana WhatsApp Bot.
"""

import os
from pathlib import Path
from typing import List
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# Centralized data directory (override with BOT_DATA_DIR=/data on 24/7 cloud volumes)
DATA_DIR = Path(os.getenv("BOT_DATA_DIR", str(BASE_DIR))).resolve()

DB_PATH = Path(os.getenv("SOLANA_DB_PATH", str(DATA_DIR / "solana_wallets.db"))).resolve()
_default_wa_dir = (
    DATA_DIR / "solana_chrome_profile"
    if (not os.getenv("WA_SESSION_DIR") and (DATA_DIR / "solana_chrome_profile").exists())
    else DATA_DIR / "wa_session"
)
WA_SESSION_DIR = Path(
    os.getenv("WA_SESSION_DIR", os.getenv("CHROME_PROFILE_DIR", str(_default_wa_dir)))
).resolve()
CHROME_PROFILE_DIR = WA_SESSION_DIR
DOWNLOADS_DIR = Path(os.getenv("DOWNLOADS_DIR", str(DATA_DIR / "downloads"))).resolve()
AUDIO_CACHE_DIR = Path(os.getenv("AUDIO_CACHE_DIR", str(DATA_DIR / "audio_cache"))).resolve()
QR_CACHE_DIR = Path(os.getenv("QR_CACHE_DIR", str(DATA_DIR / "qr_cache"))).resolve()
SESSIONS_DIR = Path(os.getenv("SESSIONS_DIR", str(DATA_DIR / "sessions"))).resolve()

SESSION_STATE_FILE = DATA_DIR / "session_state.json"
WHATSAPP_QR_FILE = DATA_DIR / "whatsapp_qr.png"

for d in (DATA_DIR, DB_PATH.parent, WA_SESSION_DIR, DOWNLOADS_DIR, AUDIO_CACHE_DIR, QR_CACHE_DIR, SESSIONS_DIR):
    d.mkdir(parents=True, exist_ok=True)

# Browser & Cloud Runtime Configuration
HEADLESS_MODE = os.getenv("HEADLESS_MODE", "false").strip().lower() in ("1", "true", "yes")
CHROME_BINARY_PATH = os.getenv("CHROME_BINARY_PATH", "").strip()
CHROMEDRIVER_PATH = os.getenv("CHROMEDRIVER_PATH", "").strip()
CHROME_USER_AGENT = os.getenv(
    "CHROME_USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
).strip()

# Dual-Wallet Security & Blockchain Configuration
MAINNET_USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
DEVNET_USDC_MINT = "4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU"


def get_solana_cluster() -> str:
    """Return normalized Solana cluster ('mainnet-beta', 'testnet', or 'devnet')."""
    raw = os.getenv("SOLANA_CLUSTER", "devnet").strip().lower()
    if raw in ("mainnet", "mainnet-beta", "main"):
        return "mainnet-beta"
    if raw == "testnet":
        return "testnet"
    return "devnet"


def is_mainnet() -> bool:
    """Return True when the active cluster is Solana Mainnet ('mainnet-beta')."""
    return get_solana_cluster() == "mainnet-beta"


def get_solana_rpc_url() -> str:
    """Return the active backend Solana JSON-RPC URL, matching SOLANA_CLUSTER by default."""
    explicit = os.getenv("SOLANA_RPC_URL", "").strip()
    if explicit:
        return explicit
    cluster = get_solana_cluster()
    if cluster == "mainnet-beta":
        return "https://api.mainnet-beta.solana.com"
    if cluster == "testnet":
        return "https://api.testnet.solana.com"
    return "https://api.devnet.solana.com"


def get_solana_browser_rpc_url() -> str:
    """Return a browser-safe Solana RPC URL for /sign and wallet extensions."""
    explicit = os.getenv("SOLANA_BROWSER_RPC_URL", "").strip()
    if explicit:
        return explicit
    cluster = get_solana_cluster()
    if cluster == "mainnet-beta":
        return "https://api.mainnet-beta.solana.com"
    if cluster == "testnet":
        return "https://api.testnet.solana.com"
    return "https://api.devnet.solana.com"


def get_solana_usdc_mint() -> str:
    """Return the active SPL USDC mint (Circle Mainnet USDC on mainnet-beta, Devnet USDC otherwise)."""
    explicit = os.getenv("SOLANA_USDC_MINT", "").strip()
    if explicit:
        return explicit
    return MAINNET_USDC_MINT if is_mainnet() else DEVNET_USDC_MINT


def get_priority_fee_microlamports() -> int:
    """Return ComputeBudget priority fee per CU (defaults to 5000 microlamports on Mainnet, 0 on Devnet)."""
    raw = os.getenv("SOLANA_PRIORITY_FEE_MICROLAMPORTS", "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return 5000 if is_mainnet() else 0


WALLET_ENCRYPTION_KEY = os.getenv("WALLET_ENCRYPTION_KEY", "").strip()
SOLANA_CLUSTER = get_solana_cluster()
SOLANA_RPC_URL = get_solana_rpc_url()
SOLANA_BROWSER_RPC_URL = get_solana_browser_rpc_url()
SOLANA_PRIORITY_FEE_MICROLAMPORTS = get_priority_fee_microlamports()
SOL_NAIRA_RATE = float(os.getenv("SOL_NAIRA_RATE", "93500.0").strip())

# Merchant, Supabase, Pollar & Public Cloud Portal Configuration
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://solabort.vercel.app").strip().rstrip("/")
WEB_PORTAL_URL = os.getenv("WEB_PORTAL_URL", "").strip().rstrip("/")
ADMIN_QR_KEY = os.getenv("ADMIN_QR_KEY", "").strip()
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
SUPABASE_PUBLISHABLE_KEY = os.getenv("SUPABASE_PUBLISHABLE_KEY", os.getenv("SUPABASE_ANON_KEY", "")).strip()
POLLAR_TX_POLL_INTERVAL = float(os.getenv("POLLAR_TX_POLL_INTERVAL", "5.0").strip())
SOLANA_USDC_MINT = get_solana_usdc_mint()
MERCHANT_EMAIL = os.getenv("MERCHANT_EMAIL", "daniyung07@gmail.com").strip().lower()
ALLOW_SELF_COMMANDS = os.getenv("ALLOW_SELF_COMMANDS", "true").strip().lower() in ("1", "true", "yes")
ENABLE_VOICE_RECEIPTS = os.getenv("ENABLE_VOICE_RECEIPTS", "false").strip().lower() in ("1", "true", "yes")

# 24/7 Cloud Watchdog, Multi-Session & Polling Controls
LOGIN_TIMEOUT_SECONDS = int(os.getenv("LOGIN_TIMEOUT_SECONDS", "300").strip())
POLL_INTERVAL_SECONDS = float(os.getenv("POLL_INTERVAL_SECONDS", "1.0").strip())
MAX_DRIVER_RESTARTS = int(os.getenv("MAX_DRIVER_RESTARTS", "10").strip())
MAX_CONCURRENT_SESSIONS = int(os.getenv("MAX_CONCURRENT_SESSIONS", "5").strip())
SESSION_TOKEN_TTL_DAYS = int(os.getenv("SESSION_TOKEN_TTL_DAYS", "14").strip())
AUTO_RESUME_SESSIONS = os.getenv("AUTO_RESUME_SESSIONS", "true").strip().lower() in ("1", "true", "yes")
ENABLE_SELENIUM_ENGINE = os.getenv("ENABLE_SELENIUM_ENGINE", "false").strip().lower() in ("1", "true", "yes")
LEGACY_SINGLE_BOT = os.getenv("LEGACY_SINGLE_BOT", "false").strip().lower() in ("1", "true", "yes")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper()


def _load_gemini_api_keys() -> List[str]:
    """Parse GEMINI_API_KEYS (comma-separated) and GEMINI_API_KEY into a deduplicated list."""
    raw_multi = os.getenv("GEMINI_API_KEYS", "")
    raw_single = os.getenv("GEMINI_API_KEY", "")
    keys: List[str] = []
    for chunk in [*(raw_multi.split(",") if raw_multi else []), raw_single]:
        cleaned = chunk.strip()
        if cleaned and cleaned not in keys:
            keys.append(cleaned)
    return keys


GEMINI_API_KEYS: List[str] = _load_gemini_api_keys()

# Battle-tested DOM Selectors from AutoBot #1
SELECTORS = {
    # Unread badge detection in left sidebar
    "UNREAD_BADGE": (
        '//div[@aria-label="Chat list"]//div[@data-testid="cell-frame-container"]'
        '[.//*[@data-testid="icon-unread-count"] or .//*[contains(@aria-label, "unread")] or contains(@aria-label, "unread")]'
        ' | //div[@id="pane-side"]//div[@data-testid="cell-frame-container"]'
        '[.//*[@data-testid="icon-unread-count"] or .//*[contains(@aria-label, "unread")] or contains(@aria-label, "unread")]'
        ' | //div[@id="pane-side"]//div[@role="listitem"]'
        '[.//*[@data-testid="icon-unread-count"] or .//*[contains(@aria-label, "unread")]]'
    ),
    "CHAT_LIST": '//div[@aria-label="Chat list"] | //div[@id="pane-side"]',
    "SEARCH_BOX": '//div[@contenteditable="true"][@data-tab="3"]',

    # Chat Header
    "HEADER_NAME": (
        '//div[@data-testid="conversation-info-header-chat-title"]'
        ' | //div[@id="main"]//header//span[@dir="auto"]'
        ' | //div[@id="main"]//header//span[@title]'
    ),

    # Message Bubbles
    "MSG_BUBBLES": '//div[starts-with(@data-testid, "conv-msg-")] | //div[@id="main"]//div[contains(@class, "message-in") or contains(@class, "message-out")]',

    # Compose / Input box
    "INPUT_BOX": (
        '//footer//div[@contenteditable="true"] | '
        '//div[@id="main"]//footer//div[@contenteditable="true"] | '
        '//div[@data-testid="conversation-compose-box-input"] | '
        '//div[@contenteditable="true"][@data-tab="10"]'
    ),

    # Send button
    "SEND_BTN": (
        '//footer//button[@aria-label="Send"] | '
        '//footer//span[@data-icon="send"]/parent::button | '
        '//span[@data-icon="send"]/parent::button'
    ),

    # Attachments & Voice Notes (scoped to #main footer so sidebar '+' buttons are never clicked)
    "ATTACH_MENU_BTN": (
        '//div[@id="main"]//footer//button[@aria-label="Attach"] | '
        '//div[@id="main"]//footer//div[@role="button" and @aria-label="Attach"] | '
        '//div[@id="main"]//footer//*[@title="Attach" or @aria-label="Attach"] | '
        '//div[@id="main"]//footer//*[local-name()="title" and (text()="plus-rounded" or text()="ic-add" or text()="attach-menu-plus" or text()="clip")]/ancestor::*[self::button or @role="button"] | '
        '//div[@id="main"]//footer//*[@data-icon="plus" or @data-icon="plus-rounded" or @data-icon="attach-menu-plus" or @data-icon="clip"]/ancestor::*[self::button or @role="button"] | '
        '//footer//button[@aria-label="Attach"] | '
        '//footer//*[@data-icon="plus" or @data-icon="clip"]'
    ),
    "ATTACH_INPUT": '//input[@type="file"]',
    "SEND_ATTACHMENT_BTN": (
        '//div[@role="button" and contains(@aria-label, "selected") and not(ancestor::footer)] | '
        '//*[local-name()="title" and text()="ic-send-filled"]/ancestor::div[@role="button"][not(ancestor::footer)] | '
        '//div[@role="button" and starts-with(@aria-label, "Send") and not(ancestor::footer)] | '
        '//span[@data-icon="send" or @data-icon="wds-ic-send-filled"]/ancestor::div[@role="button"][not(ancestor::footer)] | '
        '//*[@data-testid="send" and not(ancestor::footer)] | '
        '//div[@role="button" and contains(@aria-label, "selected")]'
    ),
    "SCROLL_BOTTOM_BTN": '//button[@aria-label="Scroll to bottom"]',
    "QR_CANVAS": (
        '//canvas[contains(translate(@aria-label, "SCANQR", "scanqr"), "scan") or '
        'contains(translate(@aria-label, "SCANQR", "scanqr"), "qr") or @data-testid="qrcode"] | '
        '//div[@data-ref]//canvas | //div[@data-ref]//*[local-name()="svg"] | //div[@data-ref]'
    ),
}

# The identity/nicknames of the bot's own WhatsApp account to ensure outgoing messages are never parsed
BOT_NICKNAMES = ["Nexus Prime", "Nexus-prime", "Nexus", "Solana Bot", "Solabort", "HivePay", "You", "Me"]
