/* ==========================================================================
   Solabort Web Portal - Modular Client Application
   ========================================================================== */

let authToken = localStorage.getItem('hivepay_session_token') || '';
let currentDash = null;
let selectedWalletType = 'custodial';
let selectedRegEngine = 'baileys';
let selectedWaEngine = 'baileys';
let selectedHasPaystack = false;
let selectedPaymentMode = 'own_opay_manual';
let selectedNoSubMode = 'own_opay_manual';
let verifiedPhoneToken = '';
let verifiedPhoneKey = '';
let profVerifiedPhoneToken = '';
let profVerifiedPhoneKey = '';
let activePage = 'overview';
let waPollTimer = null;
let waReverifyHold = null;
let activeWaPairingTab = null;
let waTabUserPinned = false;
let prevWaPairingStatus = '';
let prevWaConnected = false;
let waPairRequestPending = false;
let lastQrUrl = null;
let runtimeInfo = { solana_cluster: 'devnet', is_devnet: true, usdc_mint: '', whatsapp_number: '2349134105732' };
let confirmModalCallback = null;
let confirmModalLastFocus = null;
let authModalLastFocus = null;
let pendingBootAuthNotice = null;
let pendingPostAuthPage = '';
let activePreviewScenario = 'buy';
let dirtyOptions = false;
let dirtyPaystack = false;
let latestOrdersForExport = [];
let paystackBanksList = [];
let paystackBanksLoaded = false;
let nubanResolveTimer = null;
let lastNubanResolvedKey = '';
let dashboardEventSource = null;
let dashboardStreamConnected = false;
let sseReconnectTimer = null;
let sseReconnectAttempts = 0;
let seenPendingSignIds = new Set();
let dismissedPendingSignIds = new Set();
let pendingSignSeeded = false;
let seenIncomingMsgIds = new Set();
let incomingMsgSeeded = false;
let notifPopoverOpen = false;
let notifReadVersion = 0;
let lastNotifVersion = 0;
let pendingNotifOnboardPrompt = false;
let swRegistrationPromise = null;
let webPushSubscribed = false;
let activeDepositTab = 'wallet';
let balanceHidden = localStorage.getItem('hivepay_hide_balance') === '1';
let balanceCurrency = (localStorage.getItem('hivepay_balance_currency') || 'SOL').toUpperCase();
if (!['SOL', 'USDT', 'NGN'].includes(balanceCurrency)) balanceCurrency = 'SOL';

const PAGE_MAP = {
    overview:   { paneId: 'dpane-overview',   navId: 'nav-overview',   path: '/dashboard' },
    whatsapp:   { paneId: 'dpane-wa',         navId: 'nav-whatsapp',   path: '/dashboard/whatsapp' },
    wa:         { paneId: 'dpane-wa',         navId: 'nav-whatsapp',   path: '/dashboard/whatsapp' },
    playground: { paneId: 'dpane-playground', navId: 'nav-playground', path: '/dashboard/playground' },
    wallet:     { paneId: 'dpane-wallet',     navId: 'nav-wallet',     path: '/dashboard/wallet' },
    transfers:  { paneId: 'dpane-transfers',  navId: 'nav-transfers',  path: '/dashboard/transfers' },
    paystack:   { paneId: 'dpane-paystack',   navId: 'nav-paystack',   path: '/dashboard/paystack' },
    options:    { paneId: 'dpane-options',    navId: 'nav-options',    path: '/dashboard/options' },
    license:    { paneId: 'dpane-license',    navId: 'nav-license',    path: '/dashboard/license' },
    activity:   { paneId: 'dpane-license',    navId: 'nav-license',    path: '/dashboard/license' },
    account:    { paneId: 'dpane-account',    navId: 'nav-account',    path: '/dashboard/account' },
    faq:        { paneId: 'dpane-faq',        navId: 'nav-faq',        path: '/dashboard/faq' },
    admin:      { paneId: 'dpane-admin',      navId: 'nav-admin',      path: '/dashboard/admin' },
};

function resolvePageFromPath() {
    const p = (window.location.pathname || '/dashboard').replace(/\/+$/, '').toLowerCase();
    if (p === '/dashboard/whatsapp') return 'whatsapp';
    if (p === '/dashboard/playground') return 'playground';
    if (p === '/dashboard/wallet') return 'wallet';
    if (p === '/dashboard/transfers') return 'transfers';
    if (p === '/dashboard/paystack') return 'paystack';
    if (p === '/dashboard/options') return 'options';
    if (p === '/dashboard/license' || p === '/dashboard/activity') return 'license';
    if (p === '/dashboard/account') return 'account';
    if (p === '/dashboard/faq' || p === '/dashboard/qa') return 'faq';
    if (p === '/dashboard/admin' || p === '/admin') return 'admin';
    return 'overview';
}

function hasMerchantAccess(data = currentDash) {
    if (!data) return false;
    return Boolean(
        data.is_licensed
        || data.merchant_unlocked
        || data.is_admin
        || (data.subscription && data.subscription.is_valid)
    );
}

function applyTierUi(data) {
    const merchantOk = hasMerchantAccess(data);
    const sub = data && data.subscription;
    const isAdmin = !!(data && data.is_admin);
    const modePrefix = runtimeInfo.is_devnet ? 'Sandbox' : 'Live';

    const kpiLic = document.getElementById('kpi-license');
    if (kpiLic) {
        if (isAdmin) {
            kpiLic.innerText = 'Permanent';
        } else if (sub && sub.is_valid) {
            kpiLic.innerText = Number(sub.plan_days) === 1
                ? '1D (24h)'
                : `${sub.plan_days}D (${sub.days_left}d)`;
        } else {
            kpiLic.innerText = 'Free';
        }
    }

    const navPill = document.getElementById('nav-license-tier-pill');
    if (navPill) {
        if (isAdmin) {
            navPill.innerText = 'Lifetime';
            navPill.className = 'mono hp-badge hp-badge-accent hp-nav-pill';
        } else if (sub && sub.is_valid) {
            const pdNav = Number(sub.plan_days || 0);
            navPill.innerText = pdNav >= 3650 ? 'Lifetime' : (pdNav === 1 ? '1D' : (pdNav >= 30 ? 'Pro' : `${pdNav}D`));
            navPill.className = 'mono hp-badge hp-badge-accent hp-nav-pill';
        } else {
            navPill.innerText = 'Free';
            navPill.className = 'mono hp-badge hp-nav-pill';
        }
    }

    const planBadge = document.getElementById('license-plan-status-badge');
    if (planBadge) {
        if (isAdmin) {
            planBadge.innerText = 'Permanent Lifetime Access';
            planBadge.className = 'mono hp-badge hp-badge-accent text-[11px]';
        } else if (sub && sub.is_valid) {
            const pd = Number(sub.plan_days || 0);
            if (pd >= 3650) {
                planBadge.innerText = 'Lifetime Free Pass (Never expires)';
            } else if (pd === 1) {
                planBadge.innerText = `1-Day Trial (1D · ${sub.hours_left || 24}h left)`;
            } else if (pd === 30) {
                planBadge.innerText = `30-Day Pro (30D · ${sub.days_left}d left)`;
            } else {
                planBadge.innerText = `${pd}-Day Pass (${pd}D · ${sub.days_left}d left)`;
            }
            planBadge.className = 'mono hp-badge hp-badge-accent text-[11px]';
        } else {
            planBadge.innerText = 'Free Tier (Personal & P2P)';
            planBadge.className = 'mono hp-badge text-[11px]';
        }
    }

    const admLifeBanner = document.getElementById('license-admin-lifetime-banner');
    if (admLifeBanner) admLifeBanner.classList.toggle('hidden', !isAdmin);
    const admTrialCard = document.getElementById('admin-trial-generator-card');
    if (admTrialCard) admTrialCard.classList.toggle('hidden', !isAdmin);
    renderActiveLicenseCard(data);
    renderLicenseHistory(data);
    updatePendingLicenseButton();

    [
        ['wa-merchant-controls', 'wa-license-notice'],
        ['paystack-merchant-controls', 'paystack-license-notice'],
        ['options-merchant-controls', 'options-license-notice'],
    ].forEach(([ctrlId, noticeId]) => {
        const ctrl = document.getElementById(ctrlId);
        const notice = document.getElementById(noticeId);
        if (ctrl) ctrl.classList.toggle('hidden', !merchantOk);
        if (notice) notice.classList.toggle('hidden', merchantOk);
    });

    if (!merchantOk) {
        stopWhatsAppPolling();
        const rBadge = document.getElementById('kpi-routing-badge');
        const rSub = document.getElementById('kpi-routing-sub');
        const waBadge = document.getElementById('kpi-wa-badge');
        const waMsg = document.getElementById('kpi-wa-msg');
        const waDot = document.getElementById('menu-wa-dot');
        const telText = document.getElementById('telemetry-text');
        if (rBadge) rBadge.innerHTML = '<span class="hp-dot hp-dot-muted"></span><span>Merchant only</span>';
        if (rSub) rSub.innerText = 'Requires a merchant license';
        if (waBadge) waBadge.innerHTML = '<span class="hp-dot hp-dot-muted"></span><span>Merchant only</span>';
        if (waMsg) waMsg.innerText = 'Requires a merchant license';
        if (waDot) waDot.className = 'hp-dot hp-dot-muted';
        if (telText) telText.innerText = `${modePrefix} · Free Web`;
    }
}

function isProtectedAppPath(pathname = window.location.pathname) {
    const p = String(pathname || '/').replace(/\/+$/, '').toLowerCase() || '/';
    return p === '/portal' || p === '/admin' || p === '/dashboard' || p.startsWith('/dashboard/');
}

function navigatePage(pageKey, pushUrl = true) {
    clearToast();
    const isAdmin = !!(currentDash && currentDash.is_admin);
    if (pageKey === 'admin' && !isAdmin) {
        pageKey = 'overview';
    }
    const entry = PAGE_MAP[pageKey] || PAGE_MAP.overview;
    if (pageKey === 'wa') {
        activePage = 'whatsapp';
    } else if (pageKey === 'activity') {
        activePage = 'license';
    } else {
        activePage = PAGE_MAP[pageKey] ? pageKey : 'overview';
    }

    const uniquePanes = [
        'dpane-overview',
        'dpane-wa',
        'dpane-playground',
        'dpane-wallet',
        'dpane-transfers',
        'dpane-paystack',
        'dpane-options',
        'dpane-license',
        'dpane-account',
        'dpane-faq',
        'dpane-admin',
    ];
    uniquePanes.forEach(pid => {
        const el = document.getElementById(pid);
        if (el) el.classList.toggle('hidden', pid !== entry.paneId);
    });

    const uniqueNavs = [
        'nav-overview',
        'nav-whatsapp',
        'nav-playground',
        'nav-wallet',
        'nav-transfers',
        'nav-paystack',
        'nav-options',
        'nav-license',
        'nav-account',
        'nav-faq',
        'nav-admin',
    ];
    uniqueNavs.forEach(nid => {
        const navBtn = document.getElementById(nid);
        if (!navBtn) return;
        navBtn.classList.toggle('menu-item-active', nid === entry.navId);
    });

    if (pushUrl && window.location.pathname !== entry.path) {
        try {
            history.pushState({ page: activePage }, '', entry.path);
        } catch (e) {}
    }

    closeMobileMenu();

    if (entry.paneId === 'dpane-wa' && hasMerchantAccess(currentDash)) {
        pollMyWhatsAppStatus(false);
        startWhatsAppPolling();
    } else {
        stopWhatsAppPolling();
    }

    if (entry.paneId === 'dpane-paystack' && hasMerchantAccess(currentDash)) {
        loadPaystackBanks();
    }

    if (entry.paneId === 'dpane-admin') {
        loadAdminOverview(false);
    }

    if (entry.paneId === 'dpane-license' && isAdmin) {
        loadAdminTrialKeys();
    }

    if (entry.paneId === 'dpane-playground') {
        const pgIn = document.getElementById('pg-input');
        if (pgIn) {
            setTimeout(() => pgIn.focus(), 40);
        }
    }
}

function switchDashTab(tabName) {
    navigatePage(tabName);
}

function closeMobileMenu() {
    const sb = document.getElementById('dash-sidebar');
    const bd = document.getElementById('dash-mobile-backdrop');
    if (sb && window.innerWidth < 1024) {
        sb.classList.add('hidden');
    }
    if (bd) {
        bd.classList.add('hidden');
    }
}

function toggleMobileMenu() {
    const sb = document.getElementById('dash-sidebar');
    const bd = document.getElementById('dash-mobile-backdrop');
    if (!sb) return;
    const willOpen = sb.classList.contains('hidden');
    sb.classList.toggle('hidden', !willOpen);
    if (willOpen) {
        sb.classList.add('flex', 'flex-col');
    }
    if (bd) {
        bd.classList.toggle('hidden', !willOpen);
    }
}

window.addEventListener('popstate', () => {
    if (currentDash) {
        navigatePage(resolvePageFromPath(), false);
    } else if (isProtectedAppPath()) {
        openAuthModal('login');
    } else {
        closeAuthModal(false);
    }
});

/* ==========================================================================
   Theme Management (Light / Dark)
   ========================================================================== */

function applyTheme(theme) {
    const isLight = theme === 'light';
    const root = document.documentElement;
    root.classList.add('hp-theme-switching');
    root.classList.toggle('light', isLight);
    root.classList.toggle('dark', !isLight);
    void root.offsetWidth;
    root.classList.remove('hp-theme-switching');
    try {
        localStorage.setItem('hivepay_theme', isLight ? 'light' : 'dark');
    } catch (e) {}
    const btn = document.getElementById('btn-theme-toggle');
    const svg = document.getElementById('theme-svg');
    if (svg) {
        svg.innerHTML = isLight
            ? '<path stroke-linecap="round" stroke-linejoin="round" d="M20.354 15.354A9 9 0 018.646 3.646 9.003 9.003 0 0012 21a9.003 9.003 0 008.354-5.646z" />'
            : '<path stroke-linecap="round" stroke-linejoin="round" d="M12 3v1m0 16v1m9-9h-1M4 12H3m15.364-6.364l-.707.707M6.343 17.657l-.707.707m12.728 0l-.707-.707M6.343 6.343l-.707-.707M12 8a4 4 0 100 8 4 4 0 000-8z" />';
    }
    if (btn) {
        const nextTitle = isLight ? 'Switch to Dark Mode' : 'Switch to Light Mode';
        btn.title = nextTitle;
        btn.setAttribute('aria-label', nextTitle);
    }
}

function toggleTheme() {
    const isCurrentlyLight = document.documentElement.classList.contains('light');
    applyTheme(isCurrentlyLight ? 'dark' : 'light');
}

/* ==========================================================================
   Runtime Environment Strip & Telemetry
   ========================================================================== */

function updateGoogleAuthButtons() {
    // Third-party OAuth buttons removed; auth uses phone number & password only.
}

async function loadRuntimeInfo() {
    try {
        const rtRes = await fetch('/api/public/runtime-info', { credentials: 'same-origin' });
        if (!rtRes.ok) return;
        const info = await rtRes.json();
        const waDigits = String(info.whatsapp_number || runtimeInfo.whatsapp_number || '2349134105732').replace(/\D/g, '') || '2349134105732';
        runtimeInfo = {
            ...runtimeInfo,
            solana_cluster: (info.solana_cluster || 'devnet').toLowerCase(),
            is_devnet: info.is_devnet !== false,
            usdc_mint: info.usdc_mint || runtimeInfo.usdc_mint || '',
            whatsapp_number: waDigits,
            bot_phone: info.bot_phone || `+${waDigits}`,
        };
        const heroBotBtn = document.getElementById('btn-hero-try-bot');
        if (heroBotBtn) {
            heroBotBtn.href = `https://wa.me/${waDigits}?text=Hi%20Solabort%2C%20I%20want%20to%20start`;
        }
        updateEnvironmentBanner(runtimeInfo.solana_cluster, runtimeInfo.is_devnet);
    } catch (e) {
        updateEnvironmentBanner('devnet', true);
    }
}

function updateEnvironmentBanner(cluster, isDevnet) {
    const cleanCluster = (cluster || 'devnet').toLowerCase();
    const devMode = typeof isDevnet === 'boolean' ? isDevnet : cleanCluster !== 'mainnet-beta';
    const banner = document.getElementById('env-mode-banner');
    const badge = document.getElementById('header-cluster-badge');

    if (badge) {
        badge.innerText = devMode ? 'Devnet' : 'Mainnet';
    }
    const previewCluster = document.getElementById('preview-cluster-label');
    if (previewCluster) {
        previewCluster.textContent = devMode ? 'Devnet' : 'Mainnet';
    }
    if (!currentDash && document.getElementById('preview-chat-log')) {
        selectPreviewScenario(activePreviewScenario, false);
    }
    if (banner) {
        banner.className = 'sr-only';
        banner.innerText = devMode
            ? `Devnet Sandbox (Free Test Coins): Practice Solana tips, faucet drips, and WhatsApp orders safely. CLUSTER: ${cleanCluster.toUpperCase()}`
            : 'Mainnet Live: Live Solana transactions and real Naira payouts are active. CLUSTER: MAINNET-BETA';
    }
}

/* ==========================================================================
   Busy Button Helper & Focus-Trapped Confirm Modal
   ========================================================================== */

async function withButtonBusy(btnOrEl, asyncFn) {
    const el = typeof btnOrEl === 'string' ? document.getElementById(btnOrEl) : btnOrEl;
    if (!el || typeof el.disabled === 'undefined') {
        return await asyncFn();
    }
    if (el.dataset.hpBusy === '1') return;

    const origHtml = el.innerHTML;
    const origDisabled = el.disabled;
    const labelText = (el.textContent || '').trim() || 'Working...';

    el.dataset.hpBusy = '1';
    delete el.dataset.hpLockDisabled;
    el.disabled = true;
    el.setAttribute('aria-busy', 'true');
    el.innerHTML = `<span class="hp-spinner" aria-hidden="true"></span><span>${escapeHtml(labelText)}</span>`;
    try {
        return await asyncFn();
    } finally {
        el.innerHTML = origHtml;
        const lockedState = el.dataset.hpLockDisabled;
        if (lockedState === 'true') {
            el.disabled = true;
        } else if (lockedState === 'false') {
            el.disabled = false;
        } else {
            el.disabled = origDisabled;
        }
        delete el.dataset.hpLockDisabled;
        el.removeAttribute('aria-busy');
        delete el.dataset.hpBusy;
    }
}

function getConfirmModalFocusables() {
    const modal = document.getElementById('confirm-modal');
    if (!modal) return [];
    return Array.from(modal.querySelectorAll('button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])'));
}

function openConfirmModal({ title, body, confirmLabel = 'Confirm', danger = false, onConfirm }) {
    const modal = document.getElementById('confirm-modal');
    const titleEl = document.getElementById('confirm-modal-title');
    const bodyEl = document.getElementById('confirm-modal-body');
    const okBtn = document.getElementById('confirm-modal-confirm');
    if (!modal || !titleEl || !bodyEl || !okBtn) {
        if (typeof onConfirm === 'function') onConfirm();
        return;
    }

    confirmModalLastFocus = document.activeElement;
    titleEl.innerText = title || 'Please Confirm';
    bodyEl.innerText = body || 'Are you sure you want to continue?';
    okBtn.innerText = confirmLabel || 'Confirm';
    okBtn.className = danger
        ? 'btn-snap hp-btn-danger h-9 px-4 text-xs'
        : 'btn-snap hp-btn-primary h-9 px-4 text-xs';

    confirmModalCallback = typeof onConfirm === 'function' ? onConfirm : null;
    modal.classList.remove('hidden');
    modal.classList.add('flex');
    setTimeout(() => okBtn.focus(), 20);
}

function closeConfirmModal() {
    const modal = document.getElementById('confirm-modal');
    confirmModalCallback = null;
    if (modal) {
        modal.classList.add('hidden');
        modal.classList.remove('flex');
    }
    if (confirmModalLastFocus && typeof confirmModalLastFocus.focus === 'function') {
        try { confirmModalLastFocus.focus(); } catch (e) {}
    }
    confirmModalLastFocus = null;
}

async function handleConfirmModalProceed() {
    const cb = confirmModalCallback;
    closeConfirmModal();
    if (cb) {
        await cb();
    }
}

function isAuthModalOpen() {
    const modal = document.getElementById('auth-modal');
    return Boolean(modal && !modal.classList.contains('hidden') && !modal.hidden);
}

function getAuthModalFocusables() {
    const modal = document.getElementById('auth-modal');
    if (!modal) return [];
    return Array.from(modal.querySelectorAll(
        'button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])'
    )).filter(el => el.offsetParent !== null && !el.closest('.hidden'));
}

function openAuthModal(defaultTab = 'reg', opts = {}) {
    const modal = document.getElementById('auth-modal');
    const vAuth = document.getElementById('view-auth');
    if (!modal) return;
    if (!isAuthModalOpen()) {
        authModalLastFocus = document.activeElement;
    }
    modal.hidden = false;
    modal.classList.remove('hidden');
    modal.classList.add('flex');
    modal.setAttribute('aria-hidden', 'false');
    if (vAuth) vAuth.classList.remove('hidden');
    document.body.classList.add('hp-modal-open');
    updateGoogleAuthButtons();

    if (!opts.preserveErrors) {
        ['err-register', 'err-login', 'err-reset'].forEach(id => {
            const errEl = document.getElementById(id);
            if (errEl) {
                errEl.classList.add('hidden');
                errEl.innerText = '';
            }
        });
    }

    const targetTab = (defaultTab === 'login' || defaultTab === 'reset') ? defaultTab : 'reg';
    switchAuthTab(targetTab);

    const focusId = targetTab === 'login'
        ? (loginInputMode === 'email' ? 'login-email' : 'login-identifier')
        : (targetTab === 'reset' ? 'reset-identifier' : 'reg-name');
    setTimeout(() => {
        const focusEl = document.getElementById(focusId) || document.getElementById('btn-close-auth-modal');
        if (focusEl && typeof focusEl.focus === 'function') {
            try { focusEl.focus(); } catch (e) {}
        }
    }, 20);
}

function closeAuthModal(restoreFocus = true) {
    const modal = document.getElementById('auth-modal');
    if (modal) {
        modal.classList.add('hidden');
        modal.classList.remove('flex');
        modal.setAttribute('aria-hidden', 'true');
        modal.hidden = true;
    }
    document.body.classList.remove('hp-modal-open');

    if (restoreFocus && !pendingBootAuthNotice) {
        setAuthStatusBanner('');
        if (!currentDash && isProtectedAppPath()) {
            try { history.replaceState({}, '', '/'); } catch (e) {}
        }
    }

    if (restoreFocus && authModalLastFocus && typeof authModalLastFocus.focus === 'function' && document.contains(authModalLastFocus)) {
        try { authModalLastFocus.focus(); } catch (e) {}
    }
    authModalLastFocus = null;
}

/* ==========================================================================
   Interactive Landing WhatsApp Showcase Preview (XSS-Safe DOM Rendering)
   ========================================================================== */

function getPublicPreviewHost() {
    try {
        const loc = window.location;
        const host = String(loc.hostname || '').toLowerCase();
        if (loc.origin && loc.origin !== 'null' && !host.endsWith('.railway.app')) {
            return loc.origin.replace(/\/+$/, '');
        }
    } catch (e) {}
    return 'https://solabort.vercel.app';
}

function openAuthForPage(pageKey, defaultTab = 'reg', label = '') {
    pendingPostAuthPage = PAGE_MAP[pageKey] ? pageKey : '';
    openAuthModal(defaultTab === 'login' ? 'login' : 'reg');
    if (label && typeof setAuthStatusBanner === 'function') {
        setAuthStatusBanner(`Sign in or create a free account to jump straight to ${label}.`, false);
    }
}

function getPreviewScenarios() {
    const origin = getPublicPreviewHost();
    const clusterLabel = runtimeInfo && runtimeInfo.is_devnet === false ? 'Mainnet' : 'Devnet';
    return {
        buy: {
            command: 'Buy 0.1 SOL',
            title: 'Paystack Checkout Ready',
            body: 'Pay ₦9,350 via Paystack (OPay, Bank Transfer, or Card) to receive 0.1 SOL straight into your wallet.',
            meta: `Ref: sol_buy_8421 · Instant Verify · ${clusterLabel}`,
        },
        swap: {
            command: '!swap 0.5 SOL to JTO',
            title: 'Jupiter Coin Swap Quote',
            body: 'Swap 36+ verified coins (SOL, USDC, BTC, ETH, BONK, JUP, WIF, JTO, PENGU, TRUMP...) or any pasted SPL mint via Jupiter.',
            meta: `Jupiter API · ${clusterLabel} · Send !tokens for full list`,
        },
        sell: {
            command: '!sell 0.5 09134105732 OPay',
            title: 'SOL to Naira Bank Cashout',
            body: 'Received 0.5 SOL on-chain. Verified OPay account 09134105732 and queued ₦45,400 payout via Paystack Transfers.',
            meta: `Sell Order #1 · OPay · ${clusterLabel}`,
        },
        balance: {
            command: 'Check my balance',
            title: 'Solabort Wallet Summary',
            body: 'Option 1 Easy Wallet: 1.8500 SOL · 42.50 USDC · T+1 Bank Payouts: ₦148,000.',
            meta: `${clusterLabel} · Live Sync`,
        },
        send: {
            command: 'Send 0.05 SOL to @ada',
            title: 'Transfer Ready',
            body: `Sent 0.05 SOL instantly in Easy Wallet, or tap ${origin}/sign/tx_49c1a2 in Pro Wallet mode.`,
            meta: `Solana TX · ${clusterLabel} · 3vRt...7wLn`,
        },
        faucet: {
            command: 'Give me test SOL',
            title: 'Devnet Faucet Drip',
            body: 'Added 0.5000 test SOL to your wallet on Devnet for safe command testing.',
            meta: `${clusterLabel} · Balance 2.3500 SOL`,
        },
        help: {
            command: 'What can you do?',
            title: 'Solabort Chat Guide',
            body: 'Buy SOL with Naira via Paystack, swap SOL to USDC/BONK/JUP, sell SOL to Nigerian banks, send SOL/USDC in chat, or create bounties.',
            meta: `WhatsApp Bot · ${clusterLabel}`,
        },
    };
}

function focusWhatsAppPreview() {
    const frame = document.getElementById('landing-phone-preview');
    if (frame) {
        try { frame.scrollIntoView({ behavior: 'smooth', block: 'center' }); } catch (e) {}
        try { frame.focus({ preventScroll: true }); } catch (e) {}
        frame.classList.add('hp-phone-frame-focus');
        setTimeout(() => frame.classList.remove('hp-phone-frame-focus'), 1200);
    }
    selectPreviewScenario(activePreviewScenario || 'buy', true);
}

function selectPreviewScenario(key, animate = true) {
    const scenarios = getPreviewScenarios();
    const safeKey = Object.prototype.hasOwnProperty.call(scenarios, key) ? key : 'buy';
    activePreviewScenario = safeKey;
    const item = scenarios[safeKey];

    document.querySelectorAll('[data-preview-scenario]').forEach(btn => {
        const active = btn.getAttribute('data-preview-scenario') === safeKey;
        btn.classList.toggle('hp-wa-pill-active', active);
        btn.classList.toggle('hp-preview-pill-active', active);
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });

    const cmdEl = document.getElementById('landing-wa-cmd-preview');
    if (cmdEl) {
        cmdEl.textContent = item.command;
    }

    const log = document.getElementById('preview-chat-log');
    if (!log) return;
    log.textContent = '';

    const userBubble = document.createElement('div');
    userBubble.className = animate
        ? 'hp-wa-msg-user mono hp-preview-msg-enter'
        : 'hp-wa-msg-user mono';
    userBubble.textContent = item.command;

    const botBubble = document.createElement('div');
    botBubble.className = animate
        ? 'hp-wa-msg-bot hp-preview-msg-enter'
        : 'hp-wa-msg-bot';

    const titleEl = document.createElement('div');
    titleEl.className = 'hp-wa-msg-title';
    titleEl.textContent = item.title;

    const bodyEl = document.createElement('div');
    bodyEl.className = 'hp-wa-msg-body';
    bodyEl.textContent = item.body;

    const metaEl = document.createElement('div');
    metaEl.className = 'hp-wa-msg-meta mono';
    metaEl.textContent = item.meta;

    botBubble.appendChild(titleEl);
    botBubble.appendChild(bodyEl);
    botBubble.appendChild(metaEl);

    log.appendChild(userBubble);
    log.appendChild(botBubble);
}

function replayPreviewScenario() {
    const log = document.getElementById('preview-chat-log');
    if (log) {
        void log.offsetWidth;
    }
    selectPreviewScenario(activePreviewScenario, true);
}

function initWhatsAppShowcasePreview() {
    if (document.getElementById('preview-chat-log')) {
        selectPreviewScenario(activePreviewScenario, false);
    }
}

document.addEventListener('click', (e) => {
    if (notifPopoverOpen) {
        const wrap = document.getElementById('notif-bell-wrap');
        if (wrap && !wrap.contains(e.target)) {
            closeNotifPopover();
        }
    }
    const bankPicker = document.getElementById('payout-bank-picker');
    if (bankPicker && !bankPicker.contains(e.target)) {
        closeBankDropdown();
    }
});

document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
        const bankList = document.getElementById('payout-bank-listbox');
        if (bankList && !bankList.classList.contains('hidden')) {
            e.preventDefault();
            closeBankDropdown();
            return;
        }
    }
    const notifOnboardModal = document.getElementById('notif-onboard-modal');
    if (e.key === 'Escape' && notifOnboardModal && !notifOnboardModal.classList.contains('hidden')) {
        e.preventDefault();
        closeNotifOnboardModal(true);
        return;
    }
    const qrModal = document.getElementById('deposit-qr-modal');
    if (e.key === 'Escape' && qrModal && !qrModal.classList.contains('hidden')) {
        e.preventDefault();
        closeDepositQrModal();
        return;
    }
    if (e.key === 'Escape' && notifPopoverOpen) {
        e.preventDefault();
        closeNotifPopover();
        return;
    }
    const modal = document.getElementById('confirm-modal');
    if (modal && !modal.classList.contains('hidden')) {
        if (e.key === 'Escape') {
            e.preventDefault();
            closeConfirmModal();
            return;
        }
        if (e.key === 'Tab') {
            const focusables = getConfirmModalFocusables();
            if (!focusables.length) return;
            const first = focusables[0];
            const last = focusables[focusables.length - 1];
            if (e.shiftKey) {
                if (document.activeElement === first || !modal.contains(document.activeElement)) {
                    e.preventDefault();
                    last.focus();
                }
            } else {
                if (document.activeElement === last || !modal.contains(document.activeElement)) {
                    e.preventDefault();
                    first.focus();
                }
            }
        }
        return;
    }

    if (isAuthModalOpen()) {
        if (e.key === 'Escape') {
            e.preventDefault();
            closeAuthModal(true);
            return;
        }
        if (e.key === 'Tab') {
            const authModal = document.getElementById('auth-modal');
            const focusables = getAuthModalFocusables();
            if (!focusables.length) return;
            const first = focusables[0];
            const last = focusables[focusables.length - 1];
            if (e.shiftKey) {
                if (document.activeElement === first || (authModal && !authModal.contains(document.activeElement))) {
                    e.preventDefault();
                    last.focus();
                }
            } else {
                if (document.activeElement === last || (authModal && !authModal.contains(document.activeElement))) {
                    e.preventDefault();
                    first.focus();
                }
            }
        }
        return;
    }

    if (e.key === 'Escape') {
        closeMobileMenu();
    }
});

/* ==========================================================================
   Auth Helpers & Password Visibility
   ========================================================================== */

function togglePasswordVisibility(inputId, btnEl) {
    const el = document.getElementById(inputId);
    if (!el) return;
    const show = el.type === 'password';
    el.type = show ? 'text' : 'password';
    if (btnEl) btnEl.innerText = show ? 'Hide' : 'Show';
}

function isSyntheticPhoneEmail(email) {
    return /@phone\.solabort\.app$/i.test(String(email || '').trim());
}

function formatDisplayEmail(email, fallback = '') {
    const clean = String(email || '').trim();
    if (!clean || isSyntheticPhoneEmail(clean)) return fallback;
    return clean;
}

function isPlaceholderPhone(phone) {
    const clean = String(phone || '').trim();
    return clean.startsWith('google:') || clean.startsWith('wallet:') || clean.startsWith('email:');
}

function composePhoneWithCountryCode(rawValue, countryCodeValue = '+234') {
    const trimmed = String(rawValue || '').trim();
    if (!trimmed) return '';
    const ccDigits = String(countryCodeValue || '+234').replace(/\D/g, '') || '234';
    const compact = trimmed.replace(/[\s\-().]+/g, '');
    if (compact.startsWith('+')) {
        let digits = compact.slice(1).replace(/\D/g, '');
        if (digits.startsWith('2340') && digits.length === 14) {
            digits = '234' + digits.slice(4);
        }
        return digits ? `+${digits}` : '';
    }
    let digits = compact.replace(/\D/g, '');
    if (!digits) return '';
    if (digits.startsWith('00')) {
        digits = digits.slice(2);
        if (digits.startsWith('2340') && digits.length === 14) {
            digits = '234' + digits.slice(4);
        }
        return digits ? `+${digits}` : '';
    }
    if (digits.startsWith(ccDigits) && digits.length >= ccDigits.length + 7) {
        if (ccDigits === '234' && digits.startsWith('2340') && digits.length === 14) {
            digits = '234' + digits.slice(4);
        }
        return `+${digits}`;
    }
    if (digits.startsWith('234') && digits.length >= 13) {
        if (digits.startsWith('2340') && digits.length === 14) {
            digits = '234' + digits.slice(4);
        }
        return `+${digits}`;
    }
    const stripped = digits.replace(/^0+/, '');
    return stripped ? `+${ccDigits}${stripped}` : '';
}

function getComposedRegPhone() {
    const cc = document.getElementById('reg-country-code') ? document.getElementById('reg-country-code').value : '+234';
    const raw = document.getElementById('reg-phone') ? document.getElementById('reg-phone').value : '';
    return composePhoneWithCountryCode(raw, cc);
}

let loginInputMode = 'phone';

function switchLoginInputMode(mode) {
    loginInputMode = mode === 'email' ? 'email' : 'phone';
    const phoneWrap = document.getElementById('login-phone-wrap');
    const emailWrap = document.getElementById('login-email-wrap');
    const btnPhone = document.getElementById('btn-login-mode-phone');
    const btnEmail = document.getElementById('btn-login-mode-email');
    const isEmail = loginInputMode === 'email';
    if (phoneWrap) phoneWrap.classList.toggle('hidden', isEmail);
    if (emailWrap) emailWrap.classList.toggle('hidden', !isEmail);
    if (btnPhone) {
        btnPhone.classList.toggle('hp-seg-btn-active', !isEmail);
        btnPhone.setAttribute('aria-selected', isEmail ? 'false' : 'true');
    }
    if (btnEmail) {
        btnEmail.classList.toggle('hp-seg-btn-active', isEmail);
        btnEmail.setAttribute('aria-selected', isEmail ? 'true' : 'false');
    }
    const err = document.getElementById('err-login');
    if (err) err.classList.add('hidden');
    const focusEl = document.getElementById(isEmail ? 'login-email' : 'login-identifier');
    if (focusEl) setTimeout(() => focusEl.focus(), 20);
}

function getComposedLoginIdentifier() {
    if (loginInputMode === 'email') {
        const em = (document.getElementById('login-email') ? document.getElementById('login-email').value : '').trim().toLowerCase();
        return em;
    }
    const raw = (document.getElementById('login-identifier') ? document.getElementById('login-identifier').value : '').trim();
    if (!raw) return '';
    if (raw.includes('@')) return raw.toLowerCase();
    const cc = document.getElementById('login-country-code') ? document.getElementById('login-country-code').value : '+234';
    return composePhoneWithCountryCode(raw, cc) || raw;
}

function onRegPhoneInputChange() {
    const composed = getComposedRegPhone();
    const badge = document.getElementById('reg-phone-verified-badge');
    if (!verifiedPhoneKey || composed !== verifiedPhoneKey) {
        verifiedPhoneToken = '';
        verifiedPhoneKey = '';
        if (badge) badge.classList.add('hidden');
    }
}

function updateRegPasswordStrength() {
    const pw = document.getElementById('reg-password') ? document.getElementById('reg-password').value : '';
    const b1 = document.getElementById('pw-bar-1');
    const b2 = document.getElementById('pw-bar-2');
    const b3 = document.getElementById('pw-bar-3');
    const lbl = document.getElementById('reg-pw-strength');
    if (!b1 || !b2 || !b3 || !lbl) return;
    let score = 0;
    if (pw.length >= 6) score += 1;
    if (pw.length >= 8 && /[A-Z0-9]/.test(pw)) score += 1;
    if (pw.length >= 10 && /[^a-zA-Z0-9]/.test(pw)) score += 1;
    b1.className = `h-1 flex-1 rounded-full ${score >= 1 ? 'bg-amber-400' : 'hp-pw-bar-idle'}`;
    b2.className = `h-1 flex-1 rounded-full ${score >= 2 ? 'bg-emerald-400' : 'hp-pw-bar-idle'}`;
    b3.className = `h-1 flex-1 rounded-full ${score >= 3 ? 'bg-emerald-500' : 'hp-pw-bar-idle'}`;
    lbl.innerText = score === 0 ? 'Min 6 chars' : (score === 1 ? 'Fair' : (score === 2 ? 'Good' : 'Strong'));
}

async function sendPhoneVerificationCode() {
    const btn = document.getElementById('btn-send-phone-otp');
    return withButtonBusy(btn, async () => {
        const phone = getComposedRegPhone();
        const err = document.getElementById('err-register');
        const otpRow = document.getElementById('reg-otp-row');
        const hint = document.getElementById('reg-otp-hint');
        if (!phone || phone.length < 9) {
            if (err) {
                err.innerText = 'Enter a valid WhatsApp phone number first.';
                err.classList.remove('hidden');
            }
            return;
        }
        if (err) err.classList.add('hidden');
        try {
            const res = await fetch('/api/auth/phone/send-code', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ phone }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Could not send verification code.');
            if (otpRow) otpRow.classList.remove('hidden');
            if (hint) {
                hint.innerText = data.local_preview_code
                    ? `Code issued for ${data.phone}. Local dev preview code: ${data.local_preview_code}`
                    : `6-digit verification code sent for ${data.phone}.`;
            }
        } catch (e) {
            if (err) {
                err.innerText = e.message;
                err.classList.remove('hidden');
            }
        }
    });
}

async function confirmPhoneVerificationCode() {
    const btn = document.getElementById('btn-verify-phone-otp');
    return withButtonBusy(btn, async () => {
        const phone = getComposedRegPhone();
        const code = (document.getElementById('reg-phone-otp') ? document.getElementById('reg-phone-otp').value : '').trim();
        const err = document.getElementById('err-register');
        const otpRow = document.getElementById('reg-otp-row');
        const badge = document.getElementById('reg-phone-verified-badge');
        if (!code) {
            if (err) {
                err.innerText = 'Enter the 6-digit code sent to your phone.';
                err.classList.remove('hidden');
            }
            return;
        }
        if (err) err.classList.add('hidden');
        try {
            const res = await fetch('/api/auth/phone/verify-code', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ phone, code }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Invalid verification code.');
            verifiedPhoneToken = data.verification_token || '';
            verifiedPhoneKey = phone;
            if (badge) badge.classList.remove('hidden');
            if (otpRow) otpRow.classList.add('hidden');
        } catch (e) {
            if (err) {
                err.innerText = e.message;
                err.classList.remove('hidden');
            }
        }
    });
}

async function requestPasswordResetCode() {
    const btn = document.getElementById('btn-send-reset-code');
    return withButtonBusy(btn, async () => {
        const identifier = (document.getElementById('reset-identifier') ? document.getElementById('reset-identifier').value : '').trim();
        const err = document.getElementById('err-reset');
        const step2 = document.getElementById('reset-step-2');
        const hint = document.getElementById('reset-otp-hint');
        if (!identifier) {
            if (err) {
                err.innerText = 'Enter your registered email or phone number.';
                err.classList.remove('hidden');
            }
            return;
        }
        if (err) err.classList.add('hidden');
        try {
            const res = await fetch('/api/auth/forgot-password', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ identifier }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Could not issue reset code.');
            if (step2) step2.classList.remove('hidden');
            if (hint) {
                hint.innerText = data.local_preview_code
                    ? `Recovery code generated (local dev preview): ${data.local_preview_code}`
                    : 'Recovery code generated! Check your email or WhatsApp messages and enter the 6-digit code.';
            }
        } catch (e) {
            if (err) {
                err.innerText = e.message;
                err.classList.remove('hidden');
            }
        }
    });
}

async function confirmPasswordReset() {
    const btn = document.getElementById('btn-confirm-reset');
    return withButtonBusy(btn, async () => {
        const identifier = (document.getElementById('reset-identifier') ? document.getElementById('reset-identifier').value : '').trim();
        const code = (document.getElementById('reset-code') ? document.getElementById('reset-code').value : '').trim();
        const newPw = document.getElementById('reset-new-password') ? document.getElementById('reset-new-password').value : '';
        const confirmPw = document.getElementById('reset-confirm-password') ? document.getElementById('reset-confirm-password').value : '';
        const err = document.getElementById('err-reset');
        if (!identifier || !code || !newPw) {
            if (err) {
                err.innerText = 'Enter your email or phone number, 6-digit code, and new password.';
                err.classList.remove('hidden');
            }
            return;
        }
        if (newPw !== confirmPw) {
            if (err) {
                err.innerText = 'New passwords do not match.';
                err.classList.remove('hidden');
            }
            return;
        }
        if (err) err.classList.add('hidden');
        try {
            const res = await fetch('/api/auth/reset-password', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ identifier, code, new_password: newPw }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Password reset failed.');
            document.getElementById('reset-code').value = '';
            document.getElementById('reset-new-password').value = '';
            document.getElementById('reset-confirm-password').value = '';
            switchAuthTab('login');
            if (identifier.includes('@')) {
                switchLoginInputMode('email');
                const loginEmailEl = document.getElementById('login-email');
                if (loginEmailEl) loginEmailEl.value = identifier.toLowerCase();
            } else {
                switchLoginInputMode('phone');
                const loginPhoneEl = document.getElementById('login-identifier');
                if (loginPhoneEl) loginPhoneEl.value = identifier;
            }
            setAuthStatusBanner('Password updated cleanly! Sign in with your new password.');
        } catch (e) {
            if (err) {
                err.innerText = e.message;
                err.classList.remove('hidden');
            }
        }
    });
}

/* ==========================================================================
   API Client & Notifications
   ========================================================================== */

function authHeaders(extra = {}) {
    const h = { ...extra };
    if (authToken) h['Authorization'] = `Bearer ${authToken}`;
    return h;
}

function handleSessionExpired(message = 'Your session expired. Please sign in again.') {
    authToken = '';
    currentDash = null;
    waPairPhoneUserTouched = false;
    waPairPhonePrefilledForMerchantId = null;
    const waPairEl = document.getElementById('wa-pair-phone');
    if (waPairEl) waPairEl.value = '';
    localStorage.removeItem('hivepay_session_token');
    showLoggedOut(message, true);
    switchAuthTab('login');
}

async function apiFetch(url, options = {}) {
    const res = await fetch(url, {
        credentials: 'same-origin',
        ...options,
        headers: authHeaders(options.headers || {}),
    });
    if (res.status === 401 && currentDash && !String(url || '').startsWith('/api/auth/login')) {
        handleSessionExpired();
    }
    return res;
}

let dashToastTimer = null;
let dashToastFadeTimer = null;
let authBannerTimer = null;

function clearToast() {
    if (dashToastTimer) {
        clearTimeout(dashToastTimer);
        dashToastTimer = null;
    }
    if (dashToastFadeTimer) {
        clearTimeout(dashToastFadeTimer);
        dashToastFadeTimer = null;
    }
    const box = document.getElementById('dash-toast');
    if (box) {
        box.classList.remove('hp-toast-fading');
        box.classList.add('hidden');
        box.innerHTML = '';
    }
}

function showToast(msg, toneOrIsError = false) {
    const box = document.getElementById('dash-toast');
    if (!box) return;
    if (dashToastTimer) clearTimeout(dashToastTimer);
    if (dashToastFadeTimer) clearTimeout(dashToastFadeTimer);

    const toneCls = toneOrIsError === 'info'
        ? 'hp-alert-info'
        : (toneOrIsError ? 'hp-alert-danger' : 'hp-alert-accent');
    box.className = `hp-toast flex items-center justify-between gap-3 rounded-lg px-4 py-2.5 text-xs font-medium ${toneCls}`;
    box.innerHTML = `<span>${escapeHtml(msg)}</span><button type="button" onclick="clearToast()" aria-label="Dismiss notification" class="shrink-0 opacity-75 hover:opacity-100 px-1 text-sm leading-none">&times;</button>`;

    dashToastFadeTimer = setTimeout(() => {
        box.classList.add('hp-toast-fading');
    }, 4750);
    dashToastTimer = setTimeout(() => {
        clearToast();
    }, 5000);
}

function setAuthStatusBanner(msg = '', isError = false) {
    const box = document.getElementById('auth-status-banner');
    if (!box) return;
    if (authBannerTimer) {
        clearTimeout(authBannerTimer);
        authBannerTimer = null;
    }
    box.classList.remove('hp-alert-accent', 'hp-alert-danger');
    if (!msg) {
        box.classList.remove('hp-toast-fading');
        box.classList.add('hidden', 'hp-alert-accent');
        box.innerHTML = '';
        return;
    }
    box.classList.add(isError ? 'hp-alert-danger' : 'hp-alert-accent');
    box.innerHTML = `<div class="flex items-center justify-between gap-2"><span>${escapeHtml(msg)}</span><button type="button" onclick="setAuthStatusBanner('')" aria-label="Dismiss" class="shrink-0 opacity-75 hover:opacity-100">&times;</button></div>`;
    box.classList.remove('hidden', 'hp-toast-fading');
    authBannerTimer = setTimeout(() => {
        box.classList.add('hp-toast-fading');
        setTimeout(() => setAuthStatusBanner(''), 250);
    }, 4750);
}

function escapeHtml(s) {
    return String(s || '').replace(/[&<>"']/g, c => ({
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#39;',
    }[c]));
}

function switchAuthTab(tab) {
    const regForm = document.getElementById('form-register');
    const logForm = document.getElementById('form-login');
    const rstForm = document.getElementById('form-reset');
    const tabReg = document.getElementById('tab-reg');
    const tabLog = document.getElementById('tab-login');
    const inactiveClass = 'btn-snap rounded-md px-3 py-2 text-center hp-text-muted';
    const activeClass = 'btn-snap auth-pill-active rounded-md px-3 py-2 text-center';

    if (tab === 'reg') {
        regForm.classList.remove('hidden');
        logForm.classList.add('hidden');
        if (rstForm) rstForm.classList.add('hidden');
        tabReg.className = activeClass;
        tabLog.className = inactiveClass;
    } else if (tab === 'reset') {
        regForm.classList.add('hidden');
        logForm.classList.add('hidden');
        if (rstForm) rstForm.classList.remove('hidden');
        tabReg.className = inactiveClass;
        tabLog.className = inactiveClass;
        const loginVal = getComposedLoginIdentifier();
        const rstInput = document.getElementById('reset-identifier');
        if (rstInput && !rstInput.value && loginVal) rstInput.value = loginVal;
    } else {
        regForm.classList.add('hidden');
        logForm.classList.remove('hidden');
        if (rstForm) rstForm.classList.add('hidden');
        tabReg.className = inactiveClass;
        tabLog.className = activeClass;
    }
}

/* ==========================================================================
   Deterministic Wallet Identicons & Fallback QR Matrix
   ========================================================================== */

function buildWalletIdenticonSvg(walletAddress) {
    const clean = String(walletAddress || '').trim();
    if (!clean) {
        return '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" class="h-4 w-4 hp-text-muted" aria-hidden="true"><rect x="4" y="6" width="16" height="12" rx="2"/><circle cx="15" cy="12" r="1.5"/></svg>';
    }
    let hash = 2166136261;
    for (let i = 0; i < clean.length; i++) {
        hash ^= clean.charCodeAt(i);
        hash = Math.imul(hash, 16777619) >>> 0;
    }
    const hue = hash % 360;
    const fg = `hsl(${hue}, 68%, 48%)`;
    const bg = `hsla(${hue}, 68%, 48%, 0.14)`;
    const rects = [];
    let seed = hash;
    for (let r = 0; r < 5; r++) {
        for (let c = 0; c < 3; c++) {
            seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
            if (((seed >>> 24) & 1) === 1) {
                rects.push(`<rect x="${1 + c}" y="${1 + r}" width="1" height="1" rx="0.18" fill="${fg}"/>`);
                if (c < 2) {
                    rects.push(`<rect x="${1 + (4 - c)}" y="${1 + r}" width="1" height="1" rx="0.18" fill="${fg}"/>`);
                }
            }
        }
    }
    return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 7 7" role="img" aria-label="Wallet identicon" class="h-full w-full"><rect width="7" height="7" fill="${bg}"/>${rects.join('')}</svg>`;
}

function buildDeterministicWalletSvg(walletAddress) {
    const clean = String(walletAddress || '');
    const size = 21;
    let seed = 2166136261;
    for (let i = 0; i < clean.length; i++) {
        seed ^= clean.charCodeAt(i);
        seed = Math.imul(seed, 16777619) >>> 0;
    }
    const isFinder = (r, c) => {
        const inTopLeft = r < 7 && c < 7;
        const inTopRight = r < 7 && c >= size - 7;
        const inBottomLeft = r >= size - 7 && c < 7;
        if (!inTopLeft && !inTopRight && !inBottomLeft) return null;
        const lr = r >= size - 7 ? r - (size - 7) : r;
        const lc = c >= size - 7 ? c - (size - 7) : c;
        if (lr === 0 || lr === 6 || lc === 0 || lc === 6) return true;
        if (lr >= 2 && lr <= 4 && lc >= 2 && lc <= 4) return true;
        return false;
    };
    const cells = [];
    for (let r = 0; r < size; r++) {
        for (let c = 0; c < size; c++) {
            const f = isFinder(r, c);
            let filled = false;
            if (f !== null) {
                filled = f;
            } else if (r === 7 || c === 7) {
                filled = false;
            } else {
                seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
                filled = ((seed >>> 24) & 1) === 1;
            }
            if (filled) {
                cells.push(`<rect x="${c}" y="${r}" width="1" height="1" fill="#0f172a"/>`);
            }
        }
    }
    return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${size} ${size}" shape-rendering="crispEdges" role="img" aria-label="Wallet address visual badge" class="h-full w-full rounded"><rect width="${size}" height="${size}" fill="#ffffff"/>${cells.join('')}</svg>`;
}

function handleQrImgFallback(imgEl, walletAddress) {
    if (!imgEl || imgEl.dataset.fallbackApplied === '1') return;
    imgEl.dataset.fallbackApplied = '1';
    const parent = imgEl.parentElement;
    if (parent && walletAddress) {
        parent.innerHTML = buildDeterministicWalletSvg(walletAddress);
    }
}

/* ==========================================================================
   Lifecycle, Unsaved Changes & Live SSE Stream
   ========================================================================== */

function markOptionsDirty(isDirty) {
    dirtyOptions = !!isDirty;
    const bar = document.getElementById('unsaved-options-bar');
    if (bar) bar.classList.toggle('hidden', !dirtyOptions);
}

function markPaystackDirty(isDirty) {
    dirtyPaystack = !!isDirty;
    const bar = document.getElementById('unsaved-paystack-bar');
    if (bar) bar.classList.toggle('hidden', !dirtyPaystack);
}

function setupLiveDirtyListeners() {
    const optPane = document.getElementById('dpane-options');
    if (optPane) {
        const onOptEdit = () => {
            markOptionsDirty(true);
            updateLiveWhatsAppPreview();
        };
        optPane.addEventListener('input', onOptEdit);
        optPane.addEventListener('change', onOptEdit);
    }

    const psPane = document.getElementById('dpane-paystack');
    if (psPane) {
        const onPsEdit = () => {
            markPaystackDirty(true);
            updateLiveWhatsAppPreview();
        };
        psPane.addEventListener('input', onPsEdit);
        psPane.addEventListener('change', onPsEdit);
    }
}

function normalizeBrandDisplayName(raw) {
    const val = String(raw || '').trim();
    if (!val || val.toLowerCase() === 'hivepay') return 'Solabort';
    return val;
}

function updateLiveWhatsAppPreview() {
    const box = document.getElementById('wa-live-preview-box');
    if (!box) return;

    const shopName = normalizeBrandDisplayName(document.getElementById('opt-display-name') ? document.getElementById('opt-display-name').value : '');
    const rate = parseFloat(document.getElementById('opt-rate') ? document.getElementById('opt-rate').value : '93500') || 93500;
    const voiceOn = !!(document.getElementById('opt-voice') && document.getElementById('opt-voice').checked);
    const aiOn = !!(document.getElementById('opt-ai') && document.getElementById('opt-ai').checked);
    const ocrOn = !!(document.getElementById('opt-ocr') && document.getElementById('opt-ocr').checked);
    const buyOn = !!(document.getElementById('opt-paystack') && document.getElementById('opt-paystack').checked);
    const bountyOn = !!(document.getElementById('opt-bounties') && document.getElementById('opt-bounties').checked);
    const p2pOn = !!(document.getElementById('opt-p2p') && document.getElementById('opt-p2p').checked);
    const walletMode = document.getElementById('opt-wallet-modes') ? document.getElementById('opt-wallet-modes').value : 'both';

    const sampleNaira = (0.1 * rate).toLocaleString(undefined, { maximumFractionDigits: 0 });
    let checkoutPreview = 'Manual Bank Transfer Lock (merchant confirmation required)';
    if (selectedPaymentMode === 'own_paystack') {
        checkoutPreview = 'Instant Paystack Checkout -> Auto SOL Release';
    } else if (selectedPaymentMode === 'platform_paystack_t1') {
        checkoutPreview = 'Solabort Paystack API -> 1-Day Hold (T+1 Payout)';
    }

    const enabledChips = [
        aiOn ? 'AI Chat' : null,
        voiceOn ? 'Voice Receipts' : null,
        ocrOn ? 'Receipt OCR' : null,
        buyOn ? 'Naira Checkout' : null,
        bountyOn ? 'Bounties' : null,
        p2pOn ? 'Manual Confirm' : null,
    ].filter(Boolean);

    box.innerHTML = `
        <div class="flex flex-wrap items-center justify-between gap-2 border-b hp-divider pb-2">
            <span class="font-semibold hp-text">${escapeHtml(shopName)} WhatsApp Bot Preview</span>
            <span class="mono text-[11px] hp-text-muted">1 SOL &asymp; &#8358;${escapeHtml(Number(rate).toLocaleString())}</span>
        </div>
        <div class="space-y-2 pt-2 text-[11px] hp-text-secondary">
            <p><strong class="hp-text">Customer sends:</strong> <code class="mono hp-accent-text">Buy 0.1 SOL</code></p>
            <div class="rounded-lg border hp-divider p-3 hp-card">
                <div class="font-semibold hp-text">${escapeHtml(shopName)} &bull; Order 0.1 SOL (&#8358;${escapeHtml(sampleNaira)})</div>
                <div class="mt-1 hp-text-muted">Checkout: ${escapeHtml(checkoutPreview)}</div>
                <div class="mt-1 hp-text-muted">Customer Wallets: ${escapeHtml(walletMode.replace(/_/g, ' '))}</div>
                <div class="mt-2 flex flex-wrap gap-1.5">
                    ${enabledChips.map(c => `<span class="hp-badge hp-badge-accent text-[10px]">${escapeHtml(c)}</span>`).join('') || '<span class="hp-badge text-[10px]">Core Wallet Only</span>'}
                </div>
            </div>
        </div>
    `;
}

function isChromeNotifSupported() {
    return typeof window !== 'undefined' && 'Notification' in window;
}

function isChromePushSupported() {
    return isChromeNotifSupported() && typeof navigator !== 'undefined' && 'serviceWorker' in navigator && 'PushManager' in window;
}

function isChromeNotifGranted() {
    return isChromeNotifSupported() && Notification.permission === 'granted';
}

function isChromeNotifEnabledInSettings() {
    return !(currentDash && currentDash.settings && currentDash.settings.enable_chrome_notifications === false);
}

function shouldUseChromeNotifStream() {
    return isChromeNotifGranted() && isChromeNotifEnabledInSettings();
}

function urlBase64ToUint8Array(base64String) {
    const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
    const rawData = atob(base64);
    const outputArray = new Uint8Array(rawData.length);
    for (let i = 0; i < rawData.length; ++i) {
        outputArray[i] = rawData.charCodeAt(i);
    }
    return outputArray;
}

async function registerSolabortServiceWorker() {
    if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) return null;
    if (!swRegistrationPromise) {
        swRegistrationPromise = navigator.serviceWorker.register('/sw.js', { scope: '/' })
            .catch(() => null);
    }
    try {
        const reg = await swRegistrationPromise;
        if (!reg) swRegistrationPromise = null;
        return reg;
    } catch (e) {
        swRegistrationPromise = null;
        return null;
    }
}

async function syncChromePushSubscription(forceSubscribe = false) {
    if (!authToken || !isChromePushSupported() || !isChromeNotifGranted() || !isChromeNotifEnabledInSettings()) {
        webPushSubscribed = false;
        return false;
    }
    try {
        const reg = await registerSolabortServiceWorker();
        if (!reg || !reg.pushManager) return false;
        const readyReg = await navigator.serviceWorker.ready.catch(() => reg);
        const pm = (readyReg && readyReg.pushManager) || reg.pushManager;
        let sub = await pm.getSubscription();
        if (!sub) {
            const keyRes = await apiFetch('/api/push/vapid-public-key');
            if (!keyRes.ok) return false;
            const keyData = await keyRes.json();
            if (!keyData || !keyData.public_key) return false;
            if (!forceSubscribe && keyData.subscription_count > 0 && Notification.permission !== 'granted') {
                return false;
            }
            sub = await pm.subscribe({
                userVisibleOnly: true,
                applicationServerKey: urlBase64ToUint8Array(String(keyData.public_key)),
            });
        }
        if (!sub) return false;
        const subJson = typeof sub.toJSON === 'function' ? sub.toJSON() : null;
        if (!subJson || !subJson.endpoint || !subJson.keys || !subJson.keys.p256dh || !subJson.keys.auth) {
            return false;
        }
        const saveRes = await apiFetch('/api/dashboard/push/subscribe', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                endpoint: subJson.endpoint,
                keys: { p256dh: subJson.keys.p256dh, auth: subJson.keys.auth },
            }),
        });
        webPushSubscribed = saveRes.ok;
        updateChromeNotifUi();
        return webPushSubscribed;
    } catch (e) {
        return false;
    }
}

async function unsubscribeChromePush() {
    try {
        let ep = '';
        if (typeof navigator !== 'undefined' && 'serviceWorker' in navigator) {
            const reg = await navigator.serviceWorker.getRegistration('/');
            const sub = reg && reg.pushManager ? await reg.pushManager.getSubscription() : null;
            if (sub) {
                ep = sub.endpoint || '';
                await sub.unsubscribe().catch(() => {});
            }
        }
        if (authToken) {
            await apiFetch('/api/dashboard/push/unsubscribe', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ endpoint: ep || null }),
            });
        }
    } catch (e) {}
    webPushSubscribed = false;
    updateChromeNotifUi();
}

function playPendingSignChime() {
    try {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (!AudioCtx) return;
        const ctx = new AudioCtx();
        const now = ctx.currentTime;
        const osc1 = ctx.createOscillator();
        const gain1 = ctx.createGain();
        osc1.type = 'sine';
        osc1.frequency.setValueAtTime(587.33, now);
        osc1.frequency.setValueAtTime(880.0, now + 0.11);
        gain1.gain.setValueAtTime(0.08, now);
        gain1.gain.exponentialRampToValueAtTime(0.001, now + 0.34);
        osc1.connect(gain1);
        gain1.connect(ctx.destination);
        osc1.start(now);
        osc1.stop(now + 0.35);
    } catch (e) {}
}

async function showSolabortSystemNotification(title, opts = {}) {
    if (!isChromeNotifGranted()) return false;
    const notifOpts = {
        body: opts.body || '',
        icon: '/favicon.ico',
        badge: '/favicon.ico',
        tag: opts.tag || `solabort-${Date.now()}`,
        renotify: true,
        requireInteraction: Boolean(opts.requireInteraction),
        data: { url: opts.url || '/dashboard/transfers' },
    };
    try {
        if (typeof navigator !== 'undefined' && 'serviceWorker' in navigator) {
            const reg = await registerSolabortServiceWorker();
            const readyReg = reg ? (await navigator.serviceWorker.ready.catch(() => reg)) : null;
            if (readyReg && typeof readyReg.showNotification === 'function') {
                await readyReg.showNotification(title, notifOpts);
                return true;
            }
        }
    } catch (e) {}
    try {
        const n = new Notification(title, notifOpts);
        n.onclick = () => {
            try { window.focus(); } catch (e) {}
            if (opts.url) {
                try { window.open(opts.url, '_blank', 'noopener'); } catch (e) {}
            }
            try { n.close(); } catch (e) {}
        };
        return true;
    } catch (e) {
        return false;
    }
}

function fireChromeSignNotification(tx) {
    if (!isChromeNotifGranted() || !tx) return false;
    const txId = String(tx.id || '');
    const amt = Number(tx.amount_sol || 0);
    const kind = String(tx.tx_type || 'SEND').toUpperCase();
    const recip = String(tx.recipient_handle || tx.recipient_pubkey || 'recipient');
    const title = kind === 'BOUNTY_LOCK'
        ? `Approve Bounty Escrow (${amt} SOL)`
        : (kind === 'P2P_CONFIRM'
            ? `Approve P2P Release (${amt} SOL)`
            : `Approve Solana Transfer (${amt} SOL)`);
    const body = `${tx.memo ? tx.memo + ' · ' : ''}To: ${recip}. Click to review & sign in Phantom/Solflare.`;
    const targetUrl = tx.sign_url || `/sign/${encodeURIComponent(txId)}`;
    showSolabortSystemNotification(title, {
        body,
        tag: `solabort-sign-${txId || Date.now()}`,
        requireInteraction: true,
        url: targetUrl,
    });
    return true;
}

function updateChromeNotifUi() {
    const dot = document.getElementById('chrome-notif-dot');
    const countEl = document.getElementById('chrome-notif-count');
    const headerBtn = document.getElementById('btn-chrome-notifs');
    const badge = document.getElementById('chrome-notif-perm-badge');
    const enableBtn = document.getElementById('btn-enable-chrome-notifs');
    const helpEl = document.getElementById('chrome-notif-help-text');

    const supported = isChromeNotifSupported();
    const secureOk = typeof window === 'undefined' || window.isSecureContext !== false;
    const perm = supported ? Notification.permission : 'unsupported';
    const optEnabled = isChromeNotifEnabledInSettings();
    const pendingList = getActivePendingSignatures();
    const pendingCount = pendingList.length;

    if (countEl) {
        countEl.innerText = String(pendingCount);
        countEl.classList.toggle('hidden', pendingCount <= 0);
    }
    if (dot) {
        if (pendingCount > 0) {
            dot.classList.add('hidden');
        } else {
            dot.classList.remove('hidden');
            dot.className = (perm === 'granted' && optEnabled)
                ? 'hp-dot hp-dot-accent hp-notif-dot-corner'
                : (perm === 'denied' ? 'hp-dot hp-dot-danger hp-notif-dot-corner' : 'hp-dot hp-dot-warn hp-notif-dot-corner');
        }
    }
    if (headerBtn) {
        const title = perm === 'granted'
            ? (pendingCount > 0 ? `${pendingCount} pending signature(s) awaiting approval` : 'Chrome Pop-Up Alerts Active')
            : (perm === 'denied' ? 'Notifications Blocked in Browser Settings' : 'Click to Enable Chrome Pop-Up Alerts');
        headerBtn.title = title;
        headerBtn.setAttribute('aria-label', title);
    }

    if (badge) {
        if (!supported) {
            badge.innerText = 'Unsupported';
            badge.className = 'mono hp-badge hp-badge-danger text-[10px]';
        } else if (!secureOk && perm !== 'granted') {
            badge.innerText = 'HTTPS Required';
            badge.className = 'mono hp-badge hp-badge-info text-[10px]';
        } else if (perm === 'granted' && optEnabled && webPushSubscribed) {
            badge.innerText = 'Push Active';
            badge.className = 'mono hp-badge hp-badge-accent text-[10px]';
        } else if (perm === 'granted' && optEnabled) {
            badge.innerText = 'Enabled';
            badge.className = 'mono hp-badge hp-badge-accent text-[10px]';
        } else if (perm === 'granted' && !optEnabled) {
            badge.innerText = 'Paused in Bot Options';
            badge.className = 'mono hp-badge hp-badge-warn text-[10px]';
        } else if (perm === 'denied') {
            badge.innerText = 'Blocked by Browser';
            badge.className = 'mono hp-badge hp-badge-danger text-[10px]';
        } else {
            badge.innerText = 'Permission Required';
            badge.className = 'mono hp-badge hp-badge-warn text-[10px]';
        }
    }
    if (enableBtn) {
        enableBtn.classList.toggle('hidden', !supported || perm === 'granted');
        enableBtn.innerText = perm === 'denied' ? 'Unblock in Browser Settings' : 'Enable Chrome Pop-Ups';
    }
    if (helpEl) {
        if (!secureOk && perm !== 'granted') {
            helpEl.innerText = 'Browser push pop-ups activate on HTTPS at solabort.vercel.app.';
        } else if (perm === 'denied') {
            helpEl.innerText = 'Notifications are blocked. Allow them in browser settings.';
        } else if (perm === 'granted' && webPushSubscribed) {
            helpEl.innerText = 'Background Chrome Push works even when dashboard tabs are closed.';
        } else if (perm === 'granted') {
            helpEl.innerText = 'Chrome alerts are active while this dashboard stays open.';
        } else {
            helpEl.innerText = 'Allow background Chrome alerts so approvals arrive with closed tabs.';
        }
    }
    const popEnable = document.getElementById('btn-popover-enable-notifs');
    if (popEnable) {
        popEnable.classList.toggle('hidden', !supported || perm === 'granted');
    }
    renderNotifPopover();
}

function getIncomingMessagesList() {
    if (currentDash && Array.isArray(currentDash.incoming_messages)) {
        return currentDash.incoming_messages;
    }
    if (currentDash && currentDash.activity && Array.isArray(currentDash.activity.incoming_messages)) {
        return currentDash.activity.incoming_messages;
    }
    return [];
}

function computeNotifUnreadCount() {
    const pendingCnt = getActivePendingSignatures().length;
    const msgs = getIncomingMessagesList();
    const unreadMsgs = msgs.filter(m => Number(m.id || 0) > notifReadVersion).length;
    if (msgs.length) {
        lastNotifVersion = Math.max(lastNotifVersion, Number(msgs[0].id || 0));
    }
    return pendingCnt + unreadMsgs;
}

function renderNotifPopover() {
    const listEl = document.getElementById('notif-popover-list');
    const countEl = document.getElementById('chrome-notif-count');
    const dot = document.getElementById('chrome-notif-dot');
    const headerBtn = document.getElementById('btn-chrome-notifs');
    const statusEl = document.getElementById('notif-popover-status');

    const pendingList = getActivePendingSignatures();
    const incomingList = getIncomingMessagesList();
    const totalCount = computeNotifUnreadCount();

    if (countEl) {
        countEl.innerText = String(totalCount);
        countEl.classList.toggle('hidden', totalCount <= 0);
    }
    if (dot) {
        dot.classList.toggle('hidden', totalCount > 0);
    }
    if (headerBtn) {
        const msgCount = incomingList.length;
        const label = totalCount > 0
            ? `${totalCount} new notification(s)`
            : (msgCount > 0 ? 'View incoming messages & alerts' : 'Notifications');
        headerBtn.title = label;
        headerBtn.setAttribute('aria-label', label);
    }
    if (statusEl) {
        statusEl.innerText = `${pendingList.length} approval(s) · ${incomingList.length} message(s)`;
    }
    const permNoteEl = document.getElementById('notif-popover-perm-note');
    if (permNoteEl) {
        const supported = isChromeNotifSupported();
        const perm = supported ? Notification.permission : 'unsupported';
        const secureOk = typeof window === 'undefined' || window.isSecureContext !== false;
        if (supported && perm === 'denied') {
            permNoteEl.innerText = 'Notifications are blocked. Allow them in browser settings.';
            permNoteEl.className = 'border-b hp-divider px-3.5 py-2 text-[11px] hp-danger-text';
        } else if (!secureOk && perm !== 'granted') {
            permNoteEl.innerText = 'Push alerts activate on HTTPS at solabort.vercel.app.';
            permNoteEl.className = 'border-b hp-divider px-3.5 py-2 text-[11px] hp-info-text';
        } else {
            permNoteEl.innerText = '';
            permNoteEl.className = 'hidden border-b hp-divider px-3.5 py-2 text-[11px] hp-info-text';
        }
    }
    if (!listEl) return;

    const rows = [];
    pendingList.slice(0, 4).forEach(t => {
        const signUrl = t.sign_url || `/sign/${encodeURIComponent(String(t.id || ''))}`;
        rows.push(`
            <div class="hp-notif-item space-y-1">
                <div class="flex items-center justify-between gap-2">
                    <span class="font-semibold hp-warn-text">Approve ${escapeHtml(String(t.amount_sol || 0))} SOL</span>
                    <a href="${escapeHtml(signUrl)}" target="_blank" rel="noreferrer" class="hp-tx-link text-[11px]">Sign &rarr;</a>
                </div>
                <div class="text-[11px] hp-text-muted truncate">${escapeHtml(t.memo || t.id || '')}</div>
            </div>
        `);
    });

    incomingList.slice(0, 8).forEach(m => {
        const ts = String(m.created_at || '').slice(11, 16);
        rows.push(`
            <div class="hp-notif-item space-y-0.5">
                <div class="flex items-center justify-between gap-2">
                    <span class="mono font-semibold hp-text truncate">${escapeHtml(m.sender || 'WhatsApp')}</span>
                    <span class="mono text-[10px] hp-text-muted shrink-0">${escapeHtml(ts)}</span>
                </div>
                <div class="text-[11px] hp-text-secondary break-words">${escapeHtml(m.content || '')}</div>
            </div>
        `);
    });

    listEl.innerHTML = rows.length
        ? rows.join('')
        : '<div class="hp-notif-item hp-text-muted">No incoming messages or alerts yet.</div>';
}

function closeNotifPopover() {
    notifPopoverOpen = false;
    const pop = document.getElementById('notif-popover');
    const btn = document.getElementById('btn-chrome-notifs');
    if (pop) pop.classList.add('hidden');
    if (btn) btn.setAttribute('aria-expanded', 'false');
}

function getNotifReadStorageKey() {
    const mid = currentDash && currentDash.merchant && currentDash.merchant.id;
    return mid ? `solabort_notif_read_version_${mid}` : '';
}

function loadNotifReadVersionFromStorage() {
    const key = getNotifReadStorageKey();
    if (!key) return 0;
    try {
        const raw = Number(localStorage.getItem(key) || '0');
        return Number.isFinite(raw) && raw > 0 ? raw : 0;
    } catch (e) {
        return 0;
    }
}

function saveNotifReadVersionToStorage(ver) {
    const key = getNotifReadStorageKey();
    if (!key) return;
    try {
        localStorage.setItem(key, String(Math.max(0, Number(ver || 0))));
    } catch (e) {}
}

function markNotificationsRead() {
    const msgs = getIncomingMessagesList();
    if (msgs.length) {
        notifReadVersion = Math.max(notifReadVersion, ...msgs.map(m => Number(m.id || 0)));
    }
    saveNotifReadVersionToStorage(notifReadVersion);
    renderNotifPopover();
}

function handleHeaderNotifButtonClick() {
    const pop = document.getElementById('notif-popover');
    const btn = document.getElementById('btn-chrome-notifs');
    if (!pop) return;
    notifPopoverOpen = !notifPopoverOpen;
    pop.classList.toggle('hidden', !notifPopoverOpen);
    if (btn) btn.setAttribute('aria-expanded', notifPopoverOpen ? 'true' : 'false');
    if (notifPopoverOpen) {
        renderNotifPopover();
    }
}

function openNotifOnboardModal() {
    const modal = document.getElementById('notif-onboard-modal');
    if (!modal) return;
    modal.classList.remove('hidden');
    modal.classList.add('flex');
    const allowBtn = document.getElementById('btn-onboard-allow-notifs');
    if (allowBtn) {
        try { allowBtn.focus(); } catch (e) {}
    }
}

function closeNotifOnboardModal(persistDismiss = true) {
    const modal = document.getElementById('notif-onboard-modal');
    if (modal) {
        modal.classList.add('hidden');
        modal.classList.remove('flex');
    }
    if (persistDismiss) {
        try { localStorage.setItem('solabort_notif_onboard_dismissed', '1'); } catch (e) {}
    }
}

async function allowNotifFromOnboardModal() {
    closeNotifOnboardModal(true);
    await requestChromeNotificationPermission();
}

function maybeOpenNotifOnboardModal() {
    try {
        if (typeof window === 'undefined' || !('Notification' in window)) return;
        if (Notification.permission !== 'default') return;
        if (localStorage.getItem('solabort_notif_onboard_dismissed')) return;
        openNotifOnboardModal();
    } catch (e) {}
}

function getActivePendingSignatures() {
    const raw = (currentDash && Array.isArray(currentDash.pending_signatures))
        ? currentDash.pending_signatures
        : ((currentDash && currentDash.activity && Array.isArray(currentDash.activity.pending_transactions))
            ? currentDash.activity.pending_transactions
            : []);
    return raw.filter(t => t && String(t.status || '').toUpperCase() === 'AWAITING_SIGNATURE');
}

function dismissPendingSignBanner(txId) {
    if (txId) dismissedPendingSignIds.add(String(txId));
    renderPendingSignBanner();
}

function renderPendingSignBanner() {
    const container = document.getElementById('pending-sign-banner');
    if (!container) return;
    const active = getActivePendingSignatures().filter(t => !dismissedPendingSignIds.has(String(t.id)));
    if (!active.length) {
        container.classList.add('hidden');
        container.innerHTML = '';
        return;
    }
    container.classList.remove('hidden');
    container.innerHTML = active.map(t => {
        const txId = String(t.id || '');
        const signUrl = t.sign_url || `/sign/${encodeURIComponent(txId)}`;
        const amt = Number(t.amount_sol || 0);
        const recip = t.recipient_handle || shortWalletAddr(t.recipient_pubkey);
        const typeLabel = String(t.tx_type || 'SEND').toUpperCase();
        return `
            <div class="hp-sign-banner flex flex-wrap items-center justify-between gap-3 px-4 py-3 text-xs">
                <div class="min-w-0 flex-1 space-y-0.5">
                    <div class="flex flex-wrap items-center gap-2">
                        <span class="hp-dot hp-dot-warn"></span>
                        <span class="font-semibold hp-text">Pending Pro Wallet Approval (${escapeHtml(typeLabel)})</span>
                        <span class="mono font-bold hp-text">${amt} SOL</span>
                        <span class="hp-text-muted">&rarr; ${escapeHtml(recip)}</span>
                    </div>
                    <div class="mono text-[11px] hp-text-muted truncate">${escapeHtml(txId)}${t.memo ? ' · ' + escapeHtml(t.memo) : ''}</div>
                </div>
                <div class="flex items-center gap-2 shrink-0">
                    <a href="${escapeHtml(signUrl)}" target="_blank" rel="noreferrer" class="btn-snap hp-btn-primary h-8 px-3 text-[11px]">
                        Approve &amp; Sign &rarr;
                    </a>
                    <button type="button" onclick="dismissPendingSignBanner('${escapeHtml(txId)}')" aria-label="Dismiss alert" class="btn-snap hp-btn-secondary h-8 px-2.5 text-[11px]">
                        Dismiss
                    </button>
                </div>
            </div>
        `;
    }).join('');
}

function processPendingSignatures(pendingList, isInitialSeed = false) {
    const items = Array.isArray(pendingList)
        ? pendingList.filter(t => t && String(t.status || '').toUpperCase() === 'AWAITING_SIGNATURE')
        : [];
    if (currentDash) {
        currentDash.pending_signatures = items;
    }

    if (!pendingSignSeeded || isInitialSeed) {
        items.forEach(t => { if (t.id) seenPendingSignIds.add(String(t.id)); });
        pendingSignSeeded = true;
    } else {
        const newlyAdded = [];
        items.forEach(t => {
            const id = t.id ? String(t.id) : '';
            if (id && !seenPendingSignIds.has(id)) {
                seenPendingSignIds.add(id);
                newlyAdded.push(t);
            }
        });
        if (newlyAdded.length) {
            playPendingSignChime();
            const optEnabled = isChromeNotifEnabledInSettings();
            newlyAdded.forEach(tx => {
                if (optEnabled && isChromeNotifGranted()) {
                    fireChromeSignNotification(tx);
                }
            });
            const latest = newlyAdded[0];
            showToast(`Pending Option 2 approval: ${latest.amount_sol} SOL (${latest.id}). Click Approve & Sign above!`);
        }
    }
    renderPendingSignBanner();
    updateChromeNotifUi();
}

async function requestChromeNotificationPermission() {
    if (!isChromeNotifSupported()) {
        showToast('Browser notifications are not supported on this device.', 'info');
        updateChromeNotifUi();
        return;
    }
    if (typeof window !== 'undefined' && window.isSecureContext === false) {
        showToast('Push pop-ups activate on HTTPS at solabort.vercel.app.', 'info');
        updateChromeNotifUi();
        return;
    }
    if (Notification.permission === 'denied') {
        showToast('Notifications are blocked. Allow them in browser settings.', 'info');
        updateChromeNotifUi();
        return;
    }
    try {
        const result = await Notification.requestPermission();
        if (result === 'granted') {
            const pushOk = await syncChromePushSubscription(true);
            stopDashboardStream();
            startDashboardStream();
            updateChromeNotifUi();
            await showSolabortSystemNotification('Solabort Alerts Active', {
                body: 'WhatsApp messages and approvals will alert you here.',
                tag: 'solabort-alerts-active',
                url: '/dashboard/transfers',
            });
            showToast(
                pushOk
                    ? 'Background Chrome Push active! Alerts arrive even when tabs close.'
                    : 'Chrome Pop-Up Alerts enabled! Incoming alerts will appear here.'
            );
        } else if (result === 'denied') {
            updateChromeNotifUi();
            showToast('Notifications are blocked. Allow them in browser settings.', 'info');
        } else {
            updateChromeNotifUi();
            showToast('Notification permission was not granted. WhatsApp chat stays active.', 'info');
        }
    } catch (e) {
        updateChromeNotifUi();
        showToast('Push pop-ups activate on HTTPS at solabort.vercel.app.', 'info');
    }
}

async function sendTestChromeNotification() {
    if (!isChromeNotifSupported()) {
        showToast('Browser notifications are not supported on this device.', 'info');
        return;
    }
    if (typeof window !== 'undefined' && window.isSecureContext === false && Notification.permission !== 'granted') {
        showToast('Push pop-ups activate on HTTPS at solabort.vercel.app.', 'info');
        return;
    }
    if (Notification.permission !== 'granted') {
        await requestChromeNotificationPermission();
        return;
    }
    await syncChromePushSubscription(true);
    let pushed = false;
    if (webPushSubscribed) {
        try {
            const res = await apiFetch('/api/dashboard/push/test', { method: 'POST' });
            const data = await res.json();
            pushed = Boolean(res.ok && data && data.sent > 0);
        } catch (e) {}
    }
    playPendingSignChime();
    if (pushed) {
        showToast('Background Web Push delivered via Service Worker!');
        return;
    }
    const ok = await showSolabortSystemNotification('Solabort Test Alert', {
        body: 'Sample Option 2 alert from @customer.',
        tag: `solabort-test-${Date.now()}`,
        url: '/dashboard/license',
    });
    if (ok) {
        showToast('Test Chrome pop-up sent! Check your notification tray.');
    } else {
        showToast('System alerts are unavailable in this browser context.', 'info');
    }
}

function applyStreamSnapshot(snap, isInitialEvent = false) {
    if (!snap || typeof snap !== 'object' || !currentDash) return;
    if (snap.whatsapp_session) {
        const waNext = applyWaReverifyHold(snap.whatsapp_session);
        currentDash.whatsapp_session = waNext;
        if (hasMerchantAccess(currentDash)) {
            updateWaUi(waNext, currentDash.merchant);
        }
    }
    if (snap.settlement_ledger) {
        currentDash.settlement_ledger = snap.settlement_ledger;
        renderSettlementLedger(currentDash);
    }
    if (Array.isArray(snap.incoming_messages)) {
        currentDash.incoming_messages = snap.incoming_messages;
    }
    if (snap.activity) {
        currentDash.activity = snap.activity;
        if (Array.isArray(snap.activity.incoming_messages) && !Array.isArray(snap.incoming_messages)) {
            currentDash.incoming_messages = snap.activity.incoming_messages;
        }
        renderActivity(snap.activity, currentDash.settlement_ledger || {});
    }

    const incomingNow = getIncomingMessagesList();
    if (!incomingMsgSeeded || isInitialEvent) {
        incomingNow.forEach(m => { if (m && m.id) seenIncomingMsgIds.add(Number(m.id)); });
        incomingMsgSeeded = true;
    } else {
        const freshMsgs = [];
        incomingNow.forEach(m => {
            const mid = m && m.id ? Number(m.id) : 0;
            if (mid && !seenIncomingMsgIds.has(mid)) {
                seenIncomingMsgIds.add(mid);
                freshMsgs.push(m);
            }
        });
        const allowAllChatPopups = Boolean(
            currentDash && currentDash.settings && currentDash.settings.notify_all_incoming_chats === true
        );
        if (freshMsgs.length && allowAllChatPopups && isChromeNotifGranted() && isChromeNotifEnabledInSettings()) {
            const newest = freshMsgs[0];
            showSolabortSystemNotification(`WhatsApp: ${newest.sender || 'Customer'}`, {
                body: String(newest.content || 'New WhatsApp message').slice(0, 160),
                tag: `solabort-msg-${newest.id || Date.now()}`,
                url: '/dashboard/transfers',
            });
        }
    }

    const pendingList = Array.isArray(snap.pending_signatures)
        ? snap.pending_signatures
        : ((snap.activity && snap.activity.pending_transactions) || []);
    processPendingSignatures(pendingList, isInitialEvent && !pendingSignSeeded);
    renderNotifPopover();
    updateChromeNotifUi();
    const prog = snap.gamification || snap.progression;
    if (prog) {
        currentDash.progression = prog;
        renderGamification(prog);
    }
}

function startDashboardStream() {
    if (typeof EventSource === 'undefined' || !currentDash) return;
    if (dashboardEventSource) return;

    const notifFlag = shouldUseChromeNotifStream() ? '1' : '0';
    const streamUrl = `/api/dashboard/stream?notif=${notifFlag}`;

    try {
        const es = new EventSource(streamUrl, { withCredentials: true });
        dashboardEventSource = es;

        const handleSnapshot = (evt) => {
            dashboardStreamConnected = true;
            sseReconnectAttempts = 0;
            try {
                const parsed = JSON.parse(evt.data);
                applyStreamSnapshot(parsed, true);
            } catch (e) {}
        };
        const handleUpdate = (evt) => {
            dashboardStreamConnected = true;
            sseReconnectAttempts = 0;
            try {
                const parsed = JSON.parse(evt.data);
                applyStreamSnapshot(parsed, false);
            } catch (e) {}
        };

        es.addEventListener('snapshot', handleSnapshot);
        es.addEventListener('update', handleUpdate);
        es.onopen = () => {
            dashboardStreamConnected = true;
            sseReconnectAttempts = 0;
        };
        es.onerror = async () => {
            dashboardStreamConnected = false;
            if (dashboardEventSource) {
                dashboardEventSource.close();
                dashboardEventSource = null;
            }
            if (!currentDash || sseReconnectTimer) return;
            try {
                const probe = await fetch('/api/auth/me', { credentials: 'same-origin', headers: authHeaders() });
                if (probe.status === 401) {
                    handleSessionExpired();
                    return;
                }
            } catch (e) {}
            if (sseReconnectAttempts >= 5) return;
            const delayMs = Math.min(30000, 3000 * Math.pow(2, sseReconnectAttempts));
            sseReconnectAttempts += 1;
            sseReconnectTimer = setTimeout(() => {
                sseReconnectTimer = null;
                if (currentDash) startDashboardStream();
            }, delayMs);
        };
    } catch (e) {
        dashboardStreamConnected = false;
    }
}

function stopDashboardStream() {
    dashboardStreamConnected = false;
    if (sseReconnectTimer) {
        clearTimeout(sseReconnectTimer);
        sseReconnectTimer = null;
    }
    if (dashboardEventSource) {
        try { dashboardEventSource.close(); } catch (e) {}
        dashboardEventSource = null;
    }
}

window.addEventListener('DOMContentLoaded', async () => {
    applyTheme(document.documentElement.classList.contains('light') ? 'light' : 'dark');
    activePage = resolvePageFromPath();
    setupLiveDirtyListeners();
    initWhatsAppShowcasePreview();
    initWaPairingTabAutoDetect();
    const authedOnBoot = (await Promise.all([loadRuntimeInfo(), refreshDashboard()]))[1];
    await handleLicenseRedirectOnBoot();
    await handlePaystackDepositRedirectOnBoot(authedOnBoot);
    if (authedOnBoot && pendingNotifOnboardPrompt) {
        pendingNotifOnboardPrompt = false;
        maybeOpenNotifOnboardModal();
    }
});

async function refreshDashboard() {
    try {
        const res = await apiFetch('/api/auth/me');
        if (!res.ok) {
            showLoggedOut();
            return false;
        }
        const data = await res.json();
        currentDash = data;
        renderDashboard(data);
        startDashboardStream();
        return true;
    } catch (err) {
        showLoggedOut();
        return false;
    }
}

function showLoggedOut(bannerMsg = '', optsOrIsError = false) {
    const opts = (typeof optsOrIsError === 'object' && optsOrIsError !== null)
        ? { ...optsOrIsError }
        : { isError: Boolean(optsOrIsError) };
    if (!bannerMsg && pendingBootAuthNotice) {
        bannerMsg = pendingBootAuthNotice.msg || '';
        opts.isError = Boolean(pendingBootAuthNotice.isError);
        opts.openModal = true;
        opts.tab = pendingBootAuthNotice.tab || 'login';
        opts.preserveErrors = Boolean(pendingBootAuthNotice.preserveErrors);
        pendingBootAuthNotice = null;
    }

    document.documentElement.classList.remove('hp-boot-authed');
    stopWhatsAppPolling();
    stopDashboardStream();
    closeMobileMenu();
    verifiedPhoneToken = '';
    verifiedPhoneKey = '';
    seenPendingSignIds.clear();
    dismissedPendingSignIds.clear();
    pendingSignSeeded = false;
    seenIncomingMsgIds.clear();
    incomingMsgSeeded = false;
    closeNotifPopover();
    notifReadVersion = 0;
    lastNotifVersion = 0;
    const notifWrap = document.getElementById('notif-bell-wrap');
    if (notifWrap) {
        notifWrap.classList.add('hidden');
        notifWrap.style.display = 'none';
    }
    const extWalletInput = document.getElementById('input-wallet');
    if (extWalletInput) extWalletInput.value = '';
    const wDestInput = document.getElementById('withdraw-dest');
    if (wDestInput) wDestInput.value = '';
    const pendingBanner = document.getElementById('pending-sign-banner');
    if (pendingBanner) {
        pendingBanner.classList.add('hidden');
        pendingBanner.innerHTML = '';
    }
    updateChromeNotifUi();
    const regBadge = document.getElementById('reg-phone-verified-badge');
    const regOtpRow = document.getElementById('reg-otp-row');
    if (regBadge) regBadge.classList.add('hidden');
    if (regOtpRow) regOtpRow.classList.add('hidden');

    const vLanding = document.getElementById('view-landing');
    const vAuth = document.getElementById('view-auth');
    const vDash = document.getElementById('view-dashboard');
    if (vLanding) vLanding.classList.remove('hidden');
    if (vAuth) vAuth.classList.remove('hidden');
    if (vDash) {
        vDash.classList.add('hidden');
        vDash.classList.remove('flex');
    }

    const brandTitle = document.getElementById('brand-title');
    if (brandTitle) brandTitle.innerText = 'Solabort';

    const guestBadge = document.getElementById('nav-guest-badge');
    const landingNav = document.getElementById('nav-landing-links');
    const userBadge = document.getElementById('nav-user-badge');
    if (guestBadge) {
        guestBadge.classList.remove('hidden');
        guestBadge.style.display = '';
    }
    if (landingNav) {
        landingNav.classList.remove('hidden');
        landingNav.style.display = '';
    }
    if (userBadge) {
        userBadge.classList.add('hidden');
        userBadge.style.display = 'none';
    }
    const mobBtn = document.getElementById('btn-mobile-menu');
    if (mobBtn) mobBtn.classList.add('hidden');

    const telText = document.getElementById('telemetry-text');
    if (telText) {
        telText.innerText = runtimeInfo.is_devnet
            ? 'Sandbox · Ready'
            : 'Live · Ready';
    }

    const shouldOpenAuth = Boolean(
        opts.openModal
        || bannerMsg
        || isProtectedAppPath()
        || new URLSearchParams(window.location.search || '').has('google_auth_error')
        || (window.location.hash || '').includes('access_token=')
    );
    if (shouldOpenAuth) {
        openAuthModal(opts.tab || (bannerMsg ? 'login' : 'reg'), {
            preserveErrors: Boolean(opts.preserveErrors),
        });
    } else {
        closeAuthModal(false);
    }
    setAuthStatusBanner(bannerMsg, Boolean(opts.isError));
}

/* ==========================================================================
   Paystack & OPay Routing Mode + NUBAN Bank Resolver
   ========================================================================== */

const DEFAULT_POPULAR_BANKS = [
    { name: 'OPay', code: '999992', popular: true, aliases: 'opay digital services paycom wallet' },
    { name: 'PalmPay', code: '999991', popular: true, aliases: 'palmpay palm pay wallet' },
    { name: 'Kuda Bank', code: '50211', popular: true, aliases: 'kuda mfb microfinance' },
    { name: 'Moniepoint MFB', code: '50515', popular: true, aliases: 'moniepoint monie point teamapt mfb' },
    { name: 'GTBank (Guaranty Trust)', code: '058', popular: true, aliases: 'gtb gtbank guaranty trust bank' },
    { name: 'Access Bank', code: '044', popular: true, aliases: 'access diamond bank' },
    { name: 'Zenith Bank', code: '057', popular: true, aliases: 'zenith' },
    { name: 'First Bank of Nigeria', code: '011', popular: true, aliases: 'fbn firstbank first bank' },
    { name: 'United Bank for Africa (UBA)', code: '033', popular: true, aliases: 'uba united bank for africa' },
];

let bankDropdownFiltered = [];
let bankDropdownFocusIdx = -1;

function getBankCatalog() {
    if (Array.isArray(paystackBanksList) && paystackBanksList.length) {
        return paystackBanksList;
    }
    const sel = document.getElementById('opt-payout-bank');
    if (sel && sel.options && sel.options.length > 1) {
        const list = [];
        const seen = new Set();
        Array.from(sel.options).forEach(opt => {
            const name = (opt.value || '').trim();
            if (!name || seen.has(name.toLowerCase())) return;
            seen.add(name.toLowerCase());
            const code = (opt.getAttribute('data-code') || '').trim();
            const def = DEFAULT_POPULAR_BANKS.find(d => d.code === code || d.name.toLowerCase() === name.toLowerCase());
            list.push({
                name,
                code: code || (def ? def.code : ''),
                popular: Boolean(def && def.popular),
                aliases: def ? def.aliases : '',
            });
        });
        if (list.length) return list;
    }
    return DEFAULT_POPULAR_BANKS.slice();
}

function filterBankCatalog(rawQuery) {
    const q = String(rawQuery || '').trim().toLowerCase();
    const catalog = getBankCatalog();
    if (!q) return catalog;
    const exact = [];
    const prefix = [];
    const partial = [];
    catalog.forEach(b => {
        const name = String(b.name || '').trim();
        const lowName = name.toLowerCase();
        const code = String(b.code || '').trim().toLowerCase();
        const aliases = String(b.aliases || '').toLowerCase();
        if (lowName === q || code === q) {
            exact.push(b);
        } else if (lowName.startsWith(q) || aliases.split(/\s+/).some(tok => tok.startsWith(q))) {
            prefix.push(b);
        } else if (lowName.includes(q) || aliases.includes(q) || code.includes(q)) {
            partial.push(b);
        }
    });
    return [...exact, ...prefix, ...partial];
}

function syncBankPickerUi(selectedName = null) {
    const sel = document.getElementById('opt-payout-bank');
    const searchEl = document.getElementById('payout-bank-search');
    const clearBtn = document.getElementById('btn-clear-bank-search');
    const activeVal = (selectedName !== null ? String(selectedName || '') : (sel ? sel.value : '')).trim();

    if (searchEl && document.activeElement !== searchEl) {
        searchEl.value = activeVal;
    }
    if (clearBtn) {
        const hasText = Boolean((searchEl ? searchEl.value : activeVal).trim());
        clearBtn.classList.toggle('hidden', !hasText);
    }
    document.querySelectorAll('#payout-bank-quick-chips [data-bank-chip]').forEach(chip => {
        const chipBank = (chip.getAttribute('data-bank-chip') || '').trim().toLowerCase();
        const isActive = Boolean(activeVal) && (
            chipBank === activeVal.toLowerCase()
            || activeVal.toLowerCase().includes(chipBank.split(' ')[0])
        );
        chip.classList.toggle('hp-bank-chip-active', isActive);
    });
}

function renderBankDropdownList(rawQuery = '') {
    const box = document.getElementById('payout-bank-listbox');
    const sel = document.getElementById('opt-payout-bank');
    if (!box) return;
    const activeVal = (sel ? sel.value : '').trim().toLowerCase();
    const q = String(rawQuery || '').trim();
    const matches = filterBankCatalog(q);
    bankDropdownFiltered = matches.slice(0, 80);

    if (!bankDropdownFiltered.length) {
        bankDropdownFocusIdx = -1;
        box.innerHTML = `<div class="hp-bank-empty">No bank matching "${escapeHtml(q)}". Try OPay, PalmPay, Kuda, GTBank, or bank code.</div>`;
        return;
    }

    if (bankDropdownFocusIdx >= bankDropdownFiltered.length) {
        bankDropdownFocusIdx = 0;
    }

    const parts = [];
    let renderedPopularHeader = false;
    let renderedAllHeader = false;
    bankDropdownFiltered.forEach((b, idx) => {
        if (!q) {
            if (b.popular && !renderedPopularHeader) {
                renderedPopularHeader = true;
                parts.push('<div class="hp-bank-group-label">Popular Fintechs &amp; Banks</div>');
            } else if (!b.popular && !renderedAllHeader) {
                renderedAllHeader = true;
                parts.push('<div class="hp-bank-group-label">All Nigerian Banks</div>');
            }
        }
        const isSelected = activeVal && String(b.name || '').trim().toLowerCase() === activeVal;
        const isFocused = idx === bankDropdownFocusIdx;
        const cls = [
            'hp-bank-option',
            isSelected ? 'hp-bank-option-active' : '',
            isFocused ? 'hp-bank-option-focused' : '',
        ].filter(Boolean).join(' ');
        parts.push(
            `<button type="button" role="option" aria-selected="${isSelected ? 'true' : 'false'}" `
            + `data-bank-idx="${idx}" class="${cls}" `
            + `onmousedown="event.preventDefault(); selectBankFromPicker('${escapeHtml(b.name)}', '${escapeHtml(b.code || '')}')">`
            + `<span class="truncate">${escapeHtml(b.name)}</span>`
            + `<span class="hp-bank-option-code">${escapeHtml(b.code || '')}</span>`
            + `</button>`
        );
    });
    box.innerHTML = parts.join('');
}

function openBankDropdown(showAllIfSelected = false) {
    const box = document.getElementById('payout-bank-listbox');
    const searchEl = document.getElementById('payout-bank-search');
    const sel = document.getElementById('opt-payout-bank');
    if (!box || !searchEl) return;
    const currentSel = (sel ? sel.value : '').trim();
    const q = (showAllIfSelected && currentSel && searchEl.value.trim().toLowerCase() === currentSel.toLowerCase())
        ? ''
        : searchEl.value;
    bankDropdownFocusIdx = -1;
    renderBankDropdownList(q);
    box.classList.remove('hidden');
    searchEl.setAttribute('aria-expanded', 'true');
}

function closeBankDropdown() {
    const box = document.getElementById('payout-bank-listbox');
    const searchEl = document.getElementById('payout-bank-search');
    if (box) box.classList.add('hidden');
    if (searchEl) searchEl.setAttribute('aria-expanded', 'false');
    bankDropdownFocusIdx = -1;
    syncBankPickerUi();
}

function onBankSearchInput() {
    const searchEl = document.getElementById('payout-bank-search');
    const clearBtn = document.getElementById('btn-clear-bank-search');
    const sel = document.getElementById('opt-payout-bank');
    if (!searchEl) return;
    const q = searchEl.value;
    if (clearBtn) clearBtn.classList.toggle('hidden', !q.trim());
    if (!q.trim() && sel && sel.value) {
        sel.value = '';
        syncBankPickerUi('');
        if (typeof markDirty === 'function') markDirty('paystack');
        onPayoutBankOrAcctInput(false);
    }
    bankDropdownFocusIdx = 0;
    renderBankDropdownList(q);
    const box = document.getElementById('payout-bank-listbox');
    if (box) box.classList.remove('hidden');
    searchEl.setAttribute('aria-expanded', 'true');
}

function onBankSearchKeydown(event) {
    const box = document.getElementById('payout-bank-listbox');
    if (!event) return;
    if (event.key === 'ArrowDown') {
        event.preventDefault();
        if (box && box.classList.contains('hidden')) {
            openBankDropdown(false);
        }
        if (bankDropdownFiltered.length) {
            bankDropdownFocusIdx = (bankDropdownFocusIdx + 1) % bankDropdownFiltered.length;
            renderBankDropdownList(document.getElementById('payout-bank-search')?.value || '');
            const focusedEl = box && box.querySelector(`[data-bank-idx="${bankDropdownFocusIdx}"]`);
            if (focusedEl && focusedEl.scrollIntoView) focusedEl.scrollIntoView({ block: 'nearest' });
        }
    } else if (event.key === 'ArrowUp') {
        event.preventDefault();
        if (bankDropdownFiltered.length) {
            bankDropdownFocusIdx = bankDropdownFocusIdx <= 0
                ? bankDropdownFiltered.length - 1
                : bankDropdownFocusIdx - 1;
            renderBankDropdownList(document.getElementById('payout-bank-search')?.value || '');
            const focusedEl = box && box.querySelector(`[data-bank-idx="${bankDropdownFocusIdx}"]`);
            if (focusedEl && focusedEl.scrollIntoView) focusedEl.scrollIntoView({ block: 'nearest' });
        }
    } else if (event.key === 'Enter') {
        if (box && !box.classList.contains('hidden') && bankDropdownFiltered.length) {
            event.preventDefault();
            const pick = bankDropdownFiltered[Math.max(0, bankDropdownFocusIdx)] || bankDropdownFiltered[0];
            if (pick) selectBankFromPicker(pick.name, pick.code || '');
        }
    } else if (event.key === 'Escape') {
        event.preventDefault();
        closeBankDropdown();
    }
}

function selectBankFromPicker(bankName, bankCode = '') {
    const cleanName = String(bankName || '').trim();
    const sel = document.getElementById('opt-payout-bank');
    const searchEl = document.getElementById('payout-bank-search');
    if (sel) {
        let existing = Array.from(sel.options).find(o => o.value.toLowerCase() === cleanName.toLowerCase());
        if (!existing && cleanName) {
            const opt = document.createElement('option');
            opt.value = cleanName;
            opt.textContent = cleanName;
            if (bankCode) opt.setAttribute('data-code', bankCode);
            sel.appendChild(opt);
            existing = opt;
        } else if (existing && bankCode && !existing.getAttribute('data-code')) {
            existing.setAttribute('data-code', bankCode);
        }
        sel.value = existing ? existing.value : '';
    }
    if (searchEl) searchEl.value = cleanName;
    closeBankDropdown();
    syncBankPickerUi(cleanName);
    if (typeof markDirty === 'function') markDirty('paystack');
    onPayoutBankOrAcctInput(true);
}

function pickBankByName(bankName) {
    const target = String(bankName || '').trim().toLowerCase();
    const match = getBankCatalog().find(b =>
        String(b.name || '').trim().toLowerCase() === target
        || String(b.name || '').trim().toLowerCase().includes(target)
        || String(b.aliases || '').toLowerCase().includes(target)
    );
    if (match) {
        selectBankFromPicker(match.name, match.code || '');
    } else {
        selectBankFromPicker(bankName, '');
    }
}

function clearBankSelection() {
    const sel = document.getElementById('opt-payout-bank');
    const searchEl = document.getElementById('payout-bank-search');
    if (sel) sel.value = '';
    if (searchEl) {
        searchEl.value = '';
        searchEl.focus();
    }
    syncBankPickerUi('');
    openBankDropdown(false);
    if (typeof markDirty === 'function') markDirty('paystack');
    onPayoutBankOrAcctInput(false);
}

async function loadPaystackBanks() {
    if (!hasMerchantAccess(currentDash)) return;
    const sel = document.getElementById('opt-payout-bank');
    if (!sel || paystackBanksLoaded) return;
    try {
        const res = await apiFetch('/api/paystack/banks');
        if (!res.ok) return;
        const data = await res.json();
        const banks = Array.isArray(data.banks) ? data.banks : [];
        if (!banks.length) return;
        paystackBanksList = banks;
        paystackBanksLoaded = true;
        populateBankDropdown(banks, sel.value);
    } catch (e) {}
}

function populateBankDropdown(banks, preserveValue = '') {
    const sel = document.getElementById('opt-payout-bank');
    if (!sel) return;
    const saved = (preserveValue || sel.value || '').trim();
    const opts = ['<option value="">Select Bank / Fintech...</option>'];
    let foundSaved = !saved;
    banks.forEach(b => {
        const name = String(b.name || '').trim();
        const code = String(b.code || '').trim();
        if (!name) return;
        if (saved && name.toLowerCase() === saved.toLowerCase()) foundSaved = true;
        opts.push(`<option value="${escapeHtml(name)}" data-code="${escapeHtml(code)}">${escapeHtml(name)}</option>`);
    });
    if (saved && !foundSaved) {
        opts.push(`<option value="${escapeHtml(saved)}" data-code="">${escapeHtml(saved)}</option>`);
    }
    sel.innerHTML = opts.join('');
    if (saved) sel.value = saved;
    syncBankPickerUi(sel.value);
}

function setSelectedBankValue(bankName) {
    const sel = document.getElementById('opt-payout-bank');
    if (!sel) return;
    const clean = (bankName || '').trim();
    if (!clean) {
        sel.value = '';
        syncBankPickerUi('');
        return;
    }
    const existing = Array.from(sel.options).find(o => o.value.toLowerCase() === clean.toLowerCase());
    if (existing) {
        sel.value = existing.value;
    } else {
        const opt = document.createElement('option');
        opt.value = clean;
        opt.textContent = clean;
        sel.appendChild(opt);
        sel.value = clean;
    }
    syncBankPickerUi(sel.value);
}

function getSelectedBankCode() {
    const sel = document.getElementById('opt-payout-bank');
    if (!sel || sel.selectedIndex < 0) return '';
    const opt = sel.options[sel.selectedIndex];
    const attrCode = (opt && opt.getAttribute('data-code')) || '';
    if (attrCode) return attrCode;
    const valLow = (sel.value || '').trim().toLowerCase();
    if (!valLow) return '';
    const found = getBankCatalog().find(b => String(b.name || '').trim().toLowerCase() === valLow);
    return found ? String(found.code || '') : '';
}

function normalizeNubanDigits(raw) {
    let digits = String(raw || '').replace(/\D/g, '');
    if (digits.length === 11 && digits.startsWith('0')) {
        digits = digits.slice(1);
    }
    return digits;
}

function onPayoutBankOrAcctInput(immediate = false) {
    if (nubanResolveTimer) clearTimeout(nubanResolveTimer);
    const acctEl = document.getElementById('opt-payout-acct-num');
    const bankEl = document.getElementById('opt-payout-bank');
    const st = document.getElementById('nuban-resolve-status');
    const rawDigits = (acctEl ? acctEl.value : '').replace(/\D/g, '');
    const digits = normalizeNubanDigits(rawDigits);
    if (acctEl && rawDigits.length === 11 && rawDigits.startsWith('0') && digits.length === 10) {
        acctEl.value = digits;
    }
    if (digits.length !== 10) {
        lastNubanResolvedKey = '';
        if (st) {
            if (digits.length === 0) {
                st.innerText = '';
                st.classList.add('hidden');
            } else {
                st.innerText = 'Enter 10 digits to auto-verify account name.';
                st.className = 'text-[11px] hp-text-muted';
                st.classList.remove('hidden');
            }
        }
        return;
    }
    const bankName = bankEl ? bankEl.value.trim() : '';
    const bankCode = getSelectedBankCode();
    if (!bankName && !bankCode) {
        if (st) {
            st.innerText = 'Select your bank above to verify account name.';
            st.className = 'text-[11px] hp-info-text';
            st.classList.remove('hidden');
        }
        return;
    }
    nubanResolveTimer = setTimeout(() => resolvePayoutBankAccount(false), immediate ? 40 : 250);
}

async function resolvePayoutBankAccount(manual = false) {
    const bankEl = document.getElementById('opt-payout-bank');
    const acctEl = document.getElementById('opt-payout-acct-num');
    const nameEl = document.getElementById('opt-payout-acct-name');
    const statusEl = document.getElementById('nuban-resolve-status');
    const btn = document.getElementById('btn-resolve-nuban');
    if (!bankEl || !acctEl || !nameEl) return;

    const bankName = bankEl.value.trim();
    const bankCode = getSelectedBankCode();
    const acctNum = normalizeNubanDigits(acctEl.value);
    if (acctEl.value !== acctNum && acctNum.length === 10) {
        acctEl.value = acctNum;
    }

    if (acctNum.length !== 10) {
        if (statusEl) {
            statusEl.innerText = 'Enter a valid 10-digit NUBAN account number.';
            statusEl.className = 'text-[11px] hp-warn-text';
            statusEl.classList.remove('hidden');
        }
        if (manual) showToast('Enter a 10-digit NUBAN account number first.', true);
        return;
    }
    if (!bankName && !bankCode) {
        if (statusEl) {
            statusEl.innerText = 'Select your bank above to verify account name.';
            statusEl.className = 'text-[11px] hp-info-text';
            statusEl.classList.remove('hidden');
        }
        if (manual) showToast('Select a bank or fintech first.', true);
        return;
    }

    const reqKey = `${bankCode || bankName}:${acctNum}`;
    if (!manual && reqKey === lastNubanResolvedKey) return;

    const run = async () => {
        if (statusEl) {
            statusEl.innerText = 'Verifying account...';
            statusEl.className = 'text-[11px] hp-text-muted';
            statusEl.classList.remove('hidden');
        }
        try {
            let res = await apiFetch('/api/paystack/resolve-account', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    account_number: acctNum,
                    bank_code: bankCode,
                    bank_name: bankName,
                }),
            });
            if (res.status === 405) {
                const qs = new URLSearchParams({
                    account_number: acctNum,
                    bank_code: bankCode,
                    bank_name: bankName,
                });
                res = await apiFetch(`/api/paystack/resolve-account?${qs.toString()}`);
            }
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Could not resolve account name.');

            lastNubanResolvedKey = reqKey;
            if (data.verified && data.account_name) {
                nameEl.value = data.account_name;
                if (statusEl) {
                    statusEl.innerText = `Verified NUBAN: ${data.account_name}`;
                    statusEl.className = 'text-[11px] font-medium hp-accent-text';
                    statusEl.classList.remove('hidden');
                }
                if (manual) showToast(`Account resolved: ${data.account_name}`);
            } else if (statusEl) {
                statusEl.innerText = data.message || 'Demo mode active: enter your account name manually.';
                statusEl.className = 'text-[11px] hp-text-muted';
                statusEl.classList.remove('hidden');
            }
        } catch (e) {
            const rawErr = String((e && e.message) || 'Could not resolve account name.');
            const hasManualHint = /enter account name manually/i.test(rawErr);
            const friendlyErr = (/limit|test\s*mode/i.test(rawErr) && !hasManualHint)
                ? `${rawErr} Enter account name manually.`
                : rawErr;
            if (statusEl) {
                statusEl.innerText = friendlyErr;
                statusEl.className = 'text-[11px] hp-warn-text';
                statusEl.classList.remove('hidden');
            }
            if (manual) showToast(friendlyErr, true);
        }
    };

    if (manual && btn) return withButtonBusy(btn, run);
    return run();
}

function updateRoutingPreviewPill() {
    const pill = document.getElementById('routing-pill-preview');
    if (!pill) return;
    if (selectedPaymentMode === 'own_paystack') {
        pill.innerText = 'OWN PAYSTACK KEY';
        pill.className = 'mono hp-badge hp-badge-accent';
    } else if (selectedPaymentMode === 'platform_paystack_t1') {
        pill.innerText = 'SOLABORT PAYSTACK (T+1)';
        pill.className = 'mono hp-badge hp-badge-info';
    } else {
        pill.innerText = 'MANUAL BANK LOCK (DM)';
        pill.className = 'mono hp-badge hp-badge-warn';
    }
}

function selectNoPaystackCategory(category, userAction = false) {
    selectedNoSubMode = category === 'platform_paystack_t1' ? 'platform_paystack_t1' : 'own_opay_manual';
    if (!selectedHasPaystack) {
        selectedPaymentMode = selectedNoSubMode;
    }
    const btnOwn = document.getElementById('btn-no-own-opay');
    const btnT1 = document.getElementById('btn-no-platform-t1');
    const subOwn = document.getElementById('subpanel-own-opay');
    const subT1 = document.getElementById('subpanel-platform-t1');

    if (btnOwn && btnT1 && subOwn && subT1) {
        if (selectedNoSubMode === 'platform_paystack_t1') {
            btnOwn.className = 'btn-snap hp-option-card p-4 text-left';
            btnT1.className = 'btn-snap hp-option-card-info p-4 text-left';
            subOwn.classList.add('hidden');
            subT1.classList.remove('hidden');
            if (hasMerchantAccess(currentDash)) loadPaystackBanks();
        } else {
            btnOwn.className = 'btn-snap hp-option-card-active p-4 text-left';
            btnT1.className = 'btn-snap hp-option-card p-4 text-left';
            subOwn.classList.remove('hidden');
            subT1.classList.add('hidden');
        }
    }
    updateRoutingPreviewPill();
    updateLiveWhatsAppPreview();
    if (userAction) markPaystackDirty(true);
}

function switchPaystackMode(hasPaystack, userAction = false) {
    selectedHasPaystack = !!hasPaystack;
    selectedPaymentMode = selectedHasPaystack ? 'own_paystack' : selectedNoSubMode;
    const btnYes = document.getElementById('btn-paystack-yes');
    const btnNo = document.getElementById('btn-paystack-no');
    const pYes = document.getElementById('panel-paystack-yes');
    const pNo = document.getElementById('panel-paystack-no');

    if (selectedHasPaystack) {
        btnYes.className = 'btn-snap hp-option-card-active p-4 text-left';
        btnNo.className = 'btn-snap hp-option-card p-4 text-left';
        pYes.classList.remove('hidden');
        pNo.classList.add('hidden');
    } else {
        btnYes.className = 'btn-snap hp-option-card p-4 text-left';
        btnNo.className = 'btn-snap hp-option-card-active p-4 text-left';
        pYes.classList.add('hidden');
        pNo.classList.remove('hidden');
        selectNoPaystackCategory(selectedNoSubMode, false);
    }
    updateRoutingPreviewPill();
    updateLiveWhatsAppPreview();
    if (userAction) markPaystackDirty(true);
}

/* ==========================================================================
   Gamified Merchant Readiness (Launch Meter, Trust Score, Merchant Ranks)
   ========================================================================== */

let forceShowRanksPreview = false;

function toggleRanksPreview() {
    forceShowRanksPreview = !forceShowRanksPreview;
    const prog = currentDash && (currentDash.gamification || currentDash.progression);
    if (prog) {
        renderGamification(prog);
    } else {
        const meterCard = document.getElementById('shop-launch-meter');
        const ranksCard = document.getElementById('merchant-ranks-card');
        if (meterCard && ranksCard) {
            meterCard.classList.toggle('hidden', forceShowRanksPreview);
            ranksCard.classList.toggle('hidden', !forceShowRanksPreview);
        }
    }
}

function getRankBadgeIcon(badgeKey) {
    if (badgeKey === 'first_trade') {
        return '<svg class="h-4 w-4 shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="M13 10V3L4 14h7v7l9-11h-7z" /></svg>';
    }
    if (badgeKey === 'auto_pilot') {
        return '<svg class="h-4 w-4 shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7" /></svg>';
    }
    if (badgeKey === 'bounty_host') {
        return '<svg class="h-4 w-4 shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="M9 12l2 2 4-4m5.618-4.016A11.955 11.955 0 0112 2.944a11.955 11.955 0 01-8.618 3.04A12.02 12.02 0 003 9c0 5.591 3.824 10.29 9 11.622 5.176-1.332 9-6.03 9-11.622 0-1.042-.133-2.052-.382-3.016z" /></svg>';
    }
    return '<svg class="h-4 w-4 shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="M13 7h8m0 0v8m0-8l-8 8-4-4-6 6" /></svg>';
}

function renderTreasuryBalance(data) {
    const heroEl = document.getElementById('kpi-balance-hero');
    const srBalEl = document.getElementById('kpi-balance');
    const subEl = document.getElementById('kpi-usdc-balance');
    const depSolEl = document.getElementById('deposit-sol-balance');
    const depUsdcEl = document.getElementById('deposit-usdc-balance');
    const ncSolEl = document.getElementById('nc-sol-balance');
    const ncUsdcEl = document.getElementById('nc-usdc-balance');

    const mapBtns = [
        ['SOL', document.getElementById('btn-curr-sol')],
        ['USDT', document.getElementById('btn-curr-usdt')],
        ['NGN', document.getElementById('btn-curr-ngn')],
    ];
    mapBtns.forEach(([code, btn]) => {
        if (!btn) return;
        const active = balanceCurrency === code;
        btn.classList.toggle('hp-seg-btn-active', active);
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });

    const eyeBtn = document.getElementById('btn-toggle-balance-privacy');
    const eyeIcon = document.getElementById('balance-eye-icon');
    if (eyeBtn) {
        eyeBtn.setAttribute('aria-pressed', balanceHidden ? 'true' : 'false');
        eyeBtn.setAttribute('aria-label', balanceHidden ? 'Show balance' : 'Hide balance');
        eyeBtn.setAttribute('title', balanceHidden ? 'Show balance' : 'Hide balance');
    }
    if (eyeIcon) {
        eyeIcon.innerHTML = balanceHidden
            ? '<path stroke-linecap="round" stroke-linejoin="round" d="M3 3l18 18M10.584 10.587a2 2 0 002.828 2.826M9.363 5.365A9.466 9.466 0 0112 5c4.478 0 8.268 2.943 9.542 7a9.97 9.97 0 01-2.51 4.19M6.228 6.228A9.97 9.97 0 002.458 12c1.274 4.057 5.064 7 9.542 7 1.71 0 3.31-.428 4.716-1.182" />'
            : '<path stroke-linecap="round" stroke-linejoin="round" d="M2.458 12C3.732 7.943 7.523 5 12 5c4.478 0 8.268 2.943 9.542 7-1.274 4.057-5.064 7-9.542 7-4.477 0-8.268-2.943-9.542-7z" /><circle cx="12" cy="12" r="3" />';
    }

    const rawSol = (data && typeof data.wallet_balance_sol === 'number') ? data.wallet_balance_sol : null;
    const rawUsdc = (data && typeof data.wallet_balance_usdc === 'number') ? data.wallet_balance_usdc : 0;
    const cfg = (data && data.settings) || {};
    const rates = (data && data.market_rates) || {};
    const solNgnRate = Number(rates.sol_ngn || cfg.sol_naira_rate || 93500);
    const usdNgnRate = Number(rates.usd_ngn || 1600);
    const solUsdRate = Number(rates.sol_usd || (usdNgnRate > 0 ? solNgnRate / usdNgnRate : 58.44));

    if (balanceHidden) {
        if (heroEl) heroEl.innerText = '••••••';
        if (srBalEl) srBalEl.innerText = 'Balance: Hidden';
        if (subEl) subEl.innerText = '••••••';
        if (depSolEl) depSolEl.innerText = '••••••';
        if (depUsdcEl) depUsdcEl.innerText = '••••••';
        if (ncSolEl) ncSolEl.innerText = '••••••';
        if (ncUsdcEl) ncUsdcEl.innerText = '••••••';
        return;
    }

    const solText = rawSol !== null ? `${rawSol.toFixed(4)} SOL` : '-- SOL';
    const usdcText = `${rawUsdc.toFixed(2)} USDC`;
    if (depSolEl) depSolEl.innerText = solText;
    if (depUsdcEl) depUsdcEl.innerText = usdcText;
    if (ncSolEl) ncSolEl.innerText = solText;
    if (ncUsdcEl) ncUsdcEl.innerText = usdcText;

    if (balanceCurrency === 'USDT') {
        const totalUsdt = (rawSol || 0) * solUsdRate + rawUsdc;
        const usdtHero = rawSol === null && rawUsdc === 0
            ? '$0.00 USDT'
            : `$${totalUsdt.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} USDT`;
        if (heroEl) heroEl.innerText = usdtHero;
        if (srBalEl) srBalEl.innerText = `Balance: ${usdtHero}`;
        if (subEl) subEl.innerText = `${solText} · ${usdcText}`;
        return;
    }

    if (balanceCurrency === 'NGN') {
        const totalNgn = (rawSol || 0) * solNgnRate + rawUsdc * usdNgnRate;
        const ngnHero = rawSol === null && rawUsdc === 0
            ? '₦0'
            : `₦${Math.round(totalNgn).toLocaleString('en-US')}`;
        if (heroEl) heroEl.innerText = ngnHero;
        if (srBalEl) srBalEl.innerText = `Balance: ${ngnHero}`;
        if (subEl) subEl.innerText = `${solText} · ${usdcText}`;
        return;
    }

    if (heroEl) heroEl.innerText = solText;
    if (srBalEl) srBalEl.innerText = `Balance: ${solText}`;
    if (subEl) subEl.innerText = usdcText;
}

function toggleBalancePrivacy() {
    balanceHidden = !balanceHidden;
    try {
        localStorage.setItem('hivepay_hide_balance', balanceHidden ? '1' : '0');
    } catch (e) {}
    renderTreasuryBalance(currentDash);
}

function setBalanceCurrency(curr) {
    const clean = String(curr || 'SOL').toUpperCase();
    if (!['SOL', 'USDT', 'NGN'].includes(clean)) return;
    balanceCurrency = clean;
    try {
        localStorage.setItem('hivepay_balance_currency', balanceCurrency);
    } catch (e) {}
    renderTreasuryBalance(currentDash);
}

function renderOverviewSparkline(data) {
    const container = document.getElementById('overview-sparkline');
    if (!container) return;

    const act = (data && data.activity) || {};
    const transfers = Array.isArray(act.token_transfers) ? act.token_transfers : [];
    const orders = Array.isArray(act.orders) ? act.orders : [];
    const baseSol = typeof (data && data.wallet_balance_sol) === 'number' ? data.wallet_balance_sol : 0.25;

    let series = [];
    if (transfers.length >= 2 || orders.length >= 2) {
        const vals = []
            .concat(orders.slice(0, 6).map(o => Number(o.amount_sol || 0)))
            .concat(transfers.slice(0, 6).map(t => Number(t.amount || 0)));
        series = vals.filter(v => Number.isFinite(v) && v >= 0).slice(0, 8).reverse();
    }
    if (series.length < 4) {
        const seed = Math.max(0.1, baseSol);
        series = [seed * 0.62, seed * 0.74, seed * 0.68, seed * 0.85, seed * 0.79, seed * 0.94, seed];
    }

    const w = 124;
    const h = 42;
    const padY = 5;
    const minV = Math.min(...series);
    const maxV = Math.max(...series);
    const span = maxV - minV || 1;
    const pts = series.map((v, idx) => {
        const x = (idx / (series.length - 1)) * w;
        const y = h - padY - ((v - minV) / span) * (h - padY * 2);
        return [Number(x.toFixed(1)), Number(y.toFixed(1))];
    });

    const lineD = pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${p[0]},${p[1]}`).join(' ');
    const areaD = `${lineD} L${w},${h} L0,${h} Z`;
    const lastPt = pts[pts.length - 1];

    container.innerHTML = `
        <svg viewBox="0 0 ${w} ${h}" class="h-full w-full overflow-visible" fill="none">
            <defs>
                <linearGradient id="hpSparkGrad" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stop-color="#10b981" stop-opacity="0.28" />
                    <stop offset="100%" stop-color="#10b981" stop-opacity="0" />
                </linearGradient>
            </defs>
            <path d="${areaD}" fill="url(#hpSparkGrad)" />
            <path d="${lineD}" stroke="#10b981" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" />
            <circle cx="${lastPt[0]}" cy="${lastPt[1]}" r="2.75" fill="#10b981" />
        </svg>
    `;
}

function triggerLaunchStepAction(targetPage) {
    if (targetPage === 'account') {
        jumpToEditProfile();
    } else {
        navigatePage(targetPage || 'overview');
    }
}

async function triggerLaunchFundingCta() {
    const funding = currentDash && (currentDash.gamification || currentDash.progression)
        ? ((currentDash.gamification || currentDash.progression).launch_meter || {}).funding_step
        : null;
    if (funding && funding.action_kind === 'faucet' && currentDash && currentDash.merchant && currentDash.merchant.wallet) {
        const btn = document.getElementById('btn-launch-funding');
        return withButtonBusy(btn, async () => {
            try {
                const res = await apiFetch('/api/dashboard/deposit/faucet', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ amount_sol: 0.5 }),
                });
                const data = await res.json();
                if (!res.ok) throw new Error(data.detail || 'Devnet faucet failed.');
                await refreshDashboard();
                showToast(`Added +${data.amount_sol} Practice SOL to your wallet.`);
            } catch (e) {
                showToast(e.message, true);
            }
        });
    }
    navigatePage('transfers');
}

function renderGamification(prog) {
    if (!prog || typeof prog !== 'object') return;
    const meter = prog.launch_meter || {};
    const trust = prog.trust_score || {};
    const ranks = prog.ranks || prog.merchant_ranks || {};

    // 1. Shop Launch Meter (Borderless Hairline Rows)
    const pct = Math.max(0, Math.min(100, Number(meter.percent || 0)));
    const doneCnt = Number(meter.completed_count || 0);
    const totalCnt = Number(meter.total_steps || 4);
    const isGraduated = !!(pct >= 100 || meter.graduated || ranks.graduated);

    const pctEl = document.getElementById('launch-percent-label');
    const cntEl = document.getElementById('launch-count-label');
    const fillEl = document.getElementById('launch-progress-fill');
    const barWrap = document.getElementById('launch-progress-bar-wrap');
    if (pctEl) pctEl.innerText = `${pct}%`;
    if (cntEl) cntEl.innerText = `${doneCnt} / ${totalCnt} completed`;
    if (fillEl) fillEl.style.width = `${pct}%`;
    if (barWrap) barWrap.setAttribute('aria-valuenow', String(pct));

    const stepsList = document.getElementById('launch-steps-list');
    if (stepsList && Array.isArray(meter.steps)) {
        stepsList.innerHTML = meter.steps.map(st => {
            const done = !!st.completed;
            const iconSvg = done
                ? '<svg class="h-4 w-4 shrink-0 hp-accent-text" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z" /></svg>'
                : '<svg class="h-4 w-4 shrink-0 hp-text-muted" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><circle cx="12" cy="12" r="9" /></svg>';
            return `
                <div class="flex items-center justify-between gap-4 py-2.5 text-xs">
                    <div class="flex items-center gap-2.5 min-w-0">
                        ${iconSvg}
                        <span class="truncate font-medium ${done ? 'hp-text-secondary' : 'hp-text'}">${escapeHtml(st.title)}</span>
                        <span class="mono shrink-0 text-[11px] ${done ? 'hp-accent-text' : 'hp-text-muted'}">+${Number(st.points || 25)}%</span>
                    </div>
                    <button type="button" onclick="triggerLaunchStepAction('${escapeHtml(st.target_page || 'overview')}')"
                        class="hp-link-subtle shrink-0 text-[11px] whitespace-nowrap">
                        ${escapeHtml(st.action_label || (done ? 'Review' : 'Start'))} &rarr;
                    </button>
                </div>
            `;
        }).join('');
    }

    const fStep = meter.funding_step || {};
    const fTitle = document.getElementById('launch-funding-title');
    const fDesc = document.getElementById('launch-funding-desc');
    const fBtn = document.getElementById('btn-launch-funding');
    if (fTitle) fTitle.innerText = fStep.title || (runtimeInfo.is_devnet ? 'Claim +0.5 Practice SOL' : 'Fund Shop Wallet (SOL / USDC)');
    if (fDesc) fDesc.innerText = fStep.description || '';
    if (fBtn) {
        fBtn.innerText = fStep.action_label || (runtimeInfo.is_devnet ? 'Claim +0.5 SOL' : 'Deposit Funds');
        fBtn.className = fStep.completed
            ? 'btn-snap hp-btn-secondary h-9 shrink-0 px-3.5 text-xs'
            : 'btn-snap hp-btn-primary h-9 shrink-0 px-3.5 text-xs';
    }

    // Auto-graduate Launch Checklist -> Merchant Ranks at 100%
    const meterCard = document.getElementById('shop-launch-meter');
    const ranksCard = document.getElementById('merchant-ranks-card');
    const backWrap = document.getElementById('rank-back-to-checklist-wrap');
    if (meterCard && ranksCard) {
        const showRanks = isGraduated || forceShowRanksPreview;
        meterCard.classList.toggle('hidden', showRanks);
        ranksCard.classList.toggle('hidden', !showRanks);
        if (backWrap) {
            backWrap.classList.toggle('hidden', isGraduated || !forceShowRanksPreview);
        }
    }

    // 2. Trust Score Radial Ring (Hairline Criteria)
    const score = Math.max(0, Math.min(100, Number(trust.score || 0)));
    const circumference = 201.06;
    const offset = circumference * (1 - score / 100);
    const ringEl = document.getElementById('trust-ring-progress');
    const valEl = document.getElementById('trust-score-value');
    if (ringEl) ringEl.setAttribute('stroke-dashoffset', offset.toFixed(2));
    if (valEl) valEl.innerText = String(score);

    const trustList = document.getElementById('trust-items-list');
    if (trustList && Array.isArray(trust.items)) {
        trustList.innerHTML = trust.items.map(it => {
            const ok = !!it.completed;
            const dotIcon = ok
                ? '<svg class="h-3.5 w-3.5 shrink-0 hp-accent-text" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7" /></svg>'
                : '<svg class="h-3.5 w-3.5 shrink-0 hp-text-muted" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><circle cx="12" cy="12" r="8" /></svg>';
            return `
                <button type="button" onclick="triggerLaunchStepAction('${escapeHtml(it.target_page || 'overview')}')"
                    class="flex w-full items-center justify-between gap-3 py-2.5 text-left text-xs transition-colors hover:opacity-80">
                    <span class="flex items-center gap-2.5 min-w-0">
                        ${dotIcon}
                        <span class="truncate ${ok ? 'hp-text font-medium' : 'hp-text-muted'}">${escapeHtml(it.label)}</span>
                    </span>
                    <span class="mono shrink-0 text-[11px] font-medium ${ok ? 'hp-accent-text' : 'hp-text-muted'}">${ok ? '+' + it.points : '0/' + it.points}</span>
                </button>
            `;
        }).join('');
    }

    // 3. Post-Setup Merchant Ranks & Achievements
    const gradBadge = document.getElementById('ranks-graduation-badge');
    const tierNameEl = document.getElementById('rank-tier-name');
    const tradesSumEl = document.getElementById('rank-trades-summary');
    const uptimeSumEl = document.getElementById('rank-uptime-summary');
    const nextLblEl = document.getElementById('rank-next-label');
    const tierProgEl = document.getElementById('rank-tier-progress');
    const badgesGrid = document.getElementById('rank-badges-grid');

    if (gradBadge) {
        if (isGraduated) {
            gradBadge.innerText = 'Live Merchant';
            gradBadge.className = 'mono hp-badge hp-badge-accent text-[10px]';
        } else {
            gradBadge.innerText = `Unlocks at 100% (${pct}%)`;
            gradBadge.className = 'mono hp-badge text-[10px]';
        }
    }
    if (tierNameEl) tierNameEl.innerText = ranks.tier || 'Starter';
    if (tradesSumEl) tradesSumEl.innerText = `${Number(ranks.total_trades || 0)} trades`;
    if (uptimeSumEl) {
        const days = Number(ranks.uptime_streak_days || 0);
        uptimeSumEl.innerText = ranks.wa_online ? `Bot Online · ${days}d streak` : `Bot Offline · ${days}d streak`;
    }
    if (nextLblEl) {
        nextLblEl.innerText = ranks.next_tier
            ? `Next: ${ranks.next_tier} (${ranks.next_tier_target})`
            : 'Max Tier Reached';
    }
    if (tierProgEl) {
        tierProgEl.style.width = `${Math.max(0, Math.min(100, Number(ranks.progress_percent || 0)))}%`;
    }
    if (badgesGrid && Array.isArray(ranks.badges)) {
        badgesGrid.innerHTML = ranks.badges.map(b => {
            const unlocked = !!b.unlocked;
            return `
                <div class="${unlocked ? 'hp-badge-unlocked' : 'hp-badge-locked'} p-3.5 text-xs space-y-1.5">
                    <div class="flex items-center justify-between gap-2">
                        <span class="flex items-center gap-2 font-semibold ${unlocked ? 'hp-text' : 'hp-text-muted'}">
                            <span class="${unlocked ? 'hp-accent-text' : 'hp-text-muted'}">${getRankBadgeIcon(b.key)}</span>
                            <span>${escapeHtml(b.title)}</span>
                        </span>
                        <span class="mono text-[10px] ${unlocked ? 'hp-accent-text' : 'hp-text-muted'}">${unlocked ? 'Earned' : 'Locked'}</span>
                    </div>
                    <p class="text-[11px] hp-text-muted leading-relaxed">${escapeHtml(b.description || '')}</p>
                </div>
            `;
        }).join('');
    }
}

/* ==========================================================================
   Main Dashboard Renderer
   ========================================================================== */

function syncHeaderAndSidebarPhone(merchant, wa) {
    const m = merchant || {};
    const waObj = wa || {};
    const st = String(waObj.status || '').toUpperCase();
    const liveWaPhone = st === 'DISCONNECTED'
        ? ''
        : String(waObj.connected_phone || waObj.bot_phone || '').trim();
    const safeAcctPhone = isPlaceholderPhone(m.phone) ? '' : String(m.phone || '').trim();
    const displayPhone = liveWaPhone || safeAcctPhone;

    const navPhoneEl = document.getElementById('nav-user-phone');
    if (navPhoneEl) {
        navPhoneEl.innerText = displayPhone || formatDisplayEmail(m.email, 'Account');
    }
    const kpiPhoneEl = document.getElementById('kpi-phone');
    if (kpiPhoneEl) {
        if (liveWaPhone) {
            kpiPhoneEl.innerText = `${liveWaPhone} (WhatsApp)`;
        } else if (safeAcctPhone) {
            kpiPhoneEl.innerText = m.phone_verified ? `${safeAcctPhone} (Verified)` : safeAcctPhone;
        } else {
            kpiPhoneEl.innerText = 'No WhatsApp linked yet';
        }
    }
}

function renderDashboard(data) {
    document.documentElement.classList.remove('hp-boot-authed');
    pendingBootAuthNotice = null;
    const m = data.merchant;
    const sub = data.subscription;
    const cfg = data.settings || {};
    const wa = data.whatsapp_session || {};
    const isAdmin = !!data.is_admin;
    notifReadVersion = Math.max(notifReadVersion, loadNotifReadVersionFromStorage());

    if (data.solana_cluster || typeof data.is_devnet === 'boolean') {
        const waDigits = String(
            data.whatsapp_number || runtimeInfo.whatsapp_number || '2349134105732'
        ).replace(/\D/g, '') || '2349134105732';
        runtimeInfo = {
            ...runtimeInfo,
            solana_cluster: (data.solana_cluster || runtimeInfo.solana_cluster || 'devnet').toLowerCase(),
            is_devnet: typeof data.is_devnet === 'boolean' ? data.is_devnet : runtimeInfo.is_devnet,
            usdc_mint: data.usdc_mint || runtimeInfo.usdc_mint || '',
            whatsapp_number: waDigits,
            bot_phone: data.bot_phone || runtimeInfo.bot_phone || `+${waDigits}`,
        };
        updateEnvironmentBanner(runtimeInfo.solana_cluster, runtimeInfo.is_devnet);
    }

    setAuthStatusBanner('');
    closeAuthModal(false);
    const notifWrap = document.getElementById('notif-bell-wrap');
    if (notifWrap) {
        notifWrap.classList.remove('hidden');
        notifWrap.style.display = '';
    }
    const vLanding = document.getElementById('view-landing');
    const vAuth = document.getElementById('view-auth');
    const vDash = document.getElementById('view-dashboard');
    if (vLanding) vLanding.classList.add('hidden');
    if (vAuth) vAuth.classList.add('hidden');
    vDash.classList.remove('hidden');
    vDash.classList.add('flex');

    const guestBadge = document.getElementById('nav-guest-badge');
    const landingNav = document.getElementById('nav-landing-links');
    const userBadge = document.getElementById('nav-user-badge');
    if (guestBadge) {
        guestBadge.classList.add('hidden');
        guestBadge.style.display = 'none';
    }
    if (landingNav) {
        landingNav.classList.add('hidden');
        landingNav.style.display = 'none';
    }
    if (userBadge) {
        userBadge.classList.remove('hidden');
        userBadge.style.display = '';
    }
    const mobBtn = document.getElementById('btn-mobile-menu');
    if (mobBtn) mobBtn.classList.remove('hidden');

    const adminNavSec = document.getElementById('nav-admin-section');
    const adminBanner = document.getElementById('admin-overview-banner');
    if (adminNavSec) adminNavSec.classList.toggle('hidden', !isAdmin);
    if (adminBanner) adminBanner.classList.toggle('hidden', !isAdmin);

    document.getElementById('brand-title').innerText = normalizeBrandDisplayName(cfg.bot_display_name);
    document.getElementById('nav-user-name').innerText = m.name;
    document.getElementById('kpi-name').innerText = m.name;
    document.getElementById('kpi-email').innerText = formatDisplayEmail(m.email, 'Phone account');
    syncHeaderAndSidebarPhone(m, wa);

    const modeLabel = m.wallet
        ? (m.wallet_type === 'non_custodial' ? 'Option 2: Pro Wallet (Self-Custody)' : 'Option 1: Easy Wallet (Custodial)')
        : 'Easy Wallet (Pending)';
    document.getElementById('kpi-wallet-mode').innerText = modeLabel;
    document.getElementById('kpi-wallet').innerText = m.wallet || 'Not bound yet';

    const identiconHtml = buildWalletIdenticonSvg(m.wallet);
    ['overview-wallet-identicon', 'sidebar-wallet-identicon', 'wallet-identicon', 'pg-wallet-identicon'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.innerHTML = identiconHtml;
    });

    renderTreasuryBalance(data);
    renderOverviewSparkline(data);

    let routingMode = (cfg.payment_routing_mode || '').toLowerCase();
    if (!routingMode) {
        routingMode = (cfg.has_paystack_account && cfg.has_custom_paystack_key) ? 'own_paystack' : 'own_opay_manual';
    }
    const rBadge = document.getElementById('kpi-routing-badge');
    const rSub = document.getElementById('kpi-routing-sub');
    const telText = document.getElementById('telemetry-text');
    const modePrefix = runtimeInfo.is_devnet ? 'Sandbox' : 'Live';

    if (routingMode === 'own_paystack') {
        rBadge.innerHTML = '<span class="hp-dot hp-dot-accent"></span><span>Own Paystack</span>';
        rSub.innerText = 'Direct Paystack payout';
        if (telText) telText.innerText = `${modePrefix} · Instant Paystack`;
    } else if (routingMode === 'platform_paystack_t1') {
        rBadge.innerHTML = '<span class="hp-dot hp-dot-info"></span><span>Solabort T+1 Hold</span>';
        rSub.innerText = '1-day hold -> your bank';
        if (telText) telText.innerText = `${modePrefix} · 1-Day Payout`;
    } else {
        rBadge.innerHTML = '<span class="hp-dot hp-dot-warn"></span><span>Manual Bank Lock</span>';
        rSub.innerText = 'Manual transfer confirmation';
        if (telText) telText.innerText = `${modePrefix} · Manual Bank`;
    }

    updateWaUi(wa, m);

    const termsBadge = document.getElementById('kpi-terms-badge');
    const termsPill = document.getElementById('terms-status-pill');
    if (m.terms_accepted) {
        termsBadge.innerHTML = '<span class="hp-dot hp-dot-accent"></span><span>T&amp;C Accepted</span>';
        termsPill.innerText = 'Accepted';
        termsPill.className = 'mono hp-badge hp-badge-accent text-[10px]';
        document.getElementById('wallet-terms-checkbox').checked = true;
    } else {
        termsBadge.innerHTML = '<span class="hp-dot hp-dot-warn"></span><span>Accept T&amp;C</span>';
        termsPill.innerText = 'Required';
        termsPill.className = 'mono hp-badge hp-badge-warn text-[10px]';
    }

    applyTierUi(data);
    document.getElementById('kpi-toggles-summary').innerText =
        `Voice: ${cfg.enable_voice_receipts ? 'On' : 'Off'} • AI: ${cfg.enable_ai_natural_language ? 'On' : 'Off'} • OCR: ${cfg.enable_receipt_ocr ? 'On' : 'Off'}`;

    switchWalletMode(m.wallet_type === 'non_custodial' ? 'non_custodial' : 'custodial');
    const extInput = document.getElementById('input-wallet');
    if (extInput) {
        if (m.wallet_type === 'non_custodial' && m.wallet) {
            if (activePage !== 'wallet' || !extInput.value.trim()) {
                extInput.value = m.wallet;
            }
        } else if (activePage !== 'wallet') {
            extInput.value = '';
        }
    }
    renderDepositWithdrawPanel(data);

    selectedNoSubMode = routingMode === 'platform_paystack_t1' ? 'platform_paystack_t1' : 'own_opay_manual';
    switchPaystackMode(routingMode === 'own_paystack', false);
    if (routingMode !== 'own_paystack') {
        selectNoPaystackCategory(selectedNoSubMode, false);
    }

    document.getElementById('opt-voice').checked = !!cfg.enable_voice_receipts;
    document.getElementById('opt-ai').checked = cfg.enable_ai_natural_language !== false;
    document.getElementById('opt-ocr').checked = cfg.enable_receipt_ocr !== false;
    document.getElementById('opt-paystack').checked = cfg.enable_paystack_sales !== false;
    document.getElementById('opt-bounties').checked = cfg.enable_bounties !== false;
    document.getElementById('opt-p2p').checked = cfg.enable_p2p_requests !== false;
    document.getElementById('opt-self').checked = cfg.allow_self_commands !== false;
    document.getElementById('opt-drip').checked = cfg.enable_welcome_drip !== false;
    const chromeNotifEl = document.getElementById('opt-chrome-notifs');
    if (chromeNotifEl) chromeNotifEl.checked = cfg.enable_chrome_notifications !== false;
    const allChatPopupsEl = document.getElementById('opt-all-chat-popups');
    if (allChatPopupsEl) allChatPopupsEl.checked = cfg.notify_all_incoming_chats === true;
    const preferChromeSignEl = document.getElementById('opt-prefer-chrome-sign');
    if (preferChromeSignEl) preferChromeSignEl.checked = cfg.prefer_chrome_over_whatsapp_sign !== false;
    document.getElementById('opt-display-name').value = normalizeBrandDisplayName(cfg.bot_display_name);
    document.getElementById('opt-rate').value = cfg.sol_naira_rate || 93500;
    const baseUsdEl = document.getElementById('opt-base-usd-ngn');
    if (baseUsdEl) baseUsdEl.value = cfg.base_usd_ngn_rate ?? 1600;
    const profitEl = document.getElementById('opt-profit-margin');
    if (profitEl) profitEl.value = cfg.merchant_profit_margin_naira ?? 50;
    const minEl = document.getElementById('opt-min-margin');
    if (minEl) minEl.value = cfg.min_negotiation_margin_naira ?? 20;
    document.getElementById('opt-wallet-modes').value = cfg.allowed_wallet_modes || 'both';
    const gModeEl = document.getElementById('opt-greeting-mode');
    if (gModeEl) gModeEl.value = cfg.greeting_mode || 'smart_welcome';
    const ignEl = document.getElementById('opt-ignored-contacts');
    if (ignEl) ignEl.value = cfg.ignored_contacts || '';
    document.getElementById('opt-voice-id').value = cfg.elevenlabs_voice_id || 'JBFqnCBsd6RMkjVDRZzb';
    setSelectedBankValue(cfg.payout_bank_name || '');
    document.getElementById('opt-payout-acct-num').value = cfg.payout_account_number || '';
    document.getElementById('opt-payout-acct-name').value = cfg.payout_account_name || '';
    document.getElementById('badge-el-key').innerText = cfg.has_custom_elevenlabs_key ? 'Custom key saved (encrypted)' : 'Using server default';
    document.getElementById('badge-ps-key').innerText = cfg.has_custom_paystack_key ? 'Paystack key saved (encrypted)' : 'Not linked yet';
    document.getElementById('opt-el-key').value = '';
    document.getElementById('opt-ps-key').value = '';
    document.getElementById('opt-clear-el').checked = false;
    document.getElementById('opt-clear-ps').checked = false;

    markOptionsDirty(false);
    markPaystackDirty(false);
    updateLiveWhatsAppPreview();
    if (hasMerchantAccess(data)) {
        loadPaystackBanks();
    }

    populateAccountProfileForm(m);
    renderSettlementLedger(data);
    renderActivity(data.activity || {}, data.settlement_ledger || {});
    processPendingSignatures((data.activity && data.activity.pending_transactions) || [], !pendingSignSeeded);
    updateChromeNotifUi();
    registerSolabortServiceWorker();
    if (isChromeNotifGranted() && isChromeNotifEnabledInSettings()) {
        syncChromePushSubscription(false);
    }

    const prog = data.gamification || data.progression;
    if (prog) {
        renderGamification(prog);
    } else {
        apiFetch('/api/dashboard/gamification').then(r => r.ok ? r.json() : null).then(g => {
            if (g) renderGamification(g.gamification || g.progression || g);
        }).catch(() => {});
    }

    const curPath = (window.location.pathname || '/').replace(/\/+$/, '').toLowerCase() || '/';
    if (curPath === '/' || curPath === '/portal') {
        const targetEntry = PAGE_MAP[activePage] || PAGE_MAP.overview;
        try {
            history.replaceState({ page: activePage || 'overview' }, '', targetEntry.path);
        } catch (e) {}
    }
    navigatePage(activePage || 'overview', false);
    if (isAdmin) {
        loadAdminOverview(false);
        loadAdminTrialKeys();
    }
}

/* ==========================================================================
   WhatsApp QR & Status
   ========================================================================== */

function applyEngineCardsUi(_engine) {
    selectedWaEngine = 'baileys';
    const btnB = document.getElementById('btn-engine-baileys');
    const bB = document.getElementById('badge-engine-baileys');
    const hint = document.getElementById('wa-engine-hint');
    if (btnB) {
        btnB.classList.add('hp-engine-card-active');
    }
    if (bB) bB.classList.remove('hidden');
    if (hint) {
        hint.innerText = 'Solabort Cloud Bridge · Preserves unread phone notifications';
    }
}

function selectRegEngine(_engine) {
    selectedRegEngine = 'baileys';
}

function detectMobileWaTabDefault() {
    const narrow = typeof window !== 'undefined' && window.innerWidth < 768;
    const mobileUa = typeof navigator !== 'undefined' && /Android|webOS|iPhone|iPad|iPod|BlackBerry|IEMobile|Opera Mini/i.test(navigator.userAgent || '');
    return (narrow || mobileUa) ? 'mobile' : 'desktop';
}

function switchWaPairingTab(tab, userTriggered = true) {
    const clean = tab === 'mobile' ? 'mobile' : 'desktop';
    if (userTriggered) waTabUserPinned = true;
    activeWaPairingTab = clean;

    const btnMob = document.getElementById('btn-wa-tab-mobile');
    const btnDesk = document.getElementById('btn-wa-tab-desktop');
    const pMob = document.getElementById('wa-panel-mobile');
    const pDesk = document.getElementById('wa-panel-desktop');

    if (btnMob) {
        btnMob.classList.toggle('hp-wa-tab-active', clean === 'mobile');
        btnMob.setAttribute('aria-selected', clean === 'mobile' ? 'true' : 'false');
    }
    if (btnDesk) {
        btnDesk.classList.toggle('hp-wa-tab-active', clean === 'desktop');
        btnDesk.setAttribute('aria-selected', clean === 'desktop' ? 'true' : 'false');
    }
    if (pMob) pMob.classList.toggle('hidden', clean !== 'mobile');
    if (pDesk) pDesk.classList.toggle('hidden', clean !== 'desktop');
}

function initWaPairingTabAutoDetect() {
    switchWaPairingTab(detectMobileWaTabDefault(), false);
    if (typeof window !== 'undefined' && !window.__solabortWaResizeBound) {
        window.__solabortWaResizeBound = true;
        window.addEventListener('resize', () => {
            if (!waTabUserPinned) {
                switchWaPairingTab(detectMobileWaTabDefault(), false);
            }
        });
    }
}

let waPairPhoneUserTouched = false;
let waPairPhonePrefilledForMerchantId = null;

function onWaPairPhoneInput() {
    waPairPhoneUserTouched = true;
    const pairErrEl = document.getElementById('wa-pair-error');
    if (pairErrEl) {
        pairErrEl.innerText = '';
        pairErrEl.classList.add('hidden');
    }
}

function getComposedWaPairPhone() {
    const ccEl = document.getElementById('wa-pair-country-code');
    const pairInput = document.getElementById('wa-pair-phone');
    const cc = ccEl ? ccEl.value : '+234';
    const typed = pairInput ? pairInput.value.trim() : '';
    if (waPairPhoneUserTouched) {
        if (!typed) return '';
        const composed = composePhoneWithCountryCode(typed, cc);
        return composed ? composed.replace(/\D/g, '') : '';
    }
    const rawMerchantPhone = (currentDash && currentDash.merchant && currentDash.merchant.phone) || '';
    const safeMerchantPhone = isPlaceholderPhone(rawMerchantPhone) ? '' : rawMerchantPhone;
    const raw = typed || safeMerchantPhone;
    if (!raw) return '';
    const composed = composePhoneWithCountryCode(raw, cc);
    return composed ? composed.replace(/\D/g, '') : '';
}

function prefillWaPairPhoneInput(rawPhone, merchantId = null) {
    const pairInput = document.getElementById('wa-pair-phone');
    const ccEl = document.getElementById('wa-pair-country-code');
    if (!pairInput) return;
    const mid = merchantId != null
        ? String(merchantId)
        : String((currentDash && currentDash.merchant && currentDash.merchant.id) || '');
    // Only prefill once per logged-in merchant, and never overwrite while focused or after user edits/clears it.
    if (waPairPhoneUserTouched) return;
    if (document.activeElement === pairInput || (ccEl && document.activeElement === ccEl)) return;
    if (pairInput.value.trim()) return;
    if (mid && waPairPhonePrefilledForMerchantId === mid) return;
    const clean = String(rawPhone || '').trim();
    if (!clean || isPlaceholderPhone(clean)) return;
    const digits = clean.replace(/\D/g, '');
    if (!digits) return;
    if (mid) waPairPhonePrefilledForMerchantId = mid;
    if (ccEl) {
        const opts = Array.from(ccEl.options || []).map(o => o.value.replace(/\D/g, '')).sort((a, b) => b.length - a.length);
        const matched = opts.find(code => code && digits.startsWith(code) && digits.length >= code.length + 7);
        if (matched) {
            ccEl.value = `+${matched}`;
            pairInput.value = digits.slice(matched.length);
            return;
        }
    }
    pairInput.value = clean.startsWith('+') ? clean : digits;
}

async function copyWaPairingCode() {
    const valEl = document.getElementById('wa-pairing-code-val');
    const code = valEl ? valEl.innerText.trim() : '';
    const rawCode = code.replace(/[^A-Za-z0-9]/g, '');
    if (!rawCode || code === '----' || code.toLowerCase().includes('generat')) {
        showToast('Generate a pairing code first.', true);
        return;
    }
    try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(rawCode);
        }
        showToast(`Copied pairing code: ${code}`);
    } catch (e) {
        showToast(`Pairing code: ${code}`, 'info');
    }
}

function updateWaUi(wa, merchant) {
    const st = String(wa.status || 'STOPPED').toUpperCase();
    const badge = document.getElementById('kpi-wa-badge');
    const dot = document.getElementById('menu-wa-dot');
    const activeEng = 'baileys';
    applyEngineCardsUi(activeEng);

    if (currentDash && !hasMerchantAccess(currentDash)) {
        if (badge) badge.innerHTML = '<span class="hp-dot hp-dot-muted"></span><span>Merchant only</span>';
        if (dot) dot.className = 'hp-dot hp-dot-muted';
        const msgEl = document.getElementById('kpi-wa-msg');
        if (msgEl) msgEl.innerText = 'Requires a merchant license';
        return;
    }

    const isLive = Boolean(wa.connected) && (st === 'ONLINE' || st === 'CONNECTED');
    const isReconnecting = !isLive && st === 'RECONNECTING';

    if (isLive || wa.pairing_code || wa.pairing_error || ['STOPPED', 'DISCONNECTED', 'OFFLINE'].includes(st)) {
        waPairRequestPending = false;
    }

    const wasPending = ['STARTING', 'NEEDS_QR', 'RECONNECTING'].includes(prevWaPairingStatus) && !prevWaConnected;
    const connBanner = document.getElementById('wa-connected-banner');
    if (wasPending && isLive) {
        if (connBanner) connBanner.classList.remove('hidden');
        showToast('WhatsApp connected!');
    } else if (!isLive && connBanner) {
        connBanner.classList.add('hidden');
    }
    prevWaPairingStatus = st;
    prevWaConnected = isLive;

    if (isLive) {
        badge.innerHTML = `<span class="hp-dot hp-dot-accent"></span><span>CONNECTED</span>`;
        if (dot) dot.className = 'hp-dot hp-dot-accent';
    } else if (isReconnecting || st === 'NEEDS_QR' || st === 'STARTING') {
        badge.innerHTML = `<span class="hp-dot hp-dot-warn"></span><span>${escapeHtml(st)}</span>`;
        if (dot) dot.className = 'hp-dot hp-dot-warn';
    } else {
        badge.innerHTML = `<span class="hp-dot hp-dot-muted"></span><span>${escapeHtml(st)}</span>`;
        if (dot) dot.className = 'hp-dot hp-dot-muted';
    }

    if (isLive) {
        document.getElementById('kpi-wa-msg').innerText = wa.verified_live
            ? 'CONNECTED - Verified live'
            : 'Online - WhatsApp Live';
    } else if (isReconnecting) {
        document.getElementById('kpi-wa-msg').innerText = 'Reconnecting WhatsApp socket...';
    } else if (st === 'NEEDS_QR') {
        document.getElementById('kpi-wa-msg').innerText = wa.pairing_code ? '8-digit code ready' : 'QR ready to scan';
    } else if (st === 'STARTING') {
        document.getElementById('kpi-wa-msg').innerText = waPairRequestPending ? 'Generating 8-digit code...' : 'Starting worker...';
    } else if (st === 'DISCONNECTED') {
        document.getElementById('kpi-wa-msg').innerText = 'Disconnected';
    } else {
        document.getElementById('kpi-wa-msg').innerText = 'Worker stopped';
    }
    const engLabel = 'WhatsApp Live';
    document.getElementById('wa-session-key').innerText = `session: ${wa.session_key || 'merchant_' + merchant.id} · ${engLabel}`;
    document.getElementById('wa-bound-name').innerText = merchant.name || '---';
    document.getElementById('wa-bound-email').innerText = formatDisplayEmail(merchant.email, '---');
    const rawAcctPhone = String(merchant.phone || '');
    const acctPhoneLabel = isPlaceholderPhone(rawAcctPhone)
        ? 'Not bound yet'
        : (rawAcctPhone || '---');
    document.getElementById('wa-bound-phone').innerText = acctPhoneLabel;

    const connPhoneEl = document.getElementById('wa-connected-phone');
    const liveBotPhone = String(wa.connected_phone || wa.bot_phone || '').trim();
    if (connPhoneEl) {
        connPhoneEl.innerText = liveBotPhone || 'Not scanned yet';
    }
    syncHeaderAndSidebarPhone(merchant, wa);

    prefillWaPairPhoneInput(rawAcctPhone, merchant.id);

    const waWalletEl = document.getElementById('wa-bound-wallet');
    if (waWalletEl) {
        waWalletEl.innerText = merchant.wallet
            ? `${shortWalletAddr(merchant.wallet)} (${merchant.wallet_type === 'custodial' ? 'Easy Wallet' : 'Pro Wallet'})`
            : 'Bind a wallet in Wallet & Custody first';
        waWalletEl.title = merchant.wallet || '';
    }
    const statusLabel = wa.connection_label || (isLive ? 'CONNECTED' : st);
    const safeWaMsg = String(wa.message || 'Ready').replace(/\b(baileys|selenium)\b/gi, 'WhatsApp bridge');
    document.getElementById('wa-live-status-text').innerText = `Status: ${statusLabel} · ${safeWaMsg}`;

    const pairErrEl = document.getElementById('wa-pair-error');
    if (pairErrEl) {
        if (wa.pairing_error && !isLive) {
            pairErrEl.innerText = wa.pairing_error;
            pairErrEl.classList.remove('hidden');
        } else if (!waPairRequestPending) {
            pairErrEl.innerText = '';
            pairErrEl.classList.add('hidden');
        }
    }

    const pairBox = document.getElementById('wa-pairing-code-box');
    const pairVal = document.getElementById('wa-pairing-code-val');
    const pairCopyBtn = document.getElementById('btn-copy-wa-pair-code');
    const pairHint = document.getElementById('wa-pairing-code-hint');
    if (pairBox && pairVal) {
        if (wa.pairing_code && !isLive) {
            pairVal.innerText = wa.pairing_code;
            if (pairCopyBtn) pairCopyBtn.disabled = false;
            if (pairHint) pairHint.innerText = 'Enter this code in WhatsApp -> Linked Devices -> Link with phone number instead.';
            pairBox.classList.remove('hidden');
        } else if (waPairRequestPending && !isLive && (st === 'STARTING' || st === 'NEEDS_QR' || st === 'RECONNECTING')) {
            pairVal.innerText = 'Generating...';
            if (pairCopyBtn) pairCopyBtn.disabled = true;
            if (pairHint) pairHint.innerText = 'Connecting to WhatsApp and confirming your 8-digit code (usually 2-5 seconds)...';
            pairBox.classList.remove('hidden');
        } else {
            pairVal.innerText = '----';
            if (pairCopyBtn) pairCopyBtn.disabled = true;
            pairBox.classList.add('hidden');
        }
    }

    const isRunning = !!wa.running || st === 'STARTING' || st === 'NEEDS_QR' || isReconnecting || isLive;
    const isPaired = isLive || !!wa.connected_at;

    const btnStart = document.getElementById('btn-wa-start');
    const btnPair = document.getElementById('btn-wa-pair-code');
    const btnStop = document.getElementById('btn-wa-stop');
    const btnUnlink = document.getElementById('btn-wa-unlink');
    const setupSteps = document.getElementById('wa-setup-steps');
    const onlineGuide = document.getElementById('wa-online-guide');

    if (btnStart) {
        btnStart.classList.toggle('hidden', isRunning);
        btnStart.innerText = isPaired ? 'Resume Session' : 'Launch & Generate QR';
    }
    if (btnPair) {
        btnPair.disabled = isLive;
        btnPair.innerText = wa.pairing_code && !isLive ? 'Get New 8-Digit Code' : 'Get 8-Digit Code';
    }
    if (btnStop) btnStop.classList.toggle('hidden', !isRunning);
    if (btnUnlink) btnUnlink.classList.toggle('hidden', st === 'DISCONNECTED' && !isPaired);
    if (setupSteps) setupSteps.classList.toggle('hidden', isLive);
    if (onlineGuide) onlineGuide.classList.toggle('hidden', !isLive);

    renderQrBox(wa);
}

async function renderQrBox(wa) {
    const qrBox = document.getElementById('qr-box');
    const qrFrame = document.getElementById('wa-qr-frame');
    if (!qrBox) return;
    const st = String(wa.status || '').toUpperCase();
    if (wa.connected && (st === 'ONLINE' || st === 'CONNECTED')) {
        qrBox.dataset.qrKey = '';
        qrBox.classList.remove('hp-qr-live');
        if (qrFrame) qrFrame.classList.remove('hp-qr-frame-live');
        const subText = wa.verified_live ? 'CONNECTED - Verified live' : 'WhatsApp Connected';
        qrBox.innerHTML = `<span class="mono text-xs font-bold hp-accent-text">CONNECTED</span><span class="mt-1 text-xs font-semibold hp-text text-center px-2">${escapeHtml(subText)}</span>`;
        return;
    }
    const qrPayload = wa.qr_data || wa.qr_text || '';
    if ((wa.engine || '').toLowerCase() === 'baileys' && qrPayload) {
        const key = `ref:${qrPayload}`;
        if (qrFrame) qrFrame.classList.add('hp-qr-frame-live');
        if (qrBox.dataset.qrKey === key && qrBox.querySelector('img')) return;
        qrBox.dataset.qrKey = key;
        qrBox.classList.add('hp-qr-live');
        qrBox.innerHTML = `<img id="wa-qr-img" src="/api/qr-svg?data=${encodeURIComponent(qrPayload)}&ec_level=L&size=320" alt="WhatsApp QR Code" class="h-full w-full rounded object-contain" />`;
        return;
    }
    if (wa.qr_available) {
        const stamp = wa.qr_mtime || Date.now();
        const key = `png:${stamp}`;
        if (qrFrame) qrFrame.classList.add('hp-qr-frame-live');
        if (wa.qr_mtime && qrBox.dataset.qrKey === key && qrBox.querySelector('img')) return;
        try {
            const qrRes = await apiFetch(`/api/dashboard/whatsapp/qr?t=${encodeURIComponent(stamp)}`);
            if (qrRes.ok) {
                const blob = await qrRes.blob();
                if (lastQrUrl) URL.revokeObjectURL(lastQrUrl);
                lastQrUrl = URL.createObjectURL(blob);
                qrBox.dataset.qrKey = key;
                qrBox.classList.add('hp-qr-live');
                qrBox.innerHTML = `<img id="wa-qr-img" src="${lastQrUrl}" alt="WhatsApp QR Code" class="h-full w-full rounded object-contain" />`;
                return;
            }
        } catch (e) {}
    }
    if (qrPayload) {
        const key = `ref:${qrPayload}`;
        if (qrFrame) qrFrame.classList.add('hp-qr-frame-live');
        if (qrBox.dataset.qrKey === key && qrBox.querySelector('img')) return;
        qrBox.dataset.qrKey = key;
        qrBox.classList.add('hp-qr-live');
        qrBox.innerHTML = `<img id="wa-qr-img" src="/api/qr-svg?data=${encodeURIComponent(qrPayload)}&ec_level=L&size=320" alt="WhatsApp QR Code" class="h-full w-full rounded object-contain" />`;
        return;
    }
    qrBox.dataset.qrKey = '';
    qrBox.classList.remove('hp-qr-live');
    if (qrFrame) qrFrame.classList.remove('hp-qr-frame-live');
    if (st === 'RECONNECTING') {
        qrBox.innerHTML = `<span class="mono text-xs font-bold hp-warn-text">RECONNECTING</span><span class="mt-1 text-xs hp-text-muted text-center px-2">Restoring socket...</span>`;
    } else if (wa.running || st === 'STARTING') {
        qrBox.innerHTML = `<span class="mono text-xs font-bold hp-warn-text">STARTING</span><span class="mt-1 text-xs hp-text-muted">Generating QR...</span>`;
    } else if (st === 'DISCONNECTED') {
        qrBox.innerHTML = `<span class="mono text-xs font-bold hp-text">DISCONNECTED</span><span class="mt-1 text-xs hp-text-muted">Click Launch to pair</span>`;
    } else {
        qrBox.innerHTML = `<span class="mono text-xs font-bold hp-text">IDLE</span><span class="mt-1 text-xs hp-text-muted">Session Stopped</span>`;
    }
}

/* ==========================================================================
   T+1 Settlement Ledger, Activity & CSV Export
   ========================================================================== */

function formatSettlementStatusBadge(st) {
    const clean = (st || 'NOT_APPLICABLE').toUpperCase();
    if (clean === 'SETTLED') return '<span class="mono hp-badge hp-badge-accent text-[10px]">SETTLED</span>';
    if (clean === 'HELD_T1') return '<span class="mono hp-badge hp-badge-info text-[10px]">HELD_T1</span>';
    if (clean === 'PENDING_BUYER') return '<span class="mono hp-badge hp-badge-warn text-[10px]">PENDING_BUYER</span>';
    return `<span class="mono hp-badge text-[10px]">${escapeHtml(clean)}</span>`;
}

function renderSettlementLedger(data) {
    const container = document.getElementById('t1-payout-tracker');
    if (!container) return;

    const ledger = (data && data.settlement_ledger) || {};
    const sum = ledger.summary || {};
    const t1Orders = Array.isArray(ledger.t1_orders) ? ledger.t1_orders : [];

    const pendingNaira = Number(sum.pending_t1_naira || 0);
    const pendingCount = Number(sum.pending_t1_count || 0);
    const settledNaira = Number(sum.settled_t1_naira || 0);
    const settledCount = Number(sum.settled_t1_count || 0);
    const directNaira = Number(sum.direct_paystack_naira || 0);

    const rowsHtml = t1Orders.length
        ? t1Orders.map(o => `
            <tr>
                <td class="mono font-semibold hp-text">${escapeHtml(o.reference)}</td>
                <td class="mono">${Number(o.amount_sol || 0).toFixed(4)} SOL<div class="text-[10px] hp-text-muted">&#8358;${Number(o.amount_naira || 0).toLocaleString()}</div></td>
                <td>${escapeHtml(o.status || 'PENDING')}</td>
                <td>${formatSettlementStatusBadge(o.settlement_status)}</td>
                <td class="mono text-[11px] hp-text-muted">${escapeHtml((o.settled_at || o.settlement_due_at || o.created_at || '').slice(0, 16).replace('T', ' ')) || '-'}</td>
                <td class="mono text-[11px]">${o.payout_reference ? escapeHtml(o.payout_reference) : '<span class="hp-text-muted">Awaiting payout</span>'}</td>
            </tr>
        `).join('')
        : '<tr><td colspan="6" class="text-center py-4 hp-text-muted">No T+1 platform Paystack orders recorded yet.</td></tr>';

    container.innerHTML = `
        <div class="flex flex-wrap items-center justify-between gap-2">
            <div>
                <h3 class="text-sm font-semibold hp-text">T+1 Payout Tracker</h3>
                <p class="text-[11px] hp-text-muted">Tracks Naira held during the 1-day Paystack window and completed payouts to your bank.</p>
            </div>
        </div>
        <div class="grid grid-cols-1 gap-3 sm:grid-cols-3 text-xs">
            <div class="hp-subcard p-4">
                <div class="text-[11px] font-medium hp-text-muted">Pending T+1 Naira</div>
                <div class="mono mt-1 text-xl font-bold tabular-nums hp-info-text">&#8358;${pendingNaira.toLocaleString()}</div>
                <div class="mt-0.5 text-[11px] hp-text-muted">${pendingCount} held order(s)</div>
            </div>
            <div class="hp-subcard p-4">
                <div class="text-[11px] font-medium hp-text-muted">Settled T+1 Naira</div>
                <div class="mono mt-1 text-xl font-bold tabular-nums hp-accent-text">&#8358;${settledNaira.toLocaleString()}</div>
                <div class="mt-0.5 text-[11px] hp-text-muted">${settledCount} settled payout(s)</div>
            </div>
            <div class="hp-subcard p-4">
                <div class="text-[11px] font-medium hp-text-muted">Direct Paystack Volume</div>
                <div class="mono mt-1 text-xl font-bold tabular-nums hp-text">&#8358;${directNaira.toLocaleString()}</div>
                <div class="mt-0.5 text-[11px] hp-text-muted">Settled straight to your key</div>
            </div>
        </div>
        <div class="overflow-x-auto rounded-lg border hp-divider">
            <table class="hp-table">
                <thead>
                    <tr>
                        <th>Reference</th>
                        <th>Amount</th>
                        <th>Order</th>
                        <th>Payout Status</th>
                        <th>Due / Settled</th>
                        <th>Payout Ref</th>
                    </tr>
                </thead>
                <tbody>${rowsHtml}</tbody>
            </table>
        </div>
    `;
}

function shortWalletAddr(addr) {
    const s = String(addr || '').trim();
    if (!s) return '(none)';
    return s.length > 16 ? `${s.slice(0, 6)}...${s.slice(-4)}` : s;
}

function buildSolanaExplorerUrl(kind, value) {
    const clean = String(value || '').trim();
    if (!clean) return 'https://explorer.solana.com';
    const clusterSuffix = runtimeInfo.is_devnet ? '?cluster=devnet' : '';
    return `https://explorer.solana.com/${kind}/${encodeURIComponent(clean)}${clusterSuffix}`;
}

function formatActivityActionLink(href, label, external = false) {
    const attrs = external ? ' target="_blank" rel="noreferrer"' : '';
    return `<a href="${escapeHtml(href)}"${attrs} class="hp-tx-link text-[11px] shrink-0">${label}</a>`;
}

function renderActivity(act, ledger = {}) {
    const histEl = document.getElementById('wallet-history-list');
    const changes = act.wallet_changes || [];
    if (histEl) {
        if (!changes.length) {
            histEl.innerHTML = '<div class="hp-text-muted">No wallet changes recorded yet.</div>';
        } else {
            histEl.innerHTML = changes.map(c => {
                const modeLabel = c.new_wallet_type === 'non_custodial' ? 'Pro Wallet' : 'Easy Wallet';
                const tsLabel = (c.changed_at || '').slice(0, 16).replace('T', ' ') || 'Recent';
                return `<div class="hp-subcard flex flex-wrap items-center justify-between gap-2 p-3">
                    <div class="min-w-0 break-all"><span class="mono hp-text-muted" title="${escapeHtml(c.old_wallet || '')}">${escapeHtml(shortWalletAddr(c.old_wallet))}</span> &rarr; <span class="mono hp-accent-text" title="${escapeHtml(c.new_wallet || '')}">${escapeHtml(shortWalletAddr(c.new_wallet))}</span> <span class="text-[11px] hp-text-muted whitespace-nowrap">(${escapeHtml(modeLabel)})</span></div>
                    <div class="mono text-[11px] hp-text-muted shrink-0">${escapeHtml(tsLabel)}</div>
                </div>`;
            }).join('');
        }
    }

    const txs = act.pending_transactions || [];
    const orders = act.orders || [];
    const transfers = act.token_transfers || [];

    const orderMap = new Map();
    orders.forEach(o => { if (o && o.reference) orderMap.set(o.reference, o); });
    const ledgerOrders = Array.isArray(ledger.all_orders) ? ledger.all_orders : [];
    ledgerOrders.forEach(o => { if (o && o.reference && !orderMap.has(o.reference)) orderMap.set(o.reference, o); });
    latestOrdersForExport = Array.from(orderMap.values());

    const parts = [];
    txs.forEach(t => {
        const sig = (t.confirmed_tx_sig || '').trim();
        const rightLink = sig
            ? formatActivityActionLink(buildSolanaExplorerUrl('tx', sig), 'Explorer &nearr;', true)
            : `<a href="/sign/${encodeURIComponent(t.id)}" target="_blank" rel="noreferrer" class="hp-tx-link text-[11px] shrink-0">Open Signer &rarr;</a>`;
        parts.push(
            `<div class="hp-subcard flex flex-wrap items-center justify-between gap-2 p-3">
                <div class="min-w-0 break-words"><span class="mono font-bold hp-text">${escapeHtml(t.id)}</span> &bull; ${escapeHtml(t.tx_type)} &bull; <strong>${t.amount_sol} SOL</strong> &bull; <span class="hp-accent-text">${escapeHtml(t.status)}</span></div>
                ${rightLink}
            </div>`
        );
    });

    latestOrdersForExport.forEach(o => {
        const settleTag = o.routing_mode === 'platform_paystack_t1'
            ? ` &bull; ${formatSettlementStatusBadge(o.settlement_status)}`
            : '';
        const sig = (o.solana_tx_sig || '').trim();
        const sigLink = sig ? formatActivityActionLink(buildSolanaExplorerUrl('tx', sig), 'Explorer &nearr;', true) : '';
        parts.push(
            `<div class="hp-subcard flex flex-wrap items-center justify-between gap-2 p-3">
                <div class="min-w-0 break-words"><span class="mono font-semibold hp-text">${escapeHtml(o.reference)}</span> &bull; <strong>${o.amount_sol} SOL</strong> (&#8358;${Number(o.amount_naira || 0).toLocaleString()})${settleTag}</div>
                <div class="flex items-center gap-2 shrink-0">${sigLink}<span class="mono hp-badge hp-badge-accent text-[11px]">${escapeHtml(o.status)}</span></div>
            </div>`
        );
    });

    transfers.forEach(tr => {
        const tok = (tr.token || 'SOL').toUpperCase();
        const badgeCls = tok === 'USDC' ? 'hp-badge-info' : 'hp-badge-accent';
        const sig = (tr.tx_signature || '').trim();
        const sigLink = sig ? formatActivityActionLink(buildSolanaExplorerUrl('tx', sig), 'Explorer &nearr;', true) : '';
        parts.push(
            `<div class="hp-subcard flex flex-wrap items-center justify-between gap-2 p-3">
                <div class="min-w-0 break-words"><span class="mono hp-badge ${badgeCls} text-[10px]">${escapeHtml(tok)}</span> <span class="mono font-semibold hp-text">${escapeHtml(tr.amount)}</span> &bull; <span class="hp-text-muted">${escapeHtml(tr.sender_phone || '')} &rarr; ${escapeHtml(tr.recipient_phone || tr.recipient_address || 'External')}</span></div>
                <div class="flex items-center gap-2 shrink-0">${sigLink}<span class="mono text-[11px] hp-accent-text">${escapeHtml((tr.status || '').toUpperCase())}</span></div>
            </div>`
        );
    });

    const actEl = document.getElementById('activity-list');
    if (actEl) {
        actEl.innerHTML = parts.length
            ? parts.join('')
            : '<div class="hp-text-muted">No pending signatures, orders, or token transfers yet.</div>';
    }

    const thEl = document.getElementById('transfers-history-list');
    if (thEl) {
        if (parts.length) {
            thEl.innerHTML = parts.slice(0, 12).join('');
        } else {
            const w = (currentDash && currentDash.merchant && currentDash.merchant.wallet) || '';
            const wHref = w ? buildSolanaExplorerUrl('address', w) : 'https://explorer.solana.com';
            thEl.innerHTML = `<div class="hp-subcard flex flex-wrap items-center justify-between gap-2 p-3">
                <span class="hp-text-muted">No recent deposits, withdrawals, or orders recorded yet.</span>
                <a href="${escapeHtml(wHref)}" target="_blank" rel="noreferrer" class="hp-tx-link text-[11px]">Check on Solana Explorer &nearr;</a>
            </div>`;
        }
    }
}

function csvCell(val) {
    const s = String(val === null || val === undefined ? '' : val);
    if (/[",\r\n]/.test(s)) {
        return `"${s.replace(/"/g, '""')}"`;
    }
    return s;
}

function exportOrdersCsv() {
    if (!latestOrdersForExport.length) {
        showToast('No orders available to export yet.', true);
        return;
    }
    const headers = [
        'reference',
        'buyer_handle',
        'amount_sol',
        'amount_naira',
        'status',
        'routing_mode',
        'settlement_status',
        'settlement_due_at',
        'settled_at',
        'payout_reference',
        'solana_tx_sig',
        'created_at',
        'completed_at',
    ];
    const lines = [headers.join(',')];
    latestOrdersForExport.forEach(o => {
        lines.push(headers.map(h => csvCell(o[h])).join(','));
    });
    const blob = new Blob([lines.join('\r\n')], { type: 'text/csv;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    const dateStamp = new Date().toISOString().slice(0, 10);
    a.href = url;
    a.download = `solabort-orders-${dateStamp}.csv`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast(`Exported ${latestOrdersForExport.length} order(s) to CSV.`);
}

/* ==========================================================================
   Account Auth Actions
   ========================================================================== */

async function handleRegister() {
    const btn = document.getElementById('btn-register');
    return withButtonBusy(btn, async () => {
        const name = (document.getElementById('reg-name') ? document.getElementById('reg-name').value : '').trim();
        const email = (document.getElementById('reg-email') ? document.getElementById('reg-email').value : '').trim().toLowerCase();
        const rawPhone = (document.getElementById('reg-phone') ? document.getElementById('reg-phone').value : '').trim();
        const phone = rawPhone ? getComposedRegPhone() : '';
        const password = document.getElementById('reg-password') ? document.getElementById('reg-password').value : '';
        const confirmPassword = document.getElementById('reg-password-confirm') ? document.getElementById('reg-password-confirm').value : password;
        const terms = document.getElementById('reg-terms') ? document.getElementById('reg-terms').checked : false;
        const err = document.getElementById('err-register');

        setAuthStatusBanner('');
        if (!name || !password || (!email && !rawPhone)) {
            err.innerText = 'Full Name, Email or Phone Number, and Password are required.';
            err.classList.remove('hidden');
            return;
        }
        if (email && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) {
            err.innerText = 'Enter a valid email address (e.g. you@example.com).';
            err.classList.remove('hidden');
            return;
        }
        if (rawPhone && (!phone || phone.replace(/\D/g, '').length < 10)) {
            err.innerText = 'Enter a valid phone number (e.g. 8142397718) or leave Phone blank to sign up with email.';
            err.classList.remove('hidden');
            return;
        }
        if (password !== confirmPassword) {
            err.innerText = 'Passwords do not match. Re-enter both fields identically.';
            err.classList.remove('hidden');
            return;
        }
        if (!terms) {
            err.innerText = 'Please check the box to accept the Terms & Conditions.';
            err.classList.remove('hidden');
            return;
        }
        err.classList.add('hidden');

        try {
            const otpTok = (phone && verifiedPhoneToken && verifiedPhoneKey === phone) ? verifiedPhoneToken : '';
            const res = await fetch('/api/auth/register', {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    name,
                    email,
                    phone,
                    password,
                    wallet_type: 'custodial',
                    whatsapp_engine: selectedRegEngine,
                    terms_accepted: true,
                    phone_verification_token: otpTok,
                }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Registration failed.');
            authToken = data.token || '';
            if (authToken) localStorage.setItem('hivepay_session_token', authToken);
            document.getElementById('reg-password').value = '';
            if (document.getElementById('reg-password-confirm')) document.getElementById('reg-password-confirm').value = '';
            const targetPage = (pendingPostAuthPage && PAGE_MAP[pendingPostAuthPage]) ? pendingPostAuthPage : 'overview';
            pendingPostAuthPage = '';
            activePage = targetPage;
            await refreshDashboard();
            navigatePage(targetPage, true);
            showToast('Account created! Link your WhatsApp number whenever you are ready.');
            maybeOpenNotifOnboardModal();
        } catch (e) {
            err.innerText = e.message;
            err.classList.remove('hidden');
        }
    });
}

async function handleLogin() {
    const btn = document.getElementById('btn-login');
    return withButtonBusy(btn, async () => {
        const identifier = getComposedLoginIdentifier();
        const password = document.getElementById('login-password') ? document.getElementById('login-password').value : '';
        const err = document.getElementById('err-login');
        setAuthStatusBanner('');
        if (!identifier || !password) {
            err.innerText = loginInputMode === 'email'
                ? 'Enter your email address and password.'
                : 'Enter your phone number and password.';
            err.classList.remove('hidden');
            return;
        }
        if (loginInputMode === 'email' && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(identifier)) {
            err.innerText = 'Enter a valid email address (e.g. you@example.com).';
            err.classList.remove('hidden');
            return;
        }
        err.classList.add('hidden');

        try {
            const res = await fetch('/api/auth/login', {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ identifier, password }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Sign in failed.');
            authToken = data.token || '';
            if (authToken) localStorage.setItem('hivepay_session_token', authToken);
            document.getElementById('login-password').value = '';
            const targetPage = (pendingPostAuthPage && PAGE_MAP[pendingPostAuthPage]) ? pendingPostAuthPage : resolvePageFromPath();
            pendingPostAuthPage = '';
            activePage = targetPage;
            await refreshDashboard();
            if (targetPage !== 'overview') navigatePage(targetPage, true);
            showToast('Signed in cleanly to your isolated workspace.');
        } catch (e) {
            err.innerText = e.message;
            err.classList.remove('hidden');
        }
    });
}

async function logoutMerchant() {
    try { await apiFetch('/api/auth/logout', { method: 'POST' }); } catch (e) {}
    authToken = '';
    currentDash = null;
    waReverifyHold = null;
    waPairPhoneUserTouched = false;
    waPairPhonePrefilledForMerchantId = null;
    const waPairEl = document.getElementById('wa-pair-phone');
    if (waPairEl) waPairEl.value = '';
    localStorage.removeItem('hivepay_session_token');
    const loginPw = document.getElementById('login-password');
    if (loginPw) loginPw.value = '';
    try { history.replaceState({}, '', '/dashboard'); } catch (e) {}
    showLoggedOut('Signed out safely. Your session token was revoked. Sign back in anytime.', {
        isError: false,
        openModal: true,
        tab: 'login',
    });
    switchAuthTab('login');
}

/* ==========================================================================
   Wallet Mode & Custody Binding
   ========================================================================== */

function switchWalletMode(mode) {
    selectedWalletType = mode === 'custodial' ? 'custodial' : 'non_custodial';
    const btnCust = document.getElementById('btn-mode-custodial');
    const btnExt = document.getElementById('btn-mode-non-custodial');
    const pCust = document.getElementById('panel-wallet-custodial');
    const pExt = document.getElementById('panel-wallet-non-custodial');
    if (!btnCust || !btnExt || !pCust || !pExt) return;

    if (selectedWalletType === 'custodial') {
        btnCust.className = 'btn-snap hp-option-card-active p-4 text-left';
        btnExt.className = 'btn-snap hp-option-card p-4 text-left';
        pCust.classList.remove('hidden');
        pExt.classList.add('hidden');
    } else {
        btnCust.className = 'btn-snap hp-option-card p-4 text-left';
        btnExt.className = 'btn-snap hp-option-card-active p-4 text-left';
        pCust.classList.add('hidden');
        pExt.classList.remove('hidden');
    }
}

async function saveDashboardWallet(skipConfirm = false) {
    const termsChecked = document.getElementById('wallet-terms-checkbox').checked;
    if (!termsChecked) {
        showToast('Please read and accept the Terms & Conditions checkbox before binding a wallet.', true);
        return;
    }
    const regenChecked = selectedWalletType === 'custodial' && document.getElementById('chk-regenerate-custodial').checked;
    const extAddr = selectedWalletType === 'non_custodial' ? document.getElementById('input-wallet').value.trim() : '';

    if (selectedWalletType === 'non_custodial' && !extAddr) {
        showToast('Please paste your public Solana address (or choose Option 1 Easy Wallet).', true);
        return;
    }

    if (regenChecked && !skipConfirm) {
        openConfirmModal({
            title: 'Generate Brand-New Custodial Keypair?',
            body: 'This will replace your current Easy Wallet address. Make sure any funds on your existing wallet have been withdrawn or swept first.',
            confirmLabel: 'Generate New Keypair',
            danger: true,
            onConfirm: () => saveDashboardWallet(true),
        });
        return;
    }

    const btn = document.getElementById('btn-save-wallet');
    return withButtonBusy(btn, async () => {
        const payload = {
            wallet_type: selectedWalletType,
            solana_wallet: extAddr,
            regenerate: regenChecked,
            terms_accepted: true,
        };
        try {
            const res = await apiFetch('/api/dashboard/wallet', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Wallet update failed.');
            const extInput = document.getElementById('input-wallet');
            if (extInput) {
                extInput.value = data.wallet_type === 'non_custodial' ? (data.pubkey || extAddr) : '';
            }
            document.getElementById('chk-regenerate-custodial').checked = false;
            await refreshDashboard();
            showToast(`Bound ${data.wallet_type} wallet cleanly: ${data.pubkey}`);
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

/* ==========================================================================
   Settings Save (Paystack & Bot Options)
   ========================================================================== */

async function saveDashboardSettings(triggerBtn = null) {
    const btn = triggerBtn
        || document.getElementById(activePage === 'paystack' ? 'btn-save-paystack' : 'btn-save-options')
        || document.getElementById('btn-save-options');
    const isPaystackPane = (triggerBtn && triggerBtn.id === 'btn-save-paystack')
        || (triggerBtn && triggerBtn.closest && !!triggerBtn.closest('#dpane-paystack'))
        || (!triggerBtn && activePage === 'paystack');
    const isOptionsPane = (triggerBtn && triggerBtn.id === 'btn-save-options')
        || (triggerBtn && triggerBtn.closest && !!triggerBtn.closest('#dpane-options'))
        || (!triggerBtn && activePage === 'options');

    return withButtonBusy(btn, async () => {
        const psKey = document.getElementById('opt-ps-key').value.trim();
        const clearPs = document.getElementById('opt-clear-ps').checked;
        const hasExistingPs = !!(currentDash && currentDash.settings && currentDash.settings.has_custom_paystack_key);
        const routingMode = (selectedPaymentMode === 'own_paystack' && !clearPs)
            ? 'own_paystack'
            : (selectedNoSubMode === 'platform_paystack_t1' ? 'platform_paystack_t1' : 'own_opay_manual');
        const bankName = document.getElementById('opt-payout-bank').value.trim();
        const acctNum = document.getElementById('opt-payout-acct-num').value.trim();
        const acctName = document.getElementById('opt-payout-acct-name').value.trim();

        if (isPaystackPane || !isOptionsPane) {
            if (routingMode === 'own_paystack' && !psKey && (!hasExistingPs || clearPs)) {
                showToast('Enter your Paystack Secret Key (sk_test_... / sk_live_...) or choose a bank option.', true);
                return;
            }
            if (routingMode === 'platform_paystack_t1' && (acctNum.replace(/\D/g, '').length < 8 || !acctName)) {
                showToast('Enter your bank or fintech account number and account name for T+1 payouts.', true);
                return;
            }
        }

        const rateNum = parseFloat(document.getElementById('opt-rate').value || '93500');
        if (!Number.isFinite(rateNum) || rateNum < 1 || rateNum > 10000000) {
            showToast('SOL / Naira rate must be a finite number between 1 and 10,000,000.', true);
            return;
        }
        const baseUsdRate = parseFloat((document.getElementById('opt-base-usd-ngn') || {}).value || '1600');
        const profitMargin = parseFloat((document.getElementById('opt-profit-margin') || {}).value || '50');
        const minMargin = parseFloat((document.getElementById('opt-min-margin') || {}).value || '20');
        if (!Number.isFinite(baseUsdRate) || baseUsdRate < 1 || baseUsdRate > 100000) {
            showToast('Base USD / NGN rate must be between 1 and 100,000.', true);
            return;
        }
        if (!Number.isFinite(profitMargin) || profitMargin < 0 || profitMargin > 100000) {
            showToast('Profit margin must be between 0 and 100,000.', true);
            return;
        }
        if (!Number.isFinite(minMargin) || minMargin < 0 || minMargin > 100000) {
            showToast('Minimum floor margin must be between 0 and 100,000.', true);
            return;
        }

        const payload = {
            configured_scope: isPaystackPane ? 'routing' : (isOptionsPane ? 'options' : 'all'),
            enable_voice_receipts: document.getElementById('opt-voice').checked,
            enable_ai_natural_language: document.getElementById('opt-ai').checked,
            enable_receipt_ocr: document.getElementById('opt-ocr').checked,
            enable_paystack_sales: document.getElementById('opt-paystack').checked,
            enable_bounties: document.getElementById('opt-bounties').checked,
            enable_p2p_requests: document.getElementById('opt-p2p').checked,
            allow_self_commands: document.getElementById('opt-self').checked,
            enable_welcome_drip: document.getElementById('opt-drip').checked,
            enable_chrome_notifications: document.getElementById('opt-chrome-notifs')
                ? document.getElementById('opt-chrome-notifs').checked
                : true,
            notify_all_incoming_chats: document.getElementById('opt-all-chat-popups')
                ? document.getElementById('opt-all-chat-popups').checked
                : false,
            prefer_chrome_over_whatsapp_sign: document.getElementById('opt-prefer-chrome-sign')
                ? document.getElementById('opt-prefer-chrome-sign').checked
                : true,
            bot_display_name: normalizeBrandDisplayName(document.getElementById('opt-display-name').value),
            sol_naira_rate: rateNum,
            base_usd_ngn_rate: baseUsdRate,
            merchant_profit_margin_naira: profitMargin,
            min_negotiation_margin_naira: minMargin,
            allowed_wallet_modes: document.getElementById('opt-wallet-modes').value,
            greeting_mode: (document.getElementById('opt-greeting-mode') || {}).value || 'smart_welcome',
            ignored_contacts: ((document.getElementById('opt-ignored-contacts') || {}).value || '').trim(),
            elevenlabs_voice_id: document.getElementById('opt-voice-id').value.trim(),
            clear_elevenlabs_key: document.getElementById('opt-clear-el').checked,
        };
        if (isPaystackPane || !isOptionsPane) {
            payload.payment_routing_mode = routingMode;
            payload.has_paystack_account = routingMode === 'own_paystack';
            payload.payout_bank_name = bankName;
            payload.payout_account_number = acctNum;
            payload.payout_account_name = acctName;
            payload.clear_paystack_key = clearPs || routingMode !== 'own_paystack';
            if (routingMode === 'own_paystack' && psKey) payload.paystack_secret_key = psKey;
        }
        const elKey = document.getElementById('opt-el-key').value.trim();
        if (elKey) payload.elevenlabs_api_key = elKey;

        try {
            const res = await apiFetch('/api/dashboard/settings', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            const data = await res.json();
            if (res.status === 403) {
                markOptionsDirty(false);
                markPaystackDirty(false);
                showToast(data.detail || 'Merchant license required.', true);
                await refreshDashboard();
                return;
            }
            if (!res.ok) throw new Error(data.detail || 'Could not save options.');
            markOptionsDirty(false);
            markPaystackDirty(false);
            await refreshDashboard();
            stopDashboardStream();
            startDashboardStream();
            if (payload.enable_chrome_notifications === false) {
                unsubscribeChromePush();
            } else if (isChromeNotifGranted()) {
                syncChromePushSubscription(false);
            }
            const savedMode = data.settings.payment_routing_mode || 'own_opay_manual';
            if (activePage === 'options') {
                showToast('Bot options saved cleanly!');
            } else {
                showToast(
                    savedMode === 'own_paystack'
                        ? 'Saved! Direct Paystack API routing enabled on your own key.'
                        : (savedMode === 'platform_paystack_t1'
                            ? 'Saved! Solabort Paystack (T+1 payout to your bank) enabled.'
                            : 'Saved! Own Bank Transfer / DM Manual Lock enabled (zero auto-releases until confirmed).')
                );
            }
        } catch (e) {
            if (activePage === 'paystack') markPaystackDirty(true);
            showToast(e.message, true);
        }
    });
}

/* ==========================================================================
   WhatsApp Session Workers
   ========================================================================== */

async function selectWhatsAppEngine(_engine) {
    const clean = 'baileys';
    applyEngineCardsUi(clean);
    if (currentDash && currentDash.settings) {
        currentDash.settings.whatsapp_engine = clean;
    }
    if (currentDash && currentDash.whatsapp_session && currentDash.merchant) {
        currentDash.whatsapp_session.engine = clean;
        updateWaUi(currentDash.whatsapp_session, currentDash.merchant);
    }
    try {
        const res = await apiFetch('/api/dashboard/settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ whatsapp_engine: clean }),
        });
        if (res.ok) {
            const data = await res.json();
            if (currentDash && data.settings) {
                currentDash.settings = data.settings;
            }
            showToast('WhatsApp bridge active. Unread phone badges stay intact.');
        }
    } catch (e) {}
}

function applyWaReverifyHold(wa) {
    if (!wa || typeof wa !== 'object' || !waReverifyHold) return wa;
    if (Date.now() > Number(waReverifyHold.until || 0)) {
        waReverifyHold = null;
        return wa;
    }
    const nextSt = String(wa.status || '').toUpperCase();
    if (wa.connected || ['ONLINE', 'CONNECTED', 'NEEDS_QR', 'PAIR_CODE'].includes(nextSt)) {
        waReverifyHold = null;
        return wa;
    }
    const heldSt = String(waReverifyHold.status || '').toUpperCase();
    const shouldHold = (
        (heldSt === 'DISCONNECTED' && ['STOPPED', 'OFFLINE', 'DISCONNECTED'].includes(nextSt))
        || (heldSt === 'RECONNECTING' && ['STOPPED', 'STARTING', 'RECONNECTING'].includes(nextSt))
    );
    if (!shouldHold) {
        return wa;
    }
    return {
        ...wa,
        status: heldSt,
        connection_label: waReverifyHold.connection_label || heldSt,
        message: waReverifyHold.message || wa.message,
        connected: false,
        verified_live: false,
    };
}

async function startMyWhatsAppSession() {
    waReverifyHold = null;
    const btn = document.getElementById('btn-wa-start');
    return withButtonBusy(btn, async () => {
        try {
            const res = await apiFetch('/api/dashboard/whatsapp/start', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ engine: 'baileys' }),
            });
            const data = await res.json();
            if (res.status === 403) {
                showToast(data.detail || 'Merchant license required.', true);
                await refreshDashboard();
                return;
            }
            if (!res.ok) throw new Error(data.detail || 'Failed to launch WhatsApp session.');
            if (currentDash) {
                currentDash.whatsapp_session = data.whatsapp_session;
                updateWaUi(data.whatsapp_session, currentDash.merchant);
            }
            startWhatsAppPolling();
            showToast('WhatsApp bridge launched! QR code arriving...');
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

async function requestWhatsAppPairCode() {
    waReverifyHold = null;
    const btn = document.getElementById('btn-wa-pair-code');
    const pairErrEl = document.getElementById('wa-pair-error');
    if (pairErrEl) {
        pairErrEl.innerText = '';
        pairErrEl.classList.add('hidden');
    }
    return withButtonBusy(btn, async () => {
        try {
            applyEngineCardsUi('baileys');
            const targetPhone = getComposedWaPairPhone();
            if (!targetPhone || targetPhone.length < 10) {
                const msg = 'Enter a valid WhatsApp phone number (e.g. 8142397718 with +234 selected).';
                if (pairErrEl) {
                    pairErrEl.innerText = msg;
                    pairErrEl.classList.remove('hidden');
                }
                showToast(msg, true);
                return;
            }
            waPairRequestPending = true;
            const res = await apiFetch('/api/dashboard/whatsapp/pair-code', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ phone: `+${targetPhone}` }),
            });
            const data = await res.json();
            if (res.status === 403) {
                waPairRequestPending = false;
                showToast(data.detail || 'Merchant license required.', true);
                await refreshDashboard();
                return;
            }
            if (!res.ok) throw new Error(data.detail || 'Failed to request 8-digit pairing code.');
            if (currentDash) {
                currentDash.whatsapp_session = data.whatsapp_session;
                updateWaUi(data.whatsapp_session, currentDash.merchant);
            }
            startWhatsAppPolling();
            showToast(`Requesting 8-digit WhatsApp code for +${targetPhone}...`);
        } catch (e) {
            waPairRequestPending = false;
            if (pairErrEl) {
                pairErrEl.innerText = e.message;
                pairErrEl.classList.remove('hidden');
            }
            showToast(e.message, true);
        }
    });
}

async function stopMyWhatsAppSession(unlink = false, skipConfirm = false) {
    if (unlink && !skipConfirm) {
        openConfirmModal({
            title: 'Unlink WhatsApp Phone?',
            body: 'This will stop your bot worker and clear your linked WhatsApp Web session. You will need to scan a new QR code to reconnect.',
            confirmLabel: 'Unlink Phone',
            danger: true,
            onConfirm: () => stopMyWhatsAppSession(true, true),
        });
        return;
    }

    waReverifyHold = null;
    const btn = document.getElementById(unlink ? 'btn-wa-unlink' : 'btn-wa-stop');
    return withButtonBusy(btn, async () => {
        const url = unlink ? '/api/dashboard/whatsapp/unlink' : '/api/dashboard/whatsapp/stop';
        try {
            const res = await apiFetch(url, { method: 'POST' });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Action failed.');
            if (currentDash) updateWaUi(data.whatsapp_session, currentDash.merchant);
            showToast(unlink ? 'WhatsApp unlinked. Launch again to scan a new phone.' : 'WhatsApp session stopped.');
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

async function pollMyWhatsAppStatus(manual = false) {
    if (!currentDash || !currentDash.merchant || !hasMerchantAccess(currentDash)) return;
    if (manual) waReverifyHold = null;
    const doPoll = async () => {
        try {
            const res = await apiFetch('/api/dashboard/whatsapp/status');
            if (!res.ok) return;
            const rawWa = await res.json();
            const wa = manual ? rawWa : applyWaReverifyHold(rawWa);
            if (currentDash) currentDash.whatsapp_session = wa;
            updateWaUi(wa, currentDash.merchant);
            if (manual) showToast(`WhatsApp status: ${wa.status} · ${wa.message}`);
        } catch (e) {}
    };
    if (manual) {
        return withButtonBusy(document.getElementById('btn-wa-refresh'), doPoll);
    }
    return doPoll();
}

async function reverifyMyWhatsAppSession() {
    if (!currentDash || !currentDash.merchant || !hasMerchantAccess(currentDash)) return;
    const btn = document.getElementById('btn-wa-reverify');
    return withButtonBusy(btn, async () => {
        try {
            const res = await apiFetch('/api/dashboard/whatsapp/reverify', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({}),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Could not re-verify WhatsApp connection.');
            const wa = data.whatsapp_session || data;
            const st = String(wa.status || '').toUpperCase();
            if (!wa.connected && (st === 'DISCONNECTED' || st === 'RECONNECTING')) {
                waReverifyHold = {
                    status: st,
                    connection_label: wa.connection_label || st,
                    message: wa.message || '',
                    until: Date.now() + 5000,
                };
            } else {
                waReverifyHold = null;
            }
            if (currentDash) currentDash.whatsapp_session = wa;
            updateWaUi(wa, currentDash.merchant);
            const okLive = Boolean(wa.verified_live && wa.connected);
            showToast(
                wa.message || (okLive ? 'CONNECTED - Verified live.' : `WhatsApp status: ${wa.status}`),
                okLive ? false : 'info'
            );
        } catch (e) {
            showToast(e.message || 'Could not re-verify WhatsApp connection.', true);
        }
    });
}

function startWhatsAppPolling() {
    if (waPollTimer || !hasMerchantAccess(currentDash)) return;
    waPollTimer = setInterval(() => {
        const waSt = ((currentDash && currentDash.whatsapp_session && currentDash.whatsapp_session.status) || '').toUpperCase();
        const waPending = waSt === 'STARTING' || waSt === 'NEEDS_QR' || waSt === 'RECONNECTING' || waPairRequestPending;
        if (!dashboardStreamConnected || waPending) {
            pollMyWhatsAppStatus(false);
        }
    }, 700);
}

function stopWhatsAppPolling() {
    if (waPollTimer) {
        clearInterval(waPollTimer);
        waPollTimer = null;
    }
}

/* ==========================================================================
   License Pass & Full Editable Account Profile
   ========================================================================== */

async function redeemTokenAction() {
    const btn = document.getElementById('btn-redeem');
    return withButtonBusy(btn, async () => {
        if (!currentDash || !currentDash.merchant) return;
        const m = currentDash.merchant;
        const token_code = document.getElementById('input-token').value.trim();
        if (!token_code) {
            showToast('Enter a license token code first.', true);
            return;
        }
        if (!m.wallet) {
            showToast('Bind your Solana wallet before redeeming a license pass.', true);
            return;
        }
        try {
            const res = await apiFetch('/api/token/redeem', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    phone: m.phone,
                    email: m.email,
                    token_code,
                    solana_wallet: m.wallet,
                    wallet_type: m.wallet_type || 'non_custodial',
                }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Token redemption failed.');
            document.getElementById('input-token').value = '';
            await refreshDashboard();
            showToast('License pass activated and bound to your account!');
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

function formatFreeLicenseDuration(days) {
    const d = Math.max(1, Math.min(3650, parseInt(days, 10) || 1));
    if (d >= 3650) return 'Lifetime';
    if (d === 365) return '1-Year';
    return `${d}-Day`;
}

function updateAdminTrialButtonLabel() {
    const inp = document.getElementById('admin-trial-days');
    const btn = document.getElementById('btn-admin-gen-trial');
    if (!btn) return;
    const raw = parseInt(inp ? inp.value : '7', 10);
    const days = Number.isFinite(raw) ? Math.max(1, Math.min(3650, raw)) : 7;
    btn.innerText = `Generate ${formatFreeLicenseDuration(days)} Key`;
}

function selectAdminTrialDays(days) {
    const inp = document.getElementById('admin-trial-days');
    const clean = Math.max(1, Math.min(3650, parseInt(days, 10) || 7));
    if (inp) inp.value = String(clean);
    updateAdminTrialButtonLabel();
}

function renderAdminTrialKeys(data) {
    const quotaEl = document.getElementById('admin-trial-quota-badge');
    const listEl = document.getElementById('admin-trial-keys-list');
    const genBtn = document.getElementById('btn-admin-gen-trial');
    const keys = Array.isArray(data && data.keys) ? data.keys : [];
    const total = Number((data && data.total_issued) ?? keys.length);
    const maxKeys = Number((data && data.max_keys) ?? 25);

    if (quotaEl) {
        quotaEl.innerText = `${total} / ${maxKeys} Issued`;
    }
    if (genBtn) {
        const reachedCap = total >= maxKeys;
        genBtn.disabled = reachedCap;
        genBtn.dataset.hpLockDisabled = reachedCap ? 'true' : 'false';
        updateAdminTrialButtonLabel();
    }
    if (!listEl) return;
    if (!keys.length) {
        listEl.innerHTML = '<div class="hp-text-muted text-[11px]">No custom free license keys generated yet.</div>';
        return;
    }
    listEl.innerHTML = keys.map(k => {
        const code = String(k.token_code || '');
        const pd = Number(k.plan_days || 1);
        const durBadge = pd >= 3650 ? 'Lifetime' : `${pd}D`;
        const st = String(k.status || 'UNUSED').toUpperCase();
        const isUnused = st === 'UNUSED';
        const badgeCls = isUnused ? 'hp-badge-accent' : 'hp-badge';
        const who = k.redeemed_by_phone ? ` (${escapeHtml(k.redeemed_by_phone)})` : '';
        return `
            <div class="hp-card flex flex-wrap items-center justify-between gap-2 px-3 py-2">
                <div class="flex flex-wrap items-center gap-2 min-w-0">
                    <span class="mono font-semibold hp-text">${escapeHtml(code)}</span>
                    <span class="mono hp-badge text-[10px]">${escapeHtml(durBadge)}</span>
                    <span class="mono hp-badge ${badgeCls} text-[10px]">${escapeHtml(st)}${who}</span>
                </div>
                <div class="flex items-center gap-1.5 shrink-0">
                    <button type="button" onclick="copyTrialKey('${escapeHtml(code)}')" class="btn-snap hp-btn-secondary h-7 px-2.5 text-[11px]">Copy</button>
                    ${isUnused ? `<button type="button" onclick="revokeAdminTrialKey('${escapeHtml(code)}', this)" class="btn-snap hp-btn-danger h-7 px-2.5 text-[11px]">Revoke</button>` : ''}
                </div>
            </div>
        `;
    }).join('');
}

async function loadAdminTrialKeys() {
    if (!currentDash || !currentDash.is_admin) return;
    try {
        const res = await apiFetch('/api/dashboard/admin/trial-keys');
        if (!res.ok) return;
        const data = await res.json();
        renderAdminTrialKeys(data);
    } catch (e) {}
}

async function generateAdminTrialKeys() {
    if (!currentDash || !currentDash.is_admin) return;
    const btn = document.getElementById('btn-admin-gen-trial');
    const daysInp = document.getElementById('admin-trial-days');
    const rawDays = parseInt(daysInp ? daysInp.value : '7', 10);
    if (!Number.isFinite(rawDays) || rawDays < 1 || rawDays > 3650) {
        showToast('Enter a valid duration between 1 and 3650 days.', true);
        return;
    }
    let latestData = null;
    await withButtonBusy(btn, async () => {
        try {
            const res = await apiFetch('/api/dashboard/admin/trial-keys', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ count: 1, plan_days: rawDays }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Could not generate free license key.');
            latestData = data;
            renderAdminTrialKeys(data);
            showToast(`Generated ${formatFreeLicenseDuration(rawDays)} Free Key: ${data.token_code || ''}`);
        } catch (e) {
            showToast(e.message || 'Could not generate free license key.', 'info');
        }
    });
    if (latestData) {
        renderAdminTrialKeys(latestData);
    }
}

async function copyTrialKey(code) {
    try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(code);
        }
        showToast(`Copied ${code}`);
    } catch (e) {
        showToast(`Key: ${code}`, 'info');
    }
}

async function revokeAdminTrialKey(code, btnEl) {
    return withButtonBusy(btnEl, async () => {
        try {
            const res = await apiFetch(`/api/dashboard/admin/trial-keys/${encodeURIComponent(code)}`, {
                method: 'DELETE',
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Could not revoke trial key.');
            renderAdminTrialKeys(data);
            showToast(`Revoked unused key ${code}.`);
        } catch (e) {
            showToast(e.message || 'Could not revoke trial key.', true);
        }
    });
}

function renderActiveLicenseCard(data) {
    const card = document.getElementById('active-license-card');
    if (!card) return;
    const sub = data && data.subscription;
    const isAdmin = Boolean(data && data.is_admin);
    const subValid = Boolean(sub && sub.is_valid);
    if (!isAdmin && !subValid) {
        card.classList.add('hidden');
        return;
    }
    card.classList.remove('hidden');
    const planEl = document.getElementById('active-license-plan');
    const expEl = document.getElementById('active-license-expiry');
    const keyEl = document.getElementById('active-license-key');

    let planTitle = 'Active License';
    let expiryText = 'Active';
    if (subValid) {
        const pd = Number(sub.plan_days || 0);
        if (pd >= 3650) {
            planTitle = 'Active: Lifetime Pass';
            expiryText = 'Never expires';
        } else {
            planTitle = pd === 1 ? 'Active: 1-Day Trial' : (pd === 30 ? 'Active: 30-Day Pro' : `Active: ${pd}-Day Pass`);
            const endDate = String(sub.subscription_end || '').slice(0, 10);
            const remText = pd === 1 ? `${sub.hours_left || 24}h left` : `${sub.days_left || pd}d left`;
            expiryText = endDate ? `Valid until ${endDate} (${remText})` : remText;
        }
    } else if (isAdmin) {
        planTitle = 'Permanent Founder Access';
        expiryText = 'Never expires';
    }
    const keyVal = (sub && sub.token_code) ? sub.token_code : (isAdmin ? 'FOUNDER-LIFETIME' : 'ACTIVE-PASS');
    if (planEl) planEl.innerText = planTitle;
    if (expEl) expEl.innerText = expiryText;
    if (keyEl) keyEl.innerText = keyVal;
}

function renderLicenseHistory(data) {
    const card = document.getElementById('license-history-card');
    const listEl = document.getElementById('license-history-list');
    if (!card || !listEl) return;
    const items = Array.isArray(data && data.license_history) ? data.license_history : [];
    if (!items.length) {
        card.classList.add('hidden');
        return;
    }
    card.classList.remove('hidden');
    listEl.innerHTML = items.map(it => {
        const code = String(it.token_code || '');
        const pd = Number(it.plan_days || 30);
        const st = String(it.status || 'UNUSED').toUpperCase();
        const ts = String(it.redeemed_at || it.created_at || '').slice(0, 10);
        return `
            <div class="hp-card flex flex-wrap items-center justify-between gap-2 px-3 py-2">
                <div class="flex items-center gap-2 min-w-0">
                    <span class="mono font-semibold hp-text">${escapeHtml(code)}</span>
                    <span class="mono hp-badge hp-badge-accent text-[10px]">${pd}D · ${escapeHtml(st)}</span>
                </div>
                <div class="flex items-center gap-2 shrink-0">
                    <span class="mono text-[11px] hp-text-muted">${escapeHtml(ts)}</span>
                    <button type="button" onclick="copyTrialKey('${escapeHtml(code)}')" class="hp-link-subtle text-[11px]">Copy</button>
                </div>
            </div>
        `;
    }).join('');
}

async function copyActiveLicenseKey() {
    const el = document.getElementById('active-license-key');
    const code = el ? el.innerText.trim() : '';
    if (!code || code === '---') return;
    await copyTrialKey(code);
}

function updatePendingLicenseButton() {
    const btn = document.getElementById('btn-verify-pending-license');
    if (!btn) return;
    let pendingRef = '';
    try {
        pendingRef = localStorage.getItem('solabort_pending_license_ref') || '';
    } catch (e) {}
    btn.classList.toggle('hidden', !pendingRef);
}

async function redeemLicenseReference(refCode) {
    if (!refCode || !currentDash || !currentDash.merchant) return false;
    const m = currentDash.merchant;
    if (!m.wallet) {
        showToast('Bind your Solana wallet first, then tap Verify Recent Purchase.', true);
        return false;
    }
    try {
        const res = await apiFetch('/api/token/redeem', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                phone: m.phone,
                email: m.email,
                token_code: refCode,
                solana_wallet: m.wallet,
                wallet_type: m.wallet_type || 'non_custodial',
            }),
        });
        const data = await res.json();
        if (!res.ok) {
            const detail = String(data.detail || '');
            if (/already been redeemed/i.test(detail)) {
                try { localStorage.removeItem('solabort_pending_license_ref'); } catch (e) {}
                await refreshDashboard();
                const activeCode = (currentDash && currentDash.subscription && currentDash.subscription.token_code) || '';
                showToast(activeCode ? `License activated: ${activeCode}` : 'License is already active on your account!');
                return true;
            }
            throw new Error(detail || 'Could not verify license payment yet.');
        }
        try { localStorage.removeItem('solabort_pending_license_ref'); } catch (e) {}
        await refreshDashboard();
        const activatedCode = (data.subscription && data.subscription.token_code) || '';
        showToast(activatedCode ? `License activated! Key: ${activatedCode}` : 'License pass activated!');
        return true;
    } catch (e) {
        showToast(e.message, true);
        return false;
    }
}

async function verifyPendingLicensePurchase() {
    let ref = '';
    try { ref = localStorage.getItem('solabort_pending_license_ref') || ''; } catch (e) {}
    if (!ref) {
        showToast('No pending Paystack license reference found.', 'info');
        updatePendingLicenseButton();
        return;
    }
    const btn = document.getElementById('btn-verify-pending-license');
    return withButtonBusy(btn, async () => {
        await redeemLicenseReference(ref);
        updatePendingLicenseButton();
    });
}

async function handleLicenseRedirectOnBoot() {
    try {
        const search = new URLSearchParams(window.location.search || '');
        const ref = (search.get('license_ref') || search.get('reference') || search.get('trxref') || '').trim();
        if (!ref) return;
        search.delete('license_ref');
        search.delete('reference');
        search.delete('trxref');
        const cleanUrl = window.location.pathname + (search.toString() ? `?${search.toString()}` : '');
        try { history.replaceState({}, '', cleanUrl); } catch (e) {}
        if (!currentDash) {
            try { localStorage.setItem('solabort_pending_license_ref', ref); } catch (e) {}
            return;
        }
        navigatePage('license', false);
        await redeemLicenseReference(ref);
        updatePendingLicenseButton();
    } catch (e) {}
}

async function buyTokenAction(planDays, triggerBtn = null) {
    const btn = triggerBtn || document.getElementById(planDays === 7 ? 'btn-buy-7d' : 'btn-buy-30d');
    return withButtonBusy(btn, async () => {
        if (!currentDash || !currentDash.merchant) return;
        const m = currentDash.merchant;
        try {
            const res = await apiFetch('/api/token/buy', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ phone: m.phone, email: m.email, plan_days: planDays }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Checkout failed.');
            if (data.reference) {
                try {
                    localStorage.setItem('solabort_pending_license_ref', data.reference);
                    localStorage.setItem('last_license_ref', data.reference);
                } catch (e) {}
                updatePendingLicenseButton();
            }
            if (data.checkout_url) window.open(data.checkout_url, '_blank');
            showToast(`Paystack checkout opened (Ref: ${data.reference}). Return here or tap Verify Recent Purchase after paying.`);
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

function populateAccountProfileForm(m, forceReset = false) {
    const nameEl = document.getElementById('prof-name');
    const emailEl = document.getElementById('prof-email');
    const phoneEl = document.getElementById('prof-phone');
    const curPwEl = document.getElementById('prof-cur-pw');
    const newPwEl = document.getElementById('prof-new-pw');
    const otpRow = document.getElementById('prof-otp-row');
    const otpInput = document.getElementById('prof-phone-otp');
    const badge = document.getElementById('prof-phone-verified-badge');

    const isEditingProfile = Boolean(
        document.activeElement
        && (document.activeElement === nameEl || document.activeElement === emailEl || document.activeElement === phoneEl)
    );
    const keepActiveEdits = !forceReset && (activePage === 'account' || isEditingProfile);
    const needsPhone = Boolean(
        m.needs_phone_binding
        || isPlaceholderPhone(m.phone)
    );
    if (!keepActiveEdits || (!isEditingProfile && nameEl && !nameEl.value)) {
        if (nameEl) nameEl.value = m.name || '';
        if (emailEl) emailEl.value = formatDisplayEmail(m.email, '');
        if (phoneEl) phoneEl.value = needsPhone ? '' : (m.phone || '');
    }
    if (curPwEl) {
        const hasPw = m.has_password !== false;
        curPwEl.placeholder = !hasPw
            ? (needsPhone ? 'Optional while binding WhatsApp after sign-in' : 'Optional until you set a password')
            : 'Required for email/phone/pw changes';
    }
    if (forceReset) {
        if (curPwEl) curPwEl.value = '';
        if (newPwEl) newPwEl.value = '';
        if (otpInput) otpInput.value = '';
        if (otpRow) otpRow.classList.add('hidden');
        const rstPanel = document.getElementById('prof-reset-pw-panel');
        if (rstPanel) rstPanel.classList.add('hidden');
        profVerifiedPhoneToken = '';
    }

    profVerifiedPhoneKey = m.phone_verified ? (m.phone || '') : '';
    if (badge) {
        onProfPhoneInputChange();
    }
}

function jumpToEditProfile() {
    navigatePage('account');
    const phoneInput = document.getElementById('prof-phone');
    if (phoneInput) {
        setTimeout(() => {
            phoneInput.scrollIntoView({ behavior: 'smooth', block: 'center' });
            phoneInput.focus();
            phoneInput.select();
        }, 60);
    }
}

function onProfPhoneInputChange() {
    const phoneEl = document.getElementById('prof-phone');
    const badge = document.getElementById('prof-phone-verified-badge');
    const sendBtn = document.getElementById('btn-prof-send-otp');
    const otpRow = document.getElementById('prof-otp-row');
    const curVal = phoneEl ? phoneEl.value.trim() : '';
    const savedPhone = (currentDash && currentDash.merchant && currentDash.merchant.phone) || '';

    if (badge) badge.classList.add('hidden');
    if (sendBtn) sendBtn.classList.add('hidden');
    if (otpRow) otpRow.classList.add('hidden');

    if (profVerifiedPhoneKey && curVal === profVerifiedPhoneKey && profVerifiedPhoneToken) {
        return;
    }
    if (curVal === savedPhone && currentDash && currentDash.merchant && currentDash.merchant.phone_verified) {
        return;
    }
    profVerifiedPhoneToken = '';
}

async function sendProfilePhoneOtp() {
    const btn = document.getElementById('btn-prof-send-otp');
    return withButtonBusy(btn, async () => {
        const phone = (document.getElementById('prof-phone') ? document.getElementById('prof-phone').value : '').trim();
        const otpRow = document.getElementById('prof-otp-row');
        const hint = document.getElementById('prof-otp-hint');
        if (!phone || phone.replace(/\D/g, '').length < 8) {
            showToast('Enter a valid phone number with country code (e.g. +234...) first.', true);
            return;
        }
        try {
            const res = await apiFetch('/api/auth/phone/send-code', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ phone }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Could not send phone OTP.');
            if (otpRow) otpRow.classList.remove('hidden');
            if (hint) {
                hint.innerText = data.local_preview_code
                    ? `Code issued for ${data.phone}. Local dev preview code: ${data.local_preview_code}`
                    : `6-digit verification code sent for ${data.phone}.`;
            }
            showToast(`Verification code sent for ${data.phone}.`);
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

async function confirmProfilePhoneOtp() {
    const btn = document.getElementById('btn-prof-verify-otp');
    return withButtonBusy(btn, async () => {
        const phone = (document.getElementById('prof-phone') ? document.getElementById('prof-phone').value : '').trim();
        const code = (document.getElementById('prof-phone-otp') ? document.getElementById('prof-phone-otp').value : '').trim();
        const otpRow = document.getElementById('prof-otp-row');
        const badge = document.getElementById('prof-phone-verified-badge');
        if (!code) {
            showToast('Enter the 6-digit verification code first.', true);
            return;
        }
        try {
            const res = await apiFetch('/api/auth/phone/verify-code', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ phone, code }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Invalid verification code.');
            profVerifiedPhoneToken = data.verification_token || '';
            profVerifiedPhoneKey = data.phone || phone;
            if (badge) {
                badge.innerText = 'Verified';
                badge.className = 'mono hp-badge hp-badge-accent text-[10px]';
            }
            if (otpRow) otpRow.classList.add('hidden');
            showToast('Phone number verified! Click Update Account Info to save changes.');
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

async function saveProfileSettings() {
    const btn = document.getElementById('btn-save-profile');
    return withButtonBusy(btn, async () => {
        const name = (document.getElementById('prof-name') ? document.getElementById('prof-name').value : '').trim();
        const email = (document.getElementById('prof-email') ? document.getElementById('prof-email').value : '').trim();
        const phone = (document.getElementById('prof-phone') ? document.getElementById('prof-phone').value : '').trim();
        const current_password = document.getElementById('prof-cur-pw') ? document.getElementById('prof-cur-pw').value : '';
        const new_password = document.getElementById('prof-new-pw') ? document.getElementById('prof-new-pw').value : '';

        const m = (currentDash && currentDash.merchant) || {};
        const emailChanged = email && email.toLowerCase() !== (m.email || '').toLowerCase();
        const phoneChanged = phone && phone.toLowerCase() !== (m.phone || '').toLowerCase();
        const hasPassword = m.has_password !== false;
        const needsInitialPhoneBind = Boolean(
            m.needs_phone_binding && (m.auth_provider === 'google' || m.auth_provider === 'solana_wallet')
        );
        const canSkipCurrentPw = !hasPassword && (
            (new_password && !emailChanged && (!phoneChanged || needsInitialPhoneBind))
            || (phoneChanged && needsInitialPhoneBind && !emailChanged)
        );

        if ((emailChanged || phoneChanged || new_password) && !current_password && !canSkipCurrentPw) {
            showToast('Enter your current password to change email, bound phone, or password.', true);
            const curEl = document.getElementById('prof-cur-pw');
            if (curEl) curEl.focus();
            return;
        }

        const payload = {
            name: name || undefined,
            email: email || undefined,
            phone: phone || undefined,
            phone_verification_token: profVerifiedPhoneToken || '',
        };
        if (current_password) payload.current_password = current_password;
        if (new_password) payload.new_password = new_password;

        try {
            const res = await apiFetch('/api/dashboard/profile', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Profile update failed.');
            document.getElementById('prof-cur-pw').value = '';
            document.getElementById('prof-new-pw').value = '';
            profVerifiedPhoneToken = '';
            await refreshDashboard();
            populateAccountProfileForm(data.merchant || {}, true);
            showToast('Account info updated cleanly!');
        } catch (e) {
            if (/current password|incorrect/i.test(e.message)) {
                const panel = document.getElementById('prof-reset-pw-panel');
                if (panel) panel.classList.remove('hidden');
            }
            showToast(e.message, true);
        }
    });
}

function toggleProfilePasswordReset(forceShow = null) {
    const panel = document.getElementById('prof-reset-pw-panel');
    if (!panel) return;
    if (typeof forceShow === 'boolean') {
        panel.classList.toggle('hidden', !forceShow);
    } else {
        panel.classList.toggle('hidden');
    }
}

async function sendInAppPasswordResetCode() {
    const btn = document.getElementById('btn-prof-send-reset');
    const identifier = (currentDash && currentDash.merchant && (currentDash.merchant.email || currentDash.merchant.phone)) || '';
    if (!identifier) {
        showToast('Unable to detect account email or phone.', true);
        return;
    }
    return withButtonBusy(btn, async () => {
        try {
            const res = await fetch('/api/auth/forgot-password', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ identifier }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Could not issue recovery code.');
            const hint = document.getElementById('prof-reset-hint');
            if (hint) {
                hint.innerText = data.local_preview_code
                    ? `Dev recovery code for ${identifier}: ${data.local_preview_code}`
                    : (data.message || `6-digit recovery code sent to ${identifier}.`);
                hint.classList.remove('hidden');
            }
            showToast('Recovery code issued! Enter the 6-digit code below.');
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

async function confirmInAppPasswordReset() {
    const btn = document.getElementById('btn-prof-confirm-reset');
    const identifier = (currentDash && currentDash.merchant && (currentDash.merchant.email || currentDash.merchant.phone)) || '';
    const code = (document.getElementById('prof-reset-code') ? document.getElementById('prof-reset-code').value : '').trim();
    const new_password = document.getElementById('prof-reset-new-pw') ? document.getElementById('prof-reset-new-pw').value : '';
    if (!code || code.length < 4) {
        showToast('Enter the 6-digit recovery code.', true);
        return;
    }
    if (!new_password || new_password.length < 6) {
        showToast('New password must be at least 6 characters.', true);
        return;
    }
    return withButtonBusy(btn, async () => {
        try {
            const res = await apiFetch('/api/auth/reset-password', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ identifier, code, new_password }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Could not reset password.');
            if (data.token) {
                authToken = data.token;
                localStorage.setItem('hivepay_session_token', authToken);
                stopDashboardStream();
                startDashboardStream();
            }
            if (document.getElementById('prof-reset-code')) document.getElementById('prof-reset-code').value = '';
            if (document.getElementById('prof-reset-new-pw')) document.getElementById('prof-reset-new-pw').value = '';
            toggleProfilePasswordReset(false);
            showToast('Password updated cleanly! Your session stays active.');
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

async function verifyPaystackSecretKey() {
    const btn = document.getElementById('btn-verify-ps-key');
    const psKey = (document.getElementById('opt-ps-key') ? document.getElementById('opt-ps-key').value : '').trim();
    if (!psKey) {
        showToast('Paste your sk_test_... or sk_live_... key first to test.', true);
        return;
    }
    return withButtonBusy(btn, async () => {
        try {
            const res = await apiFetch('/api/paystack/verify-key', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ paystack_secret_key: psKey }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Paystack key check failed.');
            showToast(data.message || 'Paystack API key verified!');
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

let activeFaqCategory = 'all';

function setFaqCategory(cat, btnEl) {
    activeFaqCategory = cat || 'all';
    document.querySelectorAll('.faq-cat-btn').forEach(b => {
        b.className = 'faq-cat-btn btn-snap hp-btn-secondary h-8 px-2.5 text-[11px]';
    });
    const targetBtn = btnEl || document.querySelector(`.faq-cat-btn[data-faq-filter="${activeFaqCategory}"]`);
    if (targetBtn) {
        targetBtn.className = 'faq-cat-btn btn-snap hp-btn-primary h-8 px-2.5 text-[11px]';
    }
    filterFaqItems();
}

function filterFaqItems() {
    const qEl = document.getElementById('faq-search');
    const q = (qEl ? qEl.value : '').trim().toLowerCase();
    let visibleCount = 0;
    document.querySelectorAll('#faq-list .hp-faq-item').forEach(item => {
        const cat = (item.getAttribute('data-faq-cat') || '').toLowerCase();
        const text = (item.innerText || '').toLowerCase();
        const catOk = activeFaqCategory === 'all' || cat === activeFaqCategory;
        const qOk = !q || text.includes(q);
        const match = catOk && qOk;
        item.classList.toggle('hidden', !match);
        if (match) visibleCount += 1;
    });
    const emptyEl = document.getElementById('faq-empty-state');
    if (emptyEl) emptyEl.classList.toggle('hidden', visibleCount > 0);
}

function openFaqTopic(cat = 'all', itemId = '') {
    navigatePage('faq');
    const qEl = document.getElementById('faq-search');
    if (qEl) qEl.value = '';
    const safeCat = cat || 'all';
    setFaqCategory(safeCat, null);
    if (itemId) {
        const target = document.getElementById(itemId);
        if (target) {
            document.querySelectorAll('#faq-list .hp-faq-item').forEach(el => {
                el.classList.remove('hp-faq-highlight');
            });
            target.open = true;
            target.classList.add('hp-faq-highlight');
            setTimeout(() => {
                try { target.scrollIntoView({ behavior: 'smooth', block: 'center' }); } catch (e) {}
            }, 60);
            setTimeout(() => target.classList.remove('hp-faq-highlight'), 2400);
        }
    }
}

/* ==========================================================================
   Deposit QR via /api/qr-svg, Main Wallet Transfers, Paystack Verify & Withdrawals
   ========================================================================== */

const PENDING_DEPOSIT_REF_KEY = 'solabort_pending_deposit_ref';

function getSelectedDepositToken() {
    const el = document.getElementById('deposit-pollar-token');
    return (el && el.value ? el.value : 'SOL').toUpperCase();
}

function setQuickDepositAmount(inputId, val) {
    const inp = document.getElementById(inputId);
    if (!inp) return;
    inp.value = String(val);
    if (inputId === 'deposit-paystack-sol') {
        updateDepositNairaEstimate();
    } else {
        updateDepositQrAmount();
    }
}

function syncDepositWalletAmountFromPollar() {
    const pEl = document.getElementById('deposit-pollar-amt');
    const wEl = document.getElementById('deposit-wallet-sol');
    if (pEl && wEl) {
        wEl.value = pEl.value;
        updateDepositQrAmount();
    }
}

function syncDepositTokenFromPollar() {
    const pTok = document.getElementById('deposit-pollar-token-tab');
    const wTok = document.getElementById('deposit-pollar-token');
    if (pTok && wTok) {
        wTok.value = pTok.value;
        updateDepositQrAmount();
    }
}

function buildDepositSolanaUri(wallet, rawAmount, token = null) {
    const cleanWallet = String(wallet || '').trim();
    if (!cleanWallet) return '';
    const tok = (token || getSelectedDepositToken()).toUpperCase();
    const amt = parseFloat(rawAmount || '0');
    const params = new URLSearchParams();
    if (Number.isFinite(amt) && amt > 0) {
        params.set('amount', String(amt));
    }
    if (tok === 'USDC' && runtimeInfo.usdc_mint) {
        params.set('spl-token', runtimeInfo.usdc_mint);
    }
    params.set('label', `Solabort ${tok} Deposit`);
    const qs = params.toString();
    return qs ? `solana:${cleanWallet}?${qs}` : `solana:${cleanWallet}`;
}

function updateDepositQrAmount() {
    const m = (currentDash && currentDash.merchant) || {};
    const wallet = (m.wallet || '').trim();
    const qrBox = document.getElementById('deposit-qr-box');
    const uriLink = document.getElementById('deposit-solana-uri-link');
    const openAppBtn = document.getElementById('btn-open-main-wallet-app');
    const amtEl = document.getElementById('deposit-wallet-sol');
    const pollarAmtEl = document.getElementById('deposit-pollar-amt');
    const pollarTokEl = document.getElementById('deposit-pollar-token-tab');
    const amtPill = document.getElementById('deposit-qr-modal-amount');
    const modalAddr = document.getElementById('deposit-qr-modal-addr');
    const tok = getSelectedDepositToken();
    const rawAmt = amtEl ? amtEl.value : '0.1';
    if (pollarAmtEl && document.activeElement !== pollarAmtEl) pollarAmtEl.value = rawAmt;
    if (pollarTokEl && document.activeElement !== pollarTokEl) pollarTokEl.value = tok;
    if (!wallet) return;
    const solUri = buildDepositSolanaUri(wallet, rawAmt, tok);
    if (amtPill) {
        const amtNum = parseFloat(rawAmt || '0');
        amtPill.innerText = (Number.isFinite(amtNum) && amtNum > 0) ? `${amtNum} ${tok}` : `Any ${tok}`;
    }
    if (modalAddr) {
        modalAddr.innerText = wallet;
    }
    if (qrBox) {
        const qrSrc = `/api/qr-svg?data=${encodeURIComponent(solUri)}&size=360`;
        const img = qrBox.querySelector('img');
        if (img) {
            img.src = qrSrc;
        } else {
            qrBox.classList.add('hp-qr-live');
            qrBox.innerHTML = `<img src="${qrSrc}" alt="Solana Deposit QR Code" class="h-full w-full rounded object-contain" onerror="handleQrImgFallback(this, '${escapeHtml(wallet)}')" />`;
        }
    }
    if (uriLink) {
        uriLink.href = solUri;
    }
    if (openAppBtn) {
        openAppBtn.href = solUri;
    }
}

function openDepositQrModal() {
    const m = (currentDash && currentDash.merchant) || {};
    if (!m.wallet) {
        showToast('Bind a wallet before generating a QR code.', true);
        return;
    }
    updateDepositQrAmount();
    const modal = document.getElementById('deposit-qr-modal');
    if (modal) {
        modal.classList.remove('hidden');
        modal.classList.add('flex');
        const closeBtn = document.getElementById('btn-close-qr-modal');
        if (closeBtn) setTimeout(() => closeBtn.focus(), 20);
    }
}

function closeDepositQrModal() {
    const modal = document.getElementById('deposit-qr-modal');
    if (modal) {
        modal.classList.add('hidden');
        modal.classList.remove('flex');
    }
}

function switchDepositTab(tabKey, clearStatus = true) {
    let target = ['wallet', 'pollar', 'paystack', 'faucet'].includes(tabKey) ? tabKey : 'wallet';
    if (target === 'faucet' && !runtimeInfo.is_devnet) {
        target = 'wallet';
    }
    activeDepositTab = target;

    const map = {
        wallet: { btn: document.getElementById('tab-dep-wallet'), panel: document.getElementById('panel-dep-wallet') },
        pollar: { btn: document.getElementById('tab-dep-pollar'), panel: document.getElementById('panel-dep-pollar') },
        paystack: { btn: document.getElementById('tab-dep-paystack'), panel: document.getElementById('panel-dep-paystack') },
        faucet: { btn: document.getElementById('tab-dep-faucet'), panel: document.getElementById('panel-dep-faucet') },
    };
    Object.keys(map).forEach(k => {
        const isActive = k === target;
        const { btn, panel } = map[k];
        if (btn) {
            btn.classList.toggle('hp-dep-tab-active', isActive);
            btn.setAttribute('aria-selected', isActive ? 'true' : 'false');
        }
        if (panel) {
            panel.classList.toggle('hidden', !isActive);
        }
    });
    if (clearStatus) {
        const out = document.getElementById('deposit-result');
        if (out) {
            out.classList.add('hidden');
            out.textContent = '';
        }
    }
}

function getEffectivePlatformSolNairaRate() {
    const plat = Number(currentDash && currentDash.platform_sol_naira_rate);
    if (Number.isFinite(plat) && plat > 0) return plat;
    const setRate = Number(currentDash && currentDash.settings && currentDash.settings.sol_naira_rate);
    if (Number.isFinite(setRate) && setRate > 0) return setRate;
    return 93500;
}

function updateDepositNairaEstimate() {
    const estEl = document.getElementById('deposit-paystack-ngn-est');
    const rateEl = document.getElementById('deposit-paystack-rate-label');
    const inp = document.getElementById('deposit-paystack-sol');
    const rate = getEffectivePlatformSolNairaRate();
    if (rateEl) {
        rateEl.innerText = `Rate: ₦${Math.round(rate).toLocaleString('en-US')} / SOL`;
    }
    if (!estEl || !inp) return;
    const amt = parseFloat(inp.value || '0');
    if (!Number.isFinite(amt) || amt <= 0) {
        estEl.innerText = '≈ ₦0';
        return;
    }
    estEl.innerText = `≈ ₦${Math.round(amt * rate).toLocaleString('en-US')}`;
}

function syncPendingPaystackVerifyBox() {
    const box = document.getElementById('deposit-paystack-verify-box');
    const inp = document.getElementById('deposit-paystack-verify-ref');
    if (!box || !inp) return;
    let pendingRef = '';
    try { pendingRef = (localStorage.getItem(PENDING_DEPOSIT_REF_KEY) || '').trim(); } catch (e) {}
    if (pendingRef) {
        if (!inp.value.trim()) inp.value = pendingRef;
        box.classList.remove('hidden');
    }
}

function togglePaystackVerifyBox() {
    const box = document.getElementById('deposit-paystack-verify-box');
    const inp = document.getElementById('deposit-paystack-verify-ref');
    if (!box) return;
    const willOpen = box.classList.contains('hidden');
    box.classList.toggle('hidden', !willOpen);
    if (willOpen && inp) setTimeout(() => inp.focus(), 20);
}

function clearPendingPaystackDepositRef() {
    try { localStorage.removeItem(PENDING_DEPOSIT_REF_KEY); } catch (e) {}
    const box = document.getElementById('deposit-paystack-verify-box');
    const inp = document.getElementById('deposit-paystack-verify-ref');
    if (inp) inp.value = '';
    if (box) box.classList.add('hidden');
}

function renderDepositWithdrawPanel(data) {
    const m = (data && data.merchant) || {};
    const isNonCustodial = m.wallet_type === 'non_custodial';
    const custCard = document.getElementById('transfers-custodial-card');
    const ncCard = document.getElementById('transfers-noncustodial-card');
    const navLbl = document.getElementById('nav-transfers-label');
    const ovBtn = document.getElementById('btn-overview-transfers');
    const wlLink = document.getElementById('wallet-transfers-link');
    if (custCard) custCard.classList.toggle('hidden', isNonCustodial);
    if (ncCard) ncCard.classList.toggle('hidden', !isNonCustodial);
    if (navLbl) navLbl.innerText = isNonCustodial ? 'Transaction History' : 'Deposit & Withdraw';
    if (ovBtn) ovBtn.innerText = isNonCustodial ? 'Transaction History' : 'Deposit / Withdraw';
    if (wlLink) wlLink.innerText = isNonCustodial ? 'Transaction History →' : 'Deposit & Withdraw →';
    loadConvertMeta();
    loadConvertHistory();

    const addrEl = document.getElementById('deposit-wallet-addr');
    const qrBox = document.getElementById('deposit-qr-box');
    const uriLink = document.getElementById('deposit-solana-uri-link');
    const openAppBtn = document.getElementById('btn-open-main-wallet-app');
    const tabFaucet = document.getElementById('tab-dep-faucet');
    const expLink = document.getElementById('transfers-explorer-wallet-link');
    const ncExpLink = document.getElementById('nc-explorer-wallet-link');
    const amtEl = document.getElementById('deposit-wallet-sol');
    const modalAddr = document.getElementById('deposit-qr-modal-addr');
    const banner = document.getElementById('withdraw-mode-banner');
    const btnW = document.getElementById('btn-withdraw');
    if (!addrEl || !qrBox || !banner || !btnW) return;

    if (m.wallet) {
        addrEl.innerText = m.wallet;
        if (modalAddr) modalAddr.innerText = m.wallet;
        const solUri = buildDepositSolanaUri(m.wallet, amtEl ? amtEl.value : '');
        const qrSrc = `/api/qr-svg?data=${encodeURIComponent(solUri)}&size=360`;
        qrBox.classList.add('hp-qr-live');
        qrBox.innerHTML = `<img src="${qrSrc}" alt="Solana Deposit QR Code" class="h-full w-full rounded object-contain" onerror="handleQrImgFallback(this, '${escapeHtml(m.wallet)}')" />`;
        if (uriLink) {
            uriLink.href = solUri;
            uriLink.classList.remove('hidden');
        }
        if (openAppBtn) {
            openAppBtn.href = solUri;
            openAppBtn.classList.remove('hidden');
        }
        const expUrl = buildSolanaExplorerUrl('address', m.wallet);
        if (expLink) {
            expLink.href = expUrl;
            expLink.classList.remove('hidden');
        }
        if (ncExpLink) {
            ncExpLink.href = expUrl;
            ncExpLink.classList.remove('hidden');
        }
    } else {
        addrEl.innerText = 'Bind a wallet first';
        if (modalAddr) modalAddr.innerText = 'Bind a wallet first';
        qrBox.classList.remove('hp-qr-live');
        qrBox.innerHTML = '<span class="text-[10px] hp-text-muted">No wallet</span>';
        if (uriLink) {
            uriLink.href = '#';
            uriLink.classList.add('hidden');
        }
        if (openAppBtn) {
            openAppBtn.href = '#';
            openAppBtn.classList.add('hidden');
        }
        if (expLink) {
            expLink.href = 'https://explorer.solana.com';
            expLink.classList.add('hidden');
        }
        if (ncExpLink) {
            ncExpLink.href = 'https://explorer.solana.com';
            ncExpLink.classList.add('hidden');
        }
    }

    if (tabFaucet) {
        tabFaucet.classList.toggle('hidden', !runtimeInfo.is_devnet);
    }
    switchDepositTab(activeDepositTab, false);
    updateDepositNairaEstimate();
    syncPendingPaystackVerifyBox();

    if (m.wallet_type === 'custodial') {
        banner.innerHTML = '<strong class="hp-text">Easy Wallet active:</strong> Send SOL to any Solana wallet or withdraw to Phantom anytime.';
        btnW.disabled = false;
    } else {
        banner.innerHTML = '<strong class="hp-accent-text">Pro Wallet active:</strong> Funds stay directly inside Pollar, Phantom, or Solflare.';
        btnW.disabled = true;
    }
}

async function depositWithPollar() {
    const btn = document.getElementById('btn-deposit-pollar');
    return withButtonBusy(btn, async () => {
        const wallet = currentDash && currentDash.merchant && currentDash.merchant.wallet;
        if (!wallet) {
            showToast('Bind a wallet first.', true);
            return;
        }
        const rawVal = document.getElementById('deposit-pollar-amt')?.value || document.getElementById('deposit-wallet-sol')?.value || '0';
        const amt = parseFloat(rawVal);
        const tok = (document.getElementById('deposit-pollar-token-tab')?.value || document.getElementById('deposit-pollar-token')?.value || 'SOL').toUpperCase();
        const out = document.getElementById('deposit-result');
        if (!Number.isFinite(amt) || amt <= 0) {
            showToast('Enter a positive amount to deposit via Pollar.', true);
            return;
        }
        try {
            const res = await apiFetch('/api/dashboard/deposit/pollar', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ amount_sol: amt, token: tok }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Pollar deposit setup failed.');
            if (data.pollar_url) {
                window.open(data.pollar_url, '_blank');
                _renderDepositStatusDom(
                    out,
                    `Pollar checkout opened (${amt} ${tok}). `,
                    data.pollar_url,
                    'Open Pollar Checkout \u2192',
                    ''
                );
            }
            showToast(`Pollar checkout opened for ${amt} ${tok}.`);
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

function clearInputWallet() {
    const el = document.getElementById('input-wallet');
    el.value = '';
    el.focus();
}

async function pasteFromClipboard(targetId) {
    try {
        const text = await navigator.clipboard.readText();
        if (text && text.trim()) document.getElementById(targetId).value = text.trim();
    } catch (err) {
        const el = document.getElementById(targetId);
        el.focus();
        showToast('Press Ctrl+V to paste your Solana wallet address.', true);
    }
}

function copyBoundWallet() {
    const w = currentDash && currentDash.merchant && currentDash.merchant.wallet;
    if (!w) return;
    navigator.clipboard.writeText(w).then(() => showToast('Copied wallet address to clipboard.'));
}

function copyDepositWallet() {
    copyBoundWallet();
}

function copyDepositSolanaUri() {
    const w = currentDash && currentDash.merchant && currentDash.merchant.wallet;
    if (!w) {
        showToast('Bind a wallet first.', true);
        return;
    }
    const amtEl = document.getElementById('deposit-wallet-sol');
    const uri = buildDepositSolanaUri(w, amtEl ? amtEl.value : '');
    navigator.clipboard.writeText(uri).then(() => showToast(`Copied Solana Pay URI: ${uri}`));
}

async function checkDepositBalance() {
    try {
        await refreshDashboard();
        const bal = (currentDash && currentDash.wallet_balance_sol != null) ? Number(currentDash.wallet_balance_sol).toFixed(4) : '0.0000';
        const usdc = (currentDash && currentDash.wallet_balance_usdc != null) ? Number(currentDash.wallet_balance_usdc).toFixed(2) : '0.00';
        showToast(`Live balance refreshed: ${bal} SOL / ${usdc} USDC.`);
    } catch (e) {
        showToast(e.message || 'Could not refresh balance.', true);
    }
}

function _renderDepositStatusDom(out, prefixText, linkHref, linkLabel, suffixText = '') {
    if (!out) return;
    out.textContent = prefixText || '';
    if (linkHref && linkLabel) {
        const a = document.createElement('a');
        a.href = String(linkHref);
        if (/^https?:\/\//i.test(String(linkHref)) || String(linkHref).startsWith('/')) {
            a.target = '_blank';
            a.rel = 'noreferrer';
        }
        a.className = 'underline font-semibold';
        a.textContent = linkLabel;
        out.appendChild(a);
    }
    if (suffixText) {
        out.appendChild(document.createTextNode(suffixText));
    }
    out.classList.remove('hidden');
}

async function depositFromMainWallet() {
    const btn = document.getElementById('btn-deposit-main-wallet');
    return withButtonBusy(btn, async () => {
        const wallet = currentDash && currentDash.merchant && currentDash.merchant.wallet;
        if (!wallet) {
            showToast('Bind a Custodial or Non-Custodial wallet first.', true);
            return;
        }
        const amt = parseFloat(document.getElementById('deposit-wallet-sol')?.value || '0');
        const tok = getSelectedDepositToken();
        const out = document.getElementById('deposit-result');
        if (!Number.isFinite(amt) || amt <= 0) {
            showToast(`Enter a positive ${tok} amount to transfer from your main wallet.`, true);
            return;
        }

        const provider = (window.phantom && window.phantom.solana)
            || (window.solflare && window.solflare.isSolflare ? window.solflare : null)
            || (window.backpack && window.backpack.solana)
            || window.solana
            || null;

        let senderPubkey = '';
        if (tok === 'SOL' && provider && typeof provider.connect === 'function') {
            try {
                await provider.connect();
                senderPubkey = provider.publicKey ? provider.publicKey.toString() : '';
            } catch (err) {
                showToast(err?.message || 'Wallet connection cancelled. Use QR or Open Wallet App instead.', true);
                return;
            }
        }

        try {
            const payload = { amount_sol: amt, token: tok };
            if (senderPubkey) payload.sender_pubkey = senderPubkey;
            const res = await apiFetch('/api/dashboard/deposit/prepare-transfer', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Could not prepare main-wallet deposit.');

            // If desktop wallet + web3 available, sign & confirm right in-page; else open /sign/{tx_id}
            if (data.unsigned_tx_b64 && data.tx_id && provider && typeof window.solanaWeb3 !== 'undefined' && typeof provider.signAndSendTransaction === 'function') {
                try {
                    const raw = atob(data.unsigned_tx_b64);
                    const bytes = new Uint8Array(raw.length);
                    for (let i = 0; i < raw.length; i += 1) bytes[i] = raw.charCodeAt(i);
                    const txObj = window.solanaWeb3.Transaction.from(bytes);
                    const signedRes = await provider.signAndSendTransaction(txObj);
                    const txSig = (signedRes && signedRes.signature) ? signedRes.signature : String(signedRes || '');
                    if (txSig) {
                        const confRes = await apiFetch(`/api/tx/${encodeURIComponent(data.tx_id)}/confirm`, {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ signature: txSig }),
                        });
                        const confData = await confRes.json().catch(() => ({}));
                        await refreshDashboard();
                        _renderDepositStatusDom(
                            out,
                            `Funded ${amt} SOL from main wallet! `,
                            confData.explorer_url || buildSolanaExplorerUrl('tx', txSig),
                            'View TX \u2192',
                            ''
                        );
                        showToast(`Received ${amt} SOL from your main wallet.`);
                        return;
                    }
                } catch (inlineErr) {
                    // Fall back cleanly to /sign/{tx_id} page if user prefers signing there
                }
            }

            if (data.sign_url) {
                window.open(data.sign_url, '_blank');
                _renderDepositStatusDom(
                    out,
                    `Transfer ready for ${amt} ${tok} from ${senderPubkey.slice(0, 6)}... `,
                    data.sign_url,
                    'Approve & Sign Transfer \u2192',
                    ' (click Refresh after signing).'
                );
                showToast(`Opened signing page to send ${amt} ${tok} from your main wallet.`);
            } else {
                const payUrl = data.solana_pay_url || buildDepositSolanaUri(wallet, amt, tok);
                const qrBox = document.getElementById('deposit-qr-box');
                const uriLink = document.getElementById('deposit-solana-uri-link');
                const openAppBtn = document.getElementById('btn-open-main-wallet-app');
                if (payUrl) {
                    if (qrBox) {
                        const img = qrBox.querySelector('img');
                        if (img) img.src = `/api/qr-svg?data=${encodeURIComponent(payUrl)}&size=360`;
                    }
                    if (uriLink) {
                        uriLink.href = payUrl;
                        uriLink.classList.remove('hidden');
                    }
                    if (openAppBtn) {
                        openAppBtn.href = payUrl;
                        openAppBtn.classList.remove('hidden');
                    }
                }
                _renderDepositStatusDom(
                    out,
                    `Ready to receive ${amt} ${tok}. Copy your address, scan QR, or `,
                    payUrl,
                    'Open in Phantom / Solflare App \u2192',
                    ''
                );
                openDepositQrModal();
                showToast(`Scan QR or tap Open App to send ${amt} ${tok} from your main wallet.`);
            }
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

function toggleWithdrawAllInput() {
    const checked = document.getElementById('withdraw-all').checked;
    const amtEl = document.getElementById('withdraw-amount');
    if (!amtEl) return;
    amtEl.disabled = checked;
    if (checked) amtEl.value = '';
}

async function depositDevnetFaucet() {
    const btn = document.getElementById('btn-deposit-faucet');
    return withButtonBusy(btn, async () => {
        const out = document.getElementById('deposit-result');
        try {
            const res = await apiFetch('/api/dashboard/deposit/faucet', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ amount_sol: 0.5 }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Devnet faucet failed.');
            if (out) {
                out.innerHTML = `Credited ${data.amount_sol} SOL &bull; <a href="${escapeHtml(data.explorer_url)}" target="_blank" rel="noreferrer" class="underline font-semibold">View TX &rarr;</a>`;
                out.classList.remove('hidden');
            }
            await refreshDashboard();
            showToast(`Added ${data.amount_sol} Devnet SOL to your wallet.`);
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

async function depositWithPaystack() {
    const btn = document.getElementById('btn-deposit-paystack');
    return withButtonBusy(btn, async () => {
        const amt = parseFloat(document.getElementById('deposit-paystack-sol').value || '0');
        const out = document.getElementById('deposit-result');
        if (!amt || amt <= 0) {
            showToast('Enter a positive SOL amount to buy via Paystack.', true);
            return;
        }
        try {
            const res = await apiFetch('/api/dashboard/deposit/paystack', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ amount_sol: amt }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Paystack deposit failed.');

            const ref = String(data.reference || '').trim();
            if (ref) {
                try { localStorage.setItem(PENDING_DEPOSIT_REF_KEY, ref); } catch (e) {}
                const verifyInp = document.getElementById('deposit-paystack-verify-ref');
                const verifyBox = document.getElementById('deposit-paystack-verify-box');
                if (verifyInp) verifyInp.value = ref;
                if (verifyBox) verifyBox.classList.remove('hidden');
            }

            if (data.checkout_url && !data.demo_mode) {
                window.open(data.checkout_url, '_blank');
            }

            const nairaFmt = Number(data.amount_naira || 0).toLocaleString('en-US');
            if (out) {
                if (data.demo_mode) {
                    out.innerHTML = `Paystack demo order created (<code class="mono">${escapeHtml(ref)}</code>, &#8358;${nairaFmt}). Click <strong>Verify &amp; Credit SOL</strong> above to simulate verification.`;
                } else {
                    _renderDepositStatusDom(
                        out,
                        `Paystack checkout opened (${ref}, ₦${nairaFmt}). Complete payment, then click Verify & Credit SOL above or `,
                        data.checkout_url,
                        'Re-open Paystack Checkout \u2192',
                        ''
                    );
                }
                out.classList.remove('hidden');
            }
            showToast(
                data.demo_mode
                    ? `Demo Paystack order ${ref} ready (₦${nairaFmt}). Click Verify & Credit SOL.`
                    : `Paystack checkout opened for ${amt} SOL (₦${nairaFmt}).`
            );
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

async function verifyPaystackDeposit(refOverride = '', silentPending = false) {
    const btn = document.getElementById('btn-verify-paystack-deposit');
    const inp = document.getElementById('deposit-paystack-verify-ref');
    const out = document.getElementById('deposit-result');
    const ref = String(refOverride || (inp ? inp.value : '') || '').trim().toUpperCase();
    if (!ref) {
        showToast('Enter your Paystack deposit reference (DEP-...) first.', true);
        if (inp) inp.focus();
        return;
    }

    const run = async () => {
        try {
            const res = await apiFetch('/api/dashboard/deposit/paystack/verify', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ reference: ref }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Paystack verification failed.');

            if (data.verified && data.fulfilled) {
                clearPendingPaystackDepositRef();
                await refreshDashboard();
                _renderDepositStatusDom(
                    out,
                    `${data.message || `Credited ${data.amount_sol} SOL!`} `,
                    data.explorer_url || '',
                    data.explorer_url ? 'View Solana TX \u2192' : '',
                    ''
                );
                showToast(data.message || `Credited ${data.amount_sol} SOL to your wallet.`);
            } else if (data.verified && !data.fulfilled) {
                if (out) {
                    out.textContent = data.message || 'Payment verified! Treasury refill is in progress; keep your reference and retry shortly.';
                    out.classList.remove('hidden');
                }
                showToast(data.message || 'Payment confirmed! SOL delivery queued.', 'info');
            } else {
                if (out) {
                    out.textContent = data.message || 'Payment is not confirmed on Paystack yet. Complete checkout first, then click Verify again.';
                    out.classList.remove('hidden');
                }
                if (!silentPending) {
                    showToast(data.message || 'Payment not confirmed on Paystack yet.', 'info');
                }
            }
        } catch (e) {
            showToast(e.message || 'Could not verify Paystack deposit.', true);
        }
    };

    if (btn) {
        return withButtonBusy(btn, run);
    }
    return run();
}

async function handlePaystackDepositRedirectOnBoot(isAuthed) {
    if (!isAuthed) return;
    let depRef = '';
    try {
        const params = new URLSearchParams(window.location.search || '');
        const raw = (params.get('deposit_ref') || params.get('reference') || params.get('trxref') || '').trim();
        if (raw.toUpperCase().startsWith('DEP-')) {
            depRef = raw.toUpperCase();
            params.delete('deposit_ref');
            params.delete('reference');
            params.delete('trxref');
            const qs = params.toString();
            const cleanUrl = `${window.location.pathname}${qs ? `?${qs}` : ''}${window.location.hash || ''}`;
            window.history.replaceState({}, '', cleanUrl);
        }
    } catch (e) {}

    if (depRef) {
        try { localStorage.setItem(PENDING_DEPOSIT_REF_KEY, depRef); } catch (e) {}
        navigatePage('transfers');
        switchDepositTab('paystack', false);
        const inp = document.getElementById('deposit-paystack-verify-ref');
        const box = document.getElementById('deposit-paystack-verify-box');
        if (inp) inp.value = depRef;
        if (box) box.classList.remove('hidden');
        await verifyPaystackDeposit(depRef, false);
    } else {
        syncPendingPaystackVerifyBox();
    }
}

async function withdrawToPhantom(skipConfirm = false) {
    const destination_wallet = document.getElementById('withdraw-dest').value.trim();
    const withdraw_all = document.getElementById('withdraw-all').checked;
    const amountVal = parseFloat(document.getElementById('withdraw-amount').value || '0');
    const out = document.getElementById('withdraw-result');

    if (!destination_wallet) {
        showToast('Paste your Phantom or external Solana public address first.', true);
        return;
    }
    if (!withdraw_all && (!amountVal || amountVal <= 0)) {
        showToast('Enter a valid SOL amount or check Withdraw ALL.', true);
        return;
    }

    if (withdraw_all && !skipConfirm) {
        openConfirmModal({
            title: 'Withdraw Entire SOL Balance?',
            body: `You are about to sweep your full custodial SOL balance (minus network fee) to ${destination_wallet}. This on-chain transfer cannot be reversed.`,
            confirmLabel: 'Withdraw All SOL',
            danger: true,
            onConfirm: () => withdrawToPhantom(true),
        });
        return;
    }

    const btn = document.getElementById('btn-withdraw');
    return withButtonBusy(btn, async () => {
        try {
            const res = await apiFetch('/api/dashboard/withdraw', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    destination_wallet,
                    amount_sol: withdraw_all ? null : amountVal,
                    withdraw_all,
                }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Withdrawal failed.');
            if (out) {
                out.innerHTML = `Withdrew ${data.amount_sol} SOL &bull; <a href="${escapeHtml(data.explorer_url)}" target="_blank" rel="noreferrer" class="underline font-semibold">View Solana TX &rarr;</a>`;
                out.classList.remove('hidden');
            }
            document.getElementById('withdraw-amount').value = '';
            document.getElementById('withdraw-all').checked = false;
            toggleWithdrawAllInput();
            await refreshDashboard();
            showToast(`Withdrew ${data.amount_sol} SOL to ${destination_wallet.slice(0, 8)}...!`);
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

/* ==========================================================================
   Interactive Bot Playground & Contextual Tap-Reply Chips
   ========================================================================== */

function formatWhatsAppBubbleHtml(text) {
    let html = escapeHtml(text || '');
    html = html.replace(/`([^`\n]+)`/g, '<code class="mono rounded px-1 py-0.5 text-[11px] hp-subcard">$1</code>');
    html = html.replace(/\*([^*\n]+)\*/g, '<strong>$1</strong>');
    html = html.replace(/(^|[\s(])_([^_\n]+)_($|[\s).,!?])/g, '$1<em class="hp-text-muted">$2</em>$3');
    return html;
}

function appendPlaygroundBubble(text, isUser) {
    const log = document.getElementById('pg-chat-log');
    if (!log) return;
    const emptyState = document.getElementById('pg-empty-hint');
    if (emptyState) emptyState.remove();

    const div = document.createElement('div');
    div.className = isUser ? 'hp-chat-bubble-user' : 'hp-chat-bubble-bot';
    if (isUser) {
        div.innerText = text;
    } else {
        div.innerHTML = formatWhatsAppBubbleHtml(text);
    }
    log.appendChild(div);
    log.scrollTop = log.scrollHeight;
}

function updatePlaygroundTapChips(replyText) {
    const wrap = document.getElementById('pg-tap-chips');
    if (!wrap) return;
    const text = String(replyText || '');
    const chips = [];
    const seen = new Set();

    const addChip = (cmd, role = 'buyer', label = null) => {
        const key = `${role}:${cmd}`;
        if (seen.has(key)) return;
        seen.add(key);
        chips.push({ cmd, role, label: label || cmd });
    };

    const confirmMatch = text.match(/(?:!confirm|confirm\s+(?:order|request)?)\s+#?([A-Za-z0-9_-]+)/i);
    if (confirmMatch) {
        addChip(`Confirm order ${confirmMatch[1]}`, 'merchant', `Confirm #${confirmMatch[1]} (Merchant)`);
    }
    const paidMatch = text.match(/(?:!paid|i\s+paid)\s+([A-Za-z0-9_-]+)/i);
    if (paidMatch) {
        addChip(`I paid ${paidMatch[1]}`, 'buyer');
    }
    const verifyMatch = text.match(/(?:!verify|\bverify)\s+(tx_[A-Za-z0-9_-]+)/i);
    if (verifyMatch) {
        addChip(`Verify ${verifyMatch[1]}`, 'buyer');
    }

    if (/!buy|\bbuy\s+\d/i.test(text) || /stock/i.test(text)) {
        addChip('Buy 0.05 SOL', 'buyer');
    }
    if (/!balance|\bbalance\b/i.test(text) || confirmMatch) {
        addChip('Check my balance', 'merchant');
    }
    addChip('Show my wallet', 'buyer', 'My wallet');
    addChip('Check stock', 'buyer');
    addChip('What can you do?', 'buyer');

    wrap.innerHTML = `<span class="text-[11px] hp-text-muted">Quick replies:</span>` + chips.slice(0, 5).map(c =>
        `<div class="inline-flex"><button type="button" onclick="runPlaygroundPreset('${escapeHtml(c.cmd)}', '${escapeHtml(c.role)}')" class="btn-snap hp-chip-btn">${escapeHtml(c.label)}</button></div>`
    ).join('');
}

function clearPlaygroundChat() {
    clearToast();
    const log = document.getElementById('pg-chat-log');
    if (log) {
        log.innerHTML = '<div id="pg-empty-hint" class="text-center py-6 text-xs hp-text-muted">Pick a preset or type naturally (<code class="mono">Buy 0.1 SOL</code>, <code class="mono">Check my balance</code>).</div>';
    }
    updatePlaygroundTapChips('');
}

async function sendPlaygroundMessage(roleOverride = null) {
    const input = document.getElementById('pg-input');
    const roleEl = document.getElementById('pg-role');
    const btn = document.getElementById('btn-pg-send');
    if (!input) return;

    const message = input.value.trim();
    const role = roleOverride || (roleEl ? roleEl.value : 'buyer');
    if (!message) {
        showToast('Type a WhatsApp command or natural message to test.', true);
        input.focus();
        return;
    }

    clearToast();
    appendPlaygroundBubble(message, true);
    input.value = '';

    return withButtonBusy(btn, async () => {
        try {
            const res = await apiFetch('/api/dashboard/playground', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ message, role }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Playground simulation failed.');
            const reply = data.reply_text || 'No bot reply generated.';
            appendPlaygroundBubble(reply, false);
            updatePlaygroundTapChips(reply);
            apiFetch('/api/dashboard/gamification').then(r => r.ok ? r.json() : null).then(g => {
                if (g) renderGamification(g.gamification || g.progression || g);
            }).catch(() => {});
        } catch (e) {
            appendPlaygroundBubble(`Error: ${e.message}`, false);
        } finally {
            input.focus();
        }
    });
}

async function runPlaygroundPreset(cmdText, role = null) {
    const input = document.getElementById('pg-input');
    if (input) input.value = cmdText;
    await sendPlaygroundMessage(role);
}

/* ==========================================================================
   Platform Founder Admin Overview & T+1 Settlement Queue
   ========================================================================== */

async function loadAdminOverview(manual = false) {
    if (!currentDash || !currentDash.is_admin) return;
    const run = async () => {
        try {
            const res = await apiFetch('/api/admin/overview');
            if (!res.ok) return;
            const payload = await res.json();
            renderAdminStats(payload.stats || {});
            if (manual) showToast('Platform admin metrics refreshed.');
        } catch (e) {
            if (manual) showToast('Could not load admin metrics.', true);
        }
    };
    if (manual) {
        return withButtonBusy(document.getElementById('btn-admin-refresh'), run);
    }
    return run();
}

function renderAdminStats(s) {
    const qUsers = document.getElementById('quick-admin-users');
    const qMerchants = document.getElementById('quick-admin-merchants');
    const qWa = document.getElementById('quick-admin-wa');
    if (qUsers) qUsers.innerText = s.total_bot_users ?? 0;
    if (qMerchants) qMerchants.innerText = s.total_merchants ?? 0;
    if (qWa) qWa.innerText = s.active_whatsapp_sessions ?? 0;

    const setTxt = (id, val) => { const el = document.getElementById(id); if (el) el.innerText = val; };
    setTxt('admin-total-bot-users', s.total_bot_users ?? 0);
    setTxt('admin-custodial-noncustodial', `${s.custodial_bot_users ?? 0} cust • ${s.non_custodial_bot_users ?? 0} ext`);
    setTxt('admin-total-merchants', s.total_merchants ?? 0);
    setTxt('admin-active-wa', `${s.online_whatsapp_sessions ?? 0} / ${s.active_whatsapp_sessions ?? 0}`);
    setTxt('admin-orders-vol', `₦${Number(s.completed_naira_volume || 0).toLocaleString()}`);
    setTxt('admin-p2p-summary', `${s.completed_orders ?? 0} orders • ${s.total_p2p_requests ?? 0} P2P`);
    setTxt('admin-active-licenses', s.active_licenses ?? 0);
    setTxt('admin-bounties-count', `${s.total_bounties ?? 0} bounties`);

    setTxt('admin-t1-pending-naira', `₦${Number(s.pending_t1_naira || 0).toLocaleString()}`);
    setTxt('admin-t1-pending-count', `${s.pending_t1_count ?? 0} held order(s)`);
    setTxt('admin-t1-settled-naira', `₦${Number(s.settled_t1_naira || 0).toLocaleString()}`);

    const rb = s.routing_breakdown || {};
    setTxt('admin-count-own-ps', rb.own_paystack ?? 0);
    setTxt('admin-count-t1', rb.platform_paystack_t1 ?? 0);
    setTxt('admin-count-opay-dm', rb.own_opay_manual ?? 0);

    const t1Body = document.getElementById('admin-t1-queue-body');
    if (t1Body) {
        const queue = Array.isArray(s.pending_t1_queue) ? s.pending_t1_queue : [];
        t1Body.innerHTML = queue.length
            ? queue.map((q, idx) => {
                const inputId = `admin-settle-ref-${idx}`;
                const bankStr = `${escapeHtml(q.payout_bank_name || 'Bank')} • ${escapeHtml(q.payout_account_number || '-')} (${escapeHtml(q.payout_account_name || '-')})`;
                return `<tr>
                    <td class="mono font-semibold hp-text">${escapeHtml(q.reference)}<div class="text-[10px] hp-text-muted">${escapeHtml((q.settlement_due_at || q.completed_at || '').slice(0, 16).replace('T', ' '))}</div></td>
                    <td><div class="font-semibold hp-text">${escapeHtml(q.merchant_name || 'Merchant')}</div><div class="mono text-[10px] hp-text-muted">${escapeHtml(q.merchant_phone || '')}</div></td>
                    <td>${bankStr}</td>
                    <td class="mono font-semibold hp-text">&#8358;${Number(q.amount_naira || 0).toLocaleString()}<div class="text-[10px] hp-text-muted">${Number(q.amount_sol || 0).toFixed(4)} SOL</div></td>
                    <td>
                        <div class="flex items-center gap-2">
                            <input id="${inputId}" type="text" placeholder="Bank Payout Ref" value="BANK-${escapeHtml((q.reference || '').slice(-6))}"
                                class="hp-input mono w-32 px-2 py-1 text-[11px]">
                            <button type="button" onclick="adminSettleT1Order('${escapeHtml(q.reference)}', '${inputId}', this)"
                                class="btn-snap hp-btn-primary px-2.5 py-1 text-[11px] whitespace-nowrap">
                                Mark Settled
                            </button>
                        </div>
                    </td>
                </tr>`;
            }).join('')
            : '<tr><td colspan="5" class="py-4 text-center hp-text-muted">No pending T+1 payouts in queue.</td></tr>';
    }

    const mBody = document.getElementById('admin-merchants-body');
    if (mBody) {
        const merchants = s.merchants || [];
        mBody.innerHTML = merchants.length
            ? merchants.map(mr => {
                const payout = mr.payment_routing_mode === 'platform_paystack_t1'
                    ? `${escapeHtml(mr.payout_bank_name || 'Bank')} • ${escapeHtml(mr.payout_account_number || '-')} (${escapeHtml(mr.payout_account_name || '-')})`
                    : (mr.payout_account_number ? `${escapeHtml(mr.payout_bank_name)} ${escapeHtml(mr.payout_account_number)}` : 'Direct / N/A');
                const modeText = mr.payment_routing_mode === 'own_paystack'
                    ? 'Own Paystack'
                    : (mr.payment_routing_mode === 'platform_paystack_t1' ? 'Solabort T+1' : 'Own Bank Transfer (DM)');
                return `<tr>
                    <td class="font-medium hp-text">${escapeHtml(mr.name)}<div class="text-[10px] hp-text-muted">${escapeHtml(mr.email)}</div></td>
                    <td class="mono">${escapeHtml(mr.phone)} ${mr.phone_verified ? '<span class="hp-accent-text">&#10003;</span>' : ''}</td>
                    <td>${escapeHtml(mr.wallet_type)}<div class="mono text-[10px] hp-text-muted">${escapeHtml((mr.wallet || '').slice(0, 10) || 'Pending')}</div></td>
                    <td class="font-medium hp-text">${modeText}</td>
                    <td>${payout}</td>
                    <td class="mono hp-text-muted">${escapeHtml(mr.wa_status)}</td>
                </tr>`;
            }).join('')
            : '<tr><td colspan="6" class="py-4 text-center hp-text-muted">No merchants registered yet.</td></tr>';
    }

    const uBody = document.getElementById('admin-bot-users-body');
    if (uBody) {
        const bUsers = s.recent_bot_users || [];
        uBody.innerHTML = bUsers.length
            ? bUsers.map(bu => `<tr>
                <td class="mono hp-text">${escapeHtml(bu.handle)}</td>
                <td>${escapeHtml(bu.wallet_type)}</td>
                <td class="mono hp-text-muted">${escapeHtml((bu.pubkey || '').slice(0, 18))}...</td>
                <td class="mono hp-text-muted">${escapeHtml((bu.created_at || '').slice(0, 10))}</td>
            </tr>`).join('')
            : '<tr><td colspan="4" class="py-4 text-center hp-text-muted">No bot users recorded yet.</td></tr>';
    }
}

async function adminSettleT1Order(reference, inputId, btnEl) {
    const inp = document.getElementById(inputId);
    const payout_reference = inp ? inp.value.trim() : '';
    if (!payout_reference) {
        showToast('Enter the bank transfer payout reference first.', true);
        if (inp) inp.focus();
        return;
    }

    return withButtonBusy(btnEl, async () => {
        try {
            const res = await apiFetch(`/api/admin/settlements/${encodeURIComponent(reference)}/settle`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ payout_reference }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Could not mark order settled.');
            if (data.stats) {
                renderAdminStats(data.stats);
            } else {
                await loadAdminOverview(false);
            }
            await refreshDashboard();
            showToast(`Marked ${reference} as SETTLED (${payout_reference}).`);
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

/* ==========================================================================
   Coin Swap (Jupiter) & SOL -> Naira Bank Cashout (Off-Ramp)
   ========================================================================== */

let convertMetaLoaded = false;
let convertBuybackRate = 90695;
let sellResolveTimer = null;

async function loadConvertMeta() {
    if (convertMetaLoaded) {
        updateSellNairaEstimate();
        return;
    }
    const sel = document.getElementById('sell-bank-select');
    if (!sel) return;
    try {
        const res = await apiFetch('/api/dashboard/convert/meta');
        if (!res.ok) return;
        const data = await res.json();
        convertMetaLoaded = true;
        if (data.buyback_rate) {
            convertBuybackRate = Number(data.buyback_rate) || convertBuybackRate;
        }
        const badge = document.getElementById('convert-buyback-badge');
        if (badge) {
            badge.innerText = `Buyback: ₦${Math.round(convertBuybackRate).toLocaleString('en-US')} / SOL`;
        }
        const pill = document.getElementById('swap-cluster-pill');
        if (pill) {
            pill.innerText = data.live_swap_ready ? 'Jupiter Mainnet' : 'Jupiter Quote';
        }
        const tokens = Array.isArray(data.tokens) ? data.tokens : [];
        const fromSel = document.getElementById('swap-from-token');
        const toSel = document.getElementById('swap-to-token');
        if (tokens.length && fromSel && toSel) {
            const prevFrom = fromSel.value || 'SOL';
            const prevTo = toSel.value || 'USDC';
            const optsHtml = tokens.map(
                t => `<option value="${escapeHtml(t.symbol)}">${escapeHtml(t.symbol)} (${escapeHtml(t.name)})</option>`
            ).join('');
            fromSel.innerHTML = optsHtml;
            toSel.innerHTML = optsHtml;
            fromSel.value = tokens.some(t => t.symbol === prevFrom) ? prevFrom : 'SOL';
            toSel.value = tokens.some(t => t.symbol === prevTo) ? prevTo : 'USDC';
        }
        const banks = Array.isArray(data.banks) ? data.banks : [];
        if (banks.length && sel.options.length <= 1) {
            sel.innerHTML = '<option value="">Select bank...</option>' + banks.map(
                b => `<option value="${escapeHtml(b.code)}" data-name="${escapeHtml(b.name)}">${escapeHtml(b.name)}</option>`
            ).join('');
        }
        updateSellNairaEstimate();
    } catch (e) {}
}

function updateSellNairaEstimate() {
    const estEl = document.getElementById('sell-ngn-est');
    const inp = document.getElementById('sell-sol-amount');
    if (!estEl || !inp) return;
    const amt = parseFloat(inp.value || '0');
    if (!Number.isFinite(amt) || amt <= 0) {
        estEl.innerText = '≈ ₦0';
        return;
    }
    estEl.innerText = `≈ ₦${Math.round(amt * convertBuybackRate).toLocaleString('en-US')}`;
}

async function fetchSwapQuote() {
    const btn = document.getElementById('btn-swap-quote');
    const box = document.getElementById('swap-quote-preview');
    const amount = parseFloat((document.getElementById('swap-amount') || {}).value || '0');
    const from_token = (document.getElementById('swap-from-token') || {}).value || 'SOL';
    const customMint = ((document.getElementById('swap-custom-to-mint') || {}).value || '').trim();
    const to_token = customMint || ((document.getElementById('swap-to-token') || {}).value || 'USDC');
    if (!Number.isFinite(amount) || amount <= 0) {
        showToast('Enter a valid amount to swap.', true);
        return;
    }
    if (from_token === to_token) {
        showToast('Choose two different coins.', true);
        return;
    }
    return withButtonBusy(btn, async () => {
        try {
            const res = await apiFetch('/api/dashboard/swap/quote', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ from_token, to_token, amount }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Could not fetch swap quote.');
            const q = data.quote;
            if (box) {
                box.classList.remove('hidden');
                box.innerHTML = `<div class="font-semibold hp-text">${q.in_amount} ${escapeHtml(q.from_token)} &rarr; ~${q.out_amount} ${escapeHtml(q.to_token)}</div>`
                    + `<div class="mt-0.5 hp-text-muted">Rate: 1 ${escapeHtml(q.from_token)} &approx; ${q.rate} ${escapeHtml(q.to_token)} &bull; ${escapeHtml(q.route_label || 'Jupiter')}</div>`;
            }
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

async function executeCoinSwap() {
    const btn = document.getElementById('btn-swap-execute');
    const out = document.getElementById('swap-result');
    const amount = parseFloat((document.getElementById('swap-amount') || {}).value || '0');
    const from_token = (document.getElementById('swap-from-token') || {}).value || 'SOL';
    const customMint = ((document.getElementById('swap-custom-to-mint') || {}).value || '').trim();
    const to_token = customMint || ((document.getElementById('swap-to-token') || {}).value || 'USDC');
    if (!Number.isFinite(amount) || amount <= 0) {
        showToast('Enter a valid amount to swap.', true);
        return;
    }
    if (from_token === to_token) {
        showToast('Choose two different coins.', true);
        return;
    }
    return withButtonBusy(btn, async () => {
        try {
            const res = await apiFetch('/api/dashboard/swap/execute', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ from_token, to_token, amount }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Swap failed.');
            const r = data.result || {};
            if (out) {
                out.classList.remove('hidden');
                let html = escapeHtml(r.message || 'Swap recorded.');
                if (data.sign_url) {
                    html += ` <a href="${escapeHtml(data.sign_url)}" target="_blank" rel="noreferrer" class="hp-tx-link">Sign in Phantom &nearr;</a>`;
                } else if (r.explorer_url) {
                    html += ` <a href="${escapeHtml(r.explorer_url)}" target="_blank" rel="noreferrer" class="hp-tx-link">Explorer &nearr;</a>`;
                }
                out.innerHTML = html;
            }
            showToast(r.executed_on_chain ? 'Swap confirmed on-chain!' : 'Swap quote recorded.');
            await loadConvertHistory();
            checkDepositBalance();
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

function onSellAccountInput() {
    const inp = document.getElementById('sell-account-number');
    if (!inp) return;
    let digits = (inp.value || '').replace(/\D/g, '');
    if (digits.length === 11 && digits.startsWith('0')) {
        digits = digits.slice(1);
    }
    if (digits !== inp.value) inp.value = digits;
    if (sellResolveTimer) clearTimeout(sellResolveTimer);
    if (digits.length === 10) {
        sellResolveTimer = setTimeout(() => resolveSellBankAccount(), 350);
    }
}

async function resolveSellBankAccount() {
    const acctInp = document.getElementById('sell-account-number');
    const bankSel = document.getElementById('sell-bank-select');
    const nameInp = document.getElementById('sell-account-name');
    const statusEl = document.getElementById('sell-resolve-status');
    if (!acctInp || !bankSel) return;
    const digits = (acctInp.value || '').replace(/\D/g, '');
    const bank_code = bankSel.value || '';
    const bank_name = bankSel.options[bankSel.selectedIndex] ? bankSel.options[bankSel.selectedIndex].text : '';
    if (digits.length !== 10 || !bank_code) return;
    if (statusEl) statusEl.innerText = 'Verifying bank account...';
    try {
        const res = await apiFetch('/api/dashboard/sell/resolve-account', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ account_number: digits, bank_code, bank_name }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Could not resolve account.');
        if (data.account_name && nameInp) {
            nameInp.value = data.account_name;
        }
        if (statusEl) {
            statusEl.innerText = data.verified
                ? `Verified: ${data.account_name}`
                : (data.message || 'Enter account name manually.');
        }
    } catch (e) {
        if (statusEl) statusEl.innerText = e.message;
    }
}

async function submitSellToBank() {
    const btn = document.getElementById('btn-sell-sol');
    const out = document.getElementById('sell-result');
    const amount_sol = parseFloat((document.getElementById('sell-sol-amount') || {}).value || '0');
    const bankSel = document.getElementById('sell-bank-select');
    const bank_code = bankSel ? bankSel.value : '';
    const bank_name = (bankSel && bankSel.selectedIndex > 0) ? bankSel.options[bankSel.selectedIndex].text : '';
    const account_number = ((document.getElementById('sell-account-number') || {}).value || '').replace(/\D/g, '');
    const account_name = ((document.getElementById('sell-account-name') || {}).value || '').trim();

    if (!Number.isFinite(amount_sol) || amount_sol <= 0) {
        showToast('Enter a valid SOL amount to sell.', true);
        return;
    }
    if (!bank_code || account_number.length < 10) {
        showToast('Select your bank and enter a 10-digit account number.', true);
        return;
    }

    return withButtonBusy(btn, async () => {
        try {
            const res = await apiFetch('/api/dashboard/sell', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ amount_sol, bank_code, bank_name, account_number, account_name }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Sell order failed.');
            const ord = data.sell_order || {};
            if (out) {
                out.classList.remove('hidden');
                let html = `Order #${ord.id || ''}: ${ord.amount_sol} SOL &rarr; &#8358;${Math.round(ord.amount_naira || 0).toLocaleString('en-US')} (${escapeHtml(ord.status || '')}). `;
                if (data.sign_url) {
                    html += `<a href="${escapeHtml(data.sign_url)}" target="_blank" rel="noreferrer" class="hp-tx-link">Sign in Phantom &nearr;</a>`;
                } else if (data.explorer_url) {
                    html += `<a href="${escapeHtml(data.explorer_url)}" target="_blank" rel="noreferrer" class="hp-tx-link">View SOL Tx &nearr;</a>`;
                }
                out.innerHTML = html;
            }
            showToast(data.message || 'Sell order created.');
            await loadConvertHistory();
            checkDepositBalance();
        } catch (e) {
            showToast(e.message, true);
        }
    });
}

async function loadConvertHistory() {
    const listEl = document.getElementById('convert-history-list');
    if (!listEl) return;
    try {
        const res = await apiFetch('/api/dashboard/convert/history');
        if (!res.ok) return;
        const data = await res.json();
        const swaps = Array.isArray(data.swaps) ? data.swaps : [];
        const sells = Array.isArray(data.sells) ? data.sells : [];
        const rows = [];

        sells.slice(0, 6).forEach(s => {
            const payoutBtn = s.status === 'SOL_RECEIVED'
                ? `<button type="button" onclick="markSellPaidOut(${s.id}, this)" class="hp-link-subtle text-[11px]">Mark Paid Out</button>`
                : '';
            rows.push(
                `<div class="hp-subcard flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-[11px]">`
                + `<div><span class="font-semibold hp-text">SELL #${s.id}</span> &bull; <span class="mono">${s.amount_sol} SOL &rarr; &#8358;${Math.round(s.amount_naira || 0).toLocaleString('en-US')}</span> &bull; ${escapeHtml(s.bank_name || '')} <span class="mono">${escapeHtml(s.account_number || '')}</span></div>`
                + `<div class="flex items-center gap-2"><span class="mono hp-badge text-[10px]">${escapeHtml(s.status || '')}</span>${payoutBtn}</div>`
                + `</div>`
            );
        });

        swaps.slice(0, 6).forEach(sw => {
            rows.push(
                `<div class="hp-subcard flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-[11px]">`
                + `<div><span class="font-semibold hp-text">SWAP</span> &bull; <span class="mono">${sw.in_amount} ${escapeHtml(sw.from_token)} &rarr; ~${sw.out_amount} ${escapeHtml(sw.to_token)}</span> &bull; ${escapeHtml(sw.route_label || 'Jupiter')}</div>`
                + `<span class="mono hp-badge text-[10px]">${escapeHtml(sw.status || '')}</span>`
                + `</div>`
            );
        });

        listEl.innerHTML = rows.length ? rows.join('') : 'No swaps or cashouts yet.';
    } catch (e) {}
}

async function markSellPaidOut(orderId, btnEl) {
    return withButtonBusy(btnEl, async () => {
        try {
            const res = await apiFetch(`/api/dashboard/sell/${encodeURIComponent(orderId)}/payout`, { method: 'POST' });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Could not confirm payout.');
            showToast(`Sell order #${orderId} marked PAID OUT.`);
            await loadConvertHistory();
        } catch (e) {
            showToast(e.message, true);
        }
    });
}
