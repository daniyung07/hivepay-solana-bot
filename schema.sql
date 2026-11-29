-- ============================================================================
-- Solabort Solana WhatsApp Bot — Supabase Postgres Schema
-- Supports Pollar gasless Solana payments, WhatsApp wallet linking, and
-- dual-mode retention of Escrow Bounties / Paystack / Multi-User tracking.
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- 1. Users table linking WhatsApp numbers <-> Pollar / External Solana wallets
CREATE TABLE IF NOT EXISTS public.users (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    whatsapp_number text NOT NULL UNIQUE,
    pollar_user_id text,
    solana_address text NOT NULL,
    wallet_type text NOT NULL
        CHECK (wallet_type IN ('pollar_managed', 'external', 'custodial', 'non_custodial')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_users_solana_address
    ON public.users (solana_address);

-- 2. Transactions table bridging WhatsApp bot intents <-> Pollar checkout (/pay/:id)
CREATE TABLE IF NOT EXISTS public.transactions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    sender_phone text NOT NULL,
    recipient_phone text,
    recipient_address text,
    amount numeric(20, 9) NOT NULL CHECK (amount > 0),
    token text NOT NULL DEFAULT 'SOL'
        CHECK (token IN ('SOL', 'USDC')),
    tx_type text NOT NULL DEFAULT 'SEND'
        CHECK (tx_type IN ('SEND', 'BOUNTY_LOCK', 'BOUNTY_RELEASE', 'PAYSTACK_PURCHASE', 'P2P_CONFIRM')),
    reference_id text,
    memo text,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'confirmed', 'failed')),
    tx_signature text,
    confirmed_at timestamptz,
    notified_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_transactions_sender_phone
    ON public.transactions (sender_phone, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_transactions_status
    ON public.transactions (status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_transactions_pending_unnotified
    ON public.transactions (confirmed_at DESC)
    WHERE status = 'confirmed' AND notified_at IS NULL;

-- 3. Explicit Data API grants (required on Supabase projects created after 2026-04)
GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE ON public.users TO anon, authenticated;
GRANT SELECT, UPDATE ON public.transactions TO anon, authenticated;
GRANT ALL PRIVILEGES ON public.users, public.transactions TO service_role;

-- 4. Row-Level Security (RLS)
ALTER TABLE public.users ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.transactions ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS users_select_valid ON public.users;
CREATE POLICY users_select_valid
    ON public.users
    FOR SELECT
    TO anon, authenticated
    USING (length(trim(whatsapp_number)) >= 4);

DROP POLICY IF EXISTS users_insert_valid ON public.users;
CREATE POLICY users_insert_valid
    ON public.users
    FOR INSERT
    TO anon, authenticated
    WITH CHECK (
        length(trim(whatsapp_number)) >= 4
        AND length(trim(solana_address)) BETWEEN 32 AND 64
        AND wallet_type IN ('pollar_managed', 'external')
    );

DROP POLICY IF EXISTS users_update_valid ON public.users;
CREATE POLICY users_update_valid
    ON public.users
    FOR UPDATE
    TO anon, authenticated
    USING (length(trim(whatsapp_number)) >= 4)
    WITH CHECK (
        length(trim(solana_address)) BETWEEN 32 AND 64
        AND wallet_type IN ('pollar_managed', 'external')
    );

DROP POLICY IF EXISTS transactions_select_by_id ON public.transactions;
CREATE POLICY transactions_select_by_id
    ON public.transactions
    FOR SELECT
    TO anon, authenticated
    USING (id IS NOT NULL);

DROP POLICY IF EXISTS transactions_confirm_pending ON public.transactions;
CREATE POLICY transactions_confirm_pending
    ON public.transactions
    FOR UPDATE
    TO anon, authenticated
    USING (status = 'pending')
    WITH CHECK (
        status IN ('confirmed', 'failed')
        AND (
            status = 'failed'
            OR (tx_signature IS NOT NULL AND length(trim(tx_signature)) >= 32)
        )
    );
