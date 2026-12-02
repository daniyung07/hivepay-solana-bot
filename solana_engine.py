"""
solana_engine.py
Standalone Solana blockchain engine using `solders` and `solana` (solana-py).
Supports both Custodial signing (MessageV0 VersionedTransaction) and
Non-Custodial unsigned transaction payloads + Solana Pay links/verification.
"""

import base64
import json
import os
import threading
import time
import urllib.parse
from typing import Any, Dict, Optional, Sequence, Tuple, Union

import httpx
from solana.rpc.api import Client
from solana.rpc.commitment import Confirmed
from solana.rpc.core import RPCException
from solana.rpc.types import TxOpts
from solders.compute_budget import set_compute_unit_limit, set_compute_unit_price
from solders.keypair import Keypair
from solders.message import Message, MessageV0
from solders.pubkey import Pubkey
from solders.signature import Signature
from solders.system_program import TransferParams, transfer
from solders.transaction import Transaction, VersionedTransaction
from solders.transaction_status import TransactionConfirmationStatus

from config import (
    SOLANA_CLUSTER,
    SOLANA_RPC_URL,
    SOLANA_USDC_MINT,
    get_priority_fee_microlamports,
    get_solana_cluster,
    get_solana_rpc_url,
    get_solana_usdc_mint,
    is_mainnet,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DEVNET_RPC_URL = SOLANA_RPC_URL
LAMPORTS_PER_SOL = 1_000_000_000

# Standard Solana base transaction fee is 5,000 lamports (0.000005 SOL).
# Default escrow drain fee reserves 5,000 lamports (adjustable up to 10,000 lamports).
DEFAULT_FEE_LAMPORTS = 5_000
MAX_CONFIRM_RETRIES = 3
RPC_TIMEOUT_SECONDS = 20.0
READ_RPC_TIMEOUT_SECONDS = 4.5
_BALANCE_CACHE_TTL_SECONDS = 10.0
_BALANCE_CACHE_LOCK = threading.Lock()
_BALANCE_LAMPORTS_CACHE: Dict[Tuple[str, str], Tuple[float, int]] = {}
_USDC_BALANCE_CACHE: Dict[Tuple[str, str, str], Tuple[float, float]] = {}
_MARKET_RATES_CACHE_TTL_SECONDS = 300.0
_MARKET_RATES_FALLBACK_TTL_SECONDS = 60.0
_MARKET_RATES_LOCK = threading.Lock()
_MARKET_RATES_CACHE: Optional[Tuple[float, float, float, float, str]] = None


def get_sol_market_rates(sol_naira_rate: float = 93500.0) -> Dict[str, Any]:
    """Return cached SOL/USD, USD/NGN, and SOL/NGN conversion rates with fast offline fallback."""
    global _MARKET_RATES_CACHE
    try:
        configured_sol_ngn = float(sol_naira_rate or 93500.0)
    except (TypeError, ValueError):
        configured_sol_ngn = 93500.0
    if configured_sol_ngn <= 0:
        configured_sol_ngn = 93500.0

    try:
        default_usd_ngn = float(os.getenv("USD_NAIRA_RATE", "1600.0").strip() or "1600.0")
    except (TypeError, ValueError):
        default_usd_ngn = 1600.0
    if default_usd_ngn <= 0:
        default_usd_ngn = 1600.0

    now = time.monotonic()
    with _MARKET_RATES_LOCK:
        cached = _MARKET_RATES_CACHE
        if cached is not None and cached[0] > now:
            _, cached_usd, cached_usd_ngn, _, source = cached
            sol_usd = cached_usd if cached_usd > 0 else round(max(1.0, configured_sol_ngn / default_usd_ngn), 2)
            usd_ngn = cached_usd_ngn if cached_usd_ngn > 0 else round(configured_sol_ngn / sol_usd, 2)
            return {
                "sol_usd": round(sol_usd, 2),
                "usd_ngn": round(usd_ngn, 2),
                "sol_ngn": round(configured_sol_ngn, 2),
                "source": source,
            }

    sol_usd = 0.0
    usd_ngn = default_usd_ngn
    source = "fallback"
    try:
        resp = httpx.get(
            "https://api.coingecko.com/api/v3/simple/price",
            params={"ids": "solana", "vs_currencies": "usd,ngn"},
            timeout=1.5,
        )
        if resp.status_code == 200:
            sol_data = (resp.json() or {}).get("solana") or {}
            live_usd = float(sol_data.get("usd") or 0.0)
            live_ngn = float(sol_data.get("ngn") or 0.0)
            if live_usd > 0:
                sol_usd = round(live_usd, 2)
                usd_ngn = round(live_ngn / live_usd, 2) if live_ngn > 0 else round(configured_sol_ngn / sol_usd, 2)
                source = "coingecko"
    except Exception:
        pass

    if sol_usd <= 0:
        sol_usd = round(max(1.0, configured_sol_ngn / default_usd_ngn), 2)
        usd_ngn = round(default_usd_ngn, 2)

    ttl = _MARKET_RATES_CACHE_TTL_SECONDS if source == "coingecko" else _MARKET_RATES_FALLBACK_TTL_SECONDS
    with _MARKET_RATES_LOCK:
        _MARKET_RATES_CACHE = (now + ttl, sol_usd, usd_ngn, configured_sol_ngn, source)

    return {
        "sol_usd": round(sol_usd, 2),
        "usd_ngn": round(usd_ngn, 2),
        "sol_ngn": round(configured_sol_ngn, 2),
        "source": source,
    }


def clear_balance_cache(pubkey_str: Optional[Union[str, Pubkey]] = None) -> None:
    """Clear cached SOL/USDC balances for a single address or all addresses."""
    with _BALANCE_CACHE_LOCK:
        if pubkey_str is None:
            _BALANCE_LAMPORTS_CACHE.clear()
            _USDC_BALANCE_CACHE.clear()
            return
        pk = str(pubkey_str).strip()
        for key in [k for k in _BALANCE_LAMPORTS_CACHE if k[0] == pk]:
            _BALANCE_LAMPORTS_CACHE.pop(key, None)
        for key in [k for k in _USDC_BALANCE_CACHE if k[0] == pk]:
            _USDC_BALANCE_CACHE.pop(key, None)


class SolanaEngineError(Exception):
    """Base exception for all Solana Devnet engine failures."""


class InsufficientFundsError(SolanaEngineError):
    """Raised when a wallet lacks enough SOL for the transfer + network fee."""


class NetworkTimeoutError(SolanaEngineError):
    """Raised when the Solana Devnet RPC node times out or is unreachable."""


class BlockhashExpiredError(SolanaEngineError):
    """Raised when a transaction blockhash expires before on-chain confirmation."""


def _resolve_rpc_url(rpc_url: Optional[str] = None) -> str:
    """Resolve the active Solana RPC URL dynamically from env/config when not overridden."""
    cleaned = (rpc_url or "").strip() if isinstance(rpc_url, str) else ""
    return cleaned or get_solana_rpc_url()


def get_rpc_client(rpc_url: Optional[str] = None) -> Client:
    """Create a configured Solana RPC client connected to the configured cluster."""
    return Client(_resolve_rpc_url(rpc_url), timeout=RPC_TIMEOUT_SECONDS)


def _cluster_query_suffix() -> str:
    cluster = get_solana_cluster()
    if cluster == "mainnet-beta":
        return ""
    return f"?cluster={urllib.parse.quote(cluster)}"


def build_tx_explorer_url(signature: Union[str, Signature]) -> str:
    """Return a clickable Solana Explorer URL for a transaction signature."""
    return f"https://explorer.solana.com/tx/{str(signature)}{_cluster_query_suffix()}"


def build_address_explorer_url(pubkey: Union[str, Pubkey]) -> str:
    """Return a clickable Solana Explorer URL for a wallet address."""
    return f"https://explorer.solana.com/address/{str(pubkey)}{_cluster_query_suffix()}"


BLACKLISTED_SOLANA_ADDRESSES = frozenset(
    {
        "11111111111111111111111111111111",
        "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
        "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
        "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL",
        "NativeLoader1111111111111111111111111111111",
        "So11111111111111111111111111111111111111112",
        "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr",
        "Memo1UhkJRfHyvLMcVucJwxXeuD728EqVDDwQDxFMNo",
        "ComputeBudget111111111111111111111111111111",
    }
)
_BLACKLISTED_ADDRESS_PREFIXES = (
    "Sysvar",
    "Vote111",
    "Stake111",
    "BPFLoader",
    "Config111",
    "AddressLookupTab1e",
)


def is_valid_pubkey(pubkey_str: str, allow_off_curve: bool = False) -> bool:
    """Return True if pubkey_str is a valid user Base58 Solana public key (excluding system/program IDs)."""
    if not pubkey_str or not isinstance(pubkey_str, str):
        return False
    cleaned = pubkey_str.strip()
    if len(cleaned) < 32 or len(cleaned) > 44:
        return False
    if cleaned in BLACKLISTED_SOLANA_ADDRESSES or cleaned.startswith(_BLACKLISTED_ADDRESS_PREFIXES):
        return False
    try:
        pk = Pubkey.from_string(cleaned)
        if not allow_off_curve and not pk.is_on_curve():
            return False
        return True
    except Exception:
        return False


def load_keypair_from_secret(
    secret_data: Union[Keypair, str, bytes, bytearray, Sequence[int]],
) -> Keypair:
    """
    Load or derive a Solders Keypair from multiple stored formats:
    - An existing Keypair instance
    - A JSON string array of 64 ints (e.g. "[12, 45, ...]")
    - A Base58-encoded private key string
    - Raw 64-byte bytes/bytearray or list of integers
    """
    if isinstance(secret_data, Keypair):
        return secret_data

    try:
        if isinstance(secret_data, (bytes, bytearray)):
            return Keypair.from_bytes(bytes(secret_data))

        if isinstance(secret_data, list):
            return Keypair.from_bytes(bytes(secret_data))

        if isinstance(secret_data, str):
            cleaned = secret_data.strip()
            if not cleaned:
                raise SolanaEngineError("Secret key string is empty.")

            # JSON byte array format stored in SQLite or .env
            if cleaned.startswith("["):
                byte_list = json.loads(cleaned)
                if not isinstance(byte_list, list):
                    raise SolanaEngineError("JSON secret key must be a list of integers.")
                return Keypair.from_bytes(bytes(byte_list))

            # Fallback: Base58 private key string
            return Keypair.from_base58_string(cleaned)

        raise SolanaEngineError(f"Unsupported secret key type: {type(secret_data).__name__}")
    except SolanaEngineError:
        raise
    except Exception as exc:
        raise SolanaEngineError(f"Failed to load Solana Keypair: {exc}") from exc


def _load_master_keypair() -> Keypair:
    """Load the backup Master Devnet Treasury Keypair from MASTER_SECRET_JSON in .env."""
    raw_secret = os.getenv("MASTER_SECRET_JSON", "").strip()
    if not raw_secret:
        raise SolanaEngineError(
            "Public Devnet airdrop failed and MASTER_SECRET_JSON is not set in .env."
        )
    return load_keypair_from_secret(raw_secret)


def _parse_pubkey(pubkey_str: Union[str, Pubkey]) -> Pubkey:
    """Validate and convert a public key string into a Solders Pubkey object."""
    if isinstance(pubkey_str, Pubkey):
        return pubkey_str
    try:
        cleaned = str(pubkey_str).strip()
        return Pubkey.from_string(cleaned)
    except Exception as exc:
        raise SolanaEngineError(f"Invalid Solana public key '{pubkey_str}': {exc}") from exc


def _classify_rpc_error(exc: Exception) -> SolanaEngineError:
    """Translate raw RPC or HTTP errors into clear, actionable engine exceptions."""
    msg = str(exc)
    lower_msg = msg.lower()
    cluster_name = "Mainnet" if is_mainnet() else "Devnet"

    if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError, TimeoutError)) or (
        "timed out" in lower_msg or "timeout" in lower_msg or "connection" in lower_msg
    ):
        return NetworkTimeoutError(f"Solana {cluster_name} RPC timed out or is unreachable: {msg}")

    if "blockhash not found" in lower_msg or "block height exceeded" in lower_msg or "expired" in lower_msg:
        return BlockhashExpiredError(f"Transaction blockhash expired before confirmation: {msg}")

    if (
        "insufficient funds" in lower_msg
        or "insufficient lamports" in lower_msg
        or "attempt to debit an account but found no record" in lower_msg
    ):
        return InsufficientFundsError(f"Insufficient SOL balance for transaction: {msg}")

    return SolanaEngineError(f"Solana RPC error: {msg}")


def get_balance_lamports(pubkey_str: Union[str, Pubkey], rpc_url: Optional[str] = None) -> int:
    """Fetch the raw wallet balance in lamports (1 SOL = 1,000,000,000 lamports)."""
    pubkey = _parse_pubkey(pubkey_str)
    resolved_rpc = _resolve_rpc_url(rpc_url)
    cache_key = (str(pubkey), resolved_rpc)
    now = time.monotonic()
    with _BALANCE_CACHE_LOCK:
        cached = _BALANCE_LAMPORTS_CACHE.get(cache_key)
        if cached and (now - cached[0]) < _BALANCE_CACHE_TTL_SECONDS:
            return cached[1]

    client = Client(resolved_rpc, timeout=READ_RPC_TIMEOUT_SECONDS)
    try:
        resp = client.get_balance(pubkey, commitment=Confirmed)
        val = int(resp.value)
        with _BALANCE_CACHE_LOCK:
            _BALANCE_LAMPORTS_CACHE[cache_key] = (time.monotonic(), val)
        return val
    except Exception as exc:
        raise _classify_rpc_error(exc) from exc


def get_balance(pubkey_str: Union[str, Pubkey], rpc_url: Optional[str] = None) -> float:
    """Fetch the wallet balance converted to SOL."""
    lamports = get_balance_lamports(pubkey_str, rpc_url=rpc_url)
    return round(lamports / LAMPORTS_PER_SOL, 9)


def get_usdc_balance(
    pubkey_str: Union[str, Pubkey],
    usdc_mint: Optional[str] = None,
    rpc_url: Optional[str] = None,
) -> float:
    """Fetch the SPL USDC token balance for a wallet address via Solana JSON-RPC."""
    pubkey = _parse_pubkey(pubkey_str)
    mint = (usdc_mint or get_solana_usdc_mint() or "").strip()
    if not mint:
        return 0.0

    resolved_rpc = _resolve_rpc_url(rpc_url)
    cache_key = (str(pubkey), mint, resolved_rpc)
    now = time.monotonic()
    with _BALANCE_CACHE_LOCK:
        cached = _USDC_BALANCE_CACHE.get(cache_key)
        if cached and (now - cached[0]) < _BALANCE_CACHE_TTL_SECONDS:
            return cached[1]

    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getTokenAccountsByOwner",
        "params": [
            str(pubkey),
            {"mint": mint},
            {"encoding": "jsonParsed"},
        ],
    }

    try:
        resp = httpx.post(resolved_rpc, json=payload, timeout=READ_RPC_TIMEOUT_SECONDS)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or data.get("error"):
            return 0.0
        accounts = (data.get("result") or {}).get("value") or []
        total = 0.0
        for item in accounts:
            try:
                token_amount = (
                    item.get("account", {})
                    .get("data", {})
                    .get("parsed", {})
                    .get("info", {})
                    .get("tokenAmount", {})
                )
                ui_amt = token_amount.get("uiAmount")
                if ui_amt is None:
                    ui_amt = token_amount.get("uiAmountString")
                if ui_amt is not None:
                    total += float(ui_amt)
            except (TypeError, ValueError, AttributeError):
                continue
        res_val = round(total, 6)
        with _BALANCE_CACHE_LOCK:
            _USDC_BALANCE_CACHE[cache_key] = (time.monotonic(), res_val)
        return res_val
    except Exception:
        return 0.0


def _build_transfer_instructions(sender_pubkey: Pubkey, recipient_pubkey: Pubkey, lamports: int) -> list:
    """Build transfer instruction list, prepending ComputeBudget priority fees when configured (Mainnet)."""
    ixs = []
    priority_fee = get_priority_fee_microlamports()
    if priority_fee > 0:
        ixs.append(set_compute_unit_limit(50_000))
        ixs.append(set_compute_unit_price(priority_fee))
    ixs.append(
        transfer(
            TransferParams(
                from_pubkey=sender_pubkey,
                to_pubkey=recipient_pubkey,
                lamports=lamports,
            )
        )
    )
    return ixs


def _send_lamports_v0(
    sender_keypair: Keypair,
    recipient_pubkey: Pubkey,
    lamports: int,
    rpc_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Core V0 transaction builder, signer, broadcaster, and confirmer.
    Automatically retries up to MAX_CONFIRM_RETRIES if a blockhash expires
    or a transient network timeout occurs.
    """
    if lamports <= 0:
        raise SolanaEngineError("Transfer amount must be greater than 0 lamports.")

    client = get_rpc_client(rpc_url)
    last_error: Optional[Exception] = None

    for attempt in range(1, MAX_CONFIRM_RETRIES + 1):
        try:
            # 1. Build SystemProgram transfer instructions (with ComputeBudget priority fees on Mainnet)
            ixs = _build_transfer_instructions(
                sender_pubkey=sender_keypair.pubkey(),
                recipient_pubkey=recipient_pubkey,
                lamports=lamports,
            )

            # 2. Fetch fresh recent blockhash & last valid block height
            bh_resp = client.get_latest_blockhash(commitment=Confirmed)
            recent_blockhash = bh_resp.value.blockhash
            last_valid_block_height = bh_resp.value.last_valid_block_height

            # 3. Compile MessageV0 and sign VersionedTransaction
            msg = MessageV0.try_compile(
                payer=sender_keypair.pubkey(),
                instructions=ixs,
                address_lookup_table_accounts=[],
                recent_blockhash=recent_blockhash,
            )
            signed_tx = VersionedTransaction(msg, [sender_keypair])

            # 4. Submit transaction with preflight checks enabled
            opts = TxOpts(
                skip_preflight=False,
                preflight_commitment=Confirmed,
                max_retries=3,
            )
            send_resp = client.send_transaction(signed_tx, opts=opts)
            tx_sig: Signature = send_resp.value

            # 5. Confirm on-chain up to last_valid_block_height
            confirm_resp = client.confirm_transaction(
                tx_sig,
                commitment=Confirmed,
                sleep_seconds=0.5,
                last_valid_block_height=last_valid_block_height,
            )

            # Verify no on-chain execution error occurred inside the confirmed slot
            if confirm_resp.value and confirm_resp.value[0].err is not None:
                raise SolanaEngineError(
                    f"Transaction confirmed with on-chain error: {confirm_resp.value[0].err}"
                )

            sig_str = str(tx_sig)
            clear_balance_cache(sender_keypair.pubkey())
            clear_balance_cache(recipient_pubkey)
            return {
                "signature": sig_str,
                "explorer_url": build_tx_explorer_url(sig_str),
                "amount_sol": round(lamports / LAMPORTS_PER_SOL, 9),
                "lamports": lamports,
            }

        except Exception as exc:
            classified = _classify_rpc_error(exc)
            last_error = classified

            # Never retry if the wallet genuinely lacks funds
            if isinstance(classified, InsufficientFundsError):
                raise classified from exc

            # Retry on blockhash expiration or transient RPC network timeout
            if isinstance(classified, (BlockhashExpiredError, NetworkTimeoutError)) and attempt < MAX_CONFIRM_RETRIES:
                time.sleep(0.75 * attempt)
                continue

            raise classified from exc

    raise last_error or SolanaEngineError("Transaction failed after maximum retry attempts.")


def _effective_fee_lamports(base_fee: int = DEFAULT_FEE_LAMPORTS) -> int:
    """Return total base + priority fee lamports needed for a transfer on the active cluster."""
    pf = get_priority_fee_microlamports()
    priority_lamports = (50_000 * pf + 999_999) // 1_000_000 if pf > 0 else 0
    return max(5_000, int(base_fee)) + priority_lamports


def send_sol(
    sender_keypair: Keypair,
    recipient_pubkey_str: Union[str, Pubkey],
    amount_sol: float,
    rpc_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Send SOL on the active Solana cluster using a VersionedTransaction (MessageV0).

    Args:
        sender_keypair: Signer Keypair paying the amount and network fee.
        recipient_pubkey_str: Destination Solana address.
        amount_sol: Amount of SOL to transfer (> 0).

    Returns:
        dict containing 'signature', 'explorer_url', 'amount_sol', and 'lamports'.
    """
    if amount_sol <= 0:
        raise SolanaEngineError("Transfer amount must be greater than 0 SOL.")

    recipient_pubkey = _parse_pubkey(recipient_pubkey_str)
    lamports = int(round(amount_sol * LAMPORTS_PER_SOL))
    if lamports <= 0:
        raise SolanaEngineError("Transfer amount is too small (less than 1 lamport).")

    # Pre-flight balance check to fail fast with a clear message before hitting RPC broadcast
    available_lamports = get_balance_lamports(sender_keypair.pubkey(), rpc_url=rpc_url)
    required_lamports = lamports + _effective_fee_lamports()

    if available_lamports < required_lamports:
        avail_sol = available_lamports / LAMPORTS_PER_SOL
        req_sol = required_lamports / LAMPORTS_PER_SOL
        raise InsufficientFundsError(
            f"Insufficient balance: wallet has {avail_sol:.6f} SOL, "
            f"but needs {req_sol:.6f} SOL (including network fee)."
        )

    return _send_lamports_v0(
        sender_keypair=sender_keypair,
        recipient_pubkey=recipient_pubkey,
        lamports=lamports,
        rpc_url=rpc_url,
    )


def request_airdrop_or_drip(
    pubkey_str: Union[str, Pubkey],
    drip_sol: float = 0.5,
    rpc_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Fund a new Devnet/Testnet wallet.
    Permanently blocked on Solana Mainnet to prevent draining real treasury SOL.
    First tries the public Solana Devnet airdrop faucet; if rate-limited or offline,
    automatically drips `drip_sol` from the Master Devnet Treasury wallet (.env).

    Returns:
        dict with 'signature', 'explorer_url', 'amount_sol', and 'method' ('airdrop' or 'master_drip').
    """
    if is_mainnet():
        raise SolanaEngineError(
            "Faucet and welcome SOL drips are disabled on Solana Mainnet to protect real treasury funds."
        )

    if drip_sol <= 0:
        raise SolanaEngineError("Drip amount must be greater than 0 SOL.")

    resolved_rpc = _resolve_rpc_url(rpc_url)
    target_pubkey = _parse_pubkey(pubkey_str)
    lamports = int(round(drip_sol * LAMPORTS_PER_SOL))
    client = Client(resolved_rpc, timeout=6.0)

    # Attempt 1: Public Solana Devnet Faucet Airdrop
    try:
        airdrop_resp = client.request_airdrop(target_pubkey, lamports, commitment=Confirmed)
        tx_sig: Signature = airdrop_resp.value
        client.confirm_transaction(tx_sig, commitment=Confirmed, sleep_seconds=0.5)
        sig_str = str(tx_sig)
        clear_balance_cache(target_pubkey)
        return {
            "signature": sig_str,
            "explorer_url": build_tx_explorer_url(sig_str),
            "amount_sol": drip_sol,
            "method": "airdrop",
        }
    except Exception:
        # Public faucet frequently rate-limits (HTTP 429); fall back to Master Treasury drip
        pass

    # Attempt 2: Fallback Drip from Master Treasury Keypair (Devnet/Testnet only)
    try:
        master_kp = _load_master_keypair()
        if str(master_kp.pubkey()) == str(target_pubkey):
            raise SolanaEngineError("Target wallet is the Master Treasury itself and public faucet failed.")

        clear_balance_cache(master_kp.pubkey())
        tx_result = send_sol(
            sender_keypair=master_kp,
            recipient_pubkey_str=target_pubkey,
            amount_sol=drip_sol,
            rpc_url=resolved_rpc,
        )
        clear_balance_cache(target_pubkey)
        tx_result["method"] = "master_drip"
        return tx_result
    except InsufficientFundsError as exc:
        raise SolanaEngineError(
            "Solana Devnet public faucet is temporarily rate-limited and the local fallback drip wallet has 0 SOL. "
            "Copy your wallet address to https://faucet.solana.com for free test SOL, or retry shortly."
        ) from exc


def fund_escrow(
    creator_keypair: Keypair,
    escrow_keypair: Keypair,
    amount_sol: float,
    rpc_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Lock bounty funds from a creator's wallet into a dedicated bounty escrow wallet.
    Enforces a minimum 0.002 SOL floor so the brand-new escrow account exceeds
    Solana's rent-exemption threshold (~0.00089 SOL) and retains fee buffer.
    """
    if amount_sol < 0.002:
        raise SolanaEngineError(
            "Minimum bounty amount is 0.002 SOL so the escrow wallet stays rent-exempt."
        )

    return send_sol(
        sender_keypair=creator_keypair,
        recipient_pubkey_str=escrow_keypair.pubkey(),
        amount_sol=amount_sol,
        rpc_url=rpc_url,
    )


def release_escrow(
    escrow_keypair: Keypair,
    winner_pubkey_str: Union[str, Pubkey],
    fee_lamports: int = DEFAULT_FEE_LAMPORTS,
    rpc_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Drain an escrow wallet completely to the bounty winner's address,
    deducting the estimated network transaction fee (plus Mainnet priority fee).
    Draining to 0 lamports cleanly closes the temporary escrow account without rent errors.
    """
    effective_fee = _effective_fee_lamports(fee_lamports)

    winner_pubkey = _parse_pubkey(winner_pubkey_str)
    escrow_lamports = get_balance_lamports(escrow_keypair.pubkey(), rpc_url=rpc_url)

    if escrow_lamports <= effective_fee:
        escrow_sol = escrow_lamports / LAMPORTS_PER_SOL
        raise InsufficientFundsError(
            f"Escrow wallet balance ({escrow_sol:.6f} SOL) is too low to cover the network fee."
        )

    payout_lamports = escrow_lamports - effective_fee
    return _send_lamports_v0(
        sender_keypair=escrow_keypair,
        recipient_pubkey=winner_pubkey,
        lamports=payout_lamports,
        rpc_url=rpc_url,
    )


def sweep_sol(
    sender_keypair: Keypair,
    recipient_pubkey_str: Union[str, Pubkey],
    fee_lamports: int = DEFAULT_FEE_LAMPORTS,
    rpc_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Withdraw the entire SOL balance of a custodial wallet to an external address minus the network fee."""
    effective_fee = _effective_fee_lamports(fee_lamports)
    recipient_pubkey = _parse_pubkey(recipient_pubkey_str)
    if str(sender_keypair.pubkey()) == str(recipient_pubkey):
        raise SolanaEngineError("Destination wallet cannot be the same as the source wallet.")
    available_lamports = get_balance_lamports(sender_keypair.pubkey(), rpc_url=rpc_url)
    if available_lamports <= effective_fee:
        avail_sol = available_lamports / LAMPORTS_PER_SOL
        raise InsufficientFundsError(
            f"Wallet balance ({avail_sol:.6f} SOL) is too low to cover the {effective_fee / LAMPORTS_PER_SOL:.6f} SOL network fee."
        )
    payout_lamports = available_lamports - effective_fee
    return _send_lamports_v0(
        sender_keypair=sender_keypair,
        recipient_pubkey=recipient_pubkey,
        lamports=payout_lamports,
        rpc_url=rpc_url,
    )


def build_solana_pay_url(
    recipient_pubkey_str: Union[str, Pubkey],
    amount_sol: float,
    reference_pubkey_str: Optional[Union[str, Pubkey]] = None,
    label: str = "Solabort Solana Bot",
    message: str = "",
    spl_token: Optional[str] = None,
) -> str:
    """Build a standard Solana Pay URI (`solana:<recipient>?amount=...`) for wallet apps."""
    if amount_sol <= 0:
        raise SolanaEngineError("Solana Pay amount must be greater than 0 SOL.")
    recipient_pk = _parse_pubkey(recipient_pubkey_str)
    amount_str = f"{amount_sol:.9f}".rstrip("0").rstrip(".")
    params: Dict[str, str] = {"amount": amount_str}
    if spl_token:
        params["spl-token"] = str(_parse_pubkey(spl_token))
    if reference_pubkey_str:
        params["reference"] = str(_parse_pubkey(reference_pubkey_str))
    if label:
        params["label"] = label
    if message:
        params["message"] = message
    query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return f"solana:{str(recipient_pk)}?{query}"


def build_unsigned_transfer(
    sender_pubkey_str: Union[str, Pubkey],
    recipient_pubkey_str: Union[str, Pubkey],
    amount_sol: float,
    memo: str = "",
    rpc_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Build an unsigned legacy Solana transfer transaction payload (Base64) and a Solana Pay deep link
    so a non-custodial user can approve and sign in Phantom, Solflare, or Backpack.
    """
    if amount_sol <= 0:
        raise SolanaEngineError("Transfer amount must be greater than 0 SOL.")

    sender_pk = _parse_pubkey(sender_pubkey_str)
    recipient_pk = _parse_pubkey(recipient_pubkey_str)
    lamports = int(round(amount_sol * LAMPORTS_PER_SOL))
    if lamports <= 0:
        raise SolanaEngineError("Transfer amount is too small (less than 1 lamport).")

    reference_pubkey = str(Keypair().pubkey())
    client = get_rpc_client(rpc_url)

    try:
        bh_resp = client.get_latest_blockhash(commitment=Confirmed)
        recent_blockhash = bh_resp.value.blockhash
        last_valid_block_height = bh_resp.value.last_valid_block_height
    except Exception as exc:
        raise _classify_rpc_error(exc) from exc

    ixs = _build_transfer_instructions(
        sender_pubkey=sender_pk,
        recipient_pubkey=recipient_pk,
        lamports=lamports,
    )
    msg = Message.new_with_blockhash(ixs, sender_pk, recent_blockhash)
    unsigned_tx = Transaction.new_unsigned(msg)
    unsigned_tx_b64 = base64.b64encode(bytes(unsigned_tx)).decode("ascii")

    solana_pay_url = build_solana_pay_url(
        recipient_pubkey_str=recipient_pk,
        amount_sol=amount_sol,
        reference_pubkey_str=reference_pubkey,
        label="Solabort Solana Bot",
        message=memo or f"Send {amount_sol:g} SOL",
    )

    return {
        "sender_pubkey": str(sender_pk),
        "recipient_pubkey": str(recipient_pk),
        "amount_sol": round(lamports / LAMPORTS_PER_SOL, 9),
        "lamports": lamports,
        "recent_blockhash": str(recent_blockhash),
        "last_valid_block_height": int(last_valid_block_height),
        "reference_pubkey": reference_pubkey,
        "unsigned_tx_b64": unsigned_tx_b64,
        "solana_pay_url": solana_pay_url,
        "cluster": get_solana_cluster(),
    }


def verify_transaction_signature(
    tx_sig_str: str,
    rpc_url: Optional[str] = None,
    expected_sender: Optional[str] = None,
    expected_recipient: Optional[str] = None,
    expected_lamports: Optional[int] = None,
    expected_token: str = "SOL",
    expected_token_amount: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Verify on-chain confirmation status and optional sender/recipient/amount invariants
    for an externally signed Solana transaction signature.
    """
    cleaned = (tx_sig_str or "").strip()
    try:
        sig = Signature.from_string(cleaned)
    except Exception as exc:
        return {
            "verified": False,
            "signature": cleaned,
            "explorer_url": "",
            "error": f"Invalid Solana transaction signature format: {exc}",
        }

    client = get_rpc_client(rpc_url)
    try:
        resp = client.get_signature_statuses([sig], search_transaction_history=True)
    except Exception as exc:
        raise _classify_rpc_error(exc) from exc

    status = resp.value[0] if resp.value else None
    if status is None:
        return {
            "verified": False,
            "signature": str(sig),
            "explorer_url": build_tx_explorer_url(sig),
            "error": "Transaction signature not found on-chain yet. Wait a few seconds and retry.",
        }

    if status.err is not None:
        return {
            "verified": False,
            "signature": str(sig),
            "explorer_url": build_tx_explorer_url(sig),
            "error": f"Transaction failed on-chain: {status.err}",
        }

    conf_status = status.confirmation_status
    is_confirmed = (
        conf_status in (TransactionConfirmationStatus.Confirmed, TransactionConfirmationStatus.Finalized)
        or status.confirmations is None
        or (isinstance(status.confirmations, int) and status.confirmations > 0)
    )
    if not is_confirmed:
        return {
            "verified": False,
            "signature": str(sig),
            "explorer_url": build_tx_explorer_url(sig),
            "error": "Transaction is still being processed on Solana. Retry !verify shortly.",
        }

    if any(
        val is not None
        for val in (expected_sender, expected_recipient, expected_lamports, expected_token_amount)
    ):
        try:
            tx_resp = client.get_transaction(
                sig,
                encoding="jsonParsed",
                max_supported_transaction_version=0,
            )
            tx_payload = json.loads(tx_resp.to_json()) if hasattr(tx_resp, "to_json") else {}
        except Exception as exc:
            raise _classify_rpc_error(exc) from exc

        tx_result = tx_payload.get("result") if isinstance(tx_payload, dict) else None
        if not tx_result:
            return {
                "verified": False,
                "signature": str(sig),
                "explorer_url": build_tx_explorer_url(sig),
                "error": "Transaction details could not be loaded on-chain yet.",
            }

        meta = tx_result.get("meta") or {}
        if meta.get("err") is not None:
            return {
                "verified": False,
                "signature": str(sig),
                "explorer_url": build_tx_explorer_url(sig),
                "error": f"Transaction failed on-chain: {meta.get('err')}",
            }

        msg = ((tx_result.get("transaction") or {}).get("message") or {})
        raw_keys = msg.get("accountKeys") or []
        account_keys = []
        signers = set()
        for idx_k, item in enumerate(raw_keys):
            if isinstance(item, dict):
                pk_s = str(item.get("pubkey") or "")
                account_keys.append(pk_s)
                if item.get("signer") or idx_k == 0:
                    signers.add(pk_s)
            elif isinstance(item, str):
                account_keys.append(item)
                if idx_k == 0:
                    signers.add(item)

        if expected_sender and expected_sender not in signers:
            return {
                "verified": False,
                "signature": str(sig),
                "explorer_url": build_tx_explorer_url(sig),
                "error": "On-chain transaction signer does not match your bound wallet.",
            }

        instructions = list(msg.get("instructions") or [])
        for inner in meta.get("innerInstructions") or []:
            if isinstance(inner, dict):
                instructions.extend(inner.get("instructions") or [])

        tok_upper = (expected_token or "SOL").strip().upper()
        if tok_upper == "SOL" and expected_recipient and expected_lamports is not None:
            matched_sol = False
            min_lamports = max(1, int(expected_lamports) - 1)
            pre_b = meta.get("preBalances") or []
            post_b = meta.get("postBalances") or []
            for idx_k, pk_s in enumerate(account_keys):
                if pk_s == expected_recipient and idx_k < len(pre_b) and idx_k < len(post_b):
                    if (int(post_b[idx_k]) - int(pre_b[idx_k])) >= min_lamports:
                        matched_sol = True
                        break
            if not matched_sol:
                for ix in instructions:
                    parsed = ix.get("parsed") if isinstance(ix, dict) else None
                    if not isinstance(parsed, dict):
                        continue
                    if parsed.get("type") == "transfer":
                        info = parsed.get("info") or {}
                        if (
                            info.get("destination") == expected_recipient
                            and int(info.get("lamports") or 0) >= min_lamports
                        ):
                            matched_sol = True
                            break
            if not matched_sol:
                return {
                    "verified": False,
                    "signature": str(sig),
                    "explorer_url": build_tx_explorer_url(sig),
                    "error": "On-chain transaction recipient or SOL amount does not match this request.",
                }
        elif tok_upper == "USDC" and expected_recipient and expected_token_amount is not None:
            matched_usdc = False
            min_usdc = float(expected_token_amount) * 0.9999
            pre_tok = {}
            for tb in meta.get("preTokenBalances") or []:
                idx_tb = tb.get("accountIndex")
                amt_tb = float(((tb.get("uiTokenAmount") or {}).get("uiAmount")) or 0.0)
                pre_tok[(idx_tb, tb.get("mint"))] = amt_tb
            for tb in meta.get("postTokenBalances") or []:
                idx_tb = tb.get("accountIndex")
                mint_tb = tb.get("mint")
                owner_tb = tb.get("owner") or ""
                acct_pk = account_keys[idx_tb] if isinstance(idx_tb, int) and idx_tb < len(account_keys) else ""
                expected_mint = get_solana_usdc_mint()
                if mint_tb == expected_mint and (owner_tb == expected_recipient or acct_pk == expected_recipient):
                    after_amt = float(((tb.get("uiTokenAmount") or {}).get("uiAmount")) or 0.0)
                    before_amt = pre_tok.get((idx_tb, mint_tb), 0.0)
                    if (after_amt - before_amt) >= min_usdc:
                        matched_usdc = True
                        break
            if not matched_usdc:
                for ix in instructions:
                    parsed = ix.get("parsed") if isinstance(ix, dict) else None
                    if not isinstance(parsed, dict):
                        continue
                    if parsed.get("type") in ("transfer", "transferChecked"):
                        info = parsed.get("info") or {}
                        dest = info.get("destination") or ""
                        tok_amt = float(((info.get("tokenAmount") or {}).get("uiAmount")) or 0.0)
                        if dest == expected_recipient and tok_amt >= min_usdc:
                            matched_usdc = True
                            break
            if not matched_usdc:
                return {
                    "verified": False,
                    "signature": str(sig),
                    "explorer_url": build_tx_explorer_url(sig),
                    "error": "On-chain transaction recipient or USDC amount does not match this request.",
                }

    return {
        "verified": True,
        "signature": str(sig),
        "explorer_url": build_tx_explorer_url(sig),
        "error": None,
    }


def find_transaction_by_reference(
    reference_pubkey_str: str,
    rpc_url: str = DEVNET_RPC_URL,
) -> Optional[str]:
    """
    Look up the newest confirmed transaction referencing `reference_pubkey_str`
    (populated automatically when a user scans a Solana Pay QR / deep link).
    """
    if not reference_pubkey_str or not is_valid_pubkey(reference_pubkey_str, allow_off_curve=True):
        return None
    ref_pk = _parse_pubkey(reference_pubkey_str)
    client = get_rpc_client(rpc_url)
    try:
        resp = client.get_signatures_for_address(ref_pk, limit=1, commitment=Confirmed)
    except Exception as exc:
        raise _classify_rpc_error(exc) from exc

    entries = resp.value or []
    for entry in entries:
        if entry.err is None:
            return str(entry.signature)
    return None
