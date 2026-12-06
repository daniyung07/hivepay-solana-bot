import { createClient, type SupabaseClient } from '@supabase/supabase-js';
import { buildBotApiUrl, getPortalConfig } from './env';

export interface PortalUserRecord {
  id?: string;
  whatsapp_number: string;
  pollar_user_id?: string | null;
  solana_address: string;
  wallet_type?: string | null;
  created_at?: string;
  updated_at?: string;
}

export interface PortalTransactionRecord {
  id: string;
  sender_phone: string;
  recipient_phone?: string | null;
  recipient_address: string;
  amount: number;
  token: 'SOL' | 'USDC' | string;
  tx_type?: string;
  reference_id?: string | null;
  memo?: string | null;
  status: 'pending' | 'confirmed' | 'failed' | string;
  tx_signature?: string | null;
  confirmed_at?: string | null;
  notified_at?: string | null;
  created_at?: string;
}

let cachedClient: SupabaseClient | null = null;

export function getSupabaseClient(): SupabaseClient | null {
  if (cachedClient) {
    return cachedClient;
  }
  const { supabaseUrl, supabasePublishableKey } = getPortalConfig();
  if (!supabaseUrl || !supabasePublishableKey) {
    return null;
  }
  cachedClient = createClient(supabaseUrl, supabasePublishableKey);
  return cachedClient;
}

export function normalizePhoneValue(raw: string): string {
  return String(raw || '')
    .trim()
    .replace(/[^\d]/g, '');
}

export async function saveConnectedWallet(params: {
  whatsappNumber: string;
  pollarUserId: string;
  solanaAddress: string;
  walletType: string;
  connectToken?: string;
}): Promise<{ source: 'supabase' | 'api'; user: PortalUserRecord }> {
  const cleanPhone = normalizePhoneValue(params.whatsappNumber);
  const validTypes = new Set(['pollar_managed', 'external']);
  const safeWalletType = validTypes.has(params.walletType) ? params.walletType : 'pollar_managed';
  const nowIso = new Date().toISOString();
  const supabase = getSupabaseClient();
  const apiPayload = {
    phone: cleanPhone,
    pollar_user_id: params.pollarUserId,
    solana_address: params.solanaAddress,
    wallet_type: safeWalletType,
    ...(params.connectToken ? { connect_token: params.connectToken } : {}),
  };

  if (supabase) {
    const { data, error } = await supabase
      .from('users')
      .upsert(
        {
          whatsapp_number: cleanPhone,
          pollar_user_id: params.pollarUserId || null,
          solana_address: params.solanaAddress,
          wallet_type: safeWalletType,
          updated_at: nowIso,
        },
        { onConflict: 'whatsapp_number' }
      )
      .select()
      .maybeSingle();

    if (!error && data) {
      // Best-effort secondary sync to bot fallback API when reachable locally
      tryFallbackApi('/api/pollar/connect', apiPayload).catch(() => undefined);

      return { source: 'supabase', user: data as PortalUserRecord };
    }
    if (error) {
      // Try bot API fallback before bubbling Supabase error
      const apiRes = await tryFallbackApi('/api/pollar/connect', apiPayload).catch(() => null);
      if (apiRes?.user) {
        return { source: 'api', user: apiRes.user as PortalUserRecord };
      }
      throw new Error(error.message);
    }
  }

  const apiRes = await tryFallbackApi('/api/pollar/connect', apiPayload);
  if (!apiRes?.user) {
    throw new Error('Could not save wallet: configure Supabase or ensure bot API is reachable.');
  }
  return { source: 'api', user: apiRes.user as PortalUserRecord };
}

export async function fetchPaymentIntent(txId: string): Promise<PortalTransactionRecord> {
  const cleanId = String(txId || '').trim();
  const supabase = getSupabaseClient();

  try {
    const res = await fetch(buildBotApiUrl(`/api/pollar/tx/${encodeURIComponent(cleanId)}`), {
      credentials: 'same-origin',
    });
    if (res.ok) {
      const payload = await res.json();
      if (payload?.transaction) {
        return payload.transaction as PortalTransactionRecord;
      }
    } else if (!supabase) {
      const errBody = await res.json().catch(() => ({}));
      throw new Error(errBody.detail || `Payment intent not found (${res.status}).`);
    }
  } catch (apiErr) {
    if (!supabase) {
      throw apiErr;
    }
  }

  if (supabase) {
    const { data, error } = await supabase
      .from('transactions')
      .select('*')
      .eq('id', cleanId)
      .maybeSingle();
    if (!error && data) {
      return data as PortalTransactionRecord;
    }
  }

  throw new Error('Payment intent not found.');
}

export async function markPaymentConfirmed(params: {
  txId: string;
  txSignature: string;
  payerWallet?: string;
}): Promise<PortalTransactionRecord> {
  const cleanId = String(params.txId || '').trim();
  const nowIso = new Date().toISOString();
  const supabase = getSupabaseClient();

  if (supabase) {
    const { data, error } = await supabase
      .from('transactions')
      .update({
        status: 'confirmed',
        tx_signature: params.txSignature,
        confirmed_at: nowIso,
      })
      .eq('id', cleanId)
      .eq('status', 'pending')
      .select()
      .maybeSingle();

    if (!error && data) {
      tryFallbackApi(`/api/pollar/tx/${encodeURIComponent(cleanId)}/confirm`, {
        tx_signature: params.txSignature,
        payer_wallet: params.payerWallet || '',
      }).catch(() => undefined);
      return data as PortalTransactionRecord;
    }
  }

  const apiRes = await tryFallbackApi(`/api/pollar/tx/${encodeURIComponent(cleanId)}/confirm`, {
    tx_signature: params.txSignature,
    payer_wallet: params.payerWallet || '',
  });
  if (!apiRes?.transaction) {
    throw new Error('Failed to record confirmed transaction.');
  }
  return apiRes.transaction as PortalTransactionRecord;
}

export async function prepareDirectPollarTx(txId: string, senderPubkey = '') {
  return tryFallbackApi(`/api/pollar/tx/${encodeURIComponent(String(txId || '').trim())}/prepare-direct`, {
    sender_pubkey: senderPubkey,
  }) as Promise<{ success: boolean; token: string; unsigned_tx_b64?: string | null; solana_pay_url: string }>;
}

async function tryFallbackApi(path: string, body: Record<string, unknown>) {
  const res = await fetch(buildBotApiUrl(path), {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const errBody = await res.json().catch(() => ({}));
    throw new Error(errBody.detail || `API request failed (${res.status})`);
  }
  return res.json();
}
