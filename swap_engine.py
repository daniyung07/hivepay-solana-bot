"""
swap_engine.py
SOL <-> SPL token swap engine powered by Jupiter Swap API (v1/v6).
- Supports 36 verified Solana coins (Core, Stables, Wrapped BTC/ETH, Liquid Staked SOL,
  DeFi/Infra, Memecoins/AI) PLUS any pasted Solana SPL token contract (mint) address.
- Fetches live market quotes via Jupiter API (with graceful CoinGecko/configured fallback).
- Executes real on-chain VersionedTransaction swaps on Solana Mainnet (custodial or unsigned for Phantom /sign).
- On Solana Devnet (where Jupiter pools do not exist), returns live market quotes and transparent
  sandbox simulation results without faking an on-chain Mainnet transaction hash.
"""

import base64
import logging
import os
import re
from typing import Any, Dict, List, Optional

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
JUPITER_TOKEN_SEARCH_URL = "https://lite-api.jup.ag/tokens/v2/search"
MAINNET_RPC_FALLBACK = "https://api.mainnet-beta.solana.com"

BASE58_MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")

# 36 Canonical Verified Solana Mainnet Tokens (all verified against Jupiter Token API v2)
SUPPORTED_TOKENS: Dict[str, Dict[str, Any]] = {
    # --- Core & Stablecoins ---
    "SOL": {
        "symbol": "SOL",
        "name": "Solana",
        "category": "Core & Stables",
        "mint": "So11111111111111111111111111111111111111112",
        "decimals": 9,
        "fallback_usd": None,  # Uses live SOL/USD rate
    },
    "USDC": {
        "symbol": "USDC",
        "name": "USD Coin",
        "category": "Core & Stables",
        "mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
        "decimals": 6,
        "fallback_usd": 1.0,
    },
    "USDT": {
        "symbol": "USDT",
        "name": "Tether USD",
        "category": "Core & Stables",
        "mint": "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
        "decimals": 6,
        "fallback_usd": 1.0,
    },
    "PYUSD": {
        "symbol": "PYUSD",
        "name": "PayPal USD",
        "category": "Core & Stables",
        "mint": "2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo",
        "decimals": 6,
        "fallback_usd": 1.0,
    },
    # --- Wrapped Blue-Chips ---
    "CBBTC": {
        "symbol": "CBBTC",
        "name": "Coinbase Wrapped BTC",
        "category": "Wrapped Majors",
        "mint": "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij",
        "decimals": 8,
        "fallback_usd": 90000.0,
    },
    "WBTC": {
        "symbol": "WBTC",
        "name": "Wrapped BTC (Portal)",
        "category": "Wrapped Majors",
        "mint": "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh",
        "decimals": 8,
        "fallback_usd": 90000.0,
    },
    "WETH": {
        "symbol": "WETH",
        "name": "Ether (Portal)",
        "category": "Wrapped Majors",
        "mint": "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs",
        "decimals": 8,
        "fallback_usd": 3000.0,
    },
    # --- Liquid Staked SOL ---
    "JITOSOL": {
        "symbol": "JITOSOL",
        "name": "Jito Staked SOL",
        "category": "Liquid Staked SOL",
        "mint": "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn",
        "decimals": 9,
        "fallback_usd": 175.0,
    },
    "MSOL": {
        "symbol": "MSOL",
        "name": "Marinade Staked SOL",
        "category": "Liquid Staked SOL",
        "mint": "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So",
        "decimals": 9,
        "fallback_usd": 185.0,
    },
    "BSOL": {
        "symbol": "BSOL",
        "name": "BlazeStake Staked SOL",
        "category": "Liquid Staked SOL",
        "mint": "bSo13r4TkiE4KumL71LsHTPpL2euBYLFx6h9HP3piy1",
        "decimals": 9,
        "fallback_usd": 175.0,
    },
    "BNSOL": {
        "symbol": "BNSOL",
        "name": "Binance Staked SOL",
        "category": "Liquid Staked SOL",
        "mint": "BNso1VUJnh4zcfpZa6986Ea66P6TCp59hvtNJ8b1X85",
        "decimals": 9,
        "fallback_usd": 160.0,
    },
    # --- Solana DeFi & Infrastructure ---
    "JUP": {
        "symbol": "JUP",
        "name": "Jupiter",
        "category": "DeFi & Infra",
        "mint": "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN",
        "decimals": 6,
        "fallback_usd": 0.85,
    },
    "JLP": {
        "symbol": "JLP",
        "name": "Jupiter Perps",
        "category": "DeFi & Infra",
        "mint": "27G8MtK7VtTcCHkpASjSDdkWWYfoqT6ggEuKidVJidD4",
        "decimals": 6,
        "fallback_usd": 4.0,
    },
    "RAY": {
        "symbol": "RAY",
        "name": "Raydium",
        "category": "DeFi & Infra",
        "mint": "4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R",
        "decimals": 6,
        "fallback_usd": 3.0,
    },
    "PYTH": {
        "symbol": "PYTH",
        "name": "Pyth Network",
        "category": "DeFi & Infra",
        "mint": "HZ1JovNiVvGrGNiiYvEozEVgZ58xaU3RKwX8eACQBCt3",
        "decimals": 6,
        "fallback_usd": 0.30,
    },
    "JTO": {
        "symbol": "JTO",
        "name": "Jito",
        "category": "DeFi & Infra",
        "mint": "jtojtomepa8beP8AuQc6eXt5FriJwfFMwQx2v2f9mCL",
        "decimals": 9,
        "fallback_usd": 2.50,
    },
    "ORCA": {
        "symbol": "ORCA",
        "name": "Orca",
        "category": "DeFi & Infra",
        "mint": "orcaEKTdK7LKz57vaAYr9QeNsVEPfiu6QeMU1kektZE",
        "decimals": 6,
        "fallback_usd": 2.50,
    },
    "DRIFT": {
        "symbol": "DRIFT",
        "name": "Drift Protocol",
        "category": "DeFi & Infra",
        "mint": "DriFtupJYLTosbwoN8koMbEYSx54aFAVLddWsbksjwg7",
        "decimals": 6,
        "fallback_usd": 0.70,
    },
    "KMNO": {
        "symbol": "KMNO",
        "name": "Kamino",
        "category": "DeFi & Infra",
        "mint": "KMNo3nJsBXfcpJTVhZcXLW7RmTwTt4GVFE7suUBo9sS",
        "decimals": 6,
        "fallback_usd": 0.10,
    },
    "RENDER": {
        "symbol": "RENDER",
        "name": "Render Token",
        "category": "DeFi & Infra",
        "mint": "rndrizKT3MK1iimdxRdWabcF7Zg7AR5T4nud4EkHBof",
        "decimals": 8,
        "fallback_usd": 5.0,
    },
    "HNT": {
        "symbol": "HNT",
        "name": "Helium",
        "category": "DeFi & Infra",
        "mint": "hntyVP6YFm1Hg25TN9WGLqM12b8TQmcknKrdu1oxWux",
        "decimals": 8,
        "fallback_usd": 4.0,
    },
    "W": {
        "symbol": "W",
        "name": "Wormhole",
        "category": "DeFi & Infra",
        "mint": "85VBFQZC9TZkfaptBWjvUw7YbZjy52A6mjtPGjstQAmQ",
        "decimals": 6,
        "fallback_usd": 0.20,
    },
    "TNSR": {
        "symbol": "TNSR",
        "name": "Tensor",
        "category": "DeFi & Infra",
        "mint": "TNSRxcUxoT9xBG3de7PiJyTDYu7kskLqcpddxnEJAS6",
        "decimals": 9,
        "fallback_usd": 0.40,
    },
    "ZEUS": {
        "symbol": "ZEUS",
        "name": "Zeus Network",
        "category": "DeFi & Infra",
        "mint": "ZEUS1aR7aX8DFFJf5QjWj2ftDDdNTroMNGo8YoQm3Gq",
        "decimals": 6,
        "fallback_usd": 0.35,
    },
    "NOS": {
        "symbol": "NOS",
        "name": "Nosana",
        "category": "DeFi & Infra",
        "mint": "nosXBVoaCTtYdLvKY6Csb4AC8JCdQKKAaWYtx2ZMoo7",
        "decimals": 6,
        "fallback_usd": 1.50,
    },
    # --- Solana Memecoins & AI ---
    "BONK": {
        "symbol": "BONK",
        "name": "Bonk",
        "category": "Memes & AI",
        "mint": "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263",
        "decimals": 5,
        "fallback_usd": 0.000025,
    },
    "WIF": {
        "symbol": "WIF",
        "name": "dogwifhat",
        "category": "Memes & AI",
        "mint": "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm",
        "decimals": 6,
        "fallback_usd": 1.50,
    },
    "POPCAT": {
        "symbol": "POPCAT",
        "name": "Popcat",
        "category": "Memes & AI",
        "mint": "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr",
        "decimals": 9,
        "fallback_usd": 0.40,
    },
    "PENGU": {
        "symbol": "PENGU",
        "name": "Pudgy Penguins",
        "category": "Memes & AI",
        "mint": "2zMMhcVQEXDtdE6vsFS7S7D5oUodfJHE8vd1gnBouauv",
        "decimals": 6,
        "fallback_usd": 0.02,
    },
    "TRUMP": {
        "symbol": "TRUMP",
        "name": "OFFICIAL TRUMP",
        "category": "Memes & AI",
        "mint": "6p6xgHyF7AeE6TZkSmFsko444wqoP15icUSqi2jfGiPN",
        "decimals": 6,
        "fallback_usd": 15.0,
    },
    "FARTCOIN": {
        "symbol": "FARTCOIN",
        "name": "Fartcoin",
        "category": "Memes & AI",
        "mint": "9BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpump",
        "decimals": 6,
        "fallback_usd": 0.50,
    },
    "BOME": {
        "symbol": "BOME",
        "name": "BOOK OF MEME",
        "category": "Memes & AI",
        "mint": "ukHH6c7mMyiWCf1b9pnWe25TSpkDDt3H5pQZgZ74J82",
        "decimals": 6,
        "fallback_usd": 0.005,
    },
    "MEW": {
        "symbol": "MEW",
        "name": "cat in a dogs world",
        "category": "Memes & AI",
        "mint": "MEW1gQWJ3nEXg2qgERiKu7FAFj79PHvQVREQUzScPP5",
        "decimals": 5,
        "fallback_usd": 0.005,
    },
    "PNUT": {
        "symbol": "PNUT",
        "name": "Peanut the Squirrel",
        "category": "Memes & AI",
        "mint": "2qEHjDLDLbuBgRYvsxhc5D6uDWAivNFZGan56P1tpump",
        "decimals": 6,
        "fallback_usd": 0.25,
    },
    "AI16Z": {
        "symbol": "AI16Z",
        "name": "ai16z",
        "category": "Memes & AI",
        "mint": "HeLp6NuQkmYB4pYWo2zYs22mESHXPQYzXbB8n4V98jwC",
        "decimals": 9,
        "fallback_usd": 0.35,
    },
    "WEN": {
        "symbol": "WEN",
        "name": "Wen",
        "category": "Memes & AI",
        "mint": "WENWENvqqNya429ubCdR81ZmD69brwQaaBYY6p3LCpk",
        "decimals": 5,
        "fallback_usd": 0.0001,
    },
}

TOKEN_ALIASES: Dict[str, str] = {
    sym: sym for sym in SUPPORTED_TOKENS
}
TOKEN_ALIASES.update(
    {
        "SOLANA": "SOL",
        "WSOL": "SOL",
        "PAYPAL": "PYUSD",
        "BTC": "CBBTC",
        "BITCOIN": "CBBTC",
        "ETH": "WETH",
        "ETHER": "WETH",
        "ETHEREUM": "WETH",
        "JUPITER": "JUP",
        "RAYDIUM": "RAY",
        "JITO": "JTO",
        "KAMINO": "KMNO",
        "RNDR": "RENDER",
        "HELIUM": "HNT",
        "WORMHOLE": "W",
        "TENSOR": "TNSR",
        "NOSANA": "NOS",
        "DOGWIFHAT": "WIF",
        "PUDGY": "PENGU",
        "PEANUT": "PNUT",
    }
)

_MINT_TO_BUILTIN: Dict[str, Dict[str, Any]] = {
    info["mint"]: info for info in SUPPORTED_TOKENS.values()
}
_DYNAMIC_MINT_CACHE: Dict[str, Dict[str, Any]] = {}


class SwapEngineError(Exception):
    """Raised when a swap quote or execution fails validation or RPC submission."""


def is_valid_mint_address(raw: str) -> bool:
    cleaned = (raw or "").strip()
    if not BASE58_MINT_RE.match(cleaned):
        return False
    return solana_engine.is_valid_pubkey(cleaned)


def normalize_token_symbol(raw: str) -> Optional[str]:
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    if cleaned in _MINT_TO_BUILTIN:
        return _MINT_TO_BUILTIN[cleaned]["symbol"]
    upper = cleaned.upper().lstrip("$")
    return TOKEN_ALIASES.get(upper)


def get_natural_swap_token_pattern() -> str:
    """
    Build a case-insensitive regex alternation for all supported swap tickers/aliases
    (excluding bare 1-char 'W' to avoid casual English false positives; '$W' and 'WORMHOLE'
    still match, and explicit `!swap 10 W to SOL` always works), plus Base58 SPL mints.
    """
    aliases = sorted(
        (k for k in TOKEN_ALIASES if len(k) >= 2),
        key=len,
        reverse=True,
    )
    escaped = [re.escape(a) for a in aliases]
    return r"(?:\$?(?:" + "|".join(escaped) + r")|\$W|[1-9A-HJ-NP-Za-km-z]{32,44})"


def _lookup_custom_mint_metadata(mint: str) -> Dict[str, Any]:
    """Resolve decimals/symbol/name for any Solana SPL mint address via Jupiter Token API + RPC fallback."""
    if mint in _MINT_TO_BUILTIN:
        return dict(_MINT_TO_BUILTIN[mint])
    if mint in _DYNAMIC_MINT_CACHE:
        return dict(_DYNAMIC_MINT_CACHE[mint])

    symbol = f"{mint[:4]}..{mint[-4:]}"
    name = f"SPL Token ({mint[:6]}...)"
    decimals: Optional[int] = None
    verified = False

    # 1. Try Jupiter Token API v2 exact mint lookup
    try:
        resp = httpx.get(JUPITER_TOKEN_SEARCH_URL, params={"query": mint}, timeout=5.0)
        if resp.status_code == 200:
            items = resp.json() or []
            for item in items:
                if str((item or {}).get("id") or "") == mint:
                    raw_sym = str(item.get("symbol") or "").strip()
                    if raw_sym:
                        symbol = raw_sym[:16].upper()
                    raw_name = str(item.get("name") or "").strip()
                    if raw_name:
                        name = raw_name[:40]
                    if item.get("decimals") is not None:
                        decimals = int(item["decimals"])
                    verified = bool(item.get("isVerified"))
                    break
    except Exception as exc:
        logger.debug("Jupiter token metadata lookup failed for %s: %s", mint, exc)

    # 2. Fallback to Solana Mainnet RPC `getTokenSupply` to guarantee exact SPL decimals
    if decimals is None:
        try:
            rpc_resp = httpx.post(
                MAINNET_RPC_FALLBACK,
                json={"jsonrpc": "2.0", "id": 1, "method": "getTokenSupply", "params": [mint]},
                timeout=5.0,
            )
            if rpc_resp.status_code == 200:
                val = ((rpc_resp.json() or {}).get("result") or {}).get("value") or {}
                if val.get("decimals") is not None:
                    decimals = int(val["decimals"])
        except Exception as exc:
            logger.debug("Mainnet RPC getTokenSupply fallback failed for %s: %s", mint, exc)

    if decimals is None:
        raise SwapEngineError(
            f"Could not verify SPL token contract `{mint[:10]}...`. Check the Solana mint address and retry."
        )

    meta = {
        "symbol": symbol,
        "name": name,
        "category": "Custom SPL",
        "mint": mint,
        "decimals": decimals,
        "fallback_usd": None,
        "is_custom_mint": True,
        "verified": verified,
    }
    _DYNAMIC_MINT_CACHE[mint] = meta
    return dict(meta)


def resolve_token_info(raw: str) -> Optional[Dict[str, Any]]:
    """Resolve either a built-in ticker/alias (e.g. `SOL`, `JTO`, `BTC`) or any Base58 Solana mint address."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    sym = normalize_token_symbol(cleaned)
    if sym and sym in SUPPORTED_TOKENS:
        return dict(SUPPORTED_TOKENS[sym])
    stripped = cleaned.lstrip("$")
    if is_valid_mint_address(stripped):
        return _lookup_custom_mint_metadata(stripped)
    return None


def list_supported_tokens() -> List[Dict[str, Any]]:
    return [
        {
            "symbol": info["symbol"],
            "name": info["name"],
            "category": info.get("category", "Solana"),
            "mint": info["mint"],
            "decimals": info["decimals"],
        }
        for info in SUPPORTED_TOKENS.values()
    ]


def format_whatsapp_token_directory() -> str:
    """Format a compact, WhatsApp-friendly categorized directory of all supported swap tokens."""
    grouped: Dict[str, List[str]] = {}
    for info in SUPPORTED_TOKENS.values():
        cat = info.get("category", "Solana")
        grouped.setdefault(cat, []).append(info["symbol"])
    lines = [
        f"🪙 *Solabort Swap Coins ({len(SUPPORTED_TOKENS)} Built-In + Any SPL Mint)*",
    ]
    for cat, syms in grouped.items():
        lines.append(f"• *{cat}:* `{', '.join(syms)}`")
    lines.extend(
        [
            "",
            "*Shortcuts:* `BTC`→`CBBTC`, `ETH`→`WETH`, `RNDR`→`RENDER`, `WORMHOLE`→`W`",
            "*Any Token:* Paste any Solana SPL contract address directly!",
            "",
            "*Examples:*",
            "• `Swap 0.5 SOL to USDC`",
            "• `Swap 0.2 SOL to JTO`",
            "• `Swap 10 USDC to PENGU`",
            "• `Swap 0.1 SOL to BTC`",
        ]
    )
    return "\n".join(lines)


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
    Fetch a live SOL <-> SPL swap quote via Jupiter API (supports 36 built-in coins
    plus any pasted Solana SPL contract address), falling back cleanly to market
    reference rates for built-in coins if Jupiter is offline or rate-limited.
    """
    src = resolve_token_info(from_token)
    if not src:
        raise SwapEngineError(
            f"Unsupported source coin '{from_token}'. Send `!tokens` to see all {len(SUPPORTED_TOKENS)} coins or paste a Solana mint address."
        )
    dst = resolve_token_info(to_token)
    if not dst:
        raise SwapEngineError(
            f"Unsupported target coin '{to_token}'. Send `!tokens` to see all {len(SUPPORTED_TOKENS)} coins or paste a Solana mint address."
        )
    if src["mint"] == dst["mint"]:
        raise SwapEngineError("Source and target tokens must be different.")

    src_sym = src["symbol"]
    dst_sym = dst["symbol"]

    try:
        amt_float = float(amount)
    except (TypeError, ValueError) as exc:
        raise SwapEngineError("Swap amount must be a positive number.") from exc
    if amt_float <= 0:
        raise SwapEngineError("Swap amount must be greater than zero.")

    raw_in_amount = int(round(amt_float * (10 ** int(src["decimals"]))))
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
        out_amount = out_raw / (10 ** int(dst["decimals"]))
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
            "from_mint": src["mint"],
            "to_mint": dst["mint"],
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

    # Custom unknown mints require a live Jupiter pool quote (no fabricated fallback price)
    if src.get("is_custom_mint") or dst.get("is_custom_mint"):
        raise SwapEngineError(
            f"No active Jupiter liquidity route found for {src_sym} -> {dst_sym} right now."
        )

    # Deterministic market-rate fallback for built-in verified tokens when Jupiter is unreachable
    rates = solana_engine.get_sol_market_rates(sol_naira_rate=sol_naira_rate)
    sol_usd = float(rates.get("sol_usd") or 150.0)
    src_usd = sol_usd if src_sym == "SOL" else float(src["fallback_usd"] or 1.0)
    dst_usd = sol_usd if dst_sym == "SOL" else float(dst["fallback_usd"] or 1.0)
    out_amount = (amt_float * src_usd / dst_usd) * 0.997
    rate = out_amount / amt_float if amt_float > 0 else 0.0

    return {
        "from_token": src_sym,
        "to_token": dst_sym,
        "from_mint": src["mint"],
        "to_mint": dst["mint"],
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
