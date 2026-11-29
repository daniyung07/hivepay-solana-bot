# Solabort on WhatsApp — Autonomous Solana Commerce & Payment Hub

> **Turn any WhatsApp number into a borderless Solana storefront, escrow engine, and merchant control plane.**

Two billion people communicate and transact on WhatsApp every day, yet Web3 still forces everyday buyers and merchants through seed phrases, RPC nodes, and complex browser dApps. **Solabort** bridges local banking (Paystack / OPay / NUBAN) to sub-second Solana settlement directly inside WhatsApp — paired with an isolated multi-tenant merchant web dashboard.

---

## Core Architecture & Capabilities

- **Baileys WhatsApp Socket Engine (Default)**
  - Runs headless over `@whiskeysockets/baileys` WebSocket sessions with QR scanning and **8-digit phone pairing codes** — preserving your physical phone's unread notification badges (legacy Selenium browser automation is disabled by default).
  - **Personal-Chat Protection:** Includes a configurable **Smart Hybrid Greeting** (6-hour per-contact cooldown without trapping casual contacts in onboarding) and a **Personal Do-Not-Reply List** so family and personal chats stay personal.
- **Gemini AI Intent Parser + Zero-Token Regex Shortcuts**
  - Converts natural English and Nigerian Pidgin (`"abeg sell me 0.1 sol"`) into executable Solana commands while retaining per-user conversational context.
  - Executes explicit `!` / `/` commands directly via zero-token shortcuts for instant, low-latency responses.
- **Dual-Wallet Architecture (Option 1 & Option 2)**
  - **Option 1 — Easy Wallet (Custodial):** AES-Fernet encrypted server keypairs in SQLite for zero-friction automation, instant `!send`, `!bounty`, and one-click withdrawal/sweep to Phantom.
  - **Option 2 — Pro Wallet (Self-Custody):** Stores **zero private keys**. Generates unsigned Solana transactions, Solana Pay URIs/QRs, and `/sign/<tx_id>` browser approval links for Phantom and Solflare.
  - **Real-Time Chrome Desktop Pop-Up Notifications (SSE):** When your dashboard is open, incoming Option 2 approval requests trigger a live desktop Chrome pop-up over Server-Sent Events (`/api/dashboard/stream`) that opens `/sign/<tx_id>` in one click instead of burying links in WhatsApp chat — with automatic WhatsApp fallback whenever Chrome is closed.
- **3-Mode Naira-to-Solana Settlement Routing**
  1. **Own Paystack Key:** Instant automated Paystack checkout + HMAC-verified SOL release.
  2. **Own OPay / Manual DM Lock:** Anti-fraud protection keeping SOL locked against fake screenshots or `!paid` until you explicitly run `!confirm <id>`.
  3. **Solabort T+1 Paystack Hold:** Buyers pay via platform Paystack checkout while Naira proceeds settle T+1 to your verified Nigerian NUBAN bank/OPay account.
  - Backed by multimodal AI vision + **Zero-Token Local OCR fallback** for offline receipt reference extraction.
- **Trustless On-Chain Task Escrows (`!bounty`)**
  - Locks bounty funds in dedicated temporary escrow keypairs enforcing Solana's `0.002 SOL` rent-exemption floor, and drains cleanly to winners minus network fees on `!done <id>`.
- **Optional ElevenLabs Voice Receipts**
  - Sends spoken WhatsApp audio confirmations when on-chain trades settle.
- **Multi-Tenant Merchant Control Plane Dashboard**
  - Real-time Server-Sent Events telemetry, treasury balances (`SOL / USDT / NGN` with privacy toggle), tabbed **Deposit & Withdraw** with Solana Explorer transaction history links, interactive **Bot Playground** (sandboxed SQLite backup per request), Shop Launch Checklist graduating into Merchant Ranks, and CSV export.

---

## Quick Start

### 1. Local Setup (Python + Node.js)

```bash
# Install Python dependencies
pip install -r requirements.txt

# Install Baileys WhatsApp worker dependencies
cd baileys_worker && npm install && cd ..

# Copy environment template and configure secrets
cp .env.example .env

# Run the FastAPI dashboard & multi-tenant Baileys manager
python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/dashboard`, create an account, pair WhatsApp via **WhatsApp QR**, and test commands in **Bot Playground** (`!help`, `!buy 0.1`, `abeg sell me 0.05 sol`).

### 2. Docker Deployment

```bash
docker build -t solabort-whatsapp .
docker run -p 8000:8000 --env-file .env solabort-whatsapp
```

The container bundles Python `3.11`, Node.js `20`, and `@whiskeysockets/baileys` (without Chromium overhead) and boots `start_cloud.py`.

---

## Essential WhatsApp Commands

| Command | Description |
| :--- | :--- |
| `!help` | Show available storefront, wallet, and escrow commands |
| `!wallet` / `!balance` | Check bound wallet address and live Devnet/Mainnet SOL + USDC balance |
| `!connect <pubkey>` | Switch to Option 2 (Self-Custody) with a Phantom / Solflare public address |
| `!buy <amount>` | Start a Naira-to-SOL order (or type natural English / Pidgin like `"abeg sell me 0.1 sol"`) |
| `!paid <ref>` | Submit payment confirmation / receipt reference |
| `!confirm <id>` | Merchant confirmation to release manually locked orders or P2P trades |
| `!send <amt> <@user\|addr>` | Transfer SOL (or `!usdc <amt> <@user\|addr>` for gasless Pollar USDC) |
| `!bounty <amt> <task>` | Lock SOL into an on-chain escrow for a task (`!done <id>` releases payout) |
| `!withdraw <amt\|all> <addr>` | Withdraw SOL from Easy Wallet to an external Phantom address |
| `!deposit` / `!deposit faucet` | View funding address / claim Devnet test SOL |

---

## Security Highlights

- Custodial private keys and merchant API keys (`PAYSTACK_SECRET_KEY`, `ELEVENLABS_API_KEY`) are encrypted at rest with authenticated **Fernet (AES-CBC + HMAC-SHA256)**.
- Explicit seed-phrase & off-curve/program-address rejection on wallet binding and withdrawals.
- Single-use HMAC-SHA256 webhook verification (`X-Paystack-Signature`), atomic DB fulfillment locks (`fulfillment_locks`), and on-chain instruction verification with replay rejection for `/sign/<tx_id>`.
