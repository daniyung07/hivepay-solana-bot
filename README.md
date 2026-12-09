# Solabort — Autonomous Solana Commerce & Payments on WhatsApp

> **Turn any WhatsApp number into a borderless Solana storefront, swap desk, Naira on/off-ramp, escrow engine, and merchant control plane.**

**Live App:** [solabort.vercel.app](https://solabort.vercel.app) · **Demo Video (2:20):** [Watch on YouTube](https://youtu.be/GtxTQC-0AqA)

Two billion people communicate and transact on WhatsApp every day, yet Web3 still forces everyday buyers and merchants through seed phrases, RPC nodes, and complex browser dApps. **Solabort** bridges Nigerian banking (Paystack, OPay, PalmPay, Kuda, Moniepoint, and 200+ NUBAN banks) to sub-second Solana settlement directly inside WhatsApp — backed by an isolated, multi-tenant merchant web portal.

---

## Core Capabilities

- **WhatsApp Cloud Bridge (`@whiskeysockets/baileys`)**
  - Runs headless over native WhatsApp WebSocket sessions with QR scanning and **8-digit mobile phone pairing codes** — preserving your phone's unread notification badges without Chromium/Selenium overhead.
  - **Personal-Chat Protection:** Configurable **Smart Hybrid Greeting** (6-hour per-contact cooldown that never traps casual contacts) and a **Personal Do-Not-Reply List** so family and personal chats stay untouched.
- **Autonomous Jupiter DEX Swaps (`!swap` & `!tokens`)**
  - Instant on-chain swaps across **36 verified Solana tokens** (USDC, USDT, JUP, BONK, WIF, JTO, PYTH, RAY, POPCAT, and more) plus **any SPL token mint address** right inside WhatsApp.
- **Naira On-Ramp & Off-Ramp (`!buy`, `!sell`, `!payout`)**
  - **Buy SOL with Naira (3 Settlement Modes):**
    1. **Own Paystack Key:** Instant Paystack checkout + HMAC-SHA256 verified SOL release.
    2. **Own OPay / Manual DM Lock:** Anti-fraud protection keeping SOL locked against fake screenshots or `!paid` until you run `!confirm <id>`.
    3. **Solabort T+1 Paystack Hold:** Buyers pay via platform Paystack checkout while Naira settles T+1 to your verified Nigerian bank or fintech account.
  - **Sell SOL to Naira (`!sell` / `!payout`):** Convert SOL directly to Naira payouts across 200+ Nigerian banks with a searchable NUBAN picker (OPay, PalmPay, Kuda, Moniepoint, GTBank, Zenith, Access, etc.).
  - Backed by multimodal AI vision + **zero-token local OCR fallback** for receipt verification.
- **Gasless Pollar Checkout (`/pay/:id`)**
  - One-tap gasless SOL and USDC checkout links powered by Pollar + Solana Pay QR fallback, automatically linked to the merchant's live connected WhatsApp SIM for on-chain receipt delivery.
- **Gemini AI Intent Parser + Zero-Token Command Shortcuts**
  - Understands natural English and Nigerian Pidgin (`"abeg sell me 0.1 sol"`, `"swap 0.2 sol to usdc"`) with per-user conversational memory, while explicit `!` / `/` commands execute instantaneously with zero LLM latency.
- **Dual-Wallet Architecture (Easy Wallet & Pro Self-Custody)**
  - **Option 1 — Easy Wallet (Custodial):** Authenticated Fernet-encrypted keypairs for instant `!send`, `!swap`, `!bounty`, and one-click withdrawal to Phantom or Solflare.
  - **Option 2 — Pro Wallet (Self-Custody):** Stores **zero private keys**. Generates unsigned Solana transactions, Solana Pay URIs, and `/sign/<tx_id>` browser approval links — delivered via live desktop Chrome notifications (SSE) with automatic WhatsApp fallback.
- **Trustless On-Chain Task Escrows (`!bounty`)**
  - Locks bounty funds in isolated escrow keypairs respecting Solana's rent-exemption floor and drains cleanly to the winner on `!done <id>`.
- **Optional ElevenLabs Voice Receipts**
  - Sends spoken WhatsApp voice-note confirmations when trades or Pollar payments settle on-chain.
- **Multi-Tenant Merchant Dashboard**
  - Email, Phone, Google OAuth, and Solana Wallet (SIWS) authentication; real-time SSE telemetry; `SOL / USDT / NGN` treasury view with privacy toggle; 4-tab **Deposit & Withdraw** (Main Wallet, Pollar, Buy with Naira, Test SOL); interactive **Bot Playground** sandbox; Launch Checklist & Merchant Ranks; and CSV order export.

---

## Essential WhatsApp Commands

| Command | Description |
| :--- | :--- |
| `!help` | Show storefront, swap, wallet, payout, and escrow commands |
| `!wallet` / `!balance` | View active wallet address and live SOL + USDC balance |
| `!connect <pubkey>` | Switch to Option 2 (Self-Custody) with a Phantom / Solflare public address |
| `!buy <amount>` | Buy SOL with Naira (or chat naturally: `"abeg sell me 0.1 sol"`) |
| `!paid <ref>` | Submit payment confirmation or Paystack/deposit reference |
| `!confirm <id>` | Merchant confirmation to release manually locked orders or P2P trades |
| `!swap <amt> <from> to <to>` | Swap SOL and SPL tokens via Jupiter (e.g. `!swap 0.1 SOL to USDC`) |
| `!tokens [query]` | Browse or search supported Solana tokens and SPL mints |
| `!sell <amt>` / `!payout` | Off-ramp SOL to Naira into your verified Nigerian bank / OPay account |
| `!send <amt> <@user\|addr>` | Transfer SOL (or `!usdc <amt> <@user\|addr>` for gasless Pollar USDC) |
| `!bounty <amt> <task>` | Lock SOL in an on-chain task escrow (`!done <id>` releases payout) |
| `!withdraw <amt\|all> <addr>` | Withdraw SOL from Easy Wallet to an external Solana wallet |
| `!deposit` | View deposit address, Solana Pay QR, or Devnet faucet (Devnet only) |

---

## Quick Start

### 1. Local Development (Python 3.12 + Node.js 20+)

```bash
# Install Python dependencies
pip install -r requirements.txt

# Install Baileys WhatsApp worker dependencies
cd baileys_worker && npm install && cd ..

# Copy environment template and fill in credentials
cp .env.example .env

# Run the FastAPI server and multi-tenant Baileys manager
python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/dashboard`, create an account with **Email** or **Phone**, pair WhatsApp via **8-Digit Code** or **QR**, and test commands risk-free inside **Bot Playground**.

### 2. Docker / Railway Deployment

```bash
docker build -t solabort-whatsapp .
docker run -p 8080:8080 --env-file .env solabort-whatsapp
```

The container bundles Python `3.12`, Node.js `20`, `@whiskeysockets/baileys`, and the prebuilt `web-portal/dist` bundle, booting `start_cloud.py` with persistent volume storage at `BOT_DATA_DIR=/data`.

### 3. Switching Between Devnet and Solana Mainnet

Set the following environment variables before going live on Mainnet:

| Variable | Mainnet Value / Notes |
| :--- | :--- |
| `SOLANA_CLUSTER` | `mainnet-beta` (auto-enables ComputeBudget priority fees, Circle Mainnet USDC, and disables all Devnet faucet/welcome drips) |
| `SOLANA_RPC_URL` | Dedicated Mainnet RPC endpoint (e.g. Helius or QuickNode) |
| `SOLANA_BROWSER_RPC_URL` | Browser-safe Mainnet RPC endpoint for `/sign/<tx_id>` |
| `WALLET_ENCRYPTION_KEY` | Permanent Fernet key (required — startup fails fast on Mainnet if unset) |
| `PAYSTACK_SECRET_KEY` | Live Paystack secret key (`sk_live_...`) |

---

## Security & Reliability

- **Encrypted Custody & Secrets:** Custodial wallet keypairs and merchant API keys (`PAYSTACK_SECRET_KEY`, `ELEVENLABS_API_KEY`) are encrypted at rest with authenticated **Fernet (AES-CBC + HMAC-SHA256)**, with fail-fast key enforcement on Mainnet.
- **Transaction Safety:** Seed-phrase & off-curve/program-address rejection on wallet binding and withdrawals, single-use HMAC-SHA256 Paystack webhook verification (`X-Paystack-Signature`), atomic DB fulfillment locks (`fulfillment_locks`), and on-chain instruction verification with replay rejection on `/sign/<tx_id>`.
- **Automated Verification:** Covered by adversarial backend & Playwright mobile/desktop regression suites (`tests/test_tier5_adversarial.py`, `tests/test_tier6_audit_regressions.py`).
