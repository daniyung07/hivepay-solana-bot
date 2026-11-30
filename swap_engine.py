"""
swap_engine.py
SOL <-> SPL token swap engine powered by Jupiter Swap API (v1/v6).
- Fetches live market quotes via Jupiter API (with graceful CoinGecko/configured fallback).
- Executes real on-chain VersionedTransaction swaps on Solana Mainnet (custodial or unsigned for Phantom /sign).
- On Solana Devnet (where Jupiter pools do not exist), returns live market quotes and transparent
  sandbox simulation results without faking an on-chain Mainnet transaction hash.
"""

import base64
import logging
import os
from typing import Any, Dict, Optional

import httpx
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction

from config import SOLANA_CLUSTER, SOLANA_RPC_URL
import solana_engine

logger = logging.getLogger(__name__)

JUPITER_QUOTE_URLS = (
    "https://lite-api.jup.ag/swap/v1/quote",
    "https://quote-api.jup.ag/v6/quote",
)
JUPITER_SWAP_URLS = (
    "https://lite-api.jup.ag/swap/v1/swap",
    "https://quote-api.jup.ag/v6/swap",
)

# Canonical Solana token metadata (Mainnet mints used for Jupiter quotes & Mainnet swaps)
SUPPORTED_TOKENS: Dict[str, Dict[str, Any]] = {
    "SOL": {
        "symbol": "SOL",
        "name": "Solana",
        "mint": "So11111111111111111111111111111111111111112",
        "decimals": 9,
        "fallback_usd": None,  # Uses live SOL/USD rate
    },
    "USDC": {
        "symbol": "USDC",
        "name": "USD Coin",
        "mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
        "decimals": 6,
        "fallback_usd": 1.0,
    },
    "USDT": {
        "symbol": "USDT",
        "name": "Tether USD",
        "mint": "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
        "decimals": 6,
        "fallback_usd": 1.0,
    },
    "BONK": {
        "symbol": "BONK",
        "name": "Bonk",
        "mint": "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263",
        "decimals": 5,
        "fallback_usd": 0.000025,
    },
    "JUP": {
        "symbol": "JUP",
        "name": "Jupiter",
        "mint": "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN",
        "decimals": 6,
        "fallback_usd": 0.85,
    },
    "WIF": {
        "symbol": "WIF",
        "name": "dogwifhat",
        "mint": "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm",
        "decimals": 6,
        "fallback_usd": 1.50,
    },
}

TOKEN_ALIASES: Dict[str, str] = {
    "SOL": "SOL",
    "SOLANA": "SOL",
    "WSOL": "SOL",
    "USDC": "USDC",
    "USDT": "USDT",
    "BONK": "BONK",
    "JUP": "JUP",
    "JUPITER": "JUP",
    "WIF": "WIF",
}


class SwapEngineError(Exception):
    """Raised when a swap quote or execution fails validation or RPC submission."""


def normalize_token_symbol(raw: str) -> Optional[str]:
    clean = (raw or "").strip().upper().lstrip("$")
    return TOKEN_ALIASES.get(clean)


def list_supported_tokens() -> list[Dict[str, Any]]:
    return [
        {
            "symbol": info["symbol"],
            "name": info["name"],
            "mint": info["mint"],
            "decimals": info["decimals"],
        }
        for info in SUPPORTED_TOKENS.values()
    ]


def _current_cluster() -> str:
    return (os.getenv("SOLANA_CLUSTER", SOLANA_CLUSTER) or "devnet").strip().lower()


def _is_mainnet() -> bool:
    return _current_cluster() in ("mainnet", "mainnet-beta")


def get_swap_quote(
    from_token: str,
    to_token: str,
    amount: float,
    slippage_bps: int = 100,
    sol_naira_rate: float = 93500.0,
) -> Dict[str, Any]:
    """
    Fetch a live SOL <-> SPL swap quote via Jupiter API, falling back cleanly to
    market reference rates if offline or rate-limited.
    """
    src_sym = normalize_token_symbol(from_token)
    dst_sym = normalize_token_symbol(to_token)
    if not src_sym:
        raise SwapEngineError(
            f"Unsupported source token '{from_token}'. Supported: {', '.join(SUPPORTED_TOKENS)}."
        )
    if not dst_sym:
        raise SwapEngineError(
            f"Unsupported target token '{to_token}'. Supported: {', '.join(SUPPORTED_TOKENS)}."
        )
    if src_sym == dst_sym:
        raise SwapEngineError("Source and target tokens must be different.")

    try:
        amt_float = float(amount)
    except (TypeError, ValueError) as exc:
        raise SwapEngineError("Swap amount must be a positive number.") from exc
    if amt_float <= 0:
        raise SwapEngineError("Swap amount must be greater than zero.")

    src = SUPPORTED_TOKENS[src_sym]
    dst = SUPPORTED_TOKENS[dst_sym]
    raw_in_amount = int(round(amt_float * (10 ** src["decimals"])))
    if raw_in_amount <= 0:
        raise SwapEngineError("Swap amount is too small for token precision.")

    safe_slippage = max(10, min(int(slippage_bps or 100), 1000))
    cluster = _current_cluster()
    mainnet = _is_mainnet()

    # Try live Jupiter quote endpoints first
    jup_quote: Optional[Dict[str, Any]] = None
    for base_url in JUPITER_QUOTE_URLS:
        try:
            resp = httpx.get(
                base_url,
                params={
                    "inputMint": src["mint"],
                    "outputMint": dst["mint"],
                    "amount": str(raw_in_amount),
                    "slippageBps": str(safe_slippage),
                },
                timeout=6.0,
            )
            if resp.status_code == 200:
                body = resp.json() or {}
                if body.get("outAmount"):
                    jup_quote = body
                    break
        except Exception as exc:
            logger.debug("Jupiter quote endpoint %s failed: %s", base_url, exc)

    if jup_quote is not None:
        out_raw = int(jup_quote["outAmount"])
        out_amount = out_raw / (10 ** dst["decimals"])
        rate = out_amount / amt_float if amt_float > 0 else 0.0
        impact = float(jup_quote.get("priceImpactPct") or 0.0) * 100.0
        route_labels = []
        for step in (jup_quote.get("routePlan") or [])[:3]:
            lbl = ((step or {}).get("swapInfo") or {}).get("label")
            if lbl and lbl not in route_labels:
                route_labels.append(str(lbl))
        route_label = " -> ".join(route_labels) if route_labels else "Jupiter Aggregator"
        return {
            "from_token": src_sym,
            "to_token": dst_sym,
            "in_amount": round(amt_float, 6),
            "out_amount": round(out_amount, 6),
            "rate": round(rate, 6),
            "price_impact_pct": round(impact, 4),
            "slippage_bps": safe_slippage,
            "route_label": route_label,
            "source": "jupiter_live",
            "cluster": cluster,
            "live_swap_ready": mainnet,
            "raw_quote": jup_quote,
        }

    # Deterministic market-rate fallback when Jupiter API is unreachable (offline / tests)
    rates = solana_engine.get_sol_market_rates(sol_naira_rate=sol_naira_rate)
    sol_usd = float(rates.get("sol_usd") or 150.0)
    src_usd = sol_usd if src_sym == "SOL" else float(src["fallback_usd"] or 1.0)
    dst_usd = sol_usd if dst_sym == "SOL" else float(dst["fallback_usd"] or 1.0)
    # Apply 0.3% standard AMM fee estimate
    out_amount = (amt_float * src_usd / dst_usd) * 0.997
    rate = out_amount / amt_float if amt_float > 0 else 0.0

    return {
        "from_token": src_sym,
        "to_token": dst_sym,
        "in_amount": round(amt_float, 6),
        "out_amount": round(out_amount, 6),
        "rate": round(rate, 6),
        "price_impact_pct": 0.3,
        "slippage_bps": safe_slippage,
        "route_label": "Jupiter Reference Rate (Fallback)",
        "source": "market_fallback",
        "cluster": cluster,
        "live_swap_ready": False,
        "raw_quote": None,
    }


def build_jupiter_swap_transaction(
    quote_response: Dict[str, Any],
    user_pubkey: str,
) -> str:
    """Request an unsigned base64 VersionedTransaction from Jupiter Swap API (Mainnet)."""
    if not quote_response:
        raise SwapEngineError("Missing live Jupiter quote payload for swap transaction.")
    if not solana_engine.is_valid_pubkey(user_pubkey):
        raise SwapEngineError("Invalid Solana public key for swap.")

    payload = {
        "quoteResponse": quote_response,
        "userPublicKey": user_pubkey.strip(),
        "wrapAndUnwrapSol": True,
        "dynamicComputeUnitLimit": True,
        "prioritizationFeeLamports": "auto",
    }
    last_err = ""
    for swap_url in JUPITER_SWAP_URLS:
        try:
            resp = httpx.post(swap_url, json=payload, timeout=12.0)
            body = resp.json() if resp.content else {}
            if resp.status_code == 200 and body.get("swapTransaction"):
                return str(body["swapTransaction"])
            last_err = str(body.get("error") or f"HTTP {resp.status_code}")
        except Exception as exc:
            last_err = str(exc)

    raise SwapEngineError(f"Jupiter swap transaction build failed: {last_err or 'service unreachable'}")


def execute_custodial_swap(
    keypair: Keypair,
    from_token: str,
    to_token: str,
    amount: float,
    slippage_bps: int = 100,
    sol_naira_rate: float = 93500.0,
) -> Dict[str, Any]:
    """
    Execute a SOL <-> SPL swap for a custodial wallet:
    - Mainnet: builds Jupiter swap VersionedTransaction, signs with keypair, submits to RPC.
    - Devnet: returns live Jupiter market quote & honest sandbox simulation record.
    """
    quote = get_swap_quote(
        from_token=from_token,
        to_token=to_token,
        amount=amount,
        slippage_bps=slippage_bps,
        sol_naira_rate=sol_naira_rate,
    )
    pubkey_str = str(keypair.pubkey())

    if not _is_mainnet():
        return {
            **{k: v for k, v in quote.items() if k != "raw_quote"},
            "executed_on_chain": False,
            "mode": "devnet_simulated",
            "tx_sig": "",
            "explorer_url": "",
            "message": (
                f"Sandbox quote locked ({quote['in_amount']:g} {quote['from_token']} -> "
                f"{quote['out_amount']:g} {quote['to_token']} via {quote['route_label']}). "
                "Live on-chain Jupiter swaps execute automatically when SOLANA_CLUSTER=mainnet-beta."
            ),
        }

    if not quote.get("raw_quote"):
        raise SwapEngineError("Live Jupiter route quote is currently unavailable. Please retry shortly.")

    swap_tx_b64 = build_jupiter_swap_transaction(quote["raw_quote"], pubkey_str)
    try:
        raw_tx_bytes = base64.b64decode(swap_tx_b64)
        unsigned_vtx = VersionedTransaction.from_bytes(raw_tx_bytes)
        signed_vtx = VersionedTransaction(unsigned_vtx.message, [keypair])
        client = solana_engine.get_rpc_client(os.getenv("SOLANA_RPC_URL", SOLANA_RPC_URL))
        send_resp = client.send_raw_transaction(bytes(signed_vtx))
        tx_sig = str(send_resp.value)
    except Exception as exc:
        raise SwapEngineError(f"On-chain Jupiter swap submission failed: {exc}") from exc

    solana_engine.clear_balance_cache(pubkey_str)
    return {
        **{k: v for k, v in quote.items() if k != "raw_quote"},
        "executed_on_chain": True,
        "mode": "mainnet_jupiter",
        "tx_sig": tx_sig,
        "explorer_url": solana_engine.build_tx_explorer_url(tx_sig),
        "message": (
            f"Swapped {quote['in_amount']:g} {quote['from_token']} -> "
            f"~{quote['out_amount']:g} {quote['to_token']} on Solana Mainnet via {quote['route_label']}."
        ),
    }
