"""
solana_db.py
Standalone SQLite persistence layer for the Solana Tip, Escrow, and Bounty Bot.
Handles thread-safe dual-wallet mapping (encrypted custodial & self-custodial),
onboarding state, pending unsigned transactions, and atomic escrow transitions.
"""

import base64
import contextvars
import hashlib
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from cryptography.fernet import Fernet, InvalidToken
from solders.keypair import Keypair
from solders.pubkey import Pubkey

from config import DB_PATH as CONFIG_DB_PATH, DATA_DIR, WALLET_ENCRYPTION_KEY

logger = logging.getLogger(__name__)

# Store the database inside the centralized DATA_DIR so path resolution
# works identically across local Windows and 24/7 headless cloud volumes.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = str(CONFIG_DB_PATH)
_DB_PATH_OVERRIDE: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "_DB_PATH_OVERRIDE", default=None
)

# Re-entrant thread lock to prevent race conditions when multiple WhatsApp
# messages arrive close together.
_DB_LOCK = threading.RLock()

VALID_BOUNTY_STATUSES = ("OPEN", "PAID", "CANCELLED")
VALID_WALLET_TYPES = ("custodial", "non_custodial")
VALID_WALLET_MODES = ("both", "custodial_only", "non_custodial_only")
VALID_PAYMENT_ROUTING_MODES = ("own_paystack", "own_opay_manual", "platform_paystack_t1")
VALID_WHATSAPP_ENGINES = ("baileys", "selenium")
VALID_GREETING_MODES = ("smart_welcome", "full_bot_menu", "prefix_only")
ENC_PREFIX = "enc:v1:"


class SolanaDBError(Exception):
    """Custom exception raised when a database operation or state check fails."""


def _utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _normalize_handle(handle: str) -> str:
    """Standardize WhatsApp handles/phone numbers for consistent lookups."""
    if not handle or not isinstance(handle, str):
        raise SolanaDBError("Invalid WhatsApp handle provided.")
    cleaned = handle.strip().lower()
    if not cleaned:
        raise SolanaDBError("WhatsApp handle cannot be empty.")
    return cleaned


def _get_fernet() -> Fernet:
    """
    Build a Fernet cipher from WALLET_ENCRYPTION_KEY in .env / environment.
    On Solana Mainnet, requires WALLET_ENCRYPTION_KEY to be explicitly set
    (unless ALLOW_EPHEMERAL_MAINNET_KEY=true) so custodial wallets are never
    permanently locked after a cloud container redeploy.
    """
    from config import is_mainnet as _is_mainnet

    raw = os.getenv("WALLET_ENCRYPTION_KEY", "").strip() or WALLET_ENCRYPTION_KEY
    if not raw:
        allow_ephemeral = os.getenv("ALLOW_EPHEMERAL_MAINNET_KEY", "").strip().lower() in ("1", "true", "yes")
        if _is_mainnet() and not allow_ephemeral:
            raise RuntimeError(
                "WALLET_ENCRYPTION_KEY is required when SOLANA_CLUSTER=mainnet-beta. "
                "Set a permanent secret in your cloud environment variables so custodial wallets cannot be lost on redeploy."
            )
        key_file = DATA_DIR / ".wallet_key"
        if key_file.exists():
            raw = key_file.read_text(encoding="utf-8").strip()
        else:
            raw = Fernet.generate_key().decode("ascii")
            key_file.parent.mkdir(parents=True, exist_ok=True)
            key_file.write_text(raw, encoding="utf-8")
            try:
                if os.name != "nt":
                    os.chmod(key_file, 0o600)
            except Exception:
                pass
            logger.warning(
                "WALLET_ENCRYPTION_KEY is not set; generated fallback key at %s. "
                "Set WALLET_ENCRYPTION_KEY in .env / cloud secrets for production.",
                key_file,
            )

    try:
        return Fernet(raw.encode("ascii"))
    except Exception:
        derived = base64.urlsafe_b64encode(hashlib.sha256(raw.encode("utf-8")).digest())
        return Fernet(derived)


def _encrypt_secret(plaintext_json: str) -> str:
    """Encrypt a JSON keypair string using authenticated Fernet encryption."""
    if not plaintext_json:
        return ""
    if plaintext_json.startswith(ENC_PREFIX):
        return plaintext_json
    token = _get_fernet().encrypt(plaintext_json.encode("utf-8")).decode("ascii")
    return f"{ENC_PREFIX}{token}"


def _decrypt_secret(stored_value: Optional[str]) -> Optional[str]:
    """Decrypt a stored secret_key_json value (handles enc:v1: and legacy plaintext JSON)."""
    if not stored_value:
        return None
    val = stored_value.strip()
    if not val:
        return None
    if val.startswith(ENC_PREFIX):
        token = val[len(ENC_PREFIX):]
        try:
            return _get_fernet().decrypt(token.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise SolanaDBError(
                "Failed to decrypt stored private key. Verify WALLET_ENCRYPTION_KEY."
            ) from exc
    if val.startswith("["):
        return val
    raise SolanaDBError("Unrecognized private key storage format.")


def _serialize_keypair(kp: Keypair) -> str:
    """Convert a 64-byte Solders Keypair into a JSON array of integers."""
    return json.dumps(list(bytes(kp)))


def _deserialize_keypair(secret_value: Optional[str]) -> Optional[Keypair]:
    """Rebuild a Solders Keypair object from an encrypted or legacy JSON secret."""
    plaintext = _decrypt_secret(secret_value)
    if not plaintext:
        return None
    try:
        raw_bytes = bytes(json.loads(plaintext))
        return Keypair.from_bytes(raw_bytes)
    except Exception as exc:
        raise SolanaDBError(f"Failed to deserialize Solana keypair: {exc}") from exc


def _get_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    """
    Open a SQLite connection configured for safe concurrency:
    - WAL mode lets reads run alongside writes without blocking.
    - busy_timeout waits up to 10 seconds instead of crashing on brief locks.
    - isolation_level=None gives explicit control over BEGIN IMMEDIATE / COMMIT.
    """
    resolved_db_path = str(db_path) if db_path is not None else (_DB_PATH_OVERRIDE.get() or DB_PATH)
    parent_dir = os.path.dirname(os.path.abspath(resolved_db_path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    conn = sqlite3.connect(
        resolved_db_path,
        timeout=15.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db(db_path: Optional[str] = None) -> None:
    """
    Create or atomically migrate all SQLite tables for the dual-wallet architecture
    and encrypt any legacy plaintext private keys at rest.
    """
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            # Check existing `users` schema for dual-wallet migration
            table_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='users';"
            ).fetchone()

            if not table_exists:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        handle TEXT PRIMARY KEY,
                        pubkey TEXT NOT NULL,
                        secret_key_json TEXT,
                        wallet_type TEXT NOT NULL DEFAULT 'custodial'
                            CHECK(wallet_type IN ('custodial', 'non_custodial')),
                        onboarding_completed INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL,
                        updated_at TEXT
                    );
                    """
                )
            else:
                cols = {
                    row["name"]: row for row in conn.execute("PRAGMA table_info(users);").fetchall()
                }
                needs_rebuild = (
                    "wallet_type" not in cols
                    or "onboarding_completed" not in cols
                    or (cols.get("secret_key_json") and cols["secret_key_json"]["notnull"] == 1)
                )
                if needs_rebuild:
                    conn.execute(
                        """
                        CREATE TABLE users_v2 (
                            handle TEXT PRIMARY KEY,
                            pubkey TEXT NOT NULL,
                            secret_key_json TEXT,
                            wallet_type TEXT NOT NULL DEFAULT 'custodial'
                                CHECK(wallet_type IN ('custodial', 'non_custodial')),
                            onboarding_completed INTEGER NOT NULL DEFAULT 1,
                            created_at TEXT NOT NULL,
                            updated_at TEXT
                        );
                        """
                    )
                    existing_rows = conn.execute("SELECT * FROM users;").fetchall()
                    for r in existing_rows:
                        r_keys = r.keys()
                        raw_secret = r["secret_key_json"] if "secret_key_json" in r_keys else None
                        existing_wtype = r["wallet_type"] if "wallet_type" in r_keys else None
                        if existing_wtype in VALID_WALLET_TYPES:
                            wtype = existing_wtype
                        else:
                            wtype = "custodial" if raw_secret else "non_custodial"

                        enc_secret = None
                        if raw_secret:
                            trimmed = str(raw_secret).strip()
                            enc_secret = (
                                trimmed if trimmed.startswith(ENC_PREFIX) else _encrypt_secret(trimmed)
                            )

                        onboarded = (
                            int(r["onboarding_completed"])
                            if "onboarding_completed" in r_keys and r["onboarding_completed"] is not None
                            else 1
                        )
                        updated_at = (
                            r["updated_at"]
                            if "updated_at" in r_keys and r["updated_at"]
                            else r["created_at"]
                        )
                        conn.execute(
                            """
                            INSERT INTO users_v2 (
                                handle, pubkey, secret_key_json, wallet_type,
                                onboarding_completed, created_at, updated_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?);
                            """,
                            (
                                r["handle"],
                                r["pubkey"],
                                enc_secret,
                                wtype,
                                onboarded,
                                r["created_at"],
                                updated_at,
                            ),
                        )
                    conn.execute("DROP TABLE users;")
                    conn.execute("ALTER TABLE users_v2 RENAME TO users;")
                    logger.info("Migrated `users` table to dual-wallet encrypted schema.")

            # Encrypt any remaining plaintext user secrets in-place
            user_plain_rows = conn.execute(
                "SELECT handle, secret_key_json FROM users WHERE secret_key_json LIKE '[%';"
            ).fetchall()
            for r in user_plain_rows:
                conn.execute(
                    "UPDATE users SET secret_key_json = ? WHERE handle = ?;",
                    (_encrypt_secret(r["secret_key_json"]), r["handle"]),
                )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_onboarding_state (
                    handle TEXT PRIMARY KEY,
                    step TEXT NOT NULL CHECK(step IN ('CHOOSE_MODE', 'AWAITING_EXTERNAL_ADDRESS')),
                    pending_command TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_transactions (
                    id TEXT PRIMARY KEY,
                    sender_handle TEXT NOT NULL,
                    sender_pubkey TEXT NOT NULL,
                    recipient_handle TEXT NOT NULL,
                    recipient_pubkey TEXT NOT NULL,
                    amount_sol REAL NOT NULL CHECK(amount_sol > 0),
                    tx_type TEXT NOT NULL CHECK(tx_type IN ('SEND', 'BOUNTY_LOCK', 'P2P_CONFIRM')),
                    reference_id TEXT NOT NULL DEFAULT '',
                    reference_pubkey TEXT NOT NULL DEFAULT '',
                    unsigned_tx_b64 TEXT NOT NULL,
                    solana_pay_url TEXT NOT NULL,
                    memo TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'AWAITING_SIGNATURE'
                        CHECK(status IN ('AWAITING_SIGNATURE', 'CONFIRMED', 'EXPIRED', 'CANCELLED')),
                    confirmed_tx_sig TEXT,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                );
                """
            )

            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pending_tx_sender_status
                ON pending_transactions(sender_handle, status);
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bounties (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    creator_handle TEXT NOT NULL,
                    winner_handle TEXT,
                    amount_sol REAL NOT NULL CHECK(amount_sol > 0),
                    task_description TEXT NOT NULL,
                    escrow_pubkey TEXT NOT NULL UNIQUE,
                    escrow_secret_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'OPEN'
                        CHECK(status IN ('OPEN', 'PAID', 'CANCELLED')),
                    lock_tx_sig TEXT,
                    release_tx_sig TEXT,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                );
                """
            )

            # Encrypt any legacy plaintext bounty escrow secrets in-place
            bounty_plain_rows = conn.execute(
                "SELECT id, escrow_secret_json FROM bounties WHERE escrow_secret_json LIKE '[%';"
            ).fetchall()
            for r in bounty_plain_rows:
                conn.execute(
                    "UPDATE bounties SET escrow_secret_json = ? WHERE id = ?;",
                    (_encrypt_secret(r["escrow_secret_json"]), r["id"]),
                )

            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_bounties_status
                ON bounties(status);
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS payment_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    buyer_handle TEXT NOT NULL,
                    seller_handle TEXT NOT NULL,
                    amount_sol REAL NOT NULL CHECK(amount_sol > 0),
                    note TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING'
                        CHECK(status IN ('PENDING', 'CONFIRMED', 'CANCELLED')),
                    tx_sig TEXT,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                );
                """
            )

            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_requests_status
                ON payment_requests(status);
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reference TEXT NOT NULL UNIQUE,
                    buyer_handle TEXT NOT NULL,
                    amount_sol REAL NOT NULL CHECK(amount_sol > 0),
                    amount_naira REAL NOT NULL CHECK(amount_naira > 0),
                    status TEXT NOT NULL DEFAULT 'PENDING'
                        CHECK(status IN ('PENDING', 'COMPLETED', 'FAILED')),
                    solana_tx_sig TEXT,
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    merchant_id INTEGER,
                    routing_mode TEXT NOT NULL DEFAULT 'own_paystack',
                    settlement_status TEXT NOT NULL DEFAULT 'NOT_APPLICABLE',
                    settlement_due_at TEXT,
                    settled_at TEXT,
                    payout_reference TEXT
                );
                """
            )

            order_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(orders);").fetchall()
            }
            for col_name, col_def in (
                ("merchant_id", "INTEGER"),
                ("routing_mode", "TEXT NOT NULL DEFAULT 'own_paystack'"),
                ("settlement_status", "TEXT NOT NULL DEFAULT 'NOT_APPLICABLE'"),
                ("settlement_due_at", "TEXT"),
                ("settled_at", "TEXT"),
                ("payout_reference", "TEXT"),
            ):
                if col_name not in order_cols:
                    conn.execute(f"ALTER TABLE orders ADD COLUMN {col_name} {col_def};")

            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_orders_ref
                ON orders(reference);
                """
            )

            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_orders_buyer_status
                ON orders(buyer_handle, status);
                """
            )

            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_orders_merchant_settlement
                ON orders(merchant_id, settlement_status, id DESC);
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_memory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    handle TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    merchant_id INTEGER
                );
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS license_tokens (
                    token_code TEXT PRIMARY KEY,
                    plan_days INTEGER NOT NULL DEFAULT 30,
                    status TEXT NOT NULL DEFAULT 'UNUSED'
                        CHECK(status IN ('UNUSED', 'REDEEMED', 'EXPIRED')),
                    created_at TEXT NOT NULL,
                    redeemed_by_phone TEXT,
                    redeemed_at TEXT
                );
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS merchant_subscriptions (
                    phone_handle TEXT PRIMARY KEY,
                    pasted_wallet_pubkey TEXT NOT NULL,
                    plan_days INTEGER NOT NULL DEFAULT 30,
                    subscription_start TEXT NOT NULL,
                    subscription_end TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    merchant_email TEXT,
                    wallet_type TEXT NOT NULL DEFAULT 'non_custodial'
                );
                """
            )

            for alter_sql in (
                "ALTER TABLE merchant_subscriptions ADD COLUMN merchant_email TEXT;",
                "ALTER TABLE merchant_subscriptions ADD COLUMN wallet_type TEXT NOT NULL DEFAULT 'non_custodial';",
                "ALTER TABLE merchant_subscriptions ADD COLUMN token_code TEXT DEFAULT '';",
            ):
                try:
                    conn.execute(alter_sql)
                except Exception:
                    pass

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS merchant_accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    phone TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    salt TEXT NOT NULL,
                    pasted_wallet_pubkey TEXT DEFAULT '',
                    wallet_type TEXT NOT NULL DEFAULT 'custodial',
                    terms_accepted INTEGER NOT NULL DEFAULT 0,
                    terms_accepted_at TEXT,
                    phone_verified INTEGER NOT NULL DEFAULT 0,
                    password_set INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

            for alter_sql in (
                "ALTER TABLE merchant_accounts ADD COLUMN wallet_type TEXT NOT NULL DEFAULT 'custodial';",
                "ALTER TABLE merchant_accounts ADD COLUMN terms_accepted INTEGER NOT NULL DEFAULT 0;",
                "ALTER TABLE merchant_accounts ADD COLUMN terms_accepted_at TEXT;",
                "ALTER TABLE merchant_accounts ADD COLUMN phone_verified INTEGER NOT NULL DEFAULT 0;",
                "ALTER TABLE merchant_accounts ADD COLUMN saved_custodial_pubkey TEXT;",
                "ALTER TABLE merchant_accounts ADD COLUMN saved_custodial_secret TEXT;",
                "ALTER TABLE merchant_accounts ADD COLUMN google_sub TEXT;",
                "ALTER TABLE merchant_accounts ADD COLUMN auth_provider TEXT NOT NULL DEFAULT 'password';",
                "ALTER TABLE merchant_accounts ADD COLUMN wallet_login_pubkey TEXT DEFAULT '';",
                "ALTER TABLE merchant_accounts ADD COLUMN password_set INTEGER NOT NULL DEFAULT 1;",
            ):
                try:
                    conn.execute(alter_sql)
                except Exception:
                    pass

            conn.execute("CREATE INDEX IF NOT EXISTS idx_merchants_email ON merchant_accounts(email);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_merchants_phone ON merchant_accounts(phone);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_merchants_google_sub ON merchant_accounts(google_sub);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_merchants_wallet_login ON merchant_accounts(wallet_login_pubkey);")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS merchant_sessions (
                    token TEXT PRIMARY KEY,
                    merchant_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    FOREIGN KEY (merchant_id) REFERENCES merchant_accounts(id) ON DELETE CASCADE
                );
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_merchant_sessions_mid ON merchant_sessions(merchant_id);")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS merchant_settings (
                    merchant_id INTEGER PRIMARY KEY,
                    enable_voice_receipts INTEGER NOT NULL DEFAULT 0,
                    elevenlabs_voice_id TEXT NOT NULL DEFAULT 'JBFqnCBsd6RMkjVDRZzb',
                    elevenlabs_api_key_enc TEXT,
                    enable_ai_natural_language INTEGER NOT NULL DEFAULT 1,
                    enable_receipt_ocr INTEGER NOT NULL DEFAULT 1,
                    enable_paystack_sales INTEGER NOT NULL DEFAULT 1,
                    sol_naira_rate REAL NOT NULL DEFAULT 93500.0,
                    paystack_secret_key_enc TEXT,
                    enable_bounties INTEGER NOT NULL DEFAULT 1,
                    enable_p2p_requests INTEGER NOT NULL DEFAULT 1,
                    allow_self_commands INTEGER NOT NULL DEFAULT 1,
                    enable_welcome_drip INTEGER NOT NULL DEFAULT 1,
                    allowed_wallet_modes TEXT NOT NULL DEFAULT 'both',
                    bot_display_name TEXT NOT NULL DEFAULT 'Solabort',
                    has_paystack_account INTEGER NOT NULL DEFAULT 0,
                    payment_routing_mode TEXT NOT NULL DEFAULT 'own_opay_manual',
                    payout_bank_name TEXT NOT NULL DEFAULT '',
                    payout_account_number TEXT NOT NULL DEFAULT '',
                    payout_account_name TEXT NOT NULL DEFAULT '',
                    routing_configured INTEGER NOT NULL DEFAULT 0,
                    options_configured INTEGER NOT NULL DEFAULT 0,
                    playground_tested INTEGER NOT NULL DEFAULT 0,
                    wa_ever_connected INTEGER NOT NULL DEFAULT 0,
                    whatsapp_engine TEXT NOT NULL DEFAULT 'baileys',
                    enable_chrome_notifications INTEGER NOT NULL DEFAULT 1,
                    prefer_chrome_over_whatsapp_sign INTEGER NOT NULL DEFAULT 1,
                    notify_all_incoming_chats INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (merchant_id) REFERENCES merchant_accounts(id) ON DELETE CASCADE
                );
                """
            )

            ms_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(merchant_settings);").fetchall()
            }
            for col_name, col_def in (
                ("has_paystack_account", "INTEGER NOT NULL DEFAULT 0"),
                ("payment_routing_mode", "TEXT NOT NULL DEFAULT 'own_opay_manual'"),
                ("payout_bank_name", "TEXT NOT NULL DEFAULT ''"),
                ("payout_account_number", "TEXT NOT NULL DEFAULT ''"),
                ("payout_account_name", "TEXT NOT NULL DEFAULT ''"),
                ("routing_configured", "INTEGER NOT NULL DEFAULT 0"),
                ("options_configured", "INTEGER NOT NULL DEFAULT 0"),
                ("playground_tested", "INTEGER NOT NULL DEFAULT 0"),
                ("wa_ever_connected", "INTEGER NOT NULL DEFAULT 0"),
                ("whatsapp_engine", "TEXT NOT NULL DEFAULT 'baileys'"),
                ("base_usd_ngn_rate", "REAL NOT NULL DEFAULT 1600.0"),
                ("merchant_profit_margin_naira", "REAL NOT NULL DEFAULT 50.0"),
                ("min_negotiation_margin_naira", "REAL NOT NULL DEFAULT 20.0"),
                ("enable_chrome_notifications", "INTEGER NOT NULL DEFAULT 1"),
                ("prefer_chrome_over_whatsapp_sign", "INTEGER NOT NULL DEFAULT 1"),
                ("notify_all_incoming_chats", "INTEGER NOT NULL DEFAULT 0"),
                ("negotiation_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ):
                if col_name not in ms_cols:
                    conn.execute(f"ALTER TABLE merchant_settings ADD COLUMN {col_name} {col_def};")
            conn.execute(
                "UPDATE merchant_settings SET has_paystack_account = 1 "
                "WHERE paystack_secret_key_enc IS NOT NULL AND has_paystack_account = 0;"
            )
            conn.execute(
                "UPDATE merchant_settings SET payment_routing_mode = 'own_paystack' "
                "WHERE paystack_secret_key_enc IS NOT NULL AND payment_routing_mode = 'own_opay_manual';"
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS whatsapp_sessions (
                    merchant_id INTEGER PRIMARY KEY,
                    session_key TEXT UNIQUE NOT NULL,
                    profile_dir TEXT NOT NULL,
                    state_file TEXT NOT NULL,
                    qr_file TEXT NOT NULL,
                    bound_phone TEXT NOT NULL,
                    connected_phone TEXT NOT NULL DEFAULT '',
                    bound_email TEXT NOT NULL,
                    bound_wallet TEXT NOT NULL DEFAULT '',
                    wallet_type TEXT NOT NULL DEFAULT 'non_custodial',
                    status TEXT NOT NULL DEFAULT 'STOPPED',
                    pid INTEGER,
                    last_error TEXT,
                    connected_at TEXT,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (merchant_id) REFERENCES merchant_accounts(id) ON DELETE CASCADE
                );
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS commerce_conversation_state (
                    handle TEXT NOT NULL,
                    merchant_id INTEGER NOT NULL DEFAULT 0,
                    state TEXT NOT NULL DEFAULT 'IDLE',
                    amount_sol REAL,
                    quoted_naira REAL,
                    floor_naira REAL,
                    effective_rate REAL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (handle, merchant_id)
                );
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS wallet_change_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    merchant_id INTEGER NOT NULL,
                    old_wallet TEXT,
                    new_wallet TEXT NOT NULL,
                    old_wallet_type TEXT,
                    new_wallet_type TEXT NOT NULL,
                    changed_at TEXT NOT NULL,
                    FOREIGN KEY (merchant_id) REFERENCES merchant_accounts(id) ON DELETE CASCADE
                );
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_wallet_change_mid ON wallet_change_log(merchant_id, id DESC);")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pollar_users (
                    id TEXT PRIMARY KEY,
                    whatsapp_number TEXT UNIQUE NOT NULL,
                    pollar_user_id TEXT,
                    solana_address TEXT NOT NULL,
                    wallet_type TEXT NOT NULL
                        CHECK(wallet_type IN ('pollar_managed', 'external', 'custodial', 'non_custodial')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pollar_transactions (
                    id TEXT PRIMARY KEY,
                    sender_phone TEXT NOT NULL,
                    recipient_phone TEXT,
                    recipient_address TEXT,
                    amount REAL NOT NULL CHECK(amount > 0),
                    token TEXT NOT NULL DEFAULT 'SOL'
                        CHECK(token IN ('SOL', 'USDC')),
                    tx_type TEXT NOT NULL DEFAULT 'SEND',
                    reference_id TEXT,
                    memo TEXT,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending', 'confirmed', 'failed')),
                    tx_signature TEXT,
                    confirmed_at TEXT,
                    notified_at TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pollar_tx_unnotified
                ON pollar_transactions(status, notified_at, confirmed_at);
                """
            )

            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_chat_memory_handle
                ON chat_memory(handle, id DESC);
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS password_reset_codes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    merchant_id INTEGER NOT NULL,
                    code_hash TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    used_at TEXT,
                    failed_attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (merchant_id) REFERENCES merchant_accounts(id) ON DELETE CASCADE
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_pw_reset_mid ON password_reset_codes(merchant_id, id DESC);"
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS phone_verification_codes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    phone TEXT NOT NULL,
                    code_hash TEXT NOT NULL,
                    verified_token TEXT,
                    verified_at TEXT,
                    expires_at TEXT NOT NULL,
                    failed_attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_phone_otp_phone ON phone_verification_codes(phone, id DESC);"
            )
            for otp_tbl in ("password_reset_codes", "phone_verification_codes"):
                otp_cols = {
                    r["name"] for r in conn.execute(f"PRAGMA table_info({otp_tbl});").fetchall()
                }
                if "failed_attempts" not in otp_cols:
                    conn.execute(
                        f"ALTER TABLE {otp_tbl} ADD COLUMN failed_attempts INTEGER NOT NULL DEFAULT 0;"
                    )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS fulfillment_locks (
                    lock_key TEXT PRIMARY KEY,
                    acquired_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS system_kv (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS push_subscriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    merchant_id INTEGER NOT NULL,
                    endpoint TEXT NOT NULL UNIQUE,
                    p256dh TEXT NOT NULL,
                    auth TEXT NOT NULL,
                    user_agent TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_push_subs_merchant ON push_subscriptions(merchant_id);"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sell_orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reference TEXT NOT NULL UNIQUE,
                    merchant_id INTEGER,
                    seller_handle TEXT NOT NULL,
                    seller_pubkey TEXT NOT NULL DEFAULT '',
                    amount_sol REAL NOT NULL CHECK(amount_sol > 0),
                    rate_naira REAL NOT NULL,
                    amount_naira REAL NOT NULL,
                    bank_code TEXT NOT NULL DEFAULT '',
                    bank_name TEXT NOT NULL DEFAULT '',
                    account_number TEXT NOT NULL DEFAULT '',
                    account_name TEXT NOT NULL DEFAULT '',
                    payout_mode TEXT NOT NULL DEFAULT 'manual_merchant',
                    payout_reference TEXT NOT NULL DEFAULT '',
                    sol_tx_sig TEXT NOT NULL DEFAULT '',
                    pending_tx_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'AWAITING_SOL',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sell_orders_merchant ON sell_orders(merchant_id, id DESC);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sell_orders_seller ON sell_orders(seller_handle, id DESC);"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS swap_orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reference TEXT NOT NULL UNIQUE,
                    merchant_id INTEGER,
                    user_handle TEXT NOT NULL,
                    user_pubkey TEXT NOT NULL DEFAULT '',
                    from_token TEXT NOT NULL,
                    to_token TEXT NOT NULL,
                    in_amount REAL NOT NULL CHECK(in_amount > 0),
                    out_amount REAL NOT NULL,
                    rate REAL NOT NULL,
                    route_label TEXT NOT NULL DEFAULT '',
                    cluster TEXT NOT NULL DEFAULT 'devnet',
                    mode TEXT NOT NULL DEFAULT 'devnet_simulated',
                    tx_sig TEXT NOT NULL DEFAULT '',
                    pending_tx_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'COMPLETED',
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_swap_orders_merchant ON swap_orders(merchant_id, id DESC);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_swap_orders_user ON swap_orders(user_handle, id DESC);"
            )

            for tbl_name, col_name, col_def in (
                ("license_tokens", "payment_reference", "TEXT"),
                ("license_tokens", "payment_verified", "INTEGER NOT NULL DEFAULT 1"),
                ("bounties", "merchant_id", "INTEGER"),
                ("payment_requests", "merchant_id", "INTEGER"),
                ("pollar_transactions", "merchant_id", "INTEGER"),
                ("merchant_settings", "greeting_mode", "TEXT NOT NULL DEFAULT 'smart_welcome'"),
                ("merchant_settings", "ignored_contacts", "TEXT NOT NULL DEFAULT ''"),
                ("merchant_settings", "enable_chrome_notifications", "INTEGER NOT NULL DEFAULT 1"),
                ("merchant_settings", "prefer_chrome_over_whatsapp_sign", "INTEGER NOT NULL DEFAULT 1"),
                ("chat_memory", "merchant_id", "INTEGER"),
                ("whatsapp_sessions", "connected_phone", "TEXT NOT NULL DEFAULT ''"),
            ):
                existing_cols = {
                    r["name"] for r in conn.execute(f"PRAGMA table_info({tbl_name});").fetchall()
                }
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE {tbl_name} ADD COLUMN {col_name} {col_def};")

            conn.execute("COMMIT;")
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(f"Database initialization failed: {exc}") from exc
        finally:
            if conn:
                conn.close()


def _row_to_user_dict(row: sqlite3.Row, is_new: bool = False) -> Dict[str, Any]:
    """Hydrate a users table row into a clean dictionary with optional custodial Keypair."""
    wtype = row["wallet_type"] if row["wallet_type"] in VALID_WALLET_TYPES else "custodial"
    kp = _deserialize_keypair(row["secret_key_json"]) if wtype == "custodial" else None
    return {
        "handle": row["handle"],
        "pubkey": row["pubkey"],
        "wallet_type": wtype,
        "keypair": kp,
        "onboarding_completed": bool(row["onboarding_completed"]),
        "is_new": is_new,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _wallet_table_handle(handle: str) -> str:
    """Ensure WhatsApp `users` table handle carries a leading '@' consistently."""
    norm = _normalize_handle(handle)
    return norm if norm.startswith("@") else f"@{norm}"


def get_user(handle: str, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch an existing user wallet record without auto-creating one."""
    norm_handle = _normalize_handle(handle)
    alt_handle = norm_handle[1:] if norm_handle.startswith("@") else f"@{norm_handle}"
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            row = conn.execute(
                """
                SELECT handle, pubkey, secret_key_json, wallet_type,
                       onboarding_completed, created_at, updated_at
                FROM users
                WHERE handle = ?;
                """,
                (norm_handle,),
            ).fetchone()
            if row is None and alt_handle != norm_handle:
                row = conn.execute(
                    """
                    SELECT handle, pubkey, secret_key_json, wallet_type,
                           onboarding_completed, created_at, updated_at
                    FROM users
                    WHERE handle = ?;
                    """,
                    (alt_handle,),
                ).fetchone()
            if row is None:
                return None
            return _row_to_user_dict(row, is_new=False)
        except Exception as exc:
            raise SolanaDBError(f"Failed to fetch user '{norm_handle}': {exc}") from exc
        finally:
            if conn:
                conn.close()


def create_custodial_user(
    handle: str,
    overwrite: bool = False,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Create (or switch to / restore) an Option A Custodial wallet with Fernet-encrypted private key in SQLite.
    When switching back from Non-Custodial without `overwrite=True`, restores the merchant's previously saved
    custodial keypair instead of silently replacing it with a brand-new address.
    """
    norm_handle = _normalize_handle(handle)
    bare_phone = norm_handle.lstrip("@").strip()
    phone_candidates = tuple(
        {bare_phone, f"+{bare_phone.lstrip('+')}", bare_phone.lstrip("+")}
    )
    placeholders = ",".join("?" for _ in phone_candidates)

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            row = conn.execute(
                """
                SELECT handle, pubkey, secret_key_json, wallet_type,
                       onboarding_completed, created_at, updated_at
                FROM users
                WHERE handle = ?;
                """,
                (norm_handle,),
            ).fetchone()

            if row is not None and not overwrite and row["wallet_type"] == "custodial" and row["secret_key_json"]:
                conn.execute(
                    f"""
                    UPDATE merchant_accounts
                    SET saved_custodial_pubkey = COALESCE(NULLIF(saved_custodial_pubkey, ''), ?),
                        saved_custodial_secret = COALESCE(NULLIF(saved_custodial_secret, ''), ?)
                    WHERE phone IN ({placeholders});
                    """,
                    (row["pubkey"], row["secret_key_json"], *phone_candidates),
                )
                conn.execute("DELETE FROM user_onboarding_state WHERE handle = ?;", (norm_handle,))
                conn.execute("COMMIT;")
                return _row_to_user_dict(row, is_new=False)

            now_iso = _utc_now_iso()
            created_at = row["created_at"] if row is not None else now_iso

            if not overwrite:
                saved_row = conn.execute(
                    f"""
                    SELECT saved_custodial_pubkey, saved_custodial_secret
                    FROM merchant_accounts
                    WHERE phone IN ({placeholders})
                      AND saved_custodial_pubkey IS NOT NULL AND TRIM(saved_custodial_pubkey) != ''
                      AND saved_custodial_secret IS NOT NULL AND TRIM(saved_custodial_secret) != ''
                    LIMIT 1;
                    """,
                    phone_candidates,
                ).fetchone()
                if saved_row is not None:
                    restored_pub = str(saved_row["saved_custodial_pubkey"]).strip()
                    restored_sec = str(saved_row["saved_custodial_secret"]).strip()
                    restored_kp = _deserialize_keypair(_decrypt_secret(restored_sec))
                    conn.execute(
                        """
                        INSERT INTO users (
                            handle, pubkey, secret_key_json, wallet_type,
                            onboarding_completed, created_at, updated_at
                        )
                        VALUES (?, ?, ?, 'custodial', 1, ?, ?)
                        ON CONFLICT(handle) DO UPDATE SET
                            pubkey = excluded.pubkey,
                            secret_key_json = excluded.secret_key_json,
                            wallet_type = 'custodial',
                            onboarding_completed = 1,
                            updated_at = excluded.updated_at;
                        """,
                        (norm_handle, restored_pub, restored_sec, created_at, now_iso),
                    )
                    conn.execute("DELETE FROM user_onboarding_state WHERE handle = ?;", (norm_handle,))
                    conn.execute("COMMIT;")
                    return {
                        "handle": norm_handle,
                        "pubkey": restored_pub,
                        "wallet_type": "custodial",
                        "keypair": restored_kp,
                        "onboarding_completed": True,
                        "is_new": False,
                        "created_at": created_at,
                        "updated_at": now_iso,
                    }

            new_kp = Keypair()
            pubkey_str = str(new_kp.pubkey())
            enc_secret = _encrypt_secret(_serialize_keypair(new_kp))

            conn.execute(
                """
                INSERT INTO users (
                    handle, pubkey, secret_key_json, wallet_type,
                    onboarding_completed, created_at, updated_at
                )
                VALUES (?, ?, ?, 'custodial', 1, ?, ?)
                ON CONFLICT(handle) DO UPDATE SET
                    pubkey = excluded.pubkey,
                    secret_key_json = excluded.secret_key_json,
                    wallet_type = 'custodial',
                    onboarding_completed = 1,
                    updated_at = excluded.updated_at;
                """,
                (norm_handle, pubkey_str, enc_secret, created_at, now_iso),
            )
            conn.execute(
                f"""
                UPDATE merchant_accounts
                SET saved_custodial_pubkey = ?, saved_custodial_secret = ?
                WHERE phone IN ({placeholders});
                """,
                (pubkey_str, enc_secret, *phone_candidates),
            )
            conn.execute("DELETE FROM user_onboarding_state WHERE handle = ?;", (norm_handle,))
            conn.execute("COMMIT;")

            return {
                "handle": norm_handle,
                "pubkey": pubkey_str,
                "wallet_type": "custodial",
                "keypair": new_kp,
                "onboarding_completed": True,
                "is_new": True,
                "created_at": created_at,
                "updated_at": now_iso,
            }
        except SolanaDBError:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(
                f"Failed to create custodial wallet for '{norm_handle}': {exc}"
            ) from exc
        finally:
            if conn:
                conn.close()


def link_non_custodial_wallet(
    handle: str,
    pubkey: str,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Bind (or switch to) an Option B Non-Custodial external Solana public address.
    Explicitly clears any stored secret_key_json so no private key is held for this user.
    """
    norm_handle = _normalize_handle(handle)
    cleaned_pubkey = (pubkey or "").strip()
    try:
        validated_pk = Pubkey.from_string(cleaned_pubkey)
        cleaned_pubkey = str(validated_pk)
    except Exception as exc:
        raise SolanaDBError(f"Invalid Solana public wallet address: '{cleaned_pubkey}'") from exc

    now_iso = _utc_now_iso()

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            existing = conn.execute(
                "SELECT created_at FROM users WHERE handle = ?;",
                (norm_handle,),
            ).fetchone()
            created_at = existing["created_at"] if existing else now_iso

            conn.execute(
                """
                INSERT INTO users (
                    handle, pubkey, secret_key_json, wallet_type,
                    onboarding_completed, created_at, updated_at
                )
                VALUES (?, ?, NULL, 'non_custodial', 1, ?, ?)
                ON CONFLICT(handle) DO UPDATE SET
                    pubkey = excluded.pubkey,
                    secret_key_json = NULL,
                    wallet_type = 'non_custodial',
                    onboarding_completed = 1,
                    updated_at = excluded.updated_at;
                """,
                (norm_handle, cleaned_pubkey, created_at, now_iso),
            )
            conn.execute("DELETE FROM user_onboarding_state WHERE handle = ?;", (norm_handle,))
            conn.execute("COMMIT;")

            return {
                "handle": norm_handle,
                "pubkey": cleaned_pubkey,
                "wallet_type": "non_custodial",
                "keypair": None,
                "onboarding_completed": True,
                "is_new": existing is None,
                "created_at": created_at,
                "updated_at": now_iso,
            }
        except SolanaDBError:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(
                f"Failed to link non-custodial wallet for '{norm_handle}': {exc}"
            ) from exc
        finally:
            if conn:
                conn.close()


def get_or_create_user(handle: str, db_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Fetch an existing user's wallet (custodial OR non-custodial) by WhatsApp handle,
    or generate and save a brand-new encrypted Custodial Keypair if they do not exist.
    """
    existing = get_user(handle, db_path=db_path)
    if existing is not None:
        return existing
    return create_custodial_user(handle, overwrite=False, db_path=db_path)


def _acquire_lock(conn: sqlite3.Connection, lock_key: str, ttl_seconds: int = 300) -> bool:
    """Acquire a short-lived DB mutex inside an active BEGIN IMMEDIATE transaction."""
    now_dt = datetime.now(timezone.utc)
    cutoff_iso = (now_dt - timedelta(seconds=max(10, int(ttl_seconds)))).isoformat()
    conn.execute(
        "DELETE FROM fulfillment_locks WHERE lock_key = ? AND acquired_at < ?;",
        (lock_key, cutoff_iso),
    )
    cur = conn.execute(
        "INSERT OR IGNORE INTO fulfillment_locks (lock_key, acquired_at) VALUES (?, ?);",
        (lock_key, now_dt.isoformat()),
    )
    return cur.rowcount == 1


def create_bounty(
    creator_handle: str,
    amount_sol: float,
    task_description: str,
    escrow_kp: Optional[Keypair] = None,
    lock_tx_sig: Optional[str] = None,
    merchant_id: Optional[int] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Record a new group bounty backed by a dedicated escrow Keypair (encrypted at rest).
    """
    norm_creator = _normalize_handle(creator_handle)
    clean_task = (task_description or "").strip()

    if not clean_task:
        raise SolanaDBError("Bounty task description cannot be empty.")
    if amount_sol <= 0:
        raise SolanaDBError("Bounty amount must be greater than 0 SOL.")

    active_escrow_kp = escrow_kp if escrow_kp is not None else Keypair()
    escrow_pubkey = str(active_escrow_kp.pubkey())
    escrow_secret_enc = _encrypt_secret(_serialize_keypair(active_escrow_kp))
    eff_merchant_id = int(merchant_id) if merchant_id is not None else None
    created_at = _utc_now_iso()

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            cursor = conn.execute(
                """
                INSERT INTO bounties (
                    creator_handle,
                    winner_handle,
                    amount_sol,
                    task_description,
                    escrow_pubkey,
                    escrow_secret_json,
                    status,
                    lock_tx_sig,
                    release_tx_sig,
                    created_at,
                    resolved_at,
                    merchant_id
                )
                VALUES (?, NULL, ?, ?, ?, ?, 'OPEN', ?, NULL, ?, NULL, ?);
                """,
                (
                    norm_creator,
                    float(amount_sol),
                    clean_task,
                    escrow_pubkey,
                    escrow_secret_enc,
                    lock_tx_sig,
                    created_at,
                    eff_merchant_id,
                ),
            )
            bounty_id = cursor.lastrowid
            conn.execute("COMMIT;")

            return {
                "id": bounty_id,
                "creator_handle": norm_creator,
                "winner_handle": None,
                "amount_sol": float(amount_sol),
                "task_description": clean_task,
                "escrow_pubkey": escrow_pubkey,
                "escrow_keypair": active_escrow_kp,
                "status": "OPEN",
                "lock_tx_sig": lock_tx_sig,
                "release_tx_sig": None,
                "created_at": created_at,
                "resolved_at": None,
                "merchant_id": eff_merchant_id,
            }
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(f"Failed to create bounty: {exc}") from exc
        finally:
            if conn:
                conn.close()


def _row_to_bounty_dict(row: sqlite3.Row) -> Dict[str, Any]:
    """Convert a SQLite bounty row into a dictionary with a hydrated Keypair."""
    keys = row.keys()
    return {
        "id": row["id"],
        "creator_handle": row["creator_handle"],
        "winner_handle": row["winner_handle"],
        "amount_sol": row["amount_sol"],
        "task_description": row["task_description"],
        "escrow_pubkey": row["escrow_pubkey"],
        "escrow_keypair": _deserialize_keypair(row["escrow_secret_json"]),
        "status": row["status"],
        "lock_tx_sig": row["lock_tx_sig"],
        "release_tx_sig": row["release_tx_sig"],
        "created_at": row["created_at"],
        "resolved_at": row["resolved_at"],
        "merchant_id": row["merchant_id"] if "merchant_id" in keys else None,
    }


def set_onboarding_state(
    handle: str,
    step: str,
    pending_command: str = "",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Persist or update a new user's interactive wallet-onboarding state."""
    norm_handle = _normalize_handle(handle)
    if step not in ("CHOOSE_MODE", "AWAITING_EXTERNAL_ADDRESS"):
        raise SolanaDBError(f"Invalid onboarding step: {step}")
    now_iso = _utc_now_iso()

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO user_onboarding_state (handle, step, pending_command, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(handle) DO UPDATE SET
                    step = excluded.step,
                    pending_command = CASE
                        WHEN excluded.pending_command != '' THEN excluded.pending_command
                        ELSE user_onboarding_state.pending_command
                    END,
                    updated_at = excluded.updated_at;
                """,
                (norm_handle, step, (pending_command or "").strip(), now_iso),
            )
            conn.execute("COMMIT;")
            return {
                "handle": norm_handle,
                "step": step,
                "pending_command": (pending_command or "").strip(),
                "updated_at": now_iso,
            }
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(f"Failed to set onboarding state: {exc}") from exc
        finally:
            if conn:
                conn.close()


def get_onboarding_state(handle: str, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Retrieve a user's active onboarding state, or None."""
    norm_handle = _normalize_handle(handle)
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            row = conn.execute(
                """
                SELECT handle, step, pending_command, updated_at
                FROM user_onboarding_state
                WHERE handle = ?;
                """,
                (norm_handle,),
            ).fetchone()
            if not row:
                return None
            return {
                "handle": row["handle"],
                "step": row["step"],
                "pending_command": row["pending_command"],
                "updated_at": row["updated_at"],
            }
        except Exception as exc:
            raise SolanaDBError(f"Failed to get onboarding state: {exc}") from exc
        finally:
            if conn:
                conn.close()


def clear_onboarding_state(handle: str, db_path: Optional[str] = None) -> None:
    """Clear any pending onboarding state for a handle."""
    norm_handle = _normalize_handle(handle)
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("DELETE FROM user_onboarding_state WHERE handle = ?;", (norm_handle,))
            conn.execute("COMMIT;")
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            logger.warning("Failed to clear onboarding state for %s: %s", norm_handle, exc)
        finally:
            if conn:
                conn.close()


def _row_to_pending_tx_dict(row: sqlite3.Row) -> Dict[str, Any]:
    """Convert a pending_transactions SQLite row into a structured dict."""
    meta = {}
    try:
        meta = json.loads(row["metadata_json"] or "{}")
    except Exception:
        meta = {}
    return {
        "id": row["id"],
        "sender_handle": row["sender_handle"],
        "sender_pubkey": row["sender_pubkey"],
        "recipient_handle": row["recipient_handle"],
        "recipient_pubkey": row["recipient_pubkey"],
        "amount_sol": float(row["amount_sol"]),
        "tx_type": row["tx_type"],
        "reference_id": row["reference_id"],
        "reference_pubkey": row["reference_pubkey"],
        "unsigned_tx_b64": row["unsigned_tx_b64"],
        "solana_pay_url": row["solana_pay_url"],
        "memo": row["memo"],
        "metadata": meta,
        "status": row["status"],
        "confirmed_tx_sig": row["confirmed_tx_sig"],
        "created_at": row["created_at"],
        "resolved_at": row["resolved_at"],
    }


def create_pending_transaction(
    sender_handle: str,
    sender_pubkey: str,
    recipient_handle: str,
    recipient_pubkey: str,
    amount_sol: float,
    tx_type: str,
    unsigned_tx_b64: str,
    solana_pay_url: str,
    reference_id: str = "",
    reference_pubkey: str = "",
    memo: str = "",
    metadata: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Persist an unsigned non-custodial transaction awaiting external user signature."""
    norm_sender = _normalize_handle(sender_handle)
    norm_recip = _normalize_handle(recipient_handle)
    if tx_type not in ("SEND", "BOUNTY_LOCK", "P2P_CONFIRM"):
        raise SolanaDBError(f"Unsupported pending tx_type: {tx_type}")
    if amount_sol <= 0:
        raise SolanaDBError("amount_sol must be greater than 0.")

    tx_id = f"tx_{uuid.uuid4().hex[:8]}"
    now_iso = _utc_now_iso()
    meta_json = json.dumps(metadata or {})

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO pending_transactions (
                    id, sender_handle, sender_pubkey, recipient_handle, recipient_pubkey,
                    amount_sol, tx_type, reference_id, reference_pubkey,
                    unsigned_tx_b64, solana_pay_url, memo, metadata_json,
                    status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'AWAITING_SIGNATURE', ?);
                """,
                (
                    tx_id,
                    norm_sender,
                    sender_pubkey,
                    norm_recip,
                    recipient_pubkey,
                    float(amount_sol),
                    tx_type,
                    str(reference_id or ""),
                    str(reference_pubkey or ""),
                    unsigned_tx_b64,
                    solana_pay_url,
                    str(memo or ""),
                    meta_json,
                    now_iso,
                ),
            )
            conn.execute("COMMIT;")
            return {
                "id": tx_id,
                "sender_handle": norm_sender,
                "sender_pubkey": sender_pubkey,
                "recipient_handle": norm_recip,
                "recipient_pubkey": recipient_pubkey,
                "amount_sol": float(amount_sol),
                "tx_type": tx_type,
                "reference_id": str(reference_id or ""),
                "reference_pubkey": str(reference_pubkey or ""),
                "unsigned_tx_b64": unsigned_tx_b64,
                "solana_pay_url": solana_pay_url,
                "memo": str(memo or ""),
                "metadata": metadata or {},
                "status": "AWAITING_SIGNATURE",
                "confirmed_tx_sig": None,
                "created_at": now_iso,
                "resolved_at": None,
            }
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(f"Failed to create pending transaction: {exc}") from exc
        finally:
            if conn:
                conn.close()


def get_pending_transaction(tx_id: str, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch a pending non-custodial transaction by ID."""
    clean_id = (tx_id or "").strip().lower()
    if not clean_id:
        return None
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            row = conn.execute(
                "SELECT * FROM pending_transactions WHERE id = ?;",
                (clean_id,),
            ).fetchone()
            return _row_to_pending_tx_dict(row) if row else None
        finally:
            if conn:
                conn.close()


def get_latest_pending_transaction(
    sender_handle: str,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch the most recent AWAITING_SIGNATURE transaction for a sender."""
    norm_sender = _normalize_handle(sender_handle)
    alt_sender = _wallet_table_handle(norm_sender)
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            row = conn.execute(
                """
                SELECT * FROM pending_transactions
                WHERE sender_handle IN (?, ?) AND status = 'AWAITING_SIGNATURE'
                ORDER BY rowid DESC
                LIMIT 1;
                """,
                (norm_sender, alt_sender),
            ).fetchone()
            return _row_to_pending_tx_dict(row) if row else None
        finally:
            if conn:
                conn.close()


def mark_pending_transaction_confirmed(
    tx_id: str,
    tx_sig: str,
    db_path: Optional[str] = None,
) -> bool:
    """Atomically transition an AWAITING_SIGNATURE transaction to CONFIRMED."""
    clean_id = (tx_id or "").strip().lower()
    clean_sig = (tx_sig or "").strip()
    if not clean_id or not clean_sig:
        return False
    resolved_at = _utc_now_iso()

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            dup = conn.execute(
                "SELECT id FROM pending_transactions WHERE confirmed_tx_sig = ? AND id != ?;",
                (clean_sig, clean_id),
            ).fetchone()
            if dup is not None:
                raise SolanaDBError(
                    f"Transaction signature '{clean_sig[:12]}...' was already used to confirm transaction '{dup['id']}'."
                )
            cur = conn.execute(
                """
                UPDATE pending_transactions
                SET status = 'CONFIRMED',
                    confirmed_tx_sig = ?,
                    resolved_at = ?
                WHERE id = ? AND status = 'AWAITING_SIGNATURE';
                """,
                (clean_sig, resolved_at, clean_id),
            )
            updated = cur.rowcount > 0
            conn.execute("COMMIT;")
            return updated
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(f"Failed to confirm pending tx '{clean_id}': {exc}") from exc
        finally:
            if conn:
                conn.close()


def cancel_pending_transaction(
    tx_id: str,
    sender_handle: str,
    db_path: Optional[str] = None,
) -> bool:
    """Cancel an AWAITING_SIGNATURE pending transaction owned by sender_handle."""
    clean_id = (tx_id or "").strip().lower()
    norm_sender = _normalize_handle(sender_handle)
    resolved_at = _utc_now_iso()

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.execute(
                """
                UPDATE pending_transactions
                SET status = 'CANCELLED',
                    resolved_at = ?
                WHERE id = ? AND sender_handle = ? AND status = 'AWAITING_SIGNATURE';
                """,
                (resolved_at, clean_id, norm_sender),
            )
            updated = cur.rowcount > 0
            conn.execute("COMMIT;")
            return updated
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(f"Failed to cancel pending tx '{clean_id}': {exc}") from exc
        finally:
            if conn:
                conn.close()


def get_bounty(bounty_id: int, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Fetch a single bounty by its numeric ID.
    Returns None if no bounty exists with that ID.
    """
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            row = conn.execute(
                """
                SELECT id, creator_handle, winner_handle, amount_sol,
                       task_description, escrow_pubkey, escrow_secret_json,
                       status, lock_tx_sig, release_tx_sig, created_at, resolved_at
                FROM bounties
                WHERE id = ?;
                """,
                (int(bounty_id),),
            ).fetchone()

            if row is None:
                return None
            return _row_to_bounty_dict(row)
        except Exception as exc:
            raise SolanaDBError(f"Failed to fetch bounty #{bounty_id}: {exc}") from exc
        finally:
            if conn:
                conn.close()


def claim_bounty_for_release(
    bounty_id: int,
    creator_handle: str,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Atomically lock an OPEN bounty before sweeping escrow on-chain."""
    norm_creator = _normalize_handle(creator_handle)
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                """
                SELECT id, creator_handle, winner_handle, amount_sol,
                       task_description, escrow_pubkey, escrow_secret_json,
                       status, lock_tx_sig, release_tx_sig, created_at, resolved_at, merchant_id
                FROM bounties
                WHERE id = ?;
                """,
                (int(bounty_id),),
            ).fetchone()
            if row is None or row["status"] != "OPEN" or row["creator_handle"] != norm_creator:
                conn.execute("COMMIT;")
                return None
            if not _acquire_lock(conn, f"bounty:{int(bounty_id)}"):
                conn.execute("COMMIT;")
                return None
            conn.execute("COMMIT;")
            return _row_to_bounty_dict(row)
        except Exception:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise
        finally:
            if conn:
                conn.close()


def release_bounty_claim(bounty_id: int, db_path: Optional[str] = None) -> None:
    """Release an in-flight bounty payout lock if on-chain sweep fails."""
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("DELETE FROM fulfillment_locks WHERE lock_key = ?;", (f"bounty:{int(bounty_id)}",))
            conn.execute("COMMIT;")
        finally:
            if conn:
                conn.close()


def resolve_bounty(
    bounty_id: int,
    winner_handle: str,
    release_tx_sig: Optional[str] = None,
    status: str = "PAID",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Atomically transition an OPEN bounty to PAID (or CANCELLED).
    Enforces that only an OPEN bounty can be resolved so funds cannot be
    released twice by duplicate messages.

    Returns:
        dict representing the updated bounty record.
    """
    target_status = status.strip().upper()
    if target_status not in ("PAID", "CANCELLED"):
        raise SolanaDBError(f"Invalid resolution status '{status}'. Use 'PAID' or 'CANCELLED'.")

    norm_winner = _normalize_handle(winner_handle)
    resolved_at = _utc_now_iso()

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            row = conn.execute(
                """
                SELECT id, creator_handle, winner_handle, amount_sol,
                       task_description, escrow_pubkey, escrow_secret_json,
                       status, lock_tx_sig, release_tx_sig, created_at, resolved_at, merchant_id
                FROM bounties
                WHERE id = ?;
                """,
                (int(bounty_id),),
            ).fetchone()

            if row is None:
                raise SolanaDBError(f"Bounty #{bounty_id} does not exist.")

            if row["status"] != "OPEN":
                raise SolanaDBError(
                    f"Bounty #{bounty_id} cannot be resolved because its status is '{row['status']}'."
                )

            conn.execute(
                """
                UPDATE bounties
                SET status = ?,
                    winner_handle = ?,
                    release_tx_sig = ?,
                    resolved_at = ?
                WHERE id = ? AND status = 'OPEN';
                """,
                (target_status, norm_winner, release_tx_sig, resolved_at, int(bounty_id)),
            )
            conn.execute("DELETE FROM fulfillment_locks WHERE lock_key = ?;", (f"bounty:{int(bounty_id)}",))

            updated_row = conn.execute(
                """
                SELECT id, creator_handle, winner_handle, amount_sol,
                       task_description, escrow_pubkey, escrow_secret_json,
                       status, lock_tx_sig, release_tx_sig, created_at, resolved_at, merchant_id
                FROM bounties
                WHERE id = ?;
                """,
                (int(bounty_id),),
            ).fetchone()

            conn.execute("COMMIT;")
            return _row_to_bounty_dict(updated_row)
        except SolanaDBError:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(f"Failed to resolve bounty #{bounty_id}: {exc}") from exc
        finally:
            if conn:
                conn.close()


def list_open_bounties(merchant_id: Optional[int] = None, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return currently OPEN bounties ordered oldest-first, optionally scoped to one merchant."""
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            if merchant_id is not None:
                rows = conn.execute(
                    """
                    SELECT id, creator_handle, winner_handle, amount_sol,
                           task_description, escrow_pubkey, escrow_secret_json,
                           status, lock_tx_sig, release_tx_sig, created_at, resolved_at, merchant_id
                    FROM bounties
                    WHERE status = 'OPEN' AND merchant_id = ?
                    ORDER BY id ASC;
                    """,
                    (int(merchant_id),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, creator_handle, winner_handle, amount_sol,
                           task_description, escrow_pubkey, escrow_secret_json,
                           status, lock_tx_sig, release_tx_sig, created_at, resolved_at, merchant_id
                    FROM bounties
                    WHERE status = 'OPEN'
                    ORDER BY id ASC;
                    """
                ).fetchall()

            return [_row_to_bounty_dict(row) for row in rows]
        except Exception as exc:
            raise SolanaDBError(f"Failed to list open bounties: {exc}") from exc
        finally:
            if conn:
                conn.close()


def _row_to_request_dict(row: sqlite3.Row) -> Dict[str, Any]:
    """Convert a database row into a structured payment request dictionary."""
    keys = row.keys()
    return {
        "id": int(row["id"]),
        "buyer_handle": str(row["buyer_handle"]),
        "seller_handle": str(row["seller_handle"]),
        "amount_sol": float(row["amount_sol"]),
        "note": str(row["note"] or ""),
        "status": str(row["status"]),
        "tx_sig": row["tx_sig"],
        "created_at": str(row["created_at"]),
        "resolved_at": row["resolved_at"],
        "merchant_id": row["merchant_id"] if "merchant_id" in keys else None,
    }


def create_payment_request(
    buyer_handle: str,
    seller_handle: str,
    amount_sol: float,
    note: str = "",
    merchant_id: Optional[int] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Create a new PENDING payment/buy request from a buyer to a seller.
    """
    norm_buyer = _normalize_handle(buyer_handle)
    norm_seller = _normalize_handle(seller_handle)

    if norm_buyer == norm_seller:
        raise SolanaDBError("Buyer and seller cannot be the same user.")

    if amount_sol <= 0:
        raise SolanaDBError("Request amount must be greater than 0 SOL.")

    eff_merchant_id = int(merchant_id) if merchant_id is not None else None
    created_at = _utc_now_iso()

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            cursor = conn.execute(
                """
                INSERT INTO payment_requests (
                    buyer_handle, seller_handle, amount_sol, note,
                    status, created_at, merchant_id
                )
                VALUES (?, ?, ?, ?, 'PENDING', ?, ?);
                """,
                (norm_buyer, norm_seller, amount_sol, note.strip(), created_at, eff_merchant_id),
            )
            req_id = cursor.lastrowid
            conn.execute("COMMIT;")

            return {
                "id": req_id,
                "buyer_handle": norm_buyer,
                "seller_handle": norm_seller,
                "amount_sol": amount_sol,
                "note": note.strip(),
                "status": "PENDING",
                "tx_sig": None,
                "created_at": created_at,
                "resolved_at": None,
                "merchant_id": eff_merchant_id,
            }
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(f"Failed to create payment request: {exc}") from exc
        finally:
            if conn:
                conn.close()


def get_payment_request(
    request_id: int,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch a single payment request by ID, or None if not found."""
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            row = conn.execute(
                """
                SELECT id, buyer_handle, seller_handle, amount_sol, note,
                       status, tx_sig, created_at, resolved_at
                FROM payment_requests
                WHERE id = ?;
                """,
                (request_id,),
            ).fetchone()

            if not row:
                return None
            return _row_to_request_dict(row)
        except Exception as exc:
            raise SolanaDBError(f"Failed to fetch payment request #{request_id}: {exc}") from exc
        finally:
            if conn:
                conn.close()


def list_pending_payment_requests(
    for_handle: Optional[str] = None,
    merchant_id: Optional[int] = None,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    List PENDING payment requests, optionally filtered by user handle and/or merchant_id.
    """
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            clauses = ["status = 'PENDING'"]
            params: List[Any] = []
            if for_handle:
                norm_handle = _normalize_handle(for_handle)
                clauses.append("(buyer_handle = ? OR seller_handle = ?)")
                params.extend([norm_handle, norm_handle])
            if merchant_id is not None:
                clauses.append("merchant_id = ?")
                params.append(int(merchant_id))
            where_sql = " AND ".join(clauses)
            rows = conn.execute(
                f"""
                SELECT id, buyer_handle, seller_handle, amount_sol, note,
                       status, tx_sig, created_at, resolved_at, merchant_id
                FROM payment_requests
                WHERE {where_sql}
                ORDER BY id ASC;
                """,
                tuple(params),
            ).fetchall()

            return [_row_to_request_dict(row) for row in rows]
        except Exception as exc:
            raise SolanaDBError(f"Failed to list pending payment requests: {exc}") from exc
        finally:
            if conn:
                conn.close()


def claim_payment_request_for_confirm(
    request_id: int,
    seller_handle: str,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Atomically lock a PENDING P2P payment request before releasing SOL on-chain."""
    norm_seller = _normalize_handle(seller_handle)
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                """
                SELECT id, buyer_handle, seller_handle, amount_sol, note,
                       status, tx_sig, created_at, resolved_at, merchant_id
                FROM payment_requests
                WHERE id = ?;
                """,
                (int(request_id),),
            ).fetchone()
            if not row or row["status"] != "PENDING" or row["seller_handle"] != norm_seller:
                conn.execute("COMMIT;")
                return None
            if not _acquire_lock(conn, f"req:{int(request_id)}"):
                conn.execute("COMMIT;")
                return None
            conn.execute("COMMIT;")
            return _row_to_request_dict(row)
        except Exception:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise
        finally:
            if conn:
                conn.close()


def release_payment_request_claim(request_id: int, db_path: Optional[str] = None) -> None:
    """Release an in-flight P2P confirmation lock if on-chain transfer fails."""
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("DELETE FROM fulfillment_locks WHERE lock_key = ?;", (f"req:{int(request_id)}",))
            conn.execute("COMMIT;")
        finally:
            if conn:
                conn.close()


def confirm_payment_request(
    request_id: int,
    seller_handle: str,
    tx_sig: str,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Mark a payment request as CONFIRMED by the seller and record the on-chain transfer signature.
    """
    norm_seller = _normalize_handle(seller_handle)
    resolved_at = _utc_now_iso()

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            row = conn.execute(
                """
                SELECT id, buyer_handle, seller_handle, amount_sol, note,
                       status, tx_sig, created_at, resolved_at
                FROM payment_requests
                WHERE id = ?;
                """,
                (request_id,),
            ).fetchone()

            if not row:
                raise SolanaDBError(f"Payment request #{request_id} does not exist.")

            req = _row_to_request_dict(row)
            if req["status"] != "PENDING":
                raise SolanaDBError(
                    f"Payment request #{request_id} is already {req['status']}."
                )

            if req["seller_handle"] != norm_seller:
                raise SolanaDBError(
                    f"Only the seller {req['seller_handle']} can confirm request #{request_id}."
                )

            conn.execute(
                """
                UPDATE payment_requests
                SET status = 'CONFIRMED',
                    tx_sig = ?,
                    resolved_at = ?
                WHERE id = ? AND status = 'PENDING';
                """,
                (tx_sig, resolved_at, request_id),
            )
            conn.execute("DELETE FROM fulfillment_locks WHERE lock_key = ?;", (f"req:{int(request_id)}",))
            conn.execute("COMMIT;")

            req["status"] = "CONFIRMED"
            req["tx_sig"] = tx_sig
            req["resolved_at"] = resolved_at
            return req
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(f"Failed to confirm payment request #{request_id}: {exc}") from exc
        finally:
            if conn:
                conn.close()


def cancel_payment_request(
    request_id: int,
    user_handle: str,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Cancel a PENDING payment request. Only the buyer or seller can cancel.
    """
    norm_user = _normalize_handle(user_handle)
    resolved_at = _utc_now_iso()

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            row = conn.execute(
                """
                SELECT id, buyer_handle, seller_handle, amount_sol, note,
                       status, tx_sig, created_at, resolved_at
                FROM payment_requests
                WHERE id = ?;
                """,
                (request_id,),
            ).fetchone()

            if not row:
                raise SolanaDBError(f"Payment request #{request_id} does not exist.")

            req = _row_to_request_dict(row)
            if req["status"] != "PENDING":
                raise SolanaDBError(
                    f"Payment request #{request_id} is already {req['status']}."
                )

            if norm_user not in (req["buyer_handle"], req["seller_handle"]):
                raise SolanaDBError(
                    f"Only {req['buyer_handle']} or {req['seller_handle']} can cancel request #{request_id}."
                )

            conn.execute(
                """
                UPDATE payment_requests
                SET status = 'CANCELLED',
                    resolved_at = ?
                WHERE id = ? AND status = 'PENDING';
                """,
                (resolved_at, request_id),
            )
            conn.execute("DELETE FROM fulfillment_locks WHERE lock_key = ?;", (f"req:{int(request_id)}",))
            conn.execute("COMMIT;")

            req["status"] = "CANCELLED"
            req["resolved_at"] = resolved_at
            return req
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(f"Failed to cancel payment request #{request_id}: {exc}") from exc
        finally:
            if conn:
                conn.close()



def _row_to_order_dict(row: sqlite3.Row) -> Dict[str, Any]:
    """Convert an orders sqlite3.Row into a clean dictionary."""
    keys = row.keys()
    return {
        "id": row["id"],
        "reference": row["reference"],
        "buyer_handle": row["buyer_handle"],
        "amount_sol": float(row["amount_sol"]),
        "amount_naira": float(row["amount_naira"]),
        "status": row["status"],
        "solana_tx_sig": row["solana_tx_sig"],
        "created_at": row["created_at"],
        "completed_at": row["completed_at"],
        "merchant_id": row["merchant_id"] if "merchant_id" in keys else None,
        "routing_mode": row["routing_mode"] if "routing_mode" in keys and row["routing_mode"] else "own_paystack",
        "settlement_status": (
            row["settlement_status"]
            if "settlement_status" in keys and row["settlement_status"]
            else "NOT_APPLICABLE"
        ),
        "settlement_due_at": row["settlement_due_at"] if "settlement_due_at" in keys else None,
        "settled_at": row["settled_at"] if "settled_at" in keys else None,
        "payout_reference": row["payout_reference"] if "payout_reference" in keys else None,
    }


def create_order(
    reference: str,
    buyer_handle: str,
    amount_sol: float,
    amount_naira: float,
    merchant_id: Optional[int] = None,
    routing_mode: str = "own_paystack",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Record a new PENDING fiat-to-crypto order in SQLite.
    Stores the unique Paystack reference, expected Naira amount, SOL payout amount,
    and optional merchant/T+1 settlement metadata.
    """
    clean_ref = reference.strip()
    if not clean_ref:
        raise SolanaDBError("Order reference cannot be empty.")

    norm_buyer = _normalize_handle(buyer_handle)
    if amount_sol <= 0:
        raise SolanaDBError("amount_sol must be greater than 0.")
    if amount_naira <= 0:
        raise SolanaDBError("amount_naira must be greater than 0.")

    eff_mode = routing_mode if routing_mode in VALID_PAYMENT_ROUTING_MODES else "own_paystack"
    settlement_status = "PENDING_BUYER" if eff_mode == "platform_paystack_t1" else "NOT_APPLICABLE"
    eff_merchant_id = int(merchant_id) if merchant_id is not None else None
    created_at = _utc_now_iso()

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            cursor = conn.execute(
                """
                INSERT INTO orders (
                    reference, buyer_handle, amount_sol, amount_naira,
                    status, created_at, merchant_id, routing_mode, settlement_status
                )
                VALUES (?, ?, ?, ?, 'PENDING', ?, ?, ?, ?);
                """,
                (
                    clean_ref,
                    norm_buyer,
                    amount_sol,
                    amount_naira,
                    created_at,
                    eff_merchant_id,
                    eff_mode,
                    settlement_status,
                ),
            )
            order_id = cursor.lastrowid
            conn.execute("COMMIT;")

            return {
                "id": order_id,
                "reference": clean_ref,
                "buyer_handle": norm_buyer,
                "amount_sol": amount_sol,
                "amount_naira": amount_naira,
                "status": "PENDING",
                "solana_tx_sig": None,
                "created_at": created_at,
                "completed_at": None,
                "merchant_id": eff_merchant_id,
                "routing_mode": eff_mode,
                "settlement_status": settlement_status,
                "settlement_due_at": None,
                "settled_at": None,
                "payout_reference": None,
            }
        except sqlite3.IntegrityError as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(f"Order reference '{clean_ref}' already exists: {exc}") from exc
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(f"Failed to create order: {exc}") from exc
        finally:
            if conn:
                conn.close()


def get_order_by_reference(
    reference: str,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Retrieve an order by its unique Paystack transaction reference."""
    clean_ref = reference.strip()
    if not clean_ref:
        return None

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            row = conn.execute(
                """
                SELECT id, reference, buyer_handle, amount_sol, amount_naira,
                       status, solana_tx_sig, created_at, completed_at,
                       merchant_id, routing_mode, settlement_status,
                       settlement_due_at, settled_at, payout_reference
                FROM orders
                WHERE reference = ?;
                """,
                (clean_ref,),
            ).fetchone()

            if not row:
                return None
            return _row_to_order_dict(row)
        finally:
            if conn:
                conn.close()


def get_latest_pending_order(
    buyer_handle: str,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Get the most recent PENDING order for a buyer handle.
    Allows buyers to simply type `!paid` without retyping the long reference.
    """
    norm_buyer = _normalize_handle(buyer_handle)

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            row = conn.execute(
                """
                SELECT id, reference, buyer_handle, amount_sol, amount_naira,
                       status, solana_tx_sig, created_at, completed_at,
                       merchant_id, routing_mode, settlement_status,
                       settlement_due_at, settled_at, payout_reference
                FROM orders
                WHERE buyer_handle = ? AND status = 'PENDING'
                ORDER BY id DESC
                LIMIT 1;
                """,
                (norm_buyer,),
            ).fetchone()

            if not row:
                return None
            return _row_to_order_dict(row)
        finally:
            if conn:
                conn.close()


def claim_order_for_fulfillment(reference: str, db_path: Optional[str] = None) -> bool:
    """Atomically acquire an exclusive lock for a PENDING order before sending SOL."""
    clean_ref = (reference or "").strip()
    if not clean_ref:
        return False
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT status FROM orders WHERE reference = ?;",
                (clean_ref,),
            ).fetchone()
            if row is None or row["status"] != "PENDING":
                conn.execute("COMMIT;")
                return False
            locked = _acquire_lock(conn, f"order:{clean_ref}")
            conn.execute("COMMIT;")
            return locked
        except Exception:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise
        finally:
            if conn:
                conn.close()


def release_order_claim(reference: str, db_path: Optional[str] = None) -> None:
    """Release an order fulfillment lock if SOL delivery failed or was deferred."""
    clean_ref = (reference or "").strip()
    if not clean_ref:
        return
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("DELETE FROM fulfillment_locks WHERE lock_key = ?;", (f"order:{clean_ref}",))
            conn.execute("COMMIT;")
        finally:
            if conn:
                conn.close()


def mark_order_completed(
    reference: str,
    solana_tx_sig: str,
    db_path: Optional[str] = None,
) -> bool:
    """
    Atomically transition an order from PENDING to COMPLETED with its on-chain TX signature.
    STRICT ANTI-DOUBLE-SPEND GUARD:
      The query requires `WHERE reference = ? AND status = 'PENDING'`.
      Returns True if exactly 1 row was updated, False if already completed or missing.
    """
    clean_ref = reference.strip()
    if not clean_ref or not solana_tx_sig:
        return False

    now_dt = datetime.now(timezone.utc)
    completed_at = now_dt.isoformat()
    due_at = (now_dt + timedelta(hours=24)).isoformat()

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            cursor = conn.execute(
                """
                UPDATE orders
                SET status = 'COMPLETED',
                    solana_tx_sig = ?,
                    completed_at = ?,
                    settlement_status = CASE
                        WHEN routing_mode = 'platform_paystack_t1' THEN 'HELD_T1'
                        ELSE 'NOT_APPLICABLE'
                    END,
                    settlement_due_at = CASE
                        WHEN routing_mode = 'platform_paystack_t1' THEN ?
                        ELSE settlement_due_at
                    END
                WHERE reference = ? AND status = 'PENDING';
                """,
                (solana_tx_sig, completed_at, due_at, clean_ref),
            )
            conn.execute("DELETE FROM fulfillment_locks WHERE lock_key = ?;", (f"order:{clean_ref}",))
            updated = (cursor.rowcount > 0)
            conn.execute("COMMIT;")
            return updated
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(f"Failed to mark order '{clean_ref}' as completed: {exc}") from exc
        finally:
            if conn:
                conn.close()


def mark_order_failed(
    reference: str,
    reason: str = "",
    db_path: Optional[str] = None,
) -> bool:
    """Mark a PENDING order as FAILED."""
    clean_ref = reference.strip()
    if not clean_ref:
        return False

    completed_at = _utc_now_iso()

    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            cursor = conn.execute(
                """
                UPDATE orders
                SET status = 'FAILED',
                    completed_at = ?
                WHERE reference = ? AND status = 'PENDING';
                """,
                (completed_at, clean_ref),
            )
            updated = (cursor.rowcount > 0)
            conn.execute("COMMIT;")
            return updated
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(f"Failed to mark order '{clean_ref}' as failed: {exc}") from exc
        finally:
            if conn:
                conn.close()


def list_orders(
    buyer_handle: Optional[str] = None,
    limit: int = 20,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List recent orders, optionally filtered by buyer handle."""
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            if buyer_handle:
                norm_buyer = _normalize_handle(buyer_handle)
                rows = conn.execute(
                    """
                    SELECT id, reference, buyer_handle, amount_sol, amount_naira,
                           status, solana_tx_sig, created_at, completed_at,
                           merchant_id, routing_mode, settlement_status,
                           settlement_due_at, settled_at, payout_reference
                    FROM orders
                    WHERE buyer_handle = ?
                    ORDER BY id DESC
                    LIMIT ?;
                    """,
                    (norm_buyer, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, reference, buyer_handle, amount_sol, amount_naira,
                           status, solana_tx_sig, created_at, completed_at,
                           merchant_id, routing_mode, settlement_status,
                           settlement_due_at, settled_at, payout_reference
                    FROM orders
                    ORDER BY id DESC
                    LIMIT ?;
                    """,
                    (limit,),
                ).fetchall()

            return [_row_to_order_dict(r) for r in rows]
        finally:
            if conn:
                conn.close()


def add_chat_turn(
    handle: str,
    role: str,
    content: str,
    db_path: Optional[str] = None,
    merchant_id: Optional[int] = None,
) -> None:
    """Store a conversational chat turn ('user' or 'bot') for memory and merchant inbox context."""
    if not handle or not content:
        return
    norm_handle = _normalize_handle(handle)
    eff_mid = int(merchant_id) if merchant_id is not None else None
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO chat_memory (handle, role, content, created_at, merchant_id)
                VALUES (?, ?, ?, ?, ?);
                """,
                (norm_handle, role, content.strip(), _utc_now_iso(), eff_mid),
            )
            conn.execute("COMMIT;")
        except Exception as exc:
            if conn:
                conn.execute("ROLLBACK;")
            logger.warning("Failed to save chat memory for %s: %s", handle, exc)
        finally:
            if conn:
                conn.close()


def get_chat_history(
    handle: str,
    limit: int = 10,
    db_path: Optional[str] = None,
    merchant_id: Optional[int] = None,
) -> List[Dict[str, str]]:
    """Retrieve recent conversation turns for a given user in chronological order."""
    if not handle:
        return []
    norm_handle = _normalize_handle(handle)
    alt_handle = norm_handle[1:] if norm_handle.startswith("@") else f"@{norm_handle}"
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            if merchant_id is not None:
                rows = conn.execute(
                    """
                    SELECT role, content, created_at
                    FROM chat_memory
                    WHERE handle IN (?, ?) AND (merchant_id = ? OR merchant_id IS NULL)
                    ORDER BY id DESC
                    LIMIT ?;
                    """,
                    (norm_handle, alt_handle, int(merchant_id), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT role, content, created_at
                    FROM chat_memory
                    WHERE handle IN (?, ?)
                    ORDER BY id DESC
                    LIMIT ?;
                    """,
                    (norm_handle, alt_handle, limit),
                ).fetchall()
            # Reverse to chronological order (oldest first, newest last)
            history = [{"role": r["role"], "content": r["content"], "created_at": r["created_at"]} for r in reversed(rows)]
            return history
        except Exception as exc:
            logger.warning("Failed to load chat memory for %s: %s", handle, exc)
            return []
        finally:
            if conn:
                conn.close()


def clear_chat_history(handle: str, db_path: Optional[str] = None) -> None:
    """Clear chat history for a specific user after an order is fulfilled."""
    if not handle:
        return
    norm_handle = _normalize_handle(handle)
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("DELETE FROM chat_memory WHERE handle = ?;", (norm_handle,))
            conn.execute("COMMIT;")
        except Exception as exc:
            if conn:
                conn.execute("ROLLBACK;")
            logger.warning("Failed to clear chat memory for %s: %s", handle, exc)
        finally:
            if conn:
                conn.close()


def get_commerce_state(
    handle: str,
    merchant_id: Optional[int] = None,
    ttl_seconds: int = 3600,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch per-buyer/per-merchant conversational commerce state (`IDLE` | `AWAITING_BUY_AMOUNT` | `NEGOTIATING`)."""
    if not handle:
        return None
    norm_handle = _wallet_table_handle(handle)
    alt_handle = norm_handle[1:] if norm_handle.startswith("@") else f"@{norm_handle}"
    eff_mid = int(merchant_id) if merchant_id is not None else 0
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = _get_connection(db_path)
        row = conn.execute(
            """
            SELECT handle, merchant_id, state, amount_sol, quoted_naira, floor_naira, effective_rate, updated_at
            FROM commerce_conversation_state
            WHERE handle IN (?, ?) AND merchant_id = ?
            ORDER BY updated_at DESC
            LIMIT 1;
            """,
            (norm_handle, alt_handle, eff_mid),
        ).fetchone()
        if not row:
            return None
        if ttl_seconds > 0 and row["updated_at"]:
            try:
                upd = datetime.fromisoformat(str(row["updated_at"]).replace("Z", "+00:00"))
                if upd.tzinfo is None:
                    upd = upd.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - upd).total_seconds() > ttl_seconds:
                    return None
            except Exception:
                pass
        return {
            "handle": row["handle"],
            "merchant_id": int(row["merchant_id"]),
            "state": (row["state"] or "IDLE").upper(),
            "amount_sol": float(row["amount_sol"]) if row["amount_sol"] is not None else None,
            "quoted_naira": float(row["quoted_naira"]) if row["quoted_naira"] is not None else None,
            "floor_naira": float(row["floor_naira"]) if row["floor_naira"] is not None else None,
            "effective_rate": float(row["effective_rate"]) if row["effective_rate"] is not None else None,
            "updated_at": row["updated_at"],
        }
    except Exception as exc:
        logger.debug("Commerce state read failed for %s: %s", handle, exc)
        return None
    finally:
        if conn:
            conn.close()


def set_commerce_state(
    handle: str,
    state: str,
    merchant_id: Optional[int] = None,
    amount_sol: Optional[float] = None,
    quoted_naira: Optional[float] = None,
    floor_naira: Optional[float] = None,
    effective_rate: Optional[float] = None,
    db_path: Optional[str] = None,
) -> None:
    """Persist per-buyer/per-merchant conversational commerce state."""
    if not handle:
        return
    norm_handle = _wallet_table_handle(handle)
    alt_handle = norm_handle[1:] if norm_handle.startswith("@") else f"@{norm_handle}"
    eff_mid = int(merchant_id) if merchant_id is not None else 0
    clean_state = (state or "IDLE").strip().upper()
    if clean_state not in ("IDLE", "AWAITING_BUY_AMOUNT", "NEGOTIATING", "AWAITING_SELL_BANK"):
        clean_state = "IDLE"
    now_iso = _utc_now_iso()
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            if alt_handle != norm_handle:
                conn.execute(
                    "DELETE FROM commerce_conversation_state WHERE handle = ? AND merchant_id = ?;",
                    (alt_handle, eff_mid),
                )
            conn.execute(
                """
                INSERT INTO commerce_conversation_state (
                    handle, merchant_id, state, amount_sol, quoted_naira, floor_naira, effective_rate, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(handle, merchant_id) DO UPDATE SET
                    state = excluded.state,
                    amount_sol = excluded.amount_sol,
                    quoted_naira = excluded.quoted_naira,
                    floor_naira = excluded.floor_naira,
                    effective_rate = excluded.effective_rate,
                    updated_at = excluded.updated_at;
                """,
                (
                    norm_handle,
                    eff_mid,
                    clean_state,
                    float(amount_sol) if amount_sol is not None else None,
                    float(quoted_naira) if quoted_naira is not None else None,
                    float(floor_naira) if floor_naira is not None else None,
                    float(effective_rate) if effective_rate is not None else None,
                    now_iso,
                ),
            )
            conn.execute("COMMIT;")
        except Exception as exc:
            if conn:
                conn.execute("ROLLBACK;")
            logger.warning("Failed saving commerce state for %s: %s", handle, exc)
        finally:
            if conn:
                conn.close()


def clear_commerce_state(
    handle: str,
    merchant_id: Optional[int] = None,
    db_path: Optional[str] = None,
) -> None:
    """Reset conversational commerce state for a buyer."""
    if not handle:
        return
    norm_handle = _wallet_table_handle(handle)
    alt_handle = norm_handle[1:] if norm_handle.startswith("@") else f"@{norm_handle}"
    eff_mid = int(merchant_id) if merchant_id is not None else 0
    with _DB_LOCK:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "DELETE FROM commerce_conversation_state WHERE handle IN (?, ?) AND merchant_id = ?;",
                (norm_handle, alt_handle, eff_mid),
            )
            conn.execute("COMMIT;")
        except Exception as exc:
            if conn:
                conn.execute("ROLLBACK;")
            logger.debug("Failed clearing commerce state for %s: %s", handle, exc)
        finally:
            if conn:
                conn.close()


def create_license_token(
    token_code: str,
    plan_days: int = 30,
    payment_reference: Optional[str] = None,
    payment_verified: bool = True,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a new single-use license token (optionally payment-gated via Paystack reference)."""
    code = token_code.strip().upper()
    clean_ref = (payment_reference or "").strip() or None
    ver_int = 1 if payment_verified else 0
    now_iso = _utc_now_iso()
    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO license_tokens (token_code, plan_days, status, created_at, payment_reference, payment_verified)
                VALUES (?, ?, 'UNUSED', ?, ?, ?);
                """,
                (code, plan_days, now_iso, clean_ref, ver_int),
            )
            conn.execute("COMMIT;")
            return {
                "token_code": code,
                "plan_days": plan_days,
                "status": "UNUSED",
                "payment_reference": clean_ref,
                "payment_verified": bool(ver_int),
                "created_at": now_iso,
            }
        except Exception as exc:
            if conn:
                conn.execute("ROLLBACK;")
            raise SolanaDBError(f"Failed to create token {code}: {exc}") from exc
        finally:
            if conn:
                conn.close()


def get_license_token(code_or_ref: str, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Look up a license token by its code or Paystack payment reference."""
    clean = (code_or_ref or "").strip()
    if not clean:
        return None
    conn = None
    try:
        conn = _get_connection(db_path)
        row = conn.execute(
            """
            SELECT token_code, plan_days, status, created_at, redeemed_by_phone, redeemed_at,
                   payment_reference, payment_verified
            FROM license_tokens
            WHERE token_code = ? OR payment_reference = ?;
            """,
            (clean.upper(), clean),
        ).fetchone()
        if not row:
            return None
        return {
            "token_code": row["token_code"],
            "plan_days": int(row["plan_days"]),
            "status": row["status"],
            "created_at": row["created_at"],
            "redeemed_by_phone": row["redeemed_by_phone"],
            "redeemed_at": row["redeemed_at"],
            "payment_reference": row["payment_reference"],
            "payment_verified": bool(row["payment_verified"]) if row["payment_verified"] is not None else True,
        }
    finally:
        if conn:
            conn.close()


def mark_license_token_paid(payment_reference: str, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Unlock a payment-gated license token after Paystack confirms payment."""
    clean_ref = (payment_reference or "").strip()
    if not clean_ref:
        return None
    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "UPDATE license_tokens SET payment_verified = 1 WHERE payment_reference = ?;",
                (clean_ref,),
            )
            conn.execute("COMMIT;")
        finally:
            if conn:
                conn.close()
    return get_license_token(clean_ref, db_path=db_path)


def redeem_license_token(
    token_code: str,
    phone_handle: str,
    pasted_wallet_pubkey: str,
    merchant_email: Optional[str] = None,
    wallet_type: str = "non_custodial",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Atomic Token Redemption:
    1. Validates that the token exists, is 'UNUSED', and is payment_verified = 1.
    2. Burns the token immediately (status -> 'REDEEMED').
    3. Permanently activates/extends the user's subscription for the specified plan duration.
    4. Binds to both phone, email, and wallet_type ('custodial' or 'non_custodial').
    """
    raw_input = token_code.strip()
    code = raw_input.upper()
    norm_phone = _normalize_handle(phone_handle)
    wallet = pasted_wallet_pubkey.strip()
    email_clean = (merchant_email or "").strip().lower() or None
    clean_wtype = wallet_type if wallet_type in VALID_WALLET_TYPES else "non_custodial"
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            # If email was not passed, check if merchant account exists for phone
            if not email_clean:
                acct = conn.execute("SELECT email FROM merchant_accounts WHERE phone = ?;", (norm_phone,)).fetchone()
                if acct:
                    email_clean = acct["email"]

            # 1. Check token status & payment gate
            row = conn.execute(
                """
                SELECT token_code, plan_days, status, COALESCE(payment_verified, 1) AS payment_verified
                FROM license_tokens
                WHERE token_code = ? OR payment_reference = ?;
                """,
                (code, raw_input),
            ).fetchone()

            if not row:
                raise SolanaDBError(f"Token '{code}' does not exist.")

            actual_code = row["token_code"]
            if row["status"] != "UNUSED":
                raise SolanaDBError(f"Token '{actual_code}' has already been redeemed or expired.")

            if int(row["payment_verified"] or 0) != 1:
                raise SolanaDBError(
                    "Payment has not been verified on Paystack yet for this license. Complete checkout first."
                )

            plan_days = int(row["plan_days"])

            # 2. Burn token atomically
            burn_cur = conn.execute(
                """
                UPDATE license_tokens
                SET status = 'REDEEMED', redeemed_by_phone = ?, redeemed_at = ?
                WHERE token_code = ? AND status = 'UNUSED' AND COALESCE(payment_verified, 1) = 1;
                """,
                (norm_phone, now_iso, actual_code),
            )
            if burn_cur.rowcount == 0:
                raise SolanaDBError(f"Token '{actual_code}' could not be redeemed.")
            code = actual_code

            # 3. Calculate subscription end date (never downgrade/shorten an active subscription)
            from datetime import timedelta
            existing_sub = conn.execute(
                """
                SELECT plan_days, subscription_start, subscription_end, is_active
                FROM merchant_subscriptions
                WHERE phone_handle = ?;
                """,
                (norm_phone,),
            ).fetchone()
            base_dt = now
            start_iso = now_iso
            effective_plan_days = plan_days
            if existing_sub and int(existing_sub["is_active"] or 0) == 1 and existing_sub["subscription_end"]:
                try:
                    existing_end = datetime.fromisoformat(existing_sub["subscription_end"])
                    if existing_end.tzinfo is None:
                        existing_end = existing_end.replace(tzinfo=timezone.utc)
                    if existing_end > now:
                        base_dt = existing_end
                        start_iso = existing_sub["subscription_start"] or now_iso
                        effective_plan_days = max(int(existing_sub["plan_days"] or 0), plan_days)
                except Exception:
                    pass
            end_dt = base_dt + timedelta(days=plan_days)
            end_iso = end_dt.isoformat()

            # 4. Upsert merchant subscription (binding phone, email & wallet_type)
            conn.execute(
                """
                INSERT INTO merchant_subscriptions (
                    phone_handle, pasted_wallet_pubkey, plan_days,
                    subscription_start, subscription_end, is_active, merchant_email, wallet_type, token_code
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                ON CONFLICT(phone_handle) DO UPDATE SET
                    pasted_wallet_pubkey = excluded.pasted_wallet_pubkey,
                    plan_days = excluded.plan_days,
                    subscription_start = excluded.subscription_start,
                    subscription_end = excluded.subscription_end,
                    is_active = 1,
                    merchant_email = COALESCE(excluded.merchant_email, merchant_subscriptions.merchant_email),
                    wallet_type = excluded.wallet_type,
                    token_code = excluded.token_code;
                """,
                (norm_phone, wallet, effective_plan_days, start_iso, end_iso, email_clean, clean_wtype, code),
            )

            # 5. Also sync wallet & wallet_type to merchant account
            conn.execute(
                "UPDATE merchant_accounts SET pasted_wallet_pubkey = ?, wallet_type = ?, updated_at = ? WHERE phone = ? OR email = ?;",
                (wallet, clean_wtype, now_iso, norm_phone, email_clean or ""),
            )

            conn.execute("COMMIT;")
            return {
                "token_code": code,
                "phone_handle": norm_phone,
                "merchant_email": email_clean,
                "wallet": wallet,
                "wallet_type": clean_wtype,
                "plan_days": effective_plan_days,
                "subscription_start": start_iso,
                "subscription_end": end_iso,
                "is_active": True,
            }
        except Exception as exc:
            if conn:
                conn.execute("ROLLBACK;")
            if isinstance(exc, SolanaDBError):
                raise
            raise SolanaDBError(f"Failed to redeem token {code}: {exc}") from exc
        finally:
            if conn:
                conn.close()


def get_subscription(phone_handle: str, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Retrieve active subscription details for a phone handle."""
    if not phone_handle:
        return None
    norm_phone = _normalize_handle(phone_handle)
    conn = None
    try:
        conn = _get_connection(db_path)
        row = conn.execute(
            """
            SELECT phone_handle, pasted_wallet_pubkey, plan_days,
                   subscription_start, subscription_end, is_active, wallet_type, token_code
            FROM merchant_subscriptions
            WHERE phone_handle = ?;
            """,
            (norm_phone,),
        ).fetchone()

        if not row:
            return None

        tok_code = (row["token_code"] or "").strip() if "token_code" in row.keys() else ""
        if not tok_code:
            tok_row = conn.execute(
                """
                SELECT token_code FROM license_tokens
                WHERE redeemed_by_phone = ? AND status = 'REDEEMED'
                ORDER BY redeemed_at DESC
                LIMIT 1;
                """,
                (norm_phone,),
            ).fetchone()
            if tok_row:
                tok_code = (tok_row["token_code"] or "").strip()

        # Check if subscription has expired
        end_dt = datetime.fromisoformat(row["subscription_end"])
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        now_dt = datetime.now(timezone.utc)
        rem_secs = max(0, int((end_dt - now_dt).total_seconds()))
        days_left = int(math.ceil(rem_secs / 86400)) if rem_secs > 0 else 0
        hours_left = int(math.ceil(rem_secs / 3600)) if rem_secs > 0 else 0
        is_valid = (end_dt > now_dt) and bool(row["is_active"])

        return {
            "phone_handle": row["phone_handle"],
            "wallet": row["pasted_wallet_pubkey"],
            "wallet_type": row["wallet_type"] if "wallet_type" in row.keys() and row["wallet_type"] else "non_custodial",
            "plan_days": row["plan_days"],
            "token_code": tok_code,
            "subscription_start": row["subscription_start"],
            "subscription_end": row["subscription_end"],
            "days_left": days_left,
            "hours_left": hours_left,
            "is_valid": is_valid,
        }
    except Exception as exc:
        logger.warning("Failed to get subscription for %s: %s", phone_handle, exc)
        return None
    finally:
        if conn:
            conn.close()


def list_merchant_license_history(
    phone_handle: str,
    merchant_email: Optional[str] = None,
    limit: int = 15,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return redeemed or paid license keys associated with this merchant."""
    norm_phone = _normalize_handle(phone_handle) if phone_handle else ""
    clean_phone_digits = re.sub(r"[^0-9]", "", phone_handle or "")
    safe_limit = max(1, min(int(limit), 50))
    conn = None
    try:
        conn = _get_connection(db_path)
        rows = conn.execute(
            """
            SELECT token_code, plan_days, status, created_at, redeemed_by_phone, redeemed_at,
                   payment_reference, payment_verified
            FROM license_tokens
            WHERE redeemed_by_phone = ?
               OR (? != '' AND payment_reference LIKE ?)
            ORDER BY COALESCE(redeemed_at, created_at) DESC
            LIMIT ?;
            """,
            (
                norm_phone,
                clean_phone_digits,
                f"token_{clean_phone_digits}_%" if clean_phone_digits else "",
                safe_limit,
            ),
        ).fetchall()
        return [
            {
                "token_code": r["token_code"],
                "plan_days": int(r["plan_days"] or 30),
                "status": r["status"],
                "created_at": r["created_at"],
                "redeemed_by_phone": r["redeemed_by_phone"],
                "redeemed_at": r["redeemed_at"],
                "payment_reference": r["payment_reference"],
                "payment_verified": bool(r["payment_verified"]) if r["payment_verified"] is not None else True,
            }
            for r in rows
        ]
    except Exception as exc:
        logger.warning("Failed listing license history for %s: %s", phone_handle, exc)
        return []
    finally:
        if conn:
            conn.close()


MAX_ADMIN_TRIAL_KEYS = 25
MAX_ADMIN_TRIAL_DAYS = 3650


def list_admin_trial_keys(
    max_total_keys: int = MAX_ADMIN_TRIAL_KEYS,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """List admin-issued custom free/trial license keys and remaining quota."""
    conn = None
    try:
        conn = _get_connection(db_path)
        rows = conn.execute(
            """
            SELECT token_code, plan_days, status, created_at, redeemed_by_phone, redeemed_at
            FROM license_tokens
            WHERE token_code LIKE 'SOLA-TRIAL-%' OR token_code LIKE 'SOLA-FREE-%'
            ORDER BY created_at DESC;
            """
        ).fetchall()
        items = [
            {
                "token_code": r["token_code"],
                "plan_days": int(r["plan_days"] or 1),
                "status": r["status"],
                "created_at": r["created_at"],
                "redeemed_by_phone": r["redeemed_by_phone"],
                "redeemed_at": r["redeemed_at"],
            }
            for r in rows
        ]
        return {
            "keys": items,
            "total_issued": len(items),
            "max_keys": int(max_total_keys),
            "remaining_slots": max(0, int(max_total_keys) - len(items)),
        }
    finally:
        if conn:
            conn.close()


def create_admin_trial_keys(
    count: int = 1,
    plan_days: int = 1,
    max_total_keys: int = MAX_ADMIN_TRIAL_KEYS,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Atomically issue custom-duration free license keys (`SOLA-FREE-<N>D-XXXX` / `SOLA-TRIAL-1D-XXXX`)."""
    req_count = int(count or 1)
    if req_count < 1 or req_count > max_total_keys:
        raise SolanaDBError(f"Request between 1 and {max_total_keys} license keys at a time.")
    clean_days = int(plan_days or 1)
    if clean_days < 1 or clean_days > MAX_ADMIN_TRIAL_DAYS:
        raise SolanaDBError(f"License duration must be between 1 and {MAX_ADMIN_TRIAL_DAYS} days.")

    if clean_days == 1:
        code_prefix = "SOLA-TRIAL-1D"
    elif clean_days >= MAX_ADMIN_TRIAL_DAYS:
        code_prefix = "SOLA-FREE-LIFE"
    else:
        code_prefix = f"SOLA-FREE-{clean_days}D"

    now_iso = datetime.now(timezone.utc).isoformat()
    created_codes: List[str] = []
    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            cnt_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM license_tokens WHERE token_code LIKE 'SOLA-TRIAL-%' OR token_code LIKE 'SOLA-FREE-%';"
            ).fetchone()
            existing_count = int(cnt_row["cnt"] if cnt_row else 0)
            if existing_count + req_count > max_total_keys:
                raise SolanaDBError(
                    f"Maximum {max_total_keys} custom free license keys allowed ({existing_count}/{max_total_keys} already issued)."
                )
            for _ in range(req_count):
                code = ""
                for _attempt in range(10):
                    cand = f"{code_prefix}-{secrets.token_hex(2).upper()}"
                    dup = conn.execute(
                        "SELECT 1 FROM license_tokens WHERE token_code = ?;", (cand,)
                    ).fetchone()
                    if not dup:
                        code = cand
                        break
                if not code:
                    raise SolanaDBError("Could not allocate unique free license code.")
                ref = f"admin_free_{clean_days}d_{secrets.token_hex(4)}"
                conn.execute(
                    """
                    INSERT INTO license_tokens (token_code, plan_days, status, created_at, payment_reference, payment_verified)
                    VALUES (?, ?, 'UNUSED', ?, ?, 1);
                    """,
                    (code, clean_days, now_iso, ref),
                )
                created_codes.append(code)
            conn.execute("COMMIT;")
        except Exception as exc:
            if conn:
                conn.execute("ROLLBACK;")
            if isinstance(exc, SolanaDBError):
                raise
            raise SolanaDBError(f"Failed creating custom free license keys: {exc}") from exc
        finally:
            if conn:
                conn.close()

    summary = list_admin_trial_keys(max_total_keys=max_total_keys, db_path=db_path)
    summary["created"] = created_codes
    summary["token_code"] = created_codes[0] if created_codes else ""
    summary["plan_days"] = clean_days
    return summary


def revoke_unused_trial_key(
    token_code: str,
    max_total_keys: int = MAX_ADMIN_TRIAL_KEYS,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Delete an UNUSED admin-issued free/trial key so its slot can be reissued."""
    clean = (token_code or "").strip().upper()
    if not (clean.startswith("SOLA-TRIAL-") or clean.startswith("SOLA-FREE-")):
        raise SolanaDBError("Invalid custom free license key code.")
    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT status FROM license_tokens WHERE token_code = ?;",
                (clean,),
            ).fetchone()
            if not row:
                raise SolanaDBError(f"Trial key '{clean}' does not exist.")
            if row["status"] != "UNUSED":
                raise SolanaDBError(f"Trial key '{clean}' was already redeemed and cannot be revoked.")
            conn.execute("DELETE FROM license_tokens WHERE token_code = ?;", (clean,))
            conn.execute("COMMIT;")
        except Exception as exc:
            if conn:
                conn.execute("ROLLBACK;")
            if isinstance(exc, SolanaDBError):
                raise
            raise SolanaDBError(f"Failed revoking trial key: {exc}") from exc
        finally:
            if conn:
                conn.close()
    return list_admin_trial_keys(max_total_keys=max_total_keys, db_path=db_path)


def _hash_password(password: str) -> tuple[str, str]:
    salt = secrets.token_hex(16)
    pw_hash = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
    return pw_hash, salt


def _verify_password(password: str, pw_hash: str, salt: str) -> bool:
    calc = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
    return secrets.compare_digest(calc, pw_hash)


def _row_to_merchant_dict(row: sqlite3.Row) -> Dict[str, Any]:
    """Hydrate a merchant_accounts row into a safe dictionary."""
    keys = row.keys()
    raw_phone = str(row["phone"] or "")
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "email": row["email"],
        "phone": raw_phone,
        "wallet": row["pasted_wallet_pubkey"] or "",
        "wallet_type": row["wallet_type"] if "wallet_type" in keys and row["wallet_type"] in VALID_WALLET_TYPES else "custodial",
        "terms_accepted": bool(row["terms_accepted"]) if "terms_accepted" in keys else False,
        "terms_accepted_at": row["terms_accepted_at"] if "terms_accepted_at" in keys else None,
        "phone_verified": bool(row["phone_verified"]) if "phone_verified" in keys else False,
        "auth_provider": (row["auth_provider"] or "password") if "auth_provider" in keys else "password",
        "google_linked": bool(row["google_sub"]) if "google_sub" in keys else False,
        "wallet_login_pubkey": (row["wallet_login_pubkey"] or "") if "wallet_login_pubkey" in keys else "",
        "has_password": bool(row["password_set"]) if "password_set" in keys else True,
        "needs_phone_binding": raw_phone.startswith(("google:", "wallet:", "email:")),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row_to_settings_dict(row: sqlite3.Row, include_secrets: bool = False) -> Dict[str, Any]:
    """Hydrate a merchant_settings row without leaking encrypted API keys by default."""
    keys = row.keys()
    allowed_modes = row["allowed_wallet_modes"]
    if allowed_modes not in VALID_WALLET_MODES:
        allowed_modes = "both"

    raw_routing = row["payment_routing_mode"] if "payment_routing_mode" in keys else None
    if raw_routing in VALID_PAYMENT_ROUTING_MODES:
        routing_mode = raw_routing
    elif row["paystack_secret_key_enc"] or ("has_paystack_account" in keys and bool(row["has_paystack_account"])):
        routing_mode = "own_paystack"
    else:
        routing_mode = "own_opay_manual"
    if routing_mode == "own_opay_manual" and row["paystack_secret_key_enc"]:
        routing_mode = "own_paystack"

    raw_engine = (row["whatsapp_engine"] or "baileys").strip().lower() if "whatsapp_engine" in keys else "baileys"
    if raw_engine not in VALID_WHATSAPP_ENGINES:
        raw_engine = "baileys"
    raw_greeting = (row["greeting_mode"] or "smart_welcome").strip().lower() if "greeting_mode" in keys else "smart_welcome"
    if raw_greeting not in VALID_GREETING_MODES:
        raw_greeting = "smart_welcome"

    raw_bot_name = (row["bot_display_name"] or "Solabort").strip() or "Solabort"
    if raw_bot_name.lower() == "hivepay":
        raw_bot_name = "Solabort"

    res: Dict[str, Any] = {
        "merchant_id": int(row["merchant_id"]),
        "enable_voice_receipts": bool(row["enable_voice_receipts"]),
        "elevenlabs_voice_id": (row["elevenlabs_voice_id"] or "JBFqnCBsd6RMkjVDRZzb").strip(),
        "has_custom_elevenlabs_key": bool(row["elevenlabs_api_key_enc"]),
        "enable_ai_natural_language": bool(row["enable_ai_natural_language"]),
        "enable_receipt_ocr": bool(row["enable_receipt_ocr"]),
        "enable_paystack_sales": bool(row["enable_paystack_sales"]),
        "sol_naira_rate": float(row["sol_naira_rate"]),
        "base_usd_ngn_rate": float(row["base_usd_ngn_rate"])
        if "base_usd_ngn_rate" in keys and row["base_usd_ngn_rate"] is not None
        else 1600.0,
        "merchant_profit_margin_naira": float(row["merchant_profit_margin_naira"])
        if "merchant_profit_margin_naira" in keys and row["merchant_profit_margin_naira"] is not None
        else 50.0,
        "min_negotiation_margin_naira": float(row["min_negotiation_margin_naira"])
        if "min_negotiation_margin_naira" in keys and row["min_negotiation_margin_naira"] is not None
        else 20.0,
        "has_custom_paystack_key": bool(row["paystack_secret_key_enc"]),
        "enable_bounties": bool(row["enable_bounties"]),
        "enable_p2p_requests": bool(row["enable_p2p_requests"]),
        "allow_self_commands": bool(row["allow_self_commands"]),
        "enable_welcome_drip": bool(row["enable_welcome_drip"]),
        "allowed_wallet_modes": allowed_modes,
        "bot_display_name": raw_bot_name,
        "payment_routing_mode": routing_mode,
        "uses_platform_paystack": routing_mode == "platform_paystack_t1",
        "has_paystack_account": routing_mode == "own_paystack",
        "paystack_linked": bool(row["paystack_secret_key_enc"]) and routing_mode == "own_paystack",
        "payout_bank_name": (row["payout_bank_name"] or "").strip()
        if "payout_bank_name" in keys
        else "",
        "payout_account_number": (row["payout_account_number"] or "").strip()
        if "payout_account_number" in keys
        else "",
        "payout_account_name": (row["payout_account_name"] or "").strip()
        if "payout_account_name" in keys
        else "",
        "routing_configured": bool(row["routing_configured"]) if "routing_configured" in keys else False,
        "options_configured": bool(row["options_configured"]) if "options_configured" in keys else False,
        "playground_tested": bool(row["playground_tested"]) if "playground_tested" in keys else False,
        "wa_ever_connected": bool(row["wa_ever_connected"]) if "wa_ever_connected" in keys else False,
        "whatsapp_engine": raw_engine,
        "greeting_mode": raw_greeting,
        "ignored_contacts": (row["ignored_contacts"] or "").strip() if "ignored_contacts" in keys else "",
        "enable_chrome_notifications": bool(row["enable_chrome_notifications"])
        if "enable_chrome_notifications" in keys
        else True,
        "prefer_chrome_over_whatsapp_sign": bool(row["prefer_chrome_over_whatsapp_sign"])
        if "prefer_chrome_over_whatsapp_sign" in keys
        else True,
        "notify_all_incoming_chats": bool(row["notify_all_incoming_chats"])
        if "notify_all_incoming_chats" in keys
        else False,
        "negotiation_enabled": bool(row["negotiation_enabled"])
        if "negotiation_enabled" in keys
        else True,
        "updated_at": row["updated_at"],
    }
    if include_secrets:
        res["elevenlabs_api_key"] = (
            _decrypt_secret(row["elevenlabs_api_key_enc"]) if row["elevenlabs_api_key_enc"] else ""
        )
        res["paystack_secret_key"] = (
            _decrypt_secret(row["paystack_secret_key_enc"]) if row["paystack_secret_key_enc"] else ""
        )
    return res


def _row_to_whatsapp_session_dict(row: sqlite3.Row) -> Dict[str, Any]:
    """Hydrate a whatsapp_sessions row."""
    keys = row.keys()
    conn_phone = (row["connected_phone"] or "").strip() if "connected_phone" in keys else ""
    return {
        "merchant_id": int(row["merchant_id"]),
        "session_key": row["session_key"],
        "profile_dir": row["profile_dir"],
        "state_file": row["state_file"],
        "qr_file": row["qr_file"],
        "bound_phone": row["bound_phone"],
        "connected_phone": conn_phone,
        "bot_phone": conn_phone,
        "bound_email": row["bound_email"],
        "bound_wallet": row["bound_wallet"] or "",
        "wallet_type": row["wallet_type"] if row["wallet_type"] in VALID_WALLET_TYPES else "non_custodial",
        "status": row["status"] or "STOPPED",
        "pid": row["pid"],
        "last_error": row["last_error"],
        "connected_at": row["connected_at"],
        "updated_at": row["updated_at"],
    }


def _phone_lookup_digits_candidates(raw_identifier: str) -> List[str]:
    """Build deduplicated E.164/local digit variants so 0814..., 814..., 234814..., +2340814... all match."""
    ident = (raw_identifier or "").strip()
    if not ident or "@" in ident:
        return []
    digits = re.sub(r"[^0-9]", "", ident)
    if len(digits) < 7:
        return []
    out: List[str] = []

    def _add(val: str) -> None:
        if val and len(val) >= 7 and val not in out:
            out.append(val)

    _add(digits)
    if digits.startswith("00") and len(digits) >= 9:
        digits = digits[2:]
        _add(digits)
    if digits.startswith("2340") and len(digits) == 14:
        _add("234" + digits[4:])
    if len(digits) == 11 and digits.startswith("0") and digits[1] in ("7", "8", "9"):
        _add("234" + digits[1:])
        _add(digits[1:])
    if len(digits) == 10 and digits[0] in ("7", "8", "9"):
        _add("234" + digits)
        _add("0" + digits)
    if digits.startswith("234") and len(digits) == 13:
        _add("0" + digits[3:])
    return out


def _canonicalize_phone_for_storage(raw_phone: str) -> str:
    """Normalize a phone input into a canonical E.164-style handle (e.g. +2348142397718)."""
    cleaned = (raw_phone or "").strip()
    digits = re.sub(r"[^0-9]", "", cleaned)
    if digits.startswith("00") and len(digits) >= 9:
        digits = digits[2:]
    if digits.startswith("2340") and len(digits) == 14:
        digits = "234" + digits[4:]
    elif len(digits) == 11 and digits.startswith("0") and digits[1] in ("7", "8", "9"):
        digits = "234" + digits[1:]
    elif len(digits) == 10 and digits[0] in ("7", "8", "9"):
        digits = "234" + digits
    if digits:
        return f"+{digits}"
    return _normalize_handle(cleaned)


def register_merchant(
    name: str,
    email: str = "",
    phone: str = "",
    password: str = "",
    wallet: str = "",
    wallet_type: str = "custodial",
    terms_accepted: bool = False,
    phone_verified: bool = False,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    name = (name or "").strip()
    email = (email or "").strip().lower()
    phone = (phone or "").strip()
    wallet = (wallet or "").strip()
    clean_wtype = wallet_type if wallet_type in VALID_WALLET_TYPES else "custodial"

    if not name:
        raise SolanaDBError("Full name is required.")
    if not password or len(password) < 6:
        raise SolanaDBError("Password must be at least 6 characters long.")

    if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise SolanaDBError("A valid email address is required.")

    phone_digits_raw = re.sub(r"[^0-9]", "", phone)
    if phone and len(phone_digits_raw) < 8:
        raise SolanaDBError("A valid phone number with country code is required.")
    if not email and len(phone_digits_raw) < 8:
        raise SolanaDBError("Enter an email address or a valid phone number with country code.")

    has_real_phone = len(phone_digits_raw) >= 8
    if has_real_phone:
        norm_phone = _canonicalize_phone_for_storage(phone)
        phone_digits = re.sub(r"[^0-9]", "", norm_phone)
        if not email:
            email = f"{phone_digits}@phone.solabort.app"
    else:
        norm_phone = f"email:{secrets.token_hex(8)}"

    now_iso = _utc_now_iso()
    pw_hash, salt = _hash_password(password)
    terms_int = 1 if terms_accepted else 0
    terms_at = now_iso if terms_accepted else None
    phone_ver_int = 1 if (phone_verified and has_real_phone) else 0

    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            # Check if email or phone already registered (including +/-/0-local canonicalization)
            digit_candidates: List[str] = []
            if has_real_phone:
                digit_candidates = _phone_lookup_digits_candidates(norm_phone)
                for c in _phone_lookup_digits_candidates(phone):
                    if c not in digit_candidates:
                        digit_candidates.append(c)

            existing = conn.execute(
                "SELECT id, email, phone FROM merchant_accounts WHERE email = ? OR phone = ?;",
                (email, norm_phone),
            ).fetchone()
            if not existing and digit_candidates:
                placeholders = ",".join("?" for _ in digit_candidates)
                existing = conn.execute(
                    f"SELECT id, email, phone FROM merchant_accounts "
                    f"WHERE REPLACE(REPLACE(REPLACE(REPLACE(phone, '+', ''), ' ', ''), '-', ''), '@', '') IN ({placeholders});",
                    tuple(digit_candidates),
                ).fetchone()

            if existing:
                if existing["email"] == email and not email.endswith("@phone.solabort.app"):
                    raise SolanaDBError("An account with this email address already exists.")
                raise SolanaDBError("An account with this phone number already exists.")

            cur = conn.execute(
                """
                INSERT INTO merchant_accounts (
                    name, email, phone, password_hash, salt, pasted_wallet_pubkey,
                    wallet_type, terms_accepted, terms_accepted_at, phone_verified, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    name,
                    email,
                    norm_phone,
                    pw_hash,
                    salt,
                    wallet,
                    clean_wtype,
                    terms_int,
                    terms_at,
                    phone_ver_int,
                    now_iso,
                    now_iso,
                ),
            )
            merchant_id = int(cur.lastrowid)

            conn.execute(
                """
                INSERT OR IGNORE INTO merchant_settings (merchant_id, updated_at)
                VALUES (?, ?);
                """,
                (merchant_id, now_iso),
            )
            conn.execute("COMMIT;")

            return {
                "id": merchant_id,
                "name": name,
                "email": email,
                "phone": norm_phone,
                "wallet": wallet,
                "wallet_type": clean_wtype,
                "terms_accepted": bool(terms_int),
                "terms_accepted_at": terms_at,
                "phone_verified": bool(phone_ver_int),
                "auth_provider": "password",
                "google_linked": False,
                "needs_phone_binding": False,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
        except Exception as exc:
            if conn:
                conn.execute("ROLLBACK;")
            if isinstance(exc, SolanaDBError):
                raise
            raise SolanaDBError(f"Failed to register merchant account: {exc}") from exc
        finally:
            if conn:
                conn.close()


def upsert_google_merchant(
    email: str,
    name: str,
    google_sub: str,
    terms_accepted: bool = True,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Find or create a merchant account verified via Google OAuth / Supabase Google."""
    clean_email = (email or "").strip().lower()
    clean_sub = (google_sub or "").strip()
    clean_name = (name or "").strip() or (clean_email.split("@")[0] if "@" in clean_email else "Solabort Merchant")
    if not clean_email or "@" not in clean_email:
        raise SolanaDBError("Verified Google email address is required.")
    if not clean_sub:
        clean_sub = f"email:{clean_email}"

    now_iso = _utc_now_iso()
    terms_int = 1 if terms_accepted else 0
    terms_at = now_iso if terms_accepted else None

    with _DB_LOCK:
        conn = None
        created = False
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                """
                SELECT id, name, email, phone, pasted_wallet_pubkey, wallet_type,
                       terms_accepted, terms_accepted_at, phone_verified,
                       google_sub, auth_provider, password_set, created_at, updated_at
                FROM merchant_accounts
                WHERE google_sub = ? OR email = ?
                LIMIT 1;
                """,
                (clean_sub, clean_email),
            ).fetchone()

            if row:
                mid = int(row["id"])
                updates = ["updated_at = ?"]
                params: List[Any] = [now_iso]
                if not (row["google_sub"] or "").strip():
                    # Invalidate any unverified pre-registered credentials, reset codes, sessions,
                    # phone/verification state, and pre-bound wallet when binding a verified Google
                    # identity onto an email-matched row.
                    rand_hash, rand_salt = _hash_password(secrets.token_urlsafe(32))
                    updates.append("google_sub = ?")
                    params.append(clean_sub)
                    updates.append("password_hash = ?")
                    params.append(rand_hash)
                    updates.append("salt = ?")
                    params.append(rand_salt)
                    updates.append("password_set = 0")
                    updates.append("auth_provider = 'google'")
                    updates.append("pasted_wallet_pubkey = ''")
                    updates.append("wallet_type = 'custodial'")
                    updates.append("wallet_login_pubkey = ''")
                    if clean_name:
                        updates.append("name = ?")
                        params.append(clean_name)
                    cand_phone = f"google:{clean_sub}"[:64]
                    phone_taken = conn.execute(
                        "SELECT 1 FROM merchant_accounts WHERE phone = ? AND id != ?;",
                        (cand_phone, mid),
                    ).fetchone()
                    if phone_taken:
                        cand_phone = f"google:{secrets.token_hex(8)}"
                    updates.append("phone = ?")
                    params.append(cand_phone)
                    updates.append("phone_verified = 0")
                    if terms_accepted:
                        updates.append("terms_accepted = 1")
                        updates.append("terms_accepted_at = ?")
                        params.append(now_iso)
                    else:
                        updates.append("terms_accepted = 0")
                        updates.append("terms_accepted_at = NULL")
                    old_phone = (row["phone"] or "").strip()
                    if old_phone and not old_phone.startswith(("google:", "wallet:", "email:")):
                        conn.execute("DELETE FROM phone_verification_codes WHERE phone = ?;", (old_phone,))
                    conn.execute("DELETE FROM merchant_sessions WHERE merchant_id = ?;", (mid,))
                    conn.execute("DELETE FROM password_reset_codes WHERE merchant_id = ?;", (mid,))
                else:
                    if clean_name and not (row["name"] or "").strip():
                        updates.append("name = ?")
                        params.append(clean_name)
                    if terms_accepted and not row["terms_accepted"]:
                        updates.append("terms_accepted = 1")
                        updates.append("terms_accepted_at = COALESCE(terms_accepted_at, ?)")
                        params.append(now_iso)
                params.append(mid)
                conn.execute(
                    f"UPDATE merchant_accounts SET {', '.join(updates)} WHERE id = ?;",
                    tuple(params),
                )
            else:
                created = True
                placeholder_phone = f"google:{secrets.token_hex(8)}"
                rand_hash, rand_salt = _hash_password(secrets.token_urlsafe(32))
                cur = conn.execute(
                    """
                    INSERT INTO merchant_accounts (
                        name, email, phone, password_hash, salt, pasted_wallet_pubkey,
                        wallet_type, terms_accepted, terms_accepted_at, phone_verified,
                        google_sub, auth_provider, password_set, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, '', 'custodial', ?, ?, 0, ?, 'google', 0, ?, ?);
                    """,
                    (
                        clean_name,
                        clean_email,
                        placeholder_phone,
                        rand_hash,
                        rand_salt,
                        terms_int,
                        terms_at,
                        clean_sub,
                        now_iso,
                        now_iso,
                    ),
                )
                mid = int(cur.lastrowid)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO merchant_settings (merchant_id, updated_at)
                    VALUES (?, ?);
                    """,
                    (mid, now_iso),
                )
            conn.execute("COMMIT;")
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            if isinstance(exc, SolanaDBError):
                raise
            raise SolanaDBError(f"Google sign-in failed: {exc}") from exc
        finally:
            if conn:
                conn.close()

    acct = get_merchant_by_id(mid, db_path)
    if not acct:
        raise SolanaDBError("Failed to load merchant account after Google sign-in.")
    return {
        "created": created,
        "merchant": acct["merchant"],
        "subscription": acct["subscription"],
    }


def upsert_wallet_merchant(
    wallet_pubkey: str,
    name: Optional[str] = None,
    terms_accepted: bool = True,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Find or create a merchant account authenticated via Sign-In With Solana (SIWS)."""
    clean_pk = (wallet_pubkey or "").strip()
    if not clean_pk:
        raise SolanaDBError("Solana wallet public key is required.")
    short_pk = f"{clean_pk[:4]}...{clean_pk[-4:]}" if len(clean_pk) > 10 else clean_pk
    clean_name = (name or "").strip() or f"Solana {short_pk}"
    now_iso = _utc_now_iso()
    terms_int = 1 if terms_accepted else 0
    terms_at = now_iso if terms_accepted else None

    with _DB_LOCK:
        conn = None
        created = False
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                """
                SELECT id, name, email, phone, pasted_wallet_pubkey, wallet_type,
                       terms_accepted, terms_accepted_at, phone_verified,
                       google_sub, auth_provider, wallet_login_pubkey, created_at, updated_at
                FROM merchant_accounts
                WHERE wallet_login_pubkey = ?
                   OR (pasted_wallet_pubkey = ? AND auth_provider = 'solana_wallet')
                LIMIT 1;
                """,
                (clean_pk, clean_pk),
            ).fetchone()

            if row:
                mid = int(row["id"])
                updates = ["updated_at = ?"]
                params: List[Any] = [now_iso]
                if not (row["wallet_login_pubkey"] or "").strip():
                    updates.append("wallet_login_pubkey = ?")
                    params.append(clean_pk)
                if not (row["pasted_wallet_pubkey"] or "").strip():
                    updates.append("pasted_wallet_pubkey = ?")
                    updates.append("wallet_type = 'non_custodial'")
                    params.append(clean_pk)
                if terms_accepted and not row["terms_accepted"]:
                    updates.append("terms_accepted = 1")
                    updates.append("terms_accepted_at = COALESCE(terms_accepted_at, ?)")
                    params.append(now_iso)
                params.append(mid)
                conn.execute(
                    f"UPDATE merchant_accounts SET {', '.join(updates)} WHERE id = ?;",
                    tuple(params),
                )
            else:
                created = True
                placeholder_phone = f"wallet:{secrets.token_hex(8)}"
                candidate_email = f"wallet.{clean_pk[:12].lower()}@solabort.trade"
                dup_email = conn.execute(
                    "SELECT 1 FROM merchant_accounts WHERE email = ?;",
                    (candidate_email,),
                ).fetchone()
                if dup_email:
                    candidate_email = f"wallet.{clean_pk[:8].lower()}.{secrets.token_hex(3)}@solabort.trade"
                rand_hash, rand_salt = _hash_password(secrets.token_urlsafe(32))
                cur = conn.execute(
                    """
                    INSERT INTO merchant_accounts (
                        name, email, phone, password_hash, salt, pasted_wallet_pubkey,
                        wallet_type, terms_accepted, terms_accepted_at, phone_verified,
                        auth_provider, wallet_login_pubkey, password_set, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'non_custodial', ?, ?, 0, 'solana_wallet', ?, 0, ?, ?);
                    """,
                    (
                        clean_name,
                        candidate_email,
                        placeholder_phone,
                        rand_hash,
                        rand_salt,
                        clean_pk,
                        terms_int,
                        terms_at,
                        clean_pk,
                        now_iso,
                        now_iso,
                    ),
                )
                mid = int(cur.lastrowid)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO merchant_settings (merchant_id, updated_at)
                    VALUES (?, ?);
                    """,
                    (mid, now_iso),
                )
                wa_handle = _wallet_table_handle(placeholder_phone)
                conn.execute(
                    """
                    INSERT INTO users (
                        handle, pubkey, secret_key_json, wallet_type,
                        onboarding_completed, created_at, updated_at
                    ) VALUES (?, ?, NULL, 'non_custodial', 1, ?, ?)
                    ON CONFLICT(handle) DO UPDATE SET
                        pubkey = excluded.pubkey,
                        secret_key_json = NULL,
                        wallet_type = 'non_custodial',
                        onboarding_completed = 1,
                        updated_at = excluded.updated_at;
                    """,
                    (wa_handle, clean_pk, now_iso, now_iso),
                )
            conn.execute("COMMIT;")
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            if isinstance(exc, SolanaDBError):
                raise
            raise SolanaDBError(f"Wallet sign-in failed: {exc}") from exc
        finally:
            if conn:
                conn.close()

    acct = get_merchant_by_id(mid, db_path)
    if not acct:
        raise SolanaDBError("Failed to load merchant account after wallet sign-in.")
    return {
        "created": created,
        "merchant": acct["merchant"],
        "subscription": acct["subscription"],
    }


def authenticate_merchant(
    identifier: str,
    password: str,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    ident = (identifier or "").strip().lower()
    if not ident:
        raise SolanaDBError("Email or phone number is required.")
    if not password:
        raise SolanaDBError("Password is required.")

    norm_phone = _canonicalize_phone_for_storage(ident) if not ("@" in ident) else ident
    digit_candidates = _phone_lookup_digits_candidates(ident) if not ("@" in ident) else []

    conn = None
    try:
        conn = _get_connection(db_path)
        row = conn.execute(
            """
            SELECT id, name, email, phone, password_hash, salt, pasted_wallet_pubkey,
                   wallet_type, terms_accepted, terms_accepted_at, phone_verified,
                   google_sub, auth_provider, wallet_login_pubkey, password_set, created_at, updated_at
            FROM merchant_accounts
            WHERE email = ? OR phone = ?;
            """,
            (ident, norm_phone),
        ).fetchone()
        if not row and digit_candidates:
            placeholders = ",".join("?" for _ in digit_candidates)
            row = conn.execute(
                f"""
                SELECT id, name, email, phone, password_hash, salt, pasted_wallet_pubkey,
                       wallet_type, terms_accepted, terms_accepted_at, phone_verified,
                       google_sub, auth_provider, wallet_login_pubkey, password_set, created_at, updated_at
                FROM merchant_accounts
                WHERE REPLACE(REPLACE(REPLACE(REPLACE(phone, '+', ''), ' ', ''), '-', ''), '@', '') IN ({placeholders});
                """,
                tuple(digit_candidates),
            ).fetchone()

        if not row:
            raise SolanaDBError("No account found with that email or phone number.")

        if "password_set" in row.keys() and not bool(row["password_set"]):
            raise SolanaDBError("Incorrect password. Please try again.")

        if not _verify_password(password, row["password_hash"], row["salt"]):
            raise SolanaDBError("Incorrect password. Please try again.")

        merchant = _row_to_merchant_dict(row)

        # Check existing subscription
        sub = get_subscription(merchant["phone"], db_path)
        if not sub and merchant["email"]:
            sub = get_subscription_by_email(merchant["email"], db_path)

        return {
            "authenticated": True,
            "merchant": merchant,
            "subscription": sub,
        }
    finally:
        if conn:
            conn.close()


def get_merchant_account(
    identifier: str,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    ident = (identifier or "").strip().lower()
    if not ident:
        return None
    norm_phone = _normalize_handle(ident) if not ("@" in ident) else ident
    ident_digits = re.sub(r"[^0-9]", "", ident) if "@" not in ident else ""

    conn = None
    try:
        conn = _get_connection(db_path)
        row = conn.execute(
            """
            SELECT id, name, email, phone, pasted_wallet_pubkey, wallet_type,
                   terms_accepted, terms_accepted_at, phone_verified,
                   google_sub, auth_provider, wallet_login_pubkey, password_set, created_at, updated_at
            FROM merchant_accounts
            WHERE email = ? OR phone = ?;
            """,
            (ident, norm_phone),
        ).fetchone()
        if not row and len(ident_digits) >= 7:
            row = conn.execute(
                """
                SELECT id, name, email, phone, pasted_wallet_pubkey, wallet_type,
                       terms_accepted, terms_accepted_at, phone_verified,
                       google_sub, auth_provider, wallet_login_pubkey, password_set, created_at, updated_at
                FROM merchant_accounts
                WHERE REPLACE(REPLACE(REPLACE(REPLACE(phone, '+', ''), ' ', ''), '-', ''), '@', '') = ?;
                """,
                (ident_digits,),
            ).fetchone()

        if not row:
            return None

        merchant = _row_to_merchant_dict(row)
        sub = get_subscription(merchant["phone"], db_path)
        if not sub and merchant["email"]:
            sub = get_subscription_by_email(merchant["email"], db_path)

        return {
            "merchant": merchant,
            "subscription": sub,
        }
    finally:
        if conn:
            conn.close()


def get_merchant_by_id(
    merchant_id: int,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch full merchant account record and subscription by numeric ID."""
    conn = None
    try:
        conn = _get_connection(db_path)
        row = conn.execute(
            """
            SELECT id, name, email, phone, pasted_wallet_pubkey, wallet_type,
                   terms_accepted, terms_accepted_at, phone_verified,
                   google_sub, auth_provider, wallet_login_pubkey, password_set, created_at, updated_at
            FROM merchant_accounts
            WHERE id = ?;
            """,
            (int(merchant_id),),
        ).fetchone()
        if not row:
            return None
        merchant = _row_to_merchant_dict(row)
        sub = get_subscription(merchant["phone"], db_path)
        if not sub and merchant["email"]:
            sub = get_subscription_by_email(merchant["email"], db_path)
        return {
            "merchant": merchant,
            "subscription": sub,
        }
    finally:
        if conn:
            conn.close()


def verify_merchant_password(
    merchant_id: int,
    password: str,
    db_path: Optional[str] = None,
) -> bool:
    """Verify current password for sensitive profile changes."""
    if not password:
        return False
    conn = None
    try:
        conn = _get_connection(db_path)
        row = conn.execute(
            "SELECT password_hash, salt, password_set FROM merchant_accounts WHERE id = ?;",
            (int(merchant_id),),
        ).fetchone()
        if not row:
            return False
        if "password_set" in row.keys() and not bool(row["password_set"]):
            return False
        return _verify_password(password, row["password_hash"], row["salt"])
    finally:
        if conn:
            conn.close()


def merchant_has_password(
    merchant_id: int,
    db_path: Optional[str] = None,
) -> bool:
    """Return True if the merchant account currently has an explicitly set non-empty password hash stored."""
    conn = None
    try:
        conn = _get_connection(db_path)
        row = conn.execute(
            "SELECT password_hash, salt, password_set FROM merchant_accounts WHERE id = ?;",
            (int(merchant_id),),
        ).fetchone()
        if not row:
            return False
        pw_set = bool(row["password_set"]) if "password_set" in row.keys() else True
        return pw_set and bool((row["password_hash"] or "").strip() and (row["salt"] or "").strip())
    finally:
        if conn:
            conn.close()


def create_auth_session(
    merchant_id: int,
    ttl_days: int = 14,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a persistent DB-backed auth session token for a merchant."""
    token = secrets.token_urlsafe(32)
    now_dt = datetime.now(timezone.utc)
    expires_dt = now_dt + timedelta(days=max(1, int(ttl_days)))
    created_at = now_dt.isoformat()
    expires_at = expires_dt.isoformat()

    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO merchant_sessions (token, merchant_id, created_at, expires_at)
                VALUES (?, ?, ?, ?);
                """,
                (token, int(merchant_id), created_at, expires_at),
            )
            conn.execute("COMMIT;")
            return {
                "token": token,
                "merchant_id": int(merchant_id),
                "created_at": created_at,
                "expires_at": expires_at,
            }
        except Exception as exc:
            if conn:
                conn.execute("ROLLBACK;")
            raise SolanaDBError(f"Failed to create auth session: {exc}") from exc
        finally:
            if conn:
                conn.close()


def get_merchant_by_session_token(
    token: str,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve an active Bearer/cookie session token to its merchant, settings, and WhatsApp state."""
    clean_tok = (token or "").strip()
    if not clean_tok:
        return None

    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            sess_row = conn.execute(
                "SELECT token, merchant_id, expires_at FROM merchant_sessions WHERE token = ?;",
                (clean_tok,),
            ).fetchone()
            if not sess_row:
                return None

            expires_dt = datetime.fromisoformat(sess_row["expires_at"])
            if expires_dt <= datetime.now(timezone.utc):
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute("DELETE FROM merchant_sessions WHERE token = ?;", (clean_tok,))
                conn.execute("COMMIT;")
                return None

            merchant_id = int(sess_row["merchant_id"])
            acc = get_merchant_by_id(merchant_id, db_path)
            if not acc:
                return None

            settings = get_merchant_settings(merchant_id, include_secrets=False, db_path=db_path)
            wa_session = get_whatsapp_session(merchant_id, db_path=db_path)

            return {
                "token": clean_tok,
                "merchant": acc["merchant"],
                "subscription": acc["subscription"],
                "settings": settings,
                "whatsapp_session": wa_session,
            }
        finally:
            if conn:
                conn.close()


def revoke_auth_session(token: str, db_path: Optional[str] = None) -> None:
    """Invalidate an auth session token on sign-out."""
    clean_tok = (token or "").strip()
    if not clean_tok:
        return
    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("DELETE FROM merchant_sessions WHERE token = ?;", (clean_tok,))
            conn.execute("COMMIT;")
        finally:
            if conn:
                conn.close()


def _default_settings_dict(merchant_id: int) -> Dict[str, Any]:
    """Return a clean default merchant settings dict without requiring a DB row."""
    return {
        "merchant_id": int(merchant_id),
        "enable_voice_receipts": False,
        "elevenlabs_voice_id": "JBFqnCBsd6RMkjVDRZzb",
        "has_custom_elevenlabs_key": False,
        "enable_ai_natural_language": True,
        "enable_receipt_ocr": True,
        "enable_paystack_sales": True,
        "sol_naira_rate": 93500.0,
        "base_usd_ngn_rate": 1600.0,
        "merchant_profit_margin_naira": 50.0,
        "min_negotiation_margin_naira": 20.0,
        "has_custom_paystack_key": False,
        "enable_bounties": True,
        "enable_p2p_requests": True,
        "allow_self_commands": True,
        "enable_welcome_drip": True,
        "allowed_wallet_modes": "both",
        "bot_display_name": "Solabort",
        "payment_routing_mode": "own_opay_manual",
        "uses_platform_paystack": False,
        "has_paystack_account": False,
        "paystack_linked": False,
        "payout_bank_name": "",
        "payout_account_number": "",
        "payout_account_name": "",
        "routing_configured": False,
        "options_configured": False,
        "playground_tested": False,
        "wa_ever_connected": False,
        "whatsapp_engine": "baileys",
        "greeting_mode": "smart_welcome",
        "ignored_contacts": "",
        "enable_chrome_notifications": True,
        "prefer_chrome_over_whatsapp_sign": True,
        "notify_all_incoming_chats": False,
        "negotiation_enabled": True,
        "updated_at": _utc_now_iso(),
    }


def get_merchant_settings(
    merchant_id: int,
    include_secrets: bool = False,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Fetch per-user configurable feature toggles, creating defaults if merchant exists."""
    now_iso = _utc_now_iso()
    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            row = conn.execute(
                "SELECT * FROM merchant_settings WHERE merchant_id = ?;",
                (int(merchant_id),),
            ).fetchone()
            if row is None:
                acct_exists = conn.execute(
                    "SELECT 1 FROM merchant_accounts WHERE id = ?;",
                    (int(merchant_id),),
                ).fetchone()
                if acct_exists is None:
                    res = _default_settings_dict(int(merchant_id))
                    if include_secrets:
                        res["elevenlabs_api_key"] = ""
                        res["paystack_secret_key"] = ""
                    return res
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    "INSERT OR IGNORE INTO merchant_settings (merchant_id, updated_at) VALUES (?, ?);",
                    (int(merchant_id), now_iso),
                )
                conn.execute("COMMIT;")
                row = conn.execute(
                    "SELECT * FROM merchant_settings WHERE merchant_id = ?;",
                    (int(merchant_id),),
                ).fetchone()
            return _row_to_settings_dict(row, include_secrets=include_secrets)
        finally:
            if conn:
                conn.close()


def update_merchant_settings(
    merchant_id: int,
    updates: Dict[str, Any],
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Update per-user bot options and encrypted custom API credentials."""
    now_iso = _utc_now_iso()
    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            acct_exists = conn.execute(
                "SELECT 1 FROM merchant_accounts WHERE id = ?;",
                (int(merchant_id),),
            ).fetchone()
            if acct_exists is None:
                raise SolanaDBError(f"Merchant account #{merchant_id} not found.")
            # Ensure settings row exists
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "INSERT OR IGNORE INTO merchant_settings (merchant_id, updated_at) VALUES (?, ?);",
                (int(merchant_id), now_iso),
            )

            set_clauses = ["updated_at = ?"]
            params: List[Any] = [now_iso]

            bool_fields = (
                "enable_voice_receipts",
                "enable_ai_natural_language",
                "enable_receipt_ocr",
                "enable_paystack_sales",
                "enable_bounties",
                "enable_p2p_requests",
                "allow_self_commands",
                "enable_welcome_drip",
                "enable_chrome_notifications",
                "prefer_chrome_over_whatsapp_sign",
                "notify_all_incoming_chats",
                "negotiation_enabled",
            )
            for field in bool_fields:
                if field in updates and updates[field] is not None:
                    set_clauses.append(f"{field} = ?")
                    params.append(1 if bool(updates[field]) else 0)

            if "elevenlabs_voice_id" in updates and updates["elevenlabs_voice_id"] is not None:
                vid = str(updates["elevenlabs_voice_id"]).strip()
                if vid:
                    set_clauses.append("elevenlabs_voice_id = ?")
                    params.append(vid[:64])

            if updates.get("clear_elevenlabs_key"):
                set_clauses.append("elevenlabs_api_key_enc = NULL")
            elif "elevenlabs_api_key" in updates and updates["elevenlabs_api_key"] is not None:
                raw_el = str(updates["elevenlabs_api_key"]).strip()
                if raw_el:
                    set_clauses.append("elevenlabs_api_key_enc = ?")
                    params.append(_encrypt_secret(raw_el))

            req_mode_raw = updates.get("payment_routing_mode")
            if req_mode_raw is not None:
                req_mode = str(req_mode_raw).strip().lower()
                if req_mode not in VALID_PAYMENT_ROUTING_MODES:
                    raise SolanaDBError(
                        f"Invalid payment_routing_mode '{req_mode}'. Choose own_paystack, own_opay_manual, or platform_paystack_t1."
                    )
            elif updates.get("clear_paystack_key") or updates.get("has_paystack_account") is False:
                req_mode = "own_opay_manual"
            elif updates.get("has_paystack_account") is True or (updates.get("paystack_secret_key") or "").strip():
                req_mode = "own_paystack"
            else:
                req_mode = None

            if req_mode in ("own_opay_manual", "platform_paystack_t1") or updates.get("clear_paystack_key"):
                target_mode = req_mode or "own_opay_manual"
                set_clauses.append("paystack_secret_key_enc = NULL")
                set_clauses.append("has_paystack_account = 0")
                set_clauses.append("payment_routing_mode = ?")
                params.append(target_mode)
            elif req_mode == "own_paystack":
                set_clauses.append("payment_routing_mode = 'own_paystack'")
                set_clauses.append("has_paystack_account = 1")
                raw_ps = (
                    str(updates.get("paystack_secret_key") or "").strip()
                    if updates.get("paystack_secret_key") is not None
                    else ""
                )
                if raw_ps:
                    set_clauses.append("paystack_secret_key_enc = ?")
                    params.append(_encrypt_secret(raw_ps))

            for str_field, max_len in (
                ("payout_bank_name", 48),
                ("payout_account_number", 24),
                ("payout_account_name", 64),
            ):
                if str_field in updates and updates[str_field] is not None:
                    set_clauses.append(f"{str_field} = ?")
                    params.append(str(updates[str_field]).strip()[:max_len])

            if "sol_naira_rate" in updates and updates["sol_naira_rate"] is not None:
                try:
                    rate_val = float(updates["sol_naira_rate"])
                except (TypeError, ValueError) as exc:
                    raise SolanaDBError("Invalid SOL/NGN rate.") from exc
                if not math.isfinite(rate_val) or rate_val < 1.0 or rate_val > 10_000_000.0:
                    raise SolanaDBError("SOL/NGN exchange rate must be a finite number between 1 and 10,000,000.")
                set_clauses.append("sol_naira_rate = ?")
                params.append(rate_val)

            if "base_usd_ngn_rate" in updates and updates["base_usd_ngn_rate"] is not None:
                try:
                    base_val = float(updates["base_usd_ngn_rate"])
                except (TypeError, ValueError) as exc:
                    raise SolanaDBError("Invalid base USD/NGN rate.") from exc
                if not math.isfinite(base_val) or base_val < 1.0 or base_val > 100_000.0:
                    raise SolanaDBError("Base USD/NGN rate must be between 1 and 100,000.")
                set_clauses.append("base_usd_ngn_rate = ?")
                params.append(base_val)

            if "merchant_profit_margin_naira" in updates and updates["merchant_profit_margin_naira"] is not None:
                try:
                    prof_val = float(updates["merchant_profit_margin_naira"])
                except (TypeError, ValueError) as exc:
                    raise SolanaDBError("Invalid merchant profit margin.") from exc
                if not math.isfinite(prof_val) or prof_val < 0.0 or prof_val > 100_000.0:
                    raise SolanaDBError("Profit margin must be between 0 and 100,000 Naira.")
                set_clauses.append("merchant_profit_margin_naira = ?")
                params.append(prof_val)

            if "min_negotiation_margin_naira" in updates and updates["min_negotiation_margin_naira"] is not None:
                try:
                    min_val = float(updates["min_negotiation_margin_naira"])
                except (TypeError, ValueError) as exc:
                    raise SolanaDBError("Invalid minimum negotiation margin.") from exc
                if not math.isfinite(min_val) or min_val < 0.0 or min_val > 100_000.0:
                    raise SolanaDBError("Minimum negotiation margin must be between 0 and 100,000 Naira.")
                set_clauses.append("min_negotiation_margin_naira = ?")
                params.append(min_val)

            if "allowed_wallet_modes" in updates and updates["allowed_wallet_modes"] is not None:
                mode_val = str(updates["allowed_wallet_modes"]).strip().lower()
                if mode_val not in VALID_WALLET_MODES:
                    raise SolanaDBError(
                        f"Invalid allowed_wallet_modes '{mode_val}'. Choose both, custodial_only, or non_custodial_only."
                    )
                set_clauses.append("allowed_wallet_modes = ?")
                params.append(mode_val)

            if "bot_display_name" in updates and updates["bot_display_name"] is not None:
                name_val = str(updates["bot_display_name"]).strip()
                if not name_val:
                    raise SolanaDBError("Bot display name cannot be empty.")
                set_clauses.append("bot_display_name = ?")
                params.append(name_val[:48])

            if "whatsapp_engine" in updates and updates["whatsapp_engine"] is not None:
                eng_val = str(updates["whatsapp_engine"]).strip().lower()
                if eng_val not in VALID_WHATSAPP_ENGINES:
                    raise SolanaDBError("Invalid WhatsApp connection engine.")
                set_clauses.append("whatsapp_engine = ?")
                params.append(eng_val)

            if "greeting_mode" in updates and updates["greeting_mode"] is not None:
                g_val = str(updates["greeting_mode"]).strip().lower()
                if g_val not in VALID_GREETING_MODES:
                    raise SolanaDBError("Invalid greeting_mode. Choose smart_welcome, full_bot_menu, or prefix_only.")
                set_clauses.append("greeting_mode = ?")
                params.append(g_val)

            if "ignored_contacts" in updates and updates["ignored_contacts"] is not None:
                ign_val = str(updates["ignored_contacts"]).strip()[:2000]
                set_clauses.append("ignored_contacts = ?")
                params.append(ign_val)

            scope = str(updates.get("configured_scope") or "").strip().lower()
            mark_routing = bool(updates.get("routing_configured")) or scope in ("paystack", "routing", "both") or req_mode in ("own_paystack", "platform_paystack_t1")
            mark_options = bool(updates.get("options_configured")) or scope in ("options", "both")
            if not mark_options:
                if "bot_display_name" in updates and str(updates["bot_display_name"] or "").strip() not in ("", "Solabort", "HivePay"):
                    mark_options = True
                if "sol_naira_rate" in updates and updates["sol_naira_rate"] is not None and float(updates["sol_naira_rate"]) != 93500.0:
                    mark_options = True
                if "base_usd_ngn_rate" in updates and updates["base_usd_ngn_rate"] is not None and float(updates["base_usd_ngn_rate"]) != 1600.0:
                    mark_options = True
                if "merchant_profit_margin_naira" in updates and updates["merchant_profit_margin_naira"] is not None and float(updates["merchant_profit_margin_naira"]) != 50.0:
                    mark_options = True
                if "min_negotiation_margin_naira" in updates and updates["min_negotiation_margin_naira"] is not None and float(updates["min_negotiation_margin_naira"]) != 20.0:
                    mark_options = True
            if mark_routing:
                set_clauses.append("routing_configured = 1")
            if mark_options:
                set_clauses.append("options_configured = 1")

            params.append(int(merchant_id))
            conn.execute(
                f"UPDATE merchant_settings SET {', '.join(set_clauses)} WHERE merchant_id = ?;",
                tuple(params),
            )
            conn.execute("COMMIT;")

            row = conn.execute(
                "SELECT * FROM merchant_settings WHERE merchant_id = ?;",
                (int(merchant_id),),
            ).fetchone()
            return _row_to_settings_dict(row, include_secrets=False)
        except Exception as exc:
            if conn:
                conn.execute("ROLLBACK;")
            if isinstance(exc, SolanaDBError):
                raise
            raise SolanaDBError(f"Failed to update merchant settings: {exc}") from exc
        finally:
            if conn:
                conn.close()


def update_merchant_wallet_binding(
    merchant_id: int,
    wallet_pubkey: str,
    wallet_type: str,
    terms_accepted: bool = False,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Atomically bind or change a merchant's Solana wallet across merchant_accounts,
    merchant_subscriptions, whatsapp_sessions, users (for non-custodial), and audit log.
    Requires prior or current Terms & Conditions acceptance.
    """
    clean_wallet = (wallet_pubkey or "").strip()
    clean_wtype = (wallet_type or "").strip().lower()
    if clean_wtype not in VALID_WALLET_TYPES:
        raise SolanaDBError("Invalid wallet_type. Must be 'custodial' or 'non_custodial'.")
    if not clean_wallet:
        raise SolanaDBError("Solana wallet public address cannot be empty.")

    now_iso = _utc_now_iso()
    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            row = conn.execute(
                """
                SELECT id, phone, email, pasted_wallet_pubkey, wallet_type, terms_accepted, terms_accepted_at
                FROM merchant_accounts
                WHERE id = ?;
                """,
                (int(merchant_id),),
            ).fetchone()
            if not row:
                raise SolanaDBError("Merchant account not found.")

            already_accepted = bool(row["terms_accepted"])
            if not (already_accepted or terms_accepted):
                raise SolanaDBError(
                    "You must read and accept the Terms & Conditions and Custody Risk Disclosure before binding a wallet."
                )

            old_wallet = (row["pasted_wallet_pubkey"] or "").strip()
            old_wtype = row["wallet_type"] or "non_custodial"
            phone_handle = row["phone"]
            terms_at = row["terms_accepted_at"] or now_iso

            conn.execute(
                """
                UPDATE merchant_accounts
                SET pasted_wallet_pubkey = ?,
                    wallet_type = ?,
                    terms_accepted = 1,
                    terms_accepted_at = COALESCE(terms_accepted_at, ?),
                    updated_at = ?
                WHERE id = ?;
                """,
                (clean_wallet, clean_wtype, terms_at, now_iso, int(merchant_id)),
            )

            conn.execute(
                """
                UPDATE merchant_subscriptions
                SET pasted_wallet_pubkey = ?, wallet_type = ?
                WHERE phone_handle = ?;
                """,
                (clean_wallet, clean_wtype, phone_handle),
            )

            conn.execute(
                """
                UPDATE whatsapp_sessions
                SET bound_wallet = ?, wallet_type = ?, updated_at = ?
                WHERE merchant_id = ?;
                """,
                (clean_wallet, clean_wtype, now_iso, int(merchant_id)),
            )

            if clean_wtype == "non_custodial":
                wa_handle = _wallet_table_handle(phone_handle)
                bare_handle = phone_handle.lstrip("@")
                prev_u = conn.execute(
                    "SELECT pubkey, secret_key_json, wallet_type FROM users WHERE handle = ?;",
                    (wa_handle,),
                ).fetchone()
                if prev_u and prev_u["wallet_type"] == "custodial" and prev_u["secret_key_json"]:
                    conn.execute(
                        """
                        UPDATE merchant_accounts
                        SET saved_custodial_pubkey = ?, saved_custodial_secret = ?
                        WHERE id = ?;
                        """,
                        (prev_u["pubkey"], prev_u["secret_key_json"], int(merchant_id)),
                    )
                conn.execute("DELETE FROM users WHERE handle = ? AND handle != ?;", (bare_handle, wa_handle))
                conn.execute(
                    """
                    INSERT INTO users (
                        handle, pubkey, secret_key_json, wallet_type,
                        onboarding_completed, created_at, updated_at
                    )
                    VALUES (?, ?, NULL, 'non_custodial', 1, ?, ?)
                    ON CONFLICT(handle) DO UPDATE SET
                        pubkey = excluded.pubkey,
                        secret_key_json = NULL,
                        wallet_type = 'non_custodial',
                        onboarding_completed = 1,
                        updated_at = excluded.updated_at;
                    """,
                    (wa_handle, clean_wallet, now_iso, now_iso),
                )

            if old_wallet != clean_wallet or old_wtype != clean_wtype:
                conn.execute(
                    """
                    INSERT INTO wallet_change_log (
                        merchant_id, old_wallet, new_wallet, old_wallet_type, new_wallet_type, changed_at
                    ) VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (int(merchant_id), old_wallet, clean_wallet, old_wtype, clean_wtype, now_iso),
                )

            conn.execute("COMMIT;")
            return get_merchant_by_id(int(merchant_id), db_path)  # type: ignore[return-value]
        except Exception as exc:
            if conn:
                conn.execute("ROLLBACK;")
            if isinstance(exc, SolanaDBError):
                raise
            raise SolanaDBError(f"Failed to update wallet binding: {exc}") from exc
        finally:
            if conn:
                conn.close()


def upsert_whatsapp_session(
    merchant_id: int,
    session_key: str,
    profile_dir: str,
    state_file: str,
    qr_file: str,
    bound_phone: str,
    bound_email: str,
    bound_wallet: str = "",
    wallet_type: str = "non_custodial",
    status: str = "STOPPED",
    pid: Optional[int] = None,
    last_error: Optional[str] = None,
    connected_at: Optional[str] = None,
    connected_phone: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Create or update a per-merchant isolated WhatsApp session record."""
    now_iso = _utc_now_iso()
    clean_wtype = wallet_type if wallet_type in VALID_WALLET_TYPES else "non_custodial"
    clean_status = status.strip().upper()
    eff_connected_at = connected_at or (now_iso if clean_status == "ONLINE" else None)
    eff_conn_phone = "" if clean_status == "DISCONNECTED" else (connected_phone.strip() if connected_phone is not None else "")

    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO whatsapp_sessions (
                    merchant_id, session_key, profile_dir, state_file, qr_file,
                    bound_phone, connected_phone, bound_email, bound_wallet, wallet_type,
                    status, pid, last_error, connected_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(merchant_id) DO UPDATE SET
                    session_key = excluded.session_key,
                    profile_dir = excluded.profile_dir,
                    state_file = excluded.state_file,
                    qr_file = excluded.qr_file,
                    bound_phone = excluded.bound_phone,
                    connected_phone = CASE
                        WHEN excluded.status = 'DISCONNECTED' THEN ''
                        ELSE COALESCE(NULLIF(excluded.connected_phone, ''), whatsapp_sessions.connected_phone)
                    END,
                    bound_email = excluded.bound_email,
                    bound_wallet = excluded.bound_wallet,
                    wallet_type = excluded.wallet_type,
                    status = excluded.status,
                    pid = excluded.pid,
                    last_error = excluded.last_error,
                    connected_at = CASE
                        WHEN excluded.status = 'DISCONNECTED' THEN NULL
                        ELSE COALESCE(excluded.connected_at, whatsapp_sessions.connected_at)
                    END,
                    updated_at = excluded.updated_at;
                """,
                (
                    int(merchant_id),
                    session_key,
                    profile_dir,
                    state_file,
                    qr_file,
                    _normalize_handle(bound_phone),
                    eff_conn_phone,
                    bound_email.strip().lower(),
                    bound_wallet.strip(),
                    clean_wtype,
                    clean_status,
                    pid,
                    last_error,
                    eff_connected_at,
                    now_iso,
                ),
            )
            conn.execute("COMMIT;")
            row = conn.execute(
                "SELECT * FROM whatsapp_sessions WHERE merchant_id = ?;",
                (int(merchant_id),),
            ).fetchone()
            return _row_to_whatsapp_session_dict(row)
        except Exception as exc:
            if conn:
                conn.execute("ROLLBACK;")
            raise SolanaDBError(f"Failed to upsert WhatsApp session: {exc}") from exc
        finally:
            if conn:
                conn.close()


def get_whatsapp_session(
    merchant_id: int,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch a merchant's WhatsApp session record if present."""
    conn = None
    try:
        conn = _get_connection(db_path)
        row = conn.execute(
            "SELECT * FROM whatsapp_sessions WHERE merchant_id = ?;",
            (int(merchant_id),),
        ).fetchone()
        return _row_to_whatsapp_session_dict(row) if row else None
    finally:
        if conn:
            conn.close()


def list_whatsapp_sessions(
    status_filter: Optional[str] = None,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List persisted WhatsApp sessions, optionally filtered by status."""
    conn = None
    try:
        conn = _get_connection(db_path)
        if status_filter:
            rows = conn.execute(
                "SELECT * FROM whatsapp_sessions WHERE status = ? ORDER BY updated_at DESC;",
                (status_filter.strip().upper(),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM whatsapp_sessions ORDER BY updated_at DESC;"
            ).fetchall()
        return [_row_to_whatsapp_session_dict(r) for r in rows]
    finally:
        if conn:
            conn.close()


def list_merchant_activity(
    merchant_id: int,
    phone_handle: str,
    limit: int = 20,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Return recent pending transactions, orders, token transfers, and wallet change audit logs for a merchant."""
    norm_phone = _normalize_handle(phone_handle)
    wa_phone = _wallet_table_handle(norm_phone)
    bare_no_at = norm_phone.lstrip("@").strip()
    plus_var = f"+{bare_no_at.lstrip('+')}" if bare_no_at else norm_phone
    plain_var = bare_no_at.lstrip("+") or norm_phone
    handle_variants = tuple({norm_phone, wa_phone, plus_var, f"@{plus_var}", plain_var, f"@{plain_var}"})
    hv_placeholders = ",".join("?" for _ in handle_variants)
    safe_limit = max(1, min(int(limit), 50))
    conn = None
    try:
        conn = _get_connection(db_path)
        tx_rows = conn.execute(
            f"""
            SELECT id, sender_handle, sender_pubkey, recipient_handle, recipient_pubkey,
                   amount_sol, tx_type, reference_id, memo, status, confirmed_tx_sig, created_at, resolved_at, metadata_json
            FROM pending_transactions
            WHERE sender_handle IN ({hv_placeholders}) OR recipient_handle IN ({hv_placeholders})
            ORDER BY created_at DESC
            LIMIT ?;
            """,
            (*handle_variants, *handle_variants, safe_limit),
        ).fetchall()

        pending_txs: List[Dict[str, Any]] = []
        for r in tx_rows:
            meta: Dict[str, Any] = {}
            if r["metadata_json"]:
                try:
                    raw_meta = json.loads(r["metadata_json"])
                    if isinstance(raw_meta, dict):
                        meta = {k: v for k, v in raw_meta.items() if k != "escrow_secret_enc"}
                except Exception:
                    meta = {}
            pending_txs.append(
                {
                    "id": r["id"],
                    "sender_handle": r["sender_handle"],
                    "sender_pubkey": r["sender_pubkey"],
                    "recipient_handle": r["recipient_handle"],
                    "recipient_pubkey": r["recipient_pubkey"],
                    "amount_sol": float(r["amount_sol"]),
                    "tx_type": r["tx_type"],
                    "memo": r["memo"],
                    "sign_url": f"/sign/{r['id']}",
                    "status": r["status"],
                    "confirmed_tx_sig": r["confirmed_tx_sig"],
                    "created_at": r["created_at"],
                    "resolved_at": r["resolved_at"],
                    "metadata": meta,
                }
            )

        order_rows = conn.execute(
            """
            SELECT id, reference, buyer_handle, amount_sol, amount_naira, status, solana_tx_sig,
                   created_at, completed_at, merchant_id, routing_mode, settlement_status,
                   settlement_due_at, settled_at, payout_reference
            FROM orders
            WHERE merchant_id = ? OR buyer_handle IN (?, ?)
            ORDER BY id DESC
            LIMIT ?;
            """,
            (int(merchant_id), norm_phone, wa_phone, safe_limit),
        ).fetchall()
        orders = [_row_to_order_dict(r) for r in order_rows]

        pollar_rows = conn.execute(
            """
            SELECT id, sender_phone, recipient_phone, recipient_address, amount, token,
                   tx_type, reference_id, memo, status, tx_signature, confirmed_at, created_at
            FROM pollar_transactions
            WHERE sender_phone IN (?, ?) OR recipient_phone IN (?, ?)
            ORDER BY created_at DESC
            LIMIT ?;
            """,
            (norm_phone, wa_phone, norm_phone, wa_phone, safe_limit),
        ).fetchall()
        token_transfers = [
            {
                "id": r["id"],
                "sender_phone": r["sender_phone"],
                "recipient_phone": r["recipient_phone"],
                "recipient_address": r["recipient_address"],
                "amount": float(r["amount"]),
                "token": r["token"],
                "tx_type": r["tx_type"],
                "reference_id": r["reference_id"],
                "memo": r["memo"],
                "status": r["status"],
                "tx_signature": r["tx_signature"],
                "confirmed_at": r["confirmed_at"],
                "created_at": r["created_at"],
            }
            for r in pollar_rows
        ]

        log_rows = conn.execute(
            """
            SELECT id, old_wallet, new_wallet, old_wallet_type, new_wallet_type, changed_at
            FROM wallet_change_log
            WHERE merchant_id = ?
            ORDER BY id DESC
            LIMIT ?;
            """,
            (int(merchant_id), safe_limit),
        ).fetchall()
        wallet_changes = [
            {
                "id": int(r["id"]),
                "old_wallet": r["old_wallet"] or "",
                "new_wallet": r["new_wallet"],
                "old_wallet_type": r["old_wallet_type"] or "",
                "new_wallet_type": r["new_wallet_type"],
                "changed_at": r["changed_at"],
            }
            for r in log_rows
        ]

        msg_rows = conn.execute(
            """
            SELECT id, handle, content, created_at
            FROM chat_memory
            WHERE merchant_id = ? AND role = 'user'
            ORDER BY id DESC
            LIMIT 10;
            """,
            (int(merchant_id),),
        ).fetchall()
        incoming_messages = [
            {
                "id": int(r["id"]),
                "sender": r["handle"],
                "content": r["content"],
                "created_at": r["created_at"],
            }
            for r in msg_rows
        ]

        return {
            "pending_transactions": pending_txs,
            "orders": orders,
            "token_transfers": token_transfers,
            "wallet_changes": wallet_changes,
            "incoming_messages": incoming_messages,
        }
    finally:
        if conn:
            conn.close()


def get_merchant_settlement_ledger(
    merchant_id: int,
    phone_handle: str,
    limit: int = 30,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Return T+1 settlement summary, T+1 orders, and recent merchant/buyer orders."""
    mid = int(merchant_id)
    norm_phone = _normalize_handle(phone_handle)
    wa_phone = _wallet_table_handle(norm_phone)
    safe_limit = max(1, min(int(limit), 200))

    conn = None
    try:
        conn = _get_connection(db_path)
        agg = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN routing_mode = 'platform_paystack_t1' AND status = 'COMPLETED' AND settlement_status = 'HELD_T1' THEN amount_naira ELSE 0 END), 0.0) AS pending_t1_naira,
                COALESCE(SUM(CASE WHEN routing_mode = 'platform_paystack_t1' AND status = 'COMPLETED' AND settlement_status = 'HELD_T1' THEN 1 ELSE 0 END), 0) AS pending_t1_count,
                COALESCE(SUM(CASE WHEN routing_mode = 'platform_paystack_t1' AND settlement_status = 'SETTLED' THEN amount_naira ELSE 0 END), 0.0) AS settled_t1_naira,
                COALESCE(SUM(CASE WHEN routing_mode = 'platform_paystack_t1' AND settlement_status = 'SETTLED' THEN 1 ELSE 0 END), 0) AS settled_t1_count,
                COALESCE(SUM(CASE WHEN routing_mode = 'own_paystack' AND status = 'COMPLETED' THEN amount_naira ELSE 0 END), 0.0) AS direct_paystack_naira,
                COALESCE(SUM(CASE WHEN routing_mode = 'own_paystack' AND status = 'COMPLETED' THEN 1 ELSE 0 END), 0) AS direct_paystack_count
            FROM orders
            WHERE merchant_id = ?;
            """,
            (mid,),
        ).fetchone()

        t1_rows = conn.execute(
            """
            SELECT id, reference, buyer_handle, amount_sol, amount_naira, status, solana_tx_sig,
                   created_at, completed_at, merchant_id, routing_mode, settlement_status,
                   settlement_due_at, settled_at, payout_reference
            FROM orders
            WHERE merchant_id = ? AND routing_mode = 'platform_paystack_t1'
            ORDER BY id DESC;
            """,
            (mid,),
        ).fetchall()

        all_rows = conn.execute(
            """
            SELECT id, reference, buyer_handle, amount_sol, amount_naira, status, solana_tx_sig,
                   created_at, completed_at, merchant_id, routing_mode, settlement_status,
                   settlement_due_at, settled_at, payout_reference
            FROM orders
            WHERE merchant_id = ? OR buyer_handle IN (?, ?)
            ORDER BY id DESC
            LIMIT ?;
            """,
            (mid, norm_phone, wa_phone, safe_limit),
        ).fetchall()

        return {
            "summary": {
                "pending_t1_naira": round(float(agg["pending_t1_naira"] or 0.0), 2),
                "pending_t1_count": int(agg["pending_t1_count"] or 0),
                "settled_t1_naira": round(float(agg["settled_t1_naira"] or 0.0), 2),
                "settled_t1_count": int(agg["settled_t1_count"] or 0),
                "direct_paystack_naira": round(float(agg["direct_paystack_naira"] or 0.0), 2),
                "direct_paystack_count": int(agg["direct_paystack_count"] or 0),
            },
            "t1_orders": [_row_to_order_dict(r) for r in t1_rows],
            "all_orders": [_row_to_order_dict(r) for r in all_rows],
        }
    finally:
        if conn:
            conn.close()


def mark_t1_order_settled(
    reference: str,
    payout_reference: str,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Mark a completed platform_paystack_t1 order as SETTLED with a payout reference."""
    clean_order_ref = (reference or "").strip()
    clean_payout_ref = (payout_reference or "").strip()
    if not clean_order_ref:
        raise SolanaDBError("Order reference is required.")
    if not clean_payout_ref:
        raise SolanaDBError("Payout reference is required.")

    settled_at = _utc_now_iso()
    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            cursor = conn.execute(
                """
                UPDATE orders
                SET settlement_status = 'SETTLED',
                    settled_at = ?,
                    payout_reference = ?
                WHERE reference = ?
                  AND routing_mode = 'platform_paystack_t1'
                  AND status = 'COMPLETED';
                """,
                (settled_at, clean_payout_ref, clean_order_ref),
            )
            if cursor.rowcount == 0:
                raise SolanaDBError("Order not found or is not a completed T+1 Paystack order.")
            conn.execute("COMMIT;")
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            if isinstance(exc, SolanaDBError):
                raise
            raise SolanaDBError(f"Failed to mark T+1 order settled: {exc}") from exc
        finally:
            if conn:
                conn.close()

    order = get_order_by_reference(clean_order_ref, db_path)
    if not order:
        raise SolanaDBError("Settled order could not be reloaded.")
    return order


def update_merchant_profile_by_id(
    merchant_id: int,
    name: Optional[str] = None,
    email: Optional[str] = None,
    phone: Optional[str] = None,
    password: Optional[str] = None,
    phone_verified: Optional[bool] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Update editable merchant account fields by merchant_id and propagate email/phone changes safely."""
    mid = int(merchant_id)
    now_iso = _utc_now_iso()

    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            row = conn.execute(
                """
                SELECT id, name, email, phone, phone_verified
                FROM merchant_accounts
                WHERE id = ?;
                """,
                (mid,),
            ).fetchone()
            if not row:
                raise SolanaDBError("Merchant account not found.")

            old_email = (row["email"] or "").strip().lower()
            old_phone = row["phone"]

            updates = ["updated_at = ?"]
            params: List[Any] = [now_iso]

            if name is not None and name.strip():
                updates.append("name = ?")
                params.append(name.strip())

            clean_email = email.strip().lower() if email is not None else ""
            if clean_email:
                if "@" not in clean_email:
                    raise SolanaDBError("A valid email address is required.")
                dup_email = conn.execute(
                    "SELECT id FROM merchant_accounts WHERE email = ? AND id != ?;",
                    (clean_email, mid),
                ).fetchone()
                if dup_email:
                    raise SolanaDBError("Email is already registered to another account.")
                updates.append("email = ?")
                params.append(clean_email)
                conn.execute(
                    "UPDATE whatsapp_sessions SET bound_email = ?, updated_at = ? WHERE merchant_id = ?;",
                    (clean_email, now_iso, mid),
                )
                conn.execute(
                    "UPDATE merchant_subscriptions SET merchant_email = ? WHERE merchant_email = ? OR phone_handle = ?;",
                    (clean_email, old_email, old_phone),
                )

            phone_changed = False
            if phone is not None and phone.strip():
                digit_count = sum(1 for ch in phone if ch.isdigit())
                if digit_count < 8:
                    raise SolanaDBError("Phone number must contain at least 8 digits.")
                new_phone = _normalize_handle(phone)
                new_digits = re.sub(r"[^0-9]", "", new_phone)
                dup_phone = conn.execute(
                    "SELECT id FROM merchant_accounts WHERE phone = ? AND id != ?;",
                    (new_phone, mid),
                ).fetchone()
                if not dup_phone and len(new_digits) >= 7:
                    dup_phone = conn.execute(
                        "SELECT id FROM merchant_accounts WHERE "
                        "REPLACE(REPLACE(REPLACE(REPLACE(phone, '+', ''), ' ', ''), '-', ''), '@', '') = ? AND id != ?;",
                        (new_digits, mid),
                    ).fetchone()
                if dup_phone:
                    raise SolanaDBError("Phone number is already registered to another account.")
                if new_phone != old_phone:
                    phone_changed = True
                    updates.append("phone = ?")
                    params.append(new_phone)
                    updates.append("phone_verified = ?")
                    params.append(1 if phone_verified else 0)

                    conn.execute(
                        "UPDATE whatsapp_sessions SET bound_phone = ?, updated_at = ? WHERE merchant_id = ?;",
                        (new_phone, now_iso, mid),
                    )
                    existing_new_sub = conn.execute(
                        "SELECT phone_handle FROM merchant_subscriptions WHERE phone_handle = ?;",
                        (new_phone,),
                    ).fetchone()
                    if not existing_new_sub:
                        conn.execute(
                            "UPDATE merchant_subscriptions SET phone_handle = ? WHERE phone_handle = ?;",
                            (new_phone, old_phone),
                        )

                    old_wa_handle = _wallet_table_handle(old_phone)
                    new_wa_handle = _wallet_table_handle(new_phone)
                    old_bare_handle = old_phone.lstrip("@")
                    new_bare_handle = new_phone.lstrip("@")
                    if old_wa_handle != new_wa_handle:
                        new_exists = conn.execute(
                            "SELECT handle FROM users WHERE handle IN (?, ?);",
                            (new_wa_handle, new_bare_handle),
                        ).fetchone()
                        if not new_exists:
                            old_user = conn.execute(
                                "SELECT handle FROM users WHERE handle = ?;",
                                (old_wa_handle,),
                            ).fetchone()
                            if old_user:
                                conn.execute(
                                    "UPDATE users SET handle = ?, updated_at = ? WHERE handle = ?;",
                                    (new_wa_handle, now_iso, old_wa_handle),
                                )
                            else:
                                old_bare_user = conn.execute(
                                    "SELECT handle FROM users WHERE handle = ?;",
                                    (old_bare_handle,),
                                ).fetchone()
                                if old_bare_user:
                                    conn.execute(
                                        "UPDATE users SET handle = ?, updated_at = ? WHERE handle = ?;",
                                        (new_wa_handle, now_iso, old_bare_handle),
                                    )

            if not phone_changed and phone_verified is not None:
                updates.append("phone_verified = ?")
                params.append(1 if phone_verified else 0)

            if password is not None:
                if len(password) < 6:
                    raise SolanaDBError("Password must be at least 6 characters long.")
                pw_hash, salt = _hash_password(password)
                updates.append("password_hash = ?")
                updates.append("salt = ?")
                updates.append("password_set = 1")
                params.extend([pw_hash, salt])

            params.append(mid)
            conn.execute(
                f"UPDATE merchant_accounts SET {', '.join(updates)} WHERE id = ?;",
                tuple(params),
            )
            conn.execute("COMMIT;")
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            if isinstance(exc, SolanaDBError):
                raise
            raise SolanaDBError(f"Failed to update merchant profile: {exc}") from exc
        finally:
            if conn:
                conn.close()

    updated = get_merchant_by_id(mid, db_path)
    if not updated:
        raise SolanaDBError("Merchant account not found after update.")
    return updated


def update_merchant_profile(
    identifier: str,
    name: Optional[str] = None,
    wallet: Optional[str] = None,
    password: Optional[str] = None,
    wallet_type: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    ident = (identifier or "").strip().lower()
    norm_phone = _normalize_handle(ident) if not ("@" in ident) else ident

    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")

            row = conn.execute(
                "SELECT id, phone, email, name, pasted_wallet_pubkey FROM merchant_accounts WHERE email = ? OR phone = ?;",
                (ident, norm_phone),
            ).fetchone()

            if not row:
                raise SolanaDBError("Merchant account not found.")

            merchant_id = row["id"]
            phone = row["phone"]
            now_iso = _utc_now_iso()

            updates = ["updated_at = ?"]
            params: List[Any] = [now_iso]

            if name is not None and name.strip():
                updates.append("name = ?")
                params.append(name.strip())

            if wallet_type in VALID_WALLET_TYPES:
                updates.append("wallet_type = ?")
                params.append(wallet_type)
                conn.execute(
                    "UPDATE merchant_subscriptions SET wallet_type = ? WHERE phone_handle = ?;",
                    (wallet_type, phone),
                )

            if wallet is not None:
                updates.append("pasted_wallet_pubkey = ?")
                params.append(wallet.strip())
                # Also update merchant_subscriptions so payout routes correctly
                conn.execute(
                    "UPDATE merchant_subscriptions SET pasted_wallet_pubkey = ? WHERE phone_handle = ?;",
                    (wallet.strip(), phone),
                )

            if password is not None and len(password) >= 6:
                pw_hash, salt = _hash_password(password)
                updates.append("password_hash = ?")
                updates.append("salt = ?")
                updates.append("password_set = 1")
                params.extend([pw_hash, salt])

            params.append(merchant_id)
            conn.execute(
                f"UPDATE merchant_accounts SET {', '.join(updates)} WHERE id = ?;",
                tuple(params),
            )
            conn.execute("COMMIT;")

            return get_merchant_account(phone, db_path)  # type: ignore[return-value]
        except Exception as exc:
            if conn:
                conn.execute("ROLLBACK;")
            if isinstance(exc, SolanaDBError):
                raise
            raise SolanaDBError(f"Failed to update profile: {exc}") from exc
        finally:
            if conn:
                conn.close()


def get_subscription_by_email(email: str, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    norm_email = (email or "").strip().lower()
    if not norm_email:
        return None
    conn = None
    try:
        conn = _get_connection(db_path)
        row = conn.execute(
            """
            SELECT phone_handle, pasted_wallet_pubkey, plan_days,
                   subscription_start, subscription_end, is_active, merchant_email, wallet_type, token_code
            FROM merchant_subscriptions
            WHERE merchant_email = ?;
            """,
            (norm_email,),
        ).fetchone()
        if not row:
            return None
        tok_code = (row["token_code"] or "").strip() if "token_code" in row.keys() else ""
        if not tok_code and row["phone_handle"]:
            tok_row = conn.execute(
                """
                SELECT token_code FROM license_tokens
                WHERE redeemed_by_phone = ? AND status = 'REDEEMED'
                ORDER BY redeemed_at DESC
                LIMIT 1;
                """,
                (row["phone_handle"],),
            ).fetchone()
            if tok_row:
                tok_code = (tok_row["token_code"] or "").strip()
        end_dt = datetime.fromisoformat(row["subscription_end"])
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        now_dt = datetime.now(timezone.utc)
        rem_secs = max(0, int((end_dt - now_dt).total_seconds()))
        days_left = int(math.ceil(rem_secs / 86400)) if rem_secs > 0 else 0
        hours_left = int(math.ceil(rem_secs / 3600)) if rem_secs > 0 else 0
        is_valid = (end_dt > now_dt) and bool(row["is_active"])
        return {
            "phone_handle": row["phone_handle"],
            "wallet": row["pasted_wallet_pubkey"],
            "wallet_type": row["wallet_type"] if "wallet_type" in row.keys() and row["wallet_type"] else "non_custodial",
            "plan_days": row["plan_days"],
            "token_code": tok_code,
            "subscription_start": row["subscription_start"],
            "subscription_end": row["subscription_end"],
            "merchant_email": row["merchant_email"],
            "days_left": days_left,
            "hours_left": hours_left,
            "is_valid": is_valid,
        }
    finally:
        if conn:
            conn.close()


def _hash_otp_code(code: str) -> str:
    return hashlib.sha256((code or "").strip().encode("utf-8")).hexdigest()


def create_password_reset_code(
    identifier: str,
    ttl_minutes: int = 15,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Generate a 6-digit password reset code for an existing merchant account."""
    ident = (identifier or "").strip().lower()
    if not ident:
        raise SolanaDBError("Enter your registered phone number.")
    norm_phone = _canonicalize_phone_for_storage(ident) if "@" not in ident else ident
    now_dt = datetime.now(timezone.utc)
    expires_dt = now_dt + timedelta(minutes=max(1, int(ttl_minutes)))
    code = f"{secrets.randbelow(1000000):06d}"
    code_hash = _hash_otp_code(code)

    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            digit_candidates = _phone_lookup_digits_candidates(ident)
            row = conn.execute(
                "SELECT id, email, phone FROM merchant_accounts WHERE email = ? OR phone = ?;",
                (ident, norm_phone),
            ).fetchone()
            if not row and digit_candidates:
                placeholders = ",".join("?" for _ in digit_candidates)
                row = conn.execute(
                    f"SELECT id, email, phone FROM merchant_accounts WHERE "
                    f"REPLACE(REPLACE(REPLACE(REPLACE(phone, '+', ''), ' ', ''), '-', ''), '@', '') IN ({placeholders});",
                    tuple(digit_candidates),
                ).fetchone()
            if not row:
                raise SolanaDBError("No account found with that phone number.")

            mid = int(row["id"])
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "UPDATE password_reset_codes SET used_at = ? WHERE merchant_id = ? AND used_at IS NULL;",
                (now_dt.isoformat(), mid),
            )
            conn.execute(
                """
                INSERT INTO password_reset_codes (merchant_id, code_hash, expires_at, created_at)
                VALUES (?, ?, ?, ?);
                """,
                (mid, code_hash, expires_dt.isoformat(), now_dt.isoformat()),
            )
            conn.execute("COMMIT;")
            return {
                "merchant_id": mid,
                "email": row["email"],
                "phone": row["phone"],
                "code": code,
                "expires_at": expires_dt.isoformat(),
            }
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            if isinstance(exc, SolanaDBError):
                raise
            raise SolanaDBError(f"Failed to create reset code: {exc}") from exc
        finally:
            if conn:
                conn.close()


def reset_merchant_password_with_code(
    identifier: str,
    code: str,
    new_password: str,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify 6-digit reset code, update merchant password, and revoke active sessions."""
    ident = (identifier or "").strip().lower()
    clean_code = (code or "").strip()
    if not ident:
        raise SolanaDBError("Registered email or phone is required.")
    if not clean_code or len(clean_code) < 4:
        raise SolanaDBError("Enter the 6-digit reset code.")
    if not new_password or len(new_password) < 6:
        raise SolanaDBError("New password must be at least 6 characters long.")

    norm_phone = _canonicalize_phone_for_storage(ident) if "@" not in ident else ident
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    code_hash = _hash_otp_code(clean_code)

    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            digit_candidates = _phone_lookup_digits_candidates(ident)
            row = conn.execute(
                "SELECT id, phone FROM merchant_accounts WHERE email = ? OR phone = ?;",
                (ident, norm_phone),
            ).fetchone()
            if not row and digit_candidates:
                placeholders = ",".join("?" for _ in digit_candidates)
                row = conn.execute(
                    f"SELECT id, phone FROM merchant_accounts WHERE "
                    f"REPLACE(REPLACE(REPLACE(REPLACE(phone, '+', ''), ' ', ''), '-', ''), '@', '') IN ({placeholders});",
                    tuple(digit_candidates),
                ).fetchone()
            if not row:
                raise SolanaDBError("No account found with that phone number.")
            mid = int(row["id"])

            code_row = conn.execute(
                """
                SELECT id, code_hash, expires_at, used_at, COALESCE(failed_attempts, 0) AS failed_attempts
                FROM password_reset_codes
                WHERE merchant_id = ?
                ORDER BY id DESC LIMIT 1;
                """,
                (mid,),
            ).fetchone()
            if not code_row or code_row["used_at"] is not None:
                raise SolanaDBError("No active reset code found. Request a fresh code.")
            if int(code_row["failed_attempts"] or 0) >= 5:
                raise SolanaDBError("Too many incorrect attempts. Request a fresh recovery code.")
            if datetime.fromisoformat(code_row["expires_at"]) <= now_dt:
                raise SolanaDBError("Reset code expired. Request a new code.")
            if not secrets.compare_digest(code_row["code_hash"], code_hash):
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    "UPDATE password_reset_codes SET failed_attempts = COALESCE(failed_attempts, 0) + 1 WHERE id = ?;",
                    (int(code_row["id"]),),
                )
                conn.execute("COMMIT;")
                raise SolanaDBError("Invalid reset code. Check the 6-digit code and try again.")

            pw_hash, salt = _hash_password(new_password)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "UPDATE merchant_accounts SET password_hash = ?, salt = ?, password_set = 1, updated_at = ? WHERE id = ?;",
                (pw_hash, salt, now_iso, mid),
            )
            conn.execute(
                "UPDATE password_reset_codes SET used_at = ? WHERE id = ?;",
                (now_iso, int(code_row["id"])),
            )
            conn.execute("DELETE FROM merchant_sessions WHERE merchant_id = ?;", (mid,))
            conn.execute("COMMIT;")
            return get_merchant_by_id(mid, db_path)  # type: ignore[return-value]
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            if isinstance(exc, SolanaDBError):
                raise
            raise SolanaDBError(f"Failed to reset password: {exc}") from exc
        finally:
            if conn:
                conn.close()


def create_phone_verification_code(
    phone: str,
    ttl_minutes: int = 15,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Generate and store a 6-digit phone verification OTP code."""
    clean_raw = (phone or "").strip()
    digits_only = "".join(ch for ch in clean_raw if ch.isdigit())
    if len(digits_only) < 8:
        raise SolanaDBError("Enter a valid phone number with country code (at least 8 digits).")
    norm_phone = _normalize_handle(clean_raw)
    now_dt = datetime.now(timezone.utc)
    expires_dt = now_dt + timedelta(minutes=max(1, int(ttl_minutes)))
    code = f"{secrets.randbelow(1000000):06d}"

    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO phone_verification_codes (phone, code_hash, expires_at, created_at)
                VALUES (?, ?, ?, ?);
                """,
                (norm_phone, _hash_otp_code(code), expires_dt.isoformat(), now_dt.isoformat()),
            )
            conn.execute("COMMIT;")
            return {
                "phone": norm_phone,
                "code": code,
                "expires_at": expires_dt.isoformat(),
            }
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise SolanaDBError(f"Failed to issue verification code: {exc}") from exc
        finally:
            if conn:
                conn.close()


def verify_phone_verification_code(
    phone: str,
    code: str,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify a phone OTP code and return a short-lived verification token."""
    norm_phone = _normalize_handle((phone or "").strip())
    clean_code = (code or "").strip()
    if not clean_code or len(clean_code) < 4:
        raise SolanaDBError("Enter the 6-digit verification code.")

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    code_hash = _hash_otp_code(clean_code)

    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            row = conn.execute(
                """
                SELECT id, code_hash, expires_at, COALESCE(failed_attempts, 0) AS failed_attempts
                FROM phone_verification_codes
                WHERE phone = ?
                ORDER BY id DESC LIMIT 1;
                """,
                (norm_phone,),
            ).fetchone()
            if not row:
                raise SolanaDBError("No verification code sent for this number yet.")
            if int(row["failed_attempts"] or 0) >= 5:
                raise SolanaDBError("Too many incorrect attempts. Click Verify to request a new code.")
            if datetime.fromisoformat(row["expires_at"]) <= now_dt:
                raise SolanaDBError("Verification code expired. Click Verify to request a new code.")
            if not secrets.compare_digest(row["code_hash"], code_hash):
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    "UPDATE phone_verification_codes SET failed_attempts = COALESCE(failed_attempts, 0) + 1 WHERE id = ?;",
                    (int(row["id"]),),
                )
                conn.execute("COMMIT;")
                raise SolanaDBError("Incorrect phone verification code.")

            token = secrets.token_urlsafe(24)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "UPDATE phone_verification_codes SET verified_token = ?, verified_at = ? WHERE id = ?;",
                (token, now_iso, int(row["id"])),
            )
            conn.execute(
                "UPDATE merchant_accounts SET phone_verified = 1, updated_at = ? WHERE phone = ?;",
                (now_iso, norm_phone),
            )
            conn.execute("COMMIT;")
            return {
                "phone": norm_phone,
                "verified": True,
                "verification_token": token,
            }
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            if isinstance(exc, SolanaDBError):
                raise
            raise SolanaDBError(f"Failed to verify phone code: {exc}") from exc
        finally:
            if conn:
                conn.close()


def consume_phone_verification_token(
    phone: str,
    token: str,
    db_path: Optional[str] = None,
) -> bool:
    """Return True when the given verification_token matches a verified code for `phone`."""
    clean_tok = (token or "").strip()
    if not clean_tok or not (phone or "").strip():
        return False
    try:
        norm_phone = _normalize_handle(phone.strip())
    except SolanaDBError:
        return False

    conn = None
    try:
        conn = _get_connection(db_path)
        row = conn.execute(
            """
            SELECT verified_token, verified_at, expires_at
            FROM phone_verification_codes
            WHERE phone = ? AND verified_token = ? AND verified_at IS NOT NULL
            ORDER BY id DESC LIMIT 1;
            """,
            (norm_phone, clean_tok),
        ).fetchone()
        if not row:
            return False
        if datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc):
            return False
        return True
    finally:
        if conn:
            conn.close()


def get_platform_admin_stats(db_path: Optional[str] = None) -> Dict[str, Any]:
    """Return private founder/platform-wide metrics across bot users, merchants, sessions, and orders."""
    now_iso = _utc_now_iso()
    conn = None
    try:
        conn = _get_connection(db_path)

        u_stats = conn.execute(
            """
            SELECT
                COUNT(*) AS total_users,
                SUM(CASE WHEN wallet_type = 'custodial' THEN 1 ELSE 0 END) AS custodial_users,
                SUM(CASE WHEN wallet_type = 'non_custodial' THEN 1 ELSE 0 END) AS non_custodial_users
            FROM users;
            """
        ).fetchone()

        total_merchants = int(conn.execute("SELECT COUNT(*) FROM merchant_accounts;").fetchone()[0])

        wa_stats = conn.execute(
            """
            SELECT
                SUM(CASE WHEN status IN ('ONLINE', 'NEEDS_QR', 'STARTING') THEN 1 ELSE 0 END) AS active_sessions,
                SUM(CASE WHEN status = 'ONLINE' THEN 1 ELSE 0 END) AS online_sessions
            FROM whatsapp_sessions;
            """
        ).fetchone()

        active_licenses = int(
            conn.execute(
                "SELECT COUNT(*) FROM merchant_subscriptions WHERE is_active = 1 AND subscription_end > ?;",
                (now_iso,),
            ).fetchone()[0]
        )

        ord_stats = conn.execute(
            """
            SELECT
                COUNT(*) AS total_orders,
                SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END) AS completed_orders,
                COALESCE(SUM(CASE WHEN status = 'COMPLETED' THEN amount_naira ELSE 0 END), 0.0) AS completed_naira,
                COALESCE(SUM(CASE WHEN status = 'COMPLETED' THEN amount_sol ELSE 0 END), 0.0) AS completed_sol,
                COALESCE(SUM(CASE WHEN routing_mode = 'platform_paystack_t1' AND status = 'COMPLETED' AND settlement_status = 'HELD_T1' THEN amount_naira ELSE 0 END), 0.0) AS pending_t1_naira,
                COALESCE(SUM(CASE WHEN routing_mode = 'platform_paystack_t1' AND status = 'COMPLETED' AND settlement_status = 'HELD_T1' THEN 1 ELSE 0 END), 0) AS pending_t1_count,
                COALESCE(SUM(CASE WHEN routing_mode = 'platform_paystack_t1' AND settlement_status = 'SETTLED' THEN amount_naira ELSE 0 END), 0.0) AS settled_t1_naira
            FROM orders;
            """
        ).fetchone()

        t1_queue_rows = conn.execute(
            """
            SELECT
                o.id, o.reference, o.buyer_handle, o.amount_sol, o.amount_naira,
                o.status, o.solana_tx_sig, o.created_at, o.completed_at,
                o.merchant_id, o.routing_mode, o.settlement_status,
                o.settlement_due_at, o.settled_at, o.payout_reference,
                ma.name AS merchant_name, ma.phone AS merchant_phone,
                ms.payout_bank_name, ms.payout_account_number, ms.payout_account_name
            FROM orders o
            LEFT JOIN merchant_accounts ma ON ma.id = o.merchant_id
            LEFT JOIN merchant_settings ms ON ms.merchant_id = o.merchant_id
            WHERE o.routing_mode = 'platform_paystack_t1'
              AND o.status = 'COMPLETED'
              AND o.settlement_status = 'HELD_T1'
            ORDER BY o.id ASC;
            """
        ).fetchall()
        pending_t1_queue = [
            {
                **_row_to_order_dict(r),
                "merchant_name": r["merchant_name"] or "",
                "merchant_phone": r["merchant_phone"] or "",
                "payout_bank_name": (r["payout_bank_name"] or "").strip(),
                "payout_account_number": (r["payout_account_number"] or "").strip(),
                "payout_account_name": (r["payout_account_name"] or "").strip(),
            }
            for r in t1_queue_rows
        ]

        p2p_stats = conn.execute(
            """
            SELECT
                COUNT(*) AS total_p2p,
                SUM(CASE WHEN status = 'CONFIRMED' THEN 1 ELSE 0 END) AS confirmed_p2p
            FROM payment_requests;
            """
        ).fetchone()

        total_bounties = int(conn.execute("SELECT COUNT(*) FROM bounties;").fetchone()[0])

        merchant_rows = conn.execute(
            """
            SELECT
                ma.id, ma.name, ma.email, ma.phone, ma.phone_verified,
                ma.wallet_type, ma.pasted_wallet_pubkey, ma.created_at,
                ms.payment_routing_mode, ms.payout_bank_name, ms.payout_account_number,
                ms.payout_account_name, ms.paystack_secret_key_enc,
                ws.status AS wa_status
            FROM merchant_accounts ma
            LEFT JOIN merchant_settings ms ON ms.merchant_id = ma.id
            LEFT JOIN whatsapp_sessions ws ON ws.merchant_id = ma.id
            ORDER BY ma.id DESC
            LIMIT 100;
            """
        ).fetchall()

        routing_counts = {
            "own_paystack": 0,
            "platform_paystack_t1": 0,
            "own_opay_manual": 0,
        }
        merchants_list: List[Dict[str, Any]] = []
        for r in merchant_rows:
            mode = r["payment_routing_mode"]
            if mode not in VALID_PAYMENT_ROUTING_MODES:
                mode = "own_paystack" if r["paystack_secret_key_enc"] else "own_opay_manual"
            routing_counts[mode] = routing_counts.get(mode, 0) + 1
            merchants_list.append(
                {
                    "id": int(r["id"]),
                    "name": r["name"],
                    "email": r["email"],
                    "phone": r["phone"],
                    "phone_verified": bool(r["phone_verified"]),
                    "wallet_type": r["wallet_type"] if r["wallet_type"] in VALID_WALLET_TYPES else "custodial",
                    "wallet": r["pasted_wallet_pubkey"] or "",
                    "payment_routing_mode": mode,
                    "payout_bank_name": (r["payout_bank_name"] or "").strip(),
                    "payout_account_number": (r["payout_account_number"] or "").strip(),
                    "payout_account_name": (r["payout_account_name"] or "").strip(),
                    "wa_status": r["wa_status"] or "STOPPED",
                    "created_at": r["created_at"],
                }
            )

        user_rows = conn.execute(
            """
            SELECT handle, wallet_type, pubkey, created_at
            FROM users
            ORDER BY rowid DESC
            LIMIT 25;
            """
        ).fetchall()
        recent_users = [
            {
                "handle": ur["handle"],
                "wallet_type": ur["wallet_type"] if ur["wallet_type"] in VALID_WALLET_TYPES else "custodial",
                "pubkey": ur["pubkey"],
                "created_at": ur["created_at"],
            }
            for ur in user_rows
        ]

        return {
            "total_bot_users": int(u_stats["total_users"] or 0),
            "custodial_bot_users": int(u_stats["custodial_users"] or 0),
            "non_custodial_bot_users": int(u_stats["non_custodial_users"] or 0),
            "total_merchants": total_merchants,
            "active_whatsapp_sessions": int(wa_stats["active_sessions"] or 0),
            "online_whatsapp_sessions": int(wa_stats["online_sessions"] or 0),
            "active_licenses": active_licenses,
            "total_orders": int(ord_stats["total_orders"] or 0),
            "completed_orders": int(ord_stats["completed_orders"] or 0),
            "completed_naira_volume": round(float(ord_stats["completed_naira"] or 0.0), 2),
            "completed_sol_volume": round(float(ord_stats["completed_sol"] or 0.0), 4),
            "pending_t1_naira": round(float(ord_stats["pending_t1_naira"] or 0.0), 2),
            "pending_t1_count": int(ord_stats["pending_t1_count"] or 0),
            "settled_t1_naira": round(float(ord_stats["settled_t1_naira"] or 0.0), 2),
            "pending_t1_queue": pending_t1_queue,
            "total_p2p_requests": int(p2p_stats["total_p2p"] or 0),
            "confirmed_p2p_requests": int(p2p_stats["confirmed_p2p"] or 0),
            "total_bounties": total_bounties,
            "routing_breakdown": routing_counts,
            "merchants": merchants_list,
            "recent_bot_users": recent_users,
        }
    finally:
        if conn:
            conn.close()


def mark_merchant_playground_tested(merchant_id: int, db_path: Optional[str] = None) -> None:
    """Record that a merchant has tested at least one message in Bot Playground."""
    now_iso = _utc_now_iso()
    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "INSERT OR IGNORE INTO merchant_settings (merchant_id, updated_at) VALUES (?, ?);",
                (int(merchant_id), now_iso),
            )
            conn.execute(
                "UPDATE merchant_settings SET playground_tested = 1, updated_at = ? WHERE merchant_id = ?;",
                (now_iso, int(merchant_id)),
            )
            conn.execute("COMMIT;")
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            logger.debug("Could not mark playground_tested for merchant #%s: %s", merchant_id, exc)
        finally:
            if conn:
                conn.close()


def mark_merchant_wa_connected(merchant_id: int, db_path: Optional[str] = None) -> None:
    """Record that a merchant's WhatsApp session reached ONLINE status."""
    now_iso = _utc_now_iso()
    with _DB_LOCK:
        conn = None
        try:
            conn = _get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "INSERT OR IGNORE INTO merchant_settings (merchant_id, updated_at) VALUES (?, ?);",
                (int(merchant_id), now_iso),
            )
            conn.execute(
                "UPDATE merchant_settings SET wa_ever_connected = 1, updated_at = ? WHERE merchant_id = ? AND wa_ever_connected = 0;",
                (now_iso, int(merchant_id)),
            )
            conn.execute("COMMIT;")
        except Exception as exc:
            if conn:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            logger.debug("Could not mark wa_ever_connected for merchant #%s: %s", merchant_id, exc)
        finally:
            if conn:
                conn.close()


def get_merchant_progression(
    merchant_id: int,
    phone_handle: str,
    wallet_balance_sol: Optional[float] = None,
    wallet_balance_usdc: float = 0.0,
    wa_session: Optional[Dict[str, Any]] = None,
    is_devnet: bool = True,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Compute the merchant's 4-step Shop Launch Meter (0-100%), dynamic funding callout,
    Trust Score (0-100), and post-launch Merchant Ranks & Achievements.
    """
    mid = int(merchant_id)
    norm_phone = _normalize_handle(phone_handle)
    wa_phone = _wallet_table_handle(norm_phone)

    acc = get_merchant_by_id(mid, db_path=db_path)
    merchant = (acc or {}).get("merchant") or {}
    settings = get_merchant_settings(mid, include_secrets=False, db_path=db_path)

    wa_live = bool(
        wa_session and (wa_session.get("connected") or str(wa_session.get("status") or "").upper() == "ONLINE")
    )
    if wa_live and not settings.get("wa_ever_connected"):
        mark_merchant_wa_connected(mid, db_path=db_path)
        settings["wa_ever_connected"] = True

    conn = None
    try:
        conn = _get_connection(db_path)
        completed_orders = int(
            conn.execute(
                "SELECT COUNT(*) FROM orders WHERE merchant_id = ? AND status = 'COMPLETED';",
                (mid,),
            ).fetchone()[0]
        )
        confirmed_p2p = int(
            conn.execute(
                "SELECT COUNT(*) FROM payment_requests WHERE seller_handle IN (?, ?) AND status = 'CONFIRMED';",
                (norm_phone, wa_phone),
            ).fetchone()[0]
        )
        paid_bounties = int(
            conn.execute(
                "SELECT COUNT(*) FROM bounties WHERE creator_handle IN (?, ?) AND status = 'PAID';",
                (norm_phone, wa_phone),
            ).fetchone()[0]
        )
        wa_row = conn.execute(
            "SELECT status, connected_at FROM whatsapp_sessions WHERE merchant_id = ?;",
            (mid,),
        ).fetchone()
    finally:
        if conn:
            conn.close()

    # 1. 4-Step Shop Launch Meter (+25% each)
    sub = (acc or {}).get("subscription") or {}
    admin_emails = {"daniyung07@gmail.com"}
    for chunk in os.getenv("ADMIN_EMAILS", "").split(","):
        c = chunk.strip().lower()
        if c:
            admin_emails.add(c)
    default_admin = (os.getenv("MERCHANT_EMAIL") or "").strip().lower()
    if default_admin:
        admin_emails.add(default_admin)
    is_admin_acct = (merchant.get("email") or "").strip().lower() in admin_emails
    license_active = bool(is_admin_acct or (sub and sub.get("is_valid")))
    routing_mode = str(settings.get("payment_routing_mode") or "own_opay_manual").lower()
    has_bank_payout = bool((settings.get("payout_bank_name") or "").strip()) and bool(
        (settings.get("payout_account_number") or "").strip()
    )
    routing_saved = bool(
        settings.get("routing_configured")
        or routing_mode in ("own_paystack", "platform_paystack_t1")
        or settings.get("has_custom_paystack_key")
        or has_bank_payout
    )
    options_saved = bool(
        settings.get("options_configured")
        or str(settings.get("bot_display_name") or "Solabort").strip() not in ("", "Solabort", "HivePay")
        or float(settings.get("sol_naira_rate") or 93500.0) != 93500.0
    )
    playground_tested = bool(settings.get("playground_tested"))
    shop_and_bot_ready = options_saved and playground_tested
    whatsapp_launched = wa_live

    launch_steps = [
        {
            "key": "activate_license",
            "title": "Activate Merchant License",
            "points": 25,
            "completed": license_active,
            "target_page": "license",
            "action_label": "Active" if license_active else "Activate License",
            "description": "Activate a free pass or Pro license on License & Billing to unlock live merchant bot tools.",
        },
        {
            "key": "payout_routing",
            "title": "Pick How You Get Paid",
            "points": 25,
            "completed": routing_saved,
            "target_page": "paystack",
            "action_label": "Saved" if routing_saved else "Choose Routing",
            "description": "Save your choice on Paystack & Bank (Own Paystack Key, Solabort T+1, or Payout Bank).",
        },
        {
            "key": "shop_brand_rate",
            "title": "Set Shop Name, ₦/SOL Rate & Test Bot",
            "points": 25,
            "completed": shop_and_bot_ready,
            "options_saved": options_saved,
            "playground_tested": playground_tested,
            "target_page": "playground" if (options_saved and not playground_tested) else "options",
            "action_label": (
                "Ready"
                if shop_and_bot_ready
                else ("Test 1 Msg" if options_saved else "Customize Shop")
            ),
            "description": "Set your brand name & rate on Bot Options, then test one message in Bot Playground.",
        },
        {
            "key": "whatsapp_live",
            "title": "Connect WhatsApp & Go Live",
            "points": 25,
            "completed": whatsapp_launched,
            "target_page": "whatsapp",
            "action_label": "ONLINE" if wa_live else ("Reconnect" if settings.get("wa_ever_connected") else "Scan QR"),
            "description": "Scan your QR on WhatsApp QR until status hits ONLINE to launch your shop.",
        },
    ]
    completed_steps = sum(1 for st in launch_steps if st["completed"])
    launch_percent = completed_steps * 25
    graduated = launch_percent >= 100

    sol_bal = float(wallet_balance_sol) if isinstance(wallet_balance_sol, (int, float)) else 0.0
    usdc_bal = float(wallet_balance_usdc or 0.0)
    funding_mode_label = "Claim +0.5 Practice SOL" if is_devnet else "Fund Shop Wallet (SOL / USDC)"
    funding_step = {
        "mode": "sandbox" if is_devnet else "mainnet",
        "title": funding_mode_label,
        "description": (
            "Top up your Devnet sandbox wallet with free test SOL for instant command testing."
            if is_devnet
            else "Deposit SOL or USDC into your shop wallet to settle customer orders live."
        ),
        "completed": sol_bal > 0.0 or usdc_bal > 0.0,
        "target_page": "transfers",
        "action_kind": "faucet" if is_devnet else "transfers",
        "action_label": "Claim +0.5 SOL" if is_devnet else "Deposit Funds",
    }

    # 2. Trust Score Meter (0 -> 100, +20 each)
    wallet_bound = bool((merchant.get("wallet") or "").strip())
    liquidity_ok = sol_bal > 0.1
    trust_items = [
        {
            "key": "wallet_bound",
            "label": "Wallet bound",
            "points": 20,
            "completed": wallet_bound,
            "target_page": "wallet",
        },
        {
            "key": "license_active",
            "label": "Active merchant license",
            "points": 20,
            "completed": license_active,
            "target_page": "license",
        },
        {
            "key": "routing_saved",
            "label": "Anti-fraud / Paystack routing saved",
            "points": 20,
            "completed": routing_saved,
            "target_page": "paystack",
        },
        {
            "key": "liquidity_funded",
            "label": "Liquidity in wallet > 0.1 SOL",
            "points": 20,
            "completed": liquidity_ok,
            "target_page": "transfers",
        },
        {
            "key": "whatsapp_connected",
            "label": "WhatsApp connected",
            "points": 20,
            "completed": wa_live,
            "target_page": "whatsapp",
        },
    ]
    trust_score = sum(item["points"] for item in trust_items if item["completed"])

    # 3. Post-Setup Merchant Ranks & Achievements
    total_trades = completed_orders + confirmed_p2p
    if total_trades >= 50:
        tier = "Power Merchant"
        tier_index = 3
        next_tier = None
        next_tier_target = 50
        tier_progress = 100
    elif total_trades >= 10:
        tier = "Verified Trader"
        tier_index = 2
        next_tier = "Power Merchant"
        next_tier_target = 50
        tier_progress = min(100, int(round(((total_trades - 10) / 40.0) * 100)))
    elif total_trades >= 1:
        tier = "Starter"
        tier_index = 1
        next_tier = "Verified Trader"
        next_tier_target = 10
        tier_progress = min(100, int(round((total_trades / 10.0) * 100)))
    else:
        tier = "Newcomer"
        tier_index = 0
        next_tier = "Starter"
        next_tier_target = 1
        tier_progress = 0

    uptime_streak_days = 0
    connected_at_iso = (wa_session or {}).get("connected_at") or (wa_row["connected_at"] if wa_row else None)
    if wa_live and connected_at_iso:
        try:
            conn_dt = datetime.fromisoformat(str(connected_at_iso).replace("Z", "+00:00"))
            if conn_dt.tzinfo is None:
                conn_dt = conn_dt.replace(tzinfo=timezone.utc)
            uptime_streak_days = max(1, (datetime.now(timezone.utc) - conn_dt).days + 1)
        except Exception:
            uptime_streak_days = 1
    elif wa_live:
        uptime_streak_days = 1

    autopilot_badge = routing_mode in ("own_paystack", "platform_paystack_t1")
    badges = [
        {
            "key": "first_trade",
            "title": "First Trade",
            "unlocked": total_trades >= 1,
            "description": "Complete your first customer !buy or !confirm order.",
        },
        {
            "key": "auto_pilot",
            "title": "Auto-Pilot",
            "unlocked": autopilot_badge,
            "description": "Upgrade from manual DM checks to instant Paystack API checkout.",
        },
        {
            "key": "bounty_host",
            "title": "Bounty Host",
            "unlocked": paid_bounties >= 1,
            "description": "Lock and pay out your first on-chain !bounty.",
        },
        {
            "key": "uptime_streak_days",
            "title": "Bot Online Streak",
            "unlocked": uptime_streak_days >= 1,
            "gold": uptime_streak_days >= 7,
            "days": uptime_streak_days,
            "description": f"Bot Online: {uptime_streak_days}-day streak (7+ days for Gold).",
        },
    ]

    ranks_payload = {
        "graduated": graduated,
        "tier": tier,
        "tier_index": tier_index,
        "next_tier": next_tier,
        "total_trades": total_trades,
        "completed_orders": completed_orders,
        "confirmed_p2p": confirmed_p2p,
        "paid_bounties": paid_bounties,
        "next_tier_target": next_tier_target,
        "progress_percent": tier_progress,
        "uptime_streak_days": uptime_streak_days,
        "wa_online": wa_live,
        "badges": badges,
    }

    return {
        "funding_mode_label": funding_mode_label,
        "launch_meter": {
            "percent": launch_percent,
            "completed_count": completed_steps,
            "total_steps": 4,
            "graduated": graduated,
            "funding_mode_label": funding_mode_label,
            "steps": launch_steps,
            "funding_step": funding_step,
        },
        "trust_score": {
            "score": trust_score,
            "max_score": 100,
            "items": trust_items,
        },
        "ranks": ranks_payload,
        "merchant_ranks": ranks_payload,
    }


def get_system_kv(key: str, db_path: Optional[str] = None) -> Optional[str]:
    """Read a global runtime configuration key from system_kv."""
    clean_key = (key or "").strip()
    if not clean_key:
        return None
    conn = _get_connection(db_path)
    try:
        row = conn.execute("SELECT v FROM system_kv WHERE k = ?;", (clean_key,)).fetchone()
        return str(row["v"]) if row and row["v"] is not None else None
    finally:
        conn.close()


def set_system_kv(key: str, value: str, db_path: Optional[str] = None) -> None:
    """Persist a global runtime configuration key in system_kv."""
    clean_key = (key or "").strip()
    if not clean_key:
        return
    now = _utc_now_iso()
    with _DB_LOCK:
        conn = _get_connection(db_path)
        try:
            conn.execute(
                """
                INSERT INTO system_kv (k, v, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(k) DO UPDATE SET v = excluded.v, updated_at = excluded.updated_at;
                """,
                (clean_key, str(value), now),
            )
            conn.commit()
        finally:
            conn.close()


def upsert_push_subscription(
    merchant_id: int,
    endpoint: str,
    p256dh: str,
    auth: str,
    user_agent: str = "",
    db_path: Optional[str] = None,
) -> None:
    """Store or update a browser Web Push subscription for a merchant."""
    now = _utc_now_iso()
    with _DB_LOCK:
        conn = _get_connection(db_path)
        try:
            conn.execute(
                """
                INSERT INTO push_subscriptions (merchant_id, endpoint, p256dh, auth, user_agent, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(endpoint) DO UPDATE SET
                    merchant_id = excluded.merchant_id,
                    p256dh = excluded.p256dh,
                    auth = excluded.auth,
                    user_agent = excluded.user_agent,
                    updated_at = excluded.updated_at;
                """,
                (int(merchant_id), endpoint.strip(), p256dh.strip(), auth.strip(), (user_agent or "")[:240], now, now),
            )
            conn.commit()
        finally:
            conn.close()


def list_push_subscriptions(merchant_id: int, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return all saved Web Push subscriptions for a merchant."""
    conn = _get_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT id, merchant_id, endpoint, p256dh, auth, user_agent, created_at, updated_at
            FROM push_subscriptions
            WHERE merchant_id = ?
            ORDER BY id DESC;
            """,
            (int(merchant_id),),
        ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "merchant_id": int(r["merchant_id"]),
                "endpoint": str(r["endpoint"]),
                "p256dh": str(r["p256dh"]),
                "auth": str(r["auth"]),
                "user_agent": str(r["user_agent"] or ""),
                "created_at": str(r["created_at"] or ""),
                "updated_at": str(r["updated_at"] or ""),
            }
            for r in rows
        ]
    finally:
        conn.close()


def count_push_subscriptions(merchant_id: int, db_path: Optional[str] = None) -> int:
    """Count active Web Push subscriptions stored for a merchant."""
    conn = _get_connection(db_path)
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM push_subscriptions WHERE merchant_id = ?;",
            (int(merchant_id),),
        ).fetchone()
        return int(row["cnt"]) if row else 0
    finally:
        conn.close()


def has_push_subscriptions(merchant_id: int, db_path: Optional[str] = None) -> bool:
    """Return True if a merchant has at least one registered Web Push subscription."""
    return count_push_subscriptions(merchant_id, db_path=db_path) > 0


def delete_push_subscription(
    merchant_id: int,
    endpoint: Optional[str] = None,
    db_path: Optional[str] = None,
) -> int:
    """Remove a specific endpoint (or all endpoints) for a merchant."""
    with _DB_LOCK:
        conn = _get_connection(db_path)
        try:
            if endpoint:
                cur = conn.execute(
                    "DELETE FROM push_subscriptions WHERE merchant_id = ? AND endpoint = ?;",
                    (int(merchant_id), endpoint.strip()),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM push_subscriptions WHERE merchant_id = ?;",
                    (int(merchant_id),),
                )
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()


def delete_push_subscription_by_endpoint(endpoint: str, db_path: Optional[str] = None) -> int:
    """Prune an expired or gone Web Push endpoint across all merchants."""
    clean_ep = (endpoint or "").strip()
    if not clean_ep:
        return 0
    with _DB_LOCK:
        conn = _get_connection(db_path)
        try:
            cur = conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?;", (clean_ep,))
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()


def create_sell_order(
    seller_handle: str,
    amount_sol: float,
    rate_naira: float,
    amount_naira: float,
    *,
    merchant_id: Optional[int] = None,
    seller_pubkey: str = "",
    bank_code: str = "",
    bank_name: str = "",
    account_number: str = "",
    account_name: str = "",
    payout_mode: str = "manual_merchant",
    payout_reference: str = "",
    sol_tx_sig: str = "",
    pending_tx_id: str = "",
    status: str = "AWAITING_SOL",
    notes: str = "",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a SOL -> Naira off-ramp sell order."""
    norm_seller = _normalize_handle(seller_handle)
    amt = float(amount_sol)
    if amt <= 0:
        raise SolanaDBError("Sell amount must be greater than zero.")
    ref = f"sol_sell_{uuid.uuid4().hex[:12]}"
    now = _utc_now_iso()
    with _DB_LOCK:
        conn = _get_connection(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.execute(
                """
                INSERT INTO sell_orders (
                    reference, merchant_id, seller_handle, seller_pubkey,
                    amount_sol, rate_naira, amount_naira,
                    bank_code, bank_name, account_number, account_name,
                    payout_mode, payout_reference, sol_tx_sig, pending_tx_id,
                    status, notes, created_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    ref,
                    int(merchant_id) if merchant_id is not None else None,
                    norm_seller,
                    (seller_pubkey or "").strip(),
                    round(amt, 6),
                    round(float(rate_naira), 2),
                    round(float(amount_naira), 2),
                    (bank_code or "").strip(),
                    (bank_name or "").strip(),
                    (account_number or "").strip(),
                    (account_name or "").strip(),
                    (payout_mode or "manual_merchant").strip(),
                    (payout_reference or "").strip(),
                    (sol_tx_sig or "").strip(),
                    (pending_tx_id or "").strip(),
                    (status or "AWAITING_SOL").strip().upper(),
                    (notes or "").strip(),
                    now,
                    now,
                    now if (status or "").strip().upper() in ("PAID_OUT", "PAYOUT_SENT") else None,
                ),
            )
            order_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM sell_orders WHERE id = ?;", (order_id,)).fetchone()
            conn.execute("COMMIT;")
            return dict(row)
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()


def get_sell_order(
    order_id: Optional[int] = None,
    reference: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch a sell_orders row by numeric id or reference."""
    conn = _get_connection(db_path)
    try:
        if order_id is not None:
            row = conn.execute("SELECT * FROM sell_orders WHERE id = ?;", (int(order_id),)).fetchone()
        elif reference:
            row = conn.execute("SELECT * FROM sell_orders WHERE reference = ?;", (reference.strip(),)).fetchone()
        else:
            return None
        return dict(row) if row else None
    finally:
        conn.close()


def update_sell_order(
    order_id: int,
    *,
    status: Optional[str] = None,
    sol_tx_sig: Optional[str] = None,
    pending_tx_id: Optional[str] = None,
    payout_mode: Optional[str] = None,
    payout_reference: Optional[str] = None,
    bank_code: Optional[str] = None,
    bank_name: Optional[str] = None,
    account_number: Optional[str] = None,
    account_name: Optional[str] = None,
    notes: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Update fields on an existing sell_orders row."""
    updates: List[str] = []
    params: List[Any] = []
    now = _utc_now_iso()
    for col, val in (
        ("status", status.strip().upper() if status is not None else None),
        ("sol_tx_sig", sol_tx_sig.strip() if sol_tx_sig is not None else None),
        ("pending_tx_id", pending_tx_id.strip() if pending_tx_id is not None else None),
        ("payout_mode", payout_mode.strip() if payout_mode is not None else None),
        ("payout_reference", payout_reference.strip() if payout_reference is not None else None),
        ("bank_code", bank_code.strip() if bank_code is not None else None),
        ("bank_name", bank_name.strip() if bank_name is not None else None),
        ("account_number", account_number.strip() if account_number is not None else None),
        ("account_name", account_name.strip() if account_name is not None else None),
        ("notes", notes.strip() if notes is not None else None),
    ):
        if val is not None:
            updates.append(f"{col} = ?")
            params.append(val)
    if not updates:
        return get_sell_order(order_id=order_id, db_path=db_path)
    updates.append("updated_at = ?")
    params.append(now)
    if status and status.strip().upper() in ("PAID_OUT", "PAYOUT_SENT"):
        updates.append("completed_at = COALESCE(completed_at, ?)")
        params.append(now)
    params.append(int(order_id))

    with _DB_LOCK:
        conn = _get_connection(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(f"UPDATE sell_orders SET {', '.join(updates)} WHERE id = ?;", params)
            row = conn.execute("SELECT * FROM sell_orders WHERE id = ?;", (int(order_id),)).fetchone()
            conn.execute("COMMIT;")
            return dict(row) if row else None
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()


def list_sell_orders(
    merchant_id: Optional[int] = None,
    seller_handle: Optional[str] = None,
    limit: int = 30,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List recent SOL -> Naira sell orders."""
    clauses: List[str] = []
    params: List[Any] = []
    if merchant_id is not None:
        clauses.append("merchant_id = ?")
        params.append(int(merchant_id))
    if seller_handle:
        clauses.append("seller_handle = ?")
        params.append(_normalize_handle(seller_handle))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit or 30), 200)))
    conn = _get_connection(db_path)
    try:
        rows = conn.execute(
            f"SELECT * FROM sell_orders {where} ORDER BY id DESC LIMIT ?;",
            params,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def create_swap_order(
    user_handle: str,
    from_token: str,
    to_token: str,
    in_amount: float,
    out_amount: float,
    rate: float,
    *,
    merchant_id: Optional[int] = None,
    user_pubkey: str = "",
    route_label: str = "",
    cluster: str = "devnet",
    mode: str = "devnet_simulated",
    tx_sig: str = "",
    pending_tx_id: str = "",
    status: str = "COMPLETED",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Record a SOL <-> SPL swap order or sandbox simulation."""
    norm_user = _normalize_handle(user_handle)
    ref = f"sol_swap_{uuid.uuid4().hex[:12]}"
    now = _utc_now_iso()
    with _DB_LOCK:
        conn = _get_connection(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.execute(
                """
                INSERT INTO swap_orders (
                    reference, merchant_id, user_handle, user_pubkey,
                    from_token, to_token, in_amount, out_amount, rate,
                    route_label, cluster, mode, tx_sig, pending_tx_id, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    ref,
                    int(merchant_id) if merchant_id is not None else None,
                    norm_user,
                    (user_pubkey or "").strip(),
                    (from_token or "").strip().upper(),
                    (to_token or "").strip().upper(),
                    round(float(in_amount), 6),
                    round(float(out_amount), 6),
                    round(float(rate), 6),
                    (route_label or "").strip(),
                    (cluster or "devnet").strip().lower(),
                    (mode or "devnet_simulated").strip(),
                    (tx_sig or "").strip(),
                    (pending_tx_id or "").strip(),
                    (status or "COMPLETED").strip().upper(),
                    now,
                ),
            )
            swap_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM swap_orders WHERE id = ?;", (swap_id,)).fetchone()
            conn.execute("COMMIT;")
            return dict(row)
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()


def update_swap_order(
    swap_id: int,
    *,
    status: Optional[str] = None,
    tx_sig: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    updates: List[str] = []
    params: List[Any] = []
    if status is not None:
        updates.append("status = ?")
        params.append(status.strip().upper())
    if tx_sig is not None:
        updates.append("tx_sig = ?")
        params.append(tx_sig.strip())
    if not updates:
        return None
    params.append(int(swap_id))
    with _DB_LOCK:
        conn = _get_connection(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(f"UPDATE swap_orders SET {', '.join(updates)} WHERE id = ?;", params)
            row = conn.execute("SELECT * FROM swap_orders WHERE id = ?;", (int(swap_id),)).fetchone()
            conn.execute("COMMIT;")
            return dict(row) if row else None
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()


def list_swap_orders(
    merchant_id: Optional[int] = None,
    user_handle: Optional[str] = None,
    limit: int = 30,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if merchant_id is not None:
        clauses.append("merchant_id = ?")
        params.append(int(merchant_id))
    if user_handle:
        clauses.append("user_handle = ?")
        params.append(_normalize_handle(user_handle))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit or 30), 200)))
    conn = _get_connection(db_path)
    try:
        rows = conn.execute(
            f"SELECT * FROM swap_orders {where} ORDER BY id DESC LIMIT ?;",
            params,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# Automatically initialize tables when solana_db is imported.
init_db()
