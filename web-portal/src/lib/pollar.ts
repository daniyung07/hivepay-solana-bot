import { PollarClient } from '@pollar/core';
import { solanaWalletStandardAdapters } from '@pollar/solana-wallet-standard-adapter';
import { getPortalConfig } from './env';

export interface PollarUiContextValue {
  configured: boolean;
  isAuthenticated: boolean;
  solanaAddress: string;
  walletProvider: string;
  pollarUserId: string;
  loginWithGoogle: () => Promise<void>;
  loginWithEmail: (email: string) => Promise<void>;
  openWalletModal: () => Promise<void>;
  logoutSession: () => Promise<void>;
  sendSolanaPayment: (params: {
    destination: string;
    amount: string | number;
    token: 'SOL' | 'USDC' | string;
    usdcMint?: string;
  }) => Promise<{ status: string; hash?: string; details?: string; resultCode?: string }>;
}

let cachedPollarClient: PollarClient | null = null;
let cachedApiKey = '';

export function getOrCreatePollarClient(): PollarClient | null {
  const { pollarApiKey } = getPortalConfig();
  if (!pollarApiKey) {
    return null;
  }
  if (cachedPollarClient && cachedApiKey === pollarApiKey) {
    return cachedPollarClient;
  }
  cachedApiKey = pollarApiKey;
  cachedPollarClient = new PollarClient({
    apiKey: pollarApiKey,
    walletAdapters: [...solanaWalletStandardAdapters()],
  });
  return cachedPollarClient;
}

export function toBaseUnitsString(amountInput: string | number, decimals: number): string {
  const raw = String(amountInput ?? '').trim();
  if (!/^\d+(\.\d+)?$/.test(raw)) {
    throw new Error(`Invalid payment amount: ${raw}`);
  }
  const [intPart, fracPartRaw = ''] = raw.split('.');
  const fracPart = fracPartRaw.slice(0, decimals).padEnd(decimals, '0');
  const combined = `${intPart}${fracPart}`.replace(/^0+(?=\d)/, '') || '0';
  const big = BigInt(combined);
  if (big <= 0n) {
    throw new Error('Payment amount must be greater than zero.');
  }
  return big.toString();
}
