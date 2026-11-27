import { useEffect, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { CheckCircle2, KeyRound, Mail, RefreshCw, ShieldCheck, Wallet } from 'lucide-react';
import type { PollarUiContextValue } from '../lib/pollar';
import { normalizePhoneValue, saveConnectedWallet } from '../lib/supabase';

interface ConnectPageProps {
  pollar: PollarUiContextValue;
}

export function ConnectPage({ pollar }: ConnectPageProps) {
  const [searchParams] = useSearchParams();
  const initialPhone = searchParams.get('phone') || '';

  const [phoneInput, setPhoneInput] = useState(initialPhone);
  const [emailInput, setEmailInput] = useState('');
  const [showEmailForm, setShowEmailForm] = useState(false);
  const [busyAction, setBusyAction] = useState('');
  const [statusError, setStatusError] = useState('');
  const [savedRecord, setSavedRecord] = useState<{
    whatsappNumber: string;
    solanaAddress: string;
    walletType: string;
    source: string;
  } | null>(null);

  const cleanPhone = normalizePhoneValue(phoneInput);

  async function persistWalletBinding(showErrors = true) {
    if (!pollar.solanaAddress) {
      if (showErrors) setStatusError('Connect a Solana wallet first.');
      return;
    }
    if (!cleanPhone || cleanPhone.length < 7) {
      if (showErrors) setStatusError('Enter your WhatsApp phone number with country code first.');
      return;
    }
    setBusyAction('saving');
    setStatusError('');
    try {
      const res = await saveConnectedWallet({
        whatsappNumber: cleanPhone,
        pollarUserId: pollar.pollarUserId,
        solanaAddress: pollar.solanaAddress,
        walletType: pollar.walletProvider || 'pollar_managed',
      });
      setSavedRecord({
        whatsappNumber: res.user.whatsapp_number || cleanPhone,
        solanaAddress: res.user.solana_address || pollar.solanaAddress,
        walletType: res.user.wallet_type || pollar.walletProvider || 'pollar_managed',
        source: res.source,
      });
    } catch (err) {
      if (showErrors) {
        setStatusError(err instanceof Error ? err.message : 'Failed to save wallet link.');
      }
    } finally {
      setBusyAction('');
    }
  }

  useEffect(() => {
    if (
      pollar.isAuthenticated &&
      pollar.solanaAddress &&
      cleanPhone.length >= 7 &&
      savedRecord?.solanaAddress !== pollar.solanaAddress
    ) {
      persistWalletBinding(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pollar.isAuthenticated, pollar.solanaAddress, cleanPhone]);

  async function runAction(
    label: string,
    fn: () => Promise<void>,
    options: { requirePhone?: boolean; closeEmail?: boolean } = {}
  ) {
    const { requirePhone = true, closeEmail = false } = options;
    if (closeEmail) {
      setShowEmailForm(false);
    }
    if (requirePhone && cleanPhone.length < 7) {
      setStatusError('Enter your WhatsApp phone number with country code first.');
      return;
    }
    setBusyAction(label);
    setStatusError('');
    try {
      await fn();
    } catch (err) {
      setStatusError(
        err instanceof Error
          ? err.message
          : 'Could not reach Pollar wallet service. Check allowed origin settings or try again.'
      );
    } finally {
      setBusyAction('');
    }
  }

  return (
    <div className="space-y-6">
      <div className="rounded-2xl border border-slate-800 bg-slate-900/80 p-6 shadow-xl">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <span className="inline-flex items-center gap-1.5 rounded-full bg-emerald-500/10 px-3 py-1 text-xs font-medium text-emerald-300 ring-1 ring-emerald-500/30">
              <ShieldCheck className="h-3.5 w-3.5" />
              Solana Devnet · Gasless Pollar & Wallet Standard
            </span>
            <h1 className="mt-3 text-2xl font-bold tracking-tight text-white">
              Connect Wallet to WhatsApp
            </h1>
            <p className="mt-1 text-sm text-slate-400">
              Sign in with Google or Email to create an instant embedded Solana Devnet wallet, or
              link Phantom / Solflare cleanly.
            </p>
          </div>
          {pollar.isAuthenticated && (
            <button
              type="button"
              onClick={() => runAction('logout', pollar.logoutSession, { requirePhone: false, closeEmail: true })}
              disabled={Boolean(busyAction)}
              className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs font-medium text-slate-300 hover:bg-slate-800 disabled:opacity-50"
            >
              Switch / Disconnect
            </button>
          )}
        </div>

        <div className="mt-6">
          <label className="block text-xs font-semibold uppercase tracking-wider text-slate-400">
            WhatsApp Phone Number (digits with country code)
          </label>
          <input
            type="tel"
            value={phoneInput}
            onChange={(e) => setPhoneInput(e.target.value)}
            placeholder="e.g. 2348012345678"
            className="mt-2 w-full rounded-xl border border-slate-700 bg-slate-950 px-4 py-3 font-mono text-sm text-white placeholder-slate-500 focus:border-emerald-400 focus:outline-none"
          />
          <p className="mt-1.5 text-xs text-slate-500">
            Pre-filled automatically when you tap your WhatsApp bot onboarding link.
          </p>
        </div>

        {!pollar.configured && (
          <div className="mt-5 rounded-xl border border-amber-500/40 bg-amber-500/10 p-4 text-sm text-amber-200">
            <p className="font-semibold">Pollar Publishable Key Needed</p>
            <p className="mt-1 text-xs text-amber-100/80">
              Set <code className="rounded bg-slate-950 px-1.5 py-0.5">VITE_POLLAR_PUBLISHABLE_KEY</code>{' '}
              from <strong>dashboard.pollar.xyz</strong> in <code className="rounded bg-slate-950 px-1.5 py-0.5">web-portal/.env</code> (or Railway variables) to enable Google, Email OTP, and Phantom wallet actions.
            </p>
          </div>
        )}

        {statusError && (
          <div className="mt-4 rounded-xl border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-sm text-rose-200">
            {statusError}
          </div>
        )}

        {!pollar.solanaAddress ? (
          <div className="mt-6 grid gap-3 sm:grid-cols-3">
            <button
              type="button"
              disabled={!pollar.configured || Boolean(busyAction)}
              onClick={() => runAction('google', pollar.loginWithGoogle, { requirePhone: true, closeEmail: true })}
              className="flex items-center justify-center gap-2 rounded-xl bg-white px-4 py-3 text-sm font-semibold text-slate-950 transition hover:bg-slate-200 disabled:cursor-not-allowed disabled:opacity-45"
            >
              <KeyRound className="h-4 w-4" />
              {busyAction === 'google' ? 'Opening Google...' : 'Continue with Google'}
            </button>

            <button
              type="button"
              disabled={!pollar.configured || Boolean(busyAction)}
              onClick={() => {
                setStatusError('');
                setShowEmailForm((v) => !v);
              }}
              className="flex items-center justify-center gap-2 rounded-xl border border-slate-700 bg-slate-800 px-4 py-3 text-sm font-semibold text-white transition hover:bg-slate-700 disabled:cursor-not-allowed disabled:opacity-45"
            >
              <Mail className="h-4 w-4" />
              Continue with Email
            </button>

            <button
              type="button"
              disabled={!pollar.configured || Boolean(busyAction)}
              onClick={() => runAction('wallet', pollar.openWalletModal, { requirePhone: true, closeEmail: true })}
              className="flex items-center justify-center gap-2 rounded-xl bg-emerald-500 px-4 py-3 text-sm font-semibold text-slate-950 transition hover:bg-emerald-400 disabled:cursor-not-allowed disabled:opacity-45"
            >
              <Wallet className="h-4 w-4" />
              {busyAction === 'wallet' ? 'Connecting...' : 'Phantom / Solflare'}
            </button>
          </div>
        ) : (
          <div className="mt-6 space-y-4 rounded-xl border border-emerald-500/30 bg-emerald-500/5 p-5">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <p className="text-xs font-semibold uppercase tracking-wider text-emerald-300">
                  Connected Solana Devnet Wallet ({pollar.walletProvider || 'Pollar'})
                </p>
                <p className="mt-1 break-all font-mono text-sm text-white">
                  {pollar.solanaAddress}
                </p>
              </div>
              <button
                type="button"
                disabled={Boolean(busyAction)}
                onClick={() => persistWalletBinding(true)}
                className="inline-flex items-center gap-2 rounded-xl bg-emerald-500 px-4 py-2.5 text-sm font-semibold text-slate-950 transition hover:bg-emerald-400 disabled:opacity-50"
              >
                <RefreshCw className={`h-4 w-4 ${busyAction === 'saving' ? 'animate-spin' : ''}`} />
                {busyAction === 'saving' ? 'Syncing...' : 'Save & Bind WhatsApp'}
              </button>
            </div>
          </div>
        )}

        {showEmailForm && !pollar.solanaAddress && (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              const cleanEmail = emailInput.trim();
              if (!cleanEmail || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(cleanEmail)) {
                setStatusError('Enter a valid email address to continue.');
                return;
              }
              runAction('email', () => pollar.loginWithEmail(cleanEmail), { requirePhone: true });
            }}
            className="mt-4 flex flex-col gap-2 rounded-xl border border-slate-800 bg-slate-950/70 p-4 sm:flex-row"
          >
            <input
              type="email"
              required
              value={emailInput}
              onChange={(e) => setEmailInput(e.target.value)}
              placeholder="you@example.com"
              className="flex-1 rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-white placeholder-slate-500 focus:border-emerald-400 focus:outline-none"
            />
            <button
              type="submit"
              disabled={!pollar.configured || Boolean(busyAction)}
              className="rounded-lg bg-emerald-500 px-4 py-2 text-sm font-semibold text-slate-950 hover:bg-emerald-400 disabled:opacity-50"
            >
              {busyAction === 'email' ? 'Sending...' : 'Login via Email'}
            </button>
          </form>
        )}
      </div>

      {savedRecord && (
        <div className="rounded-2xl border border-emerald-500/40 bg-emerald-950/30 p-6">
          <div className="flex items-start gap-3">
            <CheckCircle2 className="mt-0.5 h-6 w-6 shrink-0 text-emerald-400" />
            <div className="space-y-2 text-sm">
              <h2 className="text-lg font-bold text-white">Wallet Linked to WhatsApp</h2>
              <p className="text-slate-300">
                WhatsApp <span className="font-mono text-white">{savedRecord.whatsappNumber}</span> is
                now bound to <span className="font-mono text-emerald-300">{savedRecord.solanaAddress}</span>{' '}
                (synced via <strong>{savedRecord.source}</strong>).
              </p>
              <p className="text-slate-400">
                Return to WhatsApp and type <code className="rounded bg-slate-900 px-1.5 py-0.5 text-emerald-300">!balance</code>,{' '}
                <code className="rounded bg-slate-900 px-1.5 py-0.5 text-emerald-300">pay 5 USDC to @friend</code>, or{' '}
                <code className="rounded bg-slate-900 px-1.5 py-0.5 text-emerald-300">!wallet</code>.
              </p>
              <div className="pt-2">
                <Link
                  to="/pay/demo"
                  className="text-xs font-medium text-emerald-400 hover:text-emerald-300"
                >
                  Open a payment intent URL (/pay/&lt;tx_id&gt;) &rarr;
                </Link>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
