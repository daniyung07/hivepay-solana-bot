import { BrowserRouter, Link, Navigate, Route, Routes } from 'react-router-dom';
import { PollarProvider, usePollar } from '@pollar/react';
import {
  getOrCreatePollarClient,
  toBaseUnitsString,
  type PollarUiContextValue,
} from './lib/pollar';
import { DEFAULT_DEVNET_USDC_MINT, getPortalConfig } from './lib/env';
import { ConnectPage } from './pages/ConnectPage';
import { PayPage } from './pages/PayPage';

function SolabortMark() {
  return (
    <svg className="h-9 w-9 shrink-0" viewBox="0 0 28 28" fill="none" aria-hidden="true">
      <rect width="28" height="28" rx="7" fill="#047857" />
      <path
        d="M19.5 8.5H12.2C10.16 8.5 8.5 10.16 8.5 12.2C8.5 14.24 10.16 15.9 12.2 15.9H15.8C16.85 15.9 17.7 16.75 17.7 17.8C17.7 18.85 16.85 19.7 15.8 19.7H8.5"
        stroke="#ffffff"
        strokeWidth="2.6"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <circle cx="19.5" cy="8.5" r="1.4" fill="#a7f3d0" />
    </svg>
  );
}

function PortalLayout({ children }: { children: React.ReactNode }) {
  const { cluster } = getPortalConfig();
  const clusterLabel = cluster === 'mainnet-beta' ? 'Mainnet' : 'Devnet';
  return (
    <div className="min-h-screen bg-zinc-950 text-zinc-50">
      <header className="border-b border-zinc-800/80 bg-zinc-950/90 backdrop-blur">
        <div className="mx-auto flex max-w-3xl items-center justify-between px-4 py-4">
          <Link to="/connect" className="flex items-center gap-2.5 text-white">
            <SolabortMark />
            <div>
              <span className="text-base font-bold tracking-tight">Solabort Portal</span>
              <span className="ml-2 rounded bg-zinc-900 border border-zinc-800 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-400">
                {clusterLabel}
              </span>
            </div>
          </Link>
          <nav className="flex items-center gap-4 text-xs font-medium text-zinc-400">
            <a href="/" className="hover:text-white">
              Dashboard
            </a>
            <Link to="/connect" className="hover:text-white">
              Connect Wallet
            </Link>
          </nav>
        </div>
      </header>
      <main className="mx-auto max-w-3xl px-4 py-8">{children}</main>
    </div>
  );
}

function ConfiguredPollarRoutes() {
  const { isAuthenticated, wallets, wallet, login, openLoginModal, logout, sendPayment } =
    usePollar();
  const solanaWallet =
    wallets.find((w) => w.chain === 'SOLANA') ||
    (wallet?.chain === 'SOLANA' ? wallet : null);

  const walletProvider = solanaWallet
    ? solanaWallet.custody === 'external'
      ? 'external'
      : 'pollar_managed'
    : 'pollar_managed';
  const walletLabel = solanaWallet
    ? String(solanaWallet.provider || solanaWallet.custody || 'pollar_managed')
    : 'pollar_managed';
  const pollarUserId = solanaWallet ? `${solanaWallet.custody}:${walletLabel}` : '';

  const bridgeValue: PollarUiContextValue = {
    configured: true,
    isAuthenticated,
    solanaAddress: solanaWallet?.address || '',
    walletProvider,
    pollarUserId,
    loginWithGoogle: async () => {
      await login({ provider: 'google' });
    },
    loginWithEmail: async (email: string) => {
      await login({ provider: 'email', email });
    },
    openWalletModal: async () => {
      await openLoginModal();
    },
    logoutSession: async () => {
      await logout();
    },
    sendSolanaPayment: async ({ destination, amount, token, usdcMint }) => {
      const upper = String(token || 'SOL').toUpperCase();
      const decimals = upper === 'USDC' ? 6 : 9;
      const baseAmount = toBaseUnitsString(amount, decimals);
      const mint = upper === 'USDC' ? usdcMint || DEFAULT_DEVNET_USDC_MINT : undefined;
      return sendPayment({
        chain: 'SOLANA',
        destination,
        amount: baseAmount,
        ...(mint ? { mint } : {}),
      });
    },
  };

  return (
    <Routes>
      <Route path="/" element={<Navigate to="/connect" replace />} />
      <Route path="/connect" element={<ConnectPage pollar={bridgeValue} />} />
      <Route path="/pay/:id" element={<PayPage pollar={bridgeValue} />} />
      <Route path="*" element={<Navigate to="/connect" replace />} />
    </Routes>
  );
}

function UnconfiguredPollarRoutes() {
  const noopValue: PollarUiContextValue = {
    configured: false,
    isAuthenticated: false,
    solanaAddress: '',
    walletProvider: '',
    pollarUserId: '',
    loginWithGoogle: async () => {
      throw new Error('VITE_POLLAR_PUBLISHABLE_KEY is not configured.');
    },
    loginWithEmail: async () => {
      throw new Error('VITE_POLLAR_PUBLISHABLE_KEY is not configured.');
    },
    openWalletModal: async () => {
      throw new Error('VITE_POLLAR_PUBLISHABLE_KEY is not configured.');
    },
    logoutSession: async () => undefined,
    sendSolanaPayment: async () => {
      throw new Error('VITE_POLLAR_PUBLISHABLE_KEY is not configured.');
    },
  };

  return (
    <Routes>
      <Route path="/" element={<Navigate to="/connect" replace />} />
      <Route path="/connect" element={<ConnectPage pollar={noopValue} />} />
      <Route path="/pay/:id" element={<PayPage pollar={noopValue} />} />
      <Route path="*" element={<Navigate to="/connect" replace />} />
    </Routes>
  );
}

export function App() {
  const client = getOrCreatePollarClient();

  return (
    <BrowserRouter>
      <PortalLayout>
        {client ? (
          <PollarProvider client={client}>
            <ConfiguredPollarRoutes />
          </PollarProvider>
        ) : (
          <UnconfiguredPollarRoutes />
        )}
      </PortalLayout>
    </BrowserRouter>
  );
}

export default App;
