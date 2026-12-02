export interface RuntimeEnv {
  VITE_POLLAR_PUBLISHABLE_KEY?: string;
  VITE_SUPABASE_URL?: string;
  VITE_SUPABASE_PUBLISHABLE_KEY?: string;
  VITE_SOLANA_USDC_MINT?: string;
  VITE_SOLANA_CLUSTER?: string;
  VITE_BOT_API_URL?: string;
}

declare global {
  interface Window {
    __SOLABORT_ENV__?: RuntimeEnv;
    __HIVEPAY_ENV__?: RuntimeEnv;
  }
}

function pickEnv(key: keyof RuntimeEnv, fallback = ''): string {
  const winVal =
    typeof window !== 'undefined'
      ? window.__SOLABORT_ENV__?.[key] || window.__HIVEPAY_ENV__?.[key]
      : '';
  if (typeof winVal === 'string' && winVal.trim()) {
    return winVal.trim();
  }
  const metaEnv = import.meta.env as unknown as Record<string, string | undefined>;
  const buildVal = metaEnv?.[key];
  if (typeof buildVal === 'string' && buildVal.trim()) {
    return buildVal.trim();
  }
  return fallback;
}

export const DEFAULT_DEVNET_USDC_MINT = '4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU';
export const DEFAULT_MAINNET_USDC_MINT = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v';

export function getPortalConfig() {
  const rawCluster = pickEnv('VITE_SOLANA_CLUSTER', 'devnet').toLowerCase();
  const cluster = rawCluster === 'mainnet' || rawCluster === 'main' ? 'mainnet-beta' : rawCluster;
  const defaultUsdcMint = cluster === 'mainnet-beta' ? DEFAULT_MAINNET_USDC_MINT : DEFAULT_DEVNET_USDC_MINT;
  return {
    pollarApiKey: pickEnv('VITE_POLLAR_PUBLISHABLE_KEY', ''),
    supabaseUrl: pickEnv('VITE_SUPABASE_URL', ''),
    supabasePublishableKey: pickEnv('VITE_SUPABASE_PUBLISHABLE_KEY', ''),
    usdcMint: pickEnv('VITE_SOLANA_USDC_MINT', defaultUsdcMint),
    cluster,
    botApiUrl: pickEnv('VITE_BOT_API_URL', '').replace(/\/+$/, ''),
  };
}

export function buildBotApiUrl(path: string): string {
  const { botApiUrl } = getPortalConfig();
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  return botApiUrl ? `${botApiUrl}${normalizedPath}` : normalizedPath;
}
