"""
tests/test_tier6_audit_regressions.py
Adversarial regression suite verifying:
- T6-01: Paystack Buy SOL (DEP-*) end-to-end (callback_url, live platform rate, ownership lock,
         in-portal /api/dashboard/deposit/paystack/verify, underfunded recovery, anti-double-spend,
         and WhatsApp `I paid DEP-...` working under both own_opay_manual and own_paystack modes)
- T6-02: Pollar USDC prepare-direct returns 200 with valid Solana Pay spl-token URI (no TypeError 500)
- T6-03: `!connect` (empty args) generates signed HMAC token accepted by POST /api/pollar/connect
- T6-04: Paystack Nigerian bank list paginates past 100 banks, pins OPay/popular fintechs first, and resolves aliases
- T6-05: Static CSS utility coverage (0 missing classes in portal.html, portal.js, /sign/{tx_id}),
         0 !important, 0 em-dashes in UI/API strings, 0 legacy solanabot.trade or student-only copy
- T6-06: Live Playwright end-to-end verification on Mobile (390x844) and Desktop (1280x800):
         Hero, Public Q&A, Searchable Bank Combobox ("op" -> OPay), 4-tab Transfers (Main Wallet,
         Pollar, Buy Naira, Test SOL), FAQ deep-linking, mobile toast non-overlap, light/dark modes, and /sign/{tx_id}.
"""

from __future__ import annotations

import os
import pathlib
import re
import socket
import threading
import time
import urllib.parse
import uuid
from unittest.mock import patch

import pytest
import uvicorn
from fastapi.testclient import TestClient
from solders.keypair import Keypair

import ai_solana
import command_router
import paystack_engine
import server
import solana_db
import solana_engine
import supabase_bridge
from routers.rate_limit import rate_limiter

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture()
def isolated_env(tmp_path):
    db_file = str(tmp_path / "tier6_test.db")
    tok = solana_db._DB_PATH_OVERRIDE.set(db_file)
    solana_db.init_db(db_path=db_file)
    rate_limiter.reset()
    paystack_engine._BANK_CACHE["fetched_at"] = 0.0
    paystack_engine._BANK_CACHE["banks"] = []
    try:
        yield db_file
    finally:
        rate_limiter.reset()
        paystack_engine._BANK_CACHE["fetched_at"] = 0.0
        paystack_engine._BANK_CACHE["banks"] = []
        solana_db._DB_PATH_OVERRIDE.reset(tok)


def _register_and_auth(client: TestClient, *, name: str, phone: str, password: str = "StrongPass123!"):
    reg = client.post(
        "/api/auth/register",
        json={
            "name": name,
            "phone": phone,
            "password": password,
            "terms_accepted": True,
        },
    )
    assert reg.status_code == 200, reg.text
    data = reg.json()
    token = data["token"]
    hdrs = {"Authorization": f"Bearer {token}"}
    return data, token, hdrs


def test_t6_01_dep_paystack_in_portal_verify_and_whatsapp_paid(isolated_env):
    """T6-01: Buy SOL with Paystack works in-portal (verify + callback) and via WhatsApp `I paid DEP-...`."""
    client = TestClient(server.app)
    reg_a, _, hdrs_a = _register_and_auth(client, name="Alice Buyer", phone="+2348011100001")
    _, _, hdrs_b = _register_and_auth(client, name="Bob Attacker", phone="+2348011100002")

    mid_a = int(reg_a["merchant"]["id"])
    wallet_a = reg_a["merchant"]["wallet"]
    assert wallet_a and solana_engine.is_valid_pubkey(wallet_a)

    # Confirm /api/auth/me exposes platform_sol_naira_rate matching command_router.get_platform_sol_naira_rate()
    me = client.get("/api/auth/me", headers=hdrs_a)
    assert me.status_code == 200, me.text
    expected_plat_rate = float(command_router.get_platform_sol_naira_rate())
    assert float(me.json().get("platform_sol_naira_rate") or 0) == pytest.approx(expected_plat_rate, rel=1e-4)

    master_kp = Keypair()
    init_calls = []
    verify_calls = []
    sends_log = []

    def _fake_init(**kw):
        init_calls.append(kw)
        return {
            "status": True,
            "authorization_url": f"https://checkout.paystack.com/{kw['reference']}",
            "access_code": kw["reference"],
            "reference": kw["reference"],
            "demo_mode": False,
        }

    def _fake_send(sender_keypair, recipient_pubkey_str, amount_sol, **kw):
        sends_log.append({"from": str(sender_keypair.pubkey()), "to": str(recipient_pubkey_str), "amt": amount_sol})
        return {
            "signature": f"SIG_T601_{uuid.uuid4().hex[:10]}",
            "explorer_url": "https://explorer.solana.com/tx/SIG_T601?cluster=devnet",
            "amount_sol": amount_sol,
        }

    with patch.object(paystack_engine, "initialize_payment", side_effect=_fake_init), patch.object(
        solana_engine, "_load_master_keypair", return_value=master_kp
    ), patch.object(solana_engine, "send_sol", side_effect=_fake_send):
        # 1. Initialize Paystack SOL deposit
        dep = client.post("/api/dashboard/deposit/paystack", headers=hdrs_a, json={"amount_sol": 0.2})
        assert dep.status_code == 200, dep.text
        dj = dep.json()
        ref = dj["reference"]
        assert ref.startswith(f"DEP-{mid_a}-")
        assert f"/dashboard/transfers?deposit_ref={ref}" in (init_calls[0].get("callback_url") or "")
        assert init_calls[0].get("secret_key") is None

        # 2. Cross-account verification theft blocked with 403
        steal = client.post("/api/dashboard/deposit/paystack/verify", headers=hdrs_b, json={"reference": ref})
        assert steal.status_code == 403, steal.text

        # 3. Unpaid Paystack status returns verified=False without sending SOL
        with patch.object(
            paystack_engine,
            "verify_payment",
            return_value={"verified": False, "status": "abandoned", "message": "Not paid yet"},
        ):
            v_pending = client.post("/api/dashboard/deposit/paystack/verify", headers=hdrs_a, json={"reference": ref})
            assert v_pending.status_code == 200 and v_pending.json()["verified"] is False
            assert len(sends_log) == 0

        # 4. Paid on Paystack, but Master Treasury has 0 SOL -> honest treasury_underfunded & lock released
        with patch.object(
            paystack_engine,
            "verify_payment",
            return_value={"verified": True, "status": "success", "amount_paid_naira": dj["amount_naira"]},
        ), patch.object(solana_engine, "get_balance", return_value=0.0):
            v_low = client.post("/api/dashboard/deposit/paystack/verify", headers=hdrs_a, json={"reference": ref})
            assert v_low.status_code == 200
            lj = v_low.json()
            assert lj["verified"] is True and lj["fulfilled"] is False and lj["reason"] == "treasury_underfunded"
            assert len(sends_log) == 0

        # 5. Treasury funded -> verify fulfills on-chain and replay does NOT double-send
        with patch.object(
            paystack_engine,
            "verify_payment",
            return_value={"verified": True, "status": "success", "amount_paid_naira": dj["amount_naira"]},
        ), patch.object(solana_engine, "get_balance", return_value=5.0):
            v_ok = client.post("/api/dashboard/deposit/paystack/verify", headers=hdrs_a, json={"reference": ref})
            assert v_ok.status_code == 200, v_ok.text
            oj = v_ok.json()
            assert oj["verified"] is True and oj["fulfilled"] is True and oj["already_completed"] is False
            assert len(sends_log) == 1 and sends_log[0]["to"] == wallet_a

            v_replay = client.post("/api/dashboard/deposit/paystack/verify", headers=hdrs_a, json={"reference": ref})
            assert v_replay.status_code == 200
            assert v_replay.json()["already_completed"] is True
            assert len(sends_log) == 1

        # 6. Second DEP-* order verified via WhatsApp `I paid DEP-...` while merchant is in own_opay_manual mode
        dep2 = client.post("/api/dashboard/deposit/paystack", headers=hdrs_a, json={"amount_sol": 0.15})
        assert dep2.status_code == 200
        ref2 = dep2.json()["reference"]

        assert paystack_engine.extract_reference_from_text(f"I paid {ref2}") == ref2
        agent = ai_solana.SolanaAIAgent()
        intent = agent.parse_intent(reg_a["merchant"]["phone"], f"I paid {ref2}", merchant_id=mid_a)
        assert intent == f"!paid {ref2}", f"Unexpected NLP intent for DEP-*: {intent}"

        def _capture_verify(reference, expected_naira, secret_key=None):
            verify_calls.append({"reference": reference, "secret_key": secret_key})
            return {"verified": True, "status": "success", "amount_paid_naira": expected_naira, "channel": "bank_transfer"}

        with patch.object(paystack_engine, "verify_payment", side_effect=_capture_verify), patch.object(
            solana_engine, "get_balance", return_value=5.0
        ):
            bot_reply = command_router.handle_command(
                solana_db._wallet_table_handle(reg_a["merchant"]["phone"]),
                f"paid {ref2}",
                merchant_id=mid_a,
            )
            assert "Payment Verified" in (bot_reply.get("reply_text") or "") or "SOL Delivered" in (bot_reply.get("reply_text") or "") or "Confirmed" in (bot_reply.get("reply_text") or ""), bot_reply
            assert verify_calls[-1]["secret_key"] is None, f"DEP-* must use platform key: {verify_calls}"
            assert len(sends_log) == 2


def test_t6_02_usdc_pollar_prepare_direct_no_crash(isolated_env):
    """T6-02: POST /api/pollar/tx/{tx_id}/prepare-direct for USDC returns 200 with valid spl-token Solana Pay URI."""
    client = TestClient(server.app)
    dest = str(Keypair().pubkey())
    ptx = supabase_bridge.create_pollar_transaction(
        sender_phone="2348099988877",
        recipient_address=dest,
        recipient_phone="2348011122233",
        amount=12.5,
        token="USDC",
        tx_type="SEND",
        memo="Pay 12.5 USDC test",
    )
    resp = client.post(f"/api/pollar/tx/{ptx['id']}/prepare-direct", json={})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["success"] is True and body["token"] == "USDC"
    pay_url = body["solana_pay_url"]
    assert pay_url.startswith(f"solana:{dest}?"), pay_url
    assert "amount=12.5" in pay_url and "spl-token=" in pay_url, pay_url


def test_t6_03_pollar_connect_signed_token_end_to_end(isolated_env):
    """T6-03: `!connect` with empty args emits a signed HMAC token accepted by POST /api/pollar/connect."""
    client = TestClient(server.app)
    phone = "+2348055566677"
    res = command_router.handle_command(phone, "!connect")
    reply = res.get("reply_text") or ""
    m = re.search(r"https?://[^\s]+/connect\?[^\s]+", reply)
    assert m, f"No /connect URL found in !connect reply: {reply}"
    parsed = urllib.parse.urlparse(m.group(0))
    qs = urllib.parse.parse_qs(parsed.query)
    assert "token" in qs and qs["token"][0], f"Missing signed token in !connect link: {m.group(0)}"

    wallet_pk = str(Keypair().pubkey())
    api_res = client.post(
        "/api/pollar/connect",
        json={
            "phone": qs["phone"][0],
            "solana_address": wallet_pk,
            "wallet_type": "external",
            "connect_token": qs["token"][0],
        },
    )
    assert api_res.status_code == 200, api_res.text
    assert api_res.json()["success"] is True


def test_t6_04_searchable_bank_list_untruncated_and_popular_first(isolated_env):
    """T6-04: list_banks() paginates >100 Nigerian banks, pins OPay & popular fintechs first, and resolves aliases."""
    fake_page_1 = [{"name": f"Alpha Bank {i:03d}", "code": f"10{i:03d}"} for i in range(199)]
    fake_page_1.append({"name": "OPay Digital Services Limited (OPay)", "code": "999992"})
    fake_page_2 = [
        {"name": "Zenith Bank", "code": "057"},
        {"name": "Zedvance Microfinance Bank", "code": "50999"},
    ]

    class _FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    calls = []

    def _fake_get(url, params=None, headers=None, timeout=8.0):
        calls.append(params or {})
        if not (params or {}).get("next"):
            return _FakeResp({"status": True, "data": fake_page_1, "meta": {"next": "cursor_page_2"}})
        return _FakeResp({"status": True, "data": fake_page_2, "meta": {"next": None}})

    with patch.object(paystack_engine.requests, "get", side_effect=_fake_get):
        banks = paystack_engine.list_banks(secret_key="sk_test_fake_bank_key_123456")

    assert len(calls) == 2, f"Expected 2 paginated calls, got {calls}"
    assert len(banks) >= 205, f"Bank list appears truncated: {len(banks)}"
    assert banks[0]["name"] == "OPay" and banks[0]["code"] == "999992"
    top_names = [b["name"] for b in banks[:9]]
    for expected in ("OPay", "PalmPay", "Kuda Bank", "Moniepoint MFB", "GTBank (Guaranty Trust)"):
        assert expected in top_names, f"{expected} not pinned in top banks: {top_names}"
    assert any(b["name"] == "Zedvance Microfinance Bank" for b in banks), "Page 2 bank missing"


def test_t6_05_css_coverage_sign_page_and_design_invariants():
    """T6-05: Zero missing CSS utilities, zero !important, zero em-dashes, zero stale domain/student copy."""
    tw = (REPO_ROOT / "static" / "tailwind.min.css").read_text(encoding="utf-8")
    pc = (REPO_ROOT / "static" / "portal.css").read_text(encoding="utf-8")
    pc_no_comments = re.sub(r"/\*.*?\*/", "", pc, flags=re.S)
    combined_css = tw + "\n" + pc_no_comments

    assert "!important" not in pc_no_comments, "Found !important in static/portal.css"

    def css_has_class(cls: str) -> bool:
        esc = re.escape(cls)
        tw_esc = re.sub(r"([:\[\]/\.#%()])", r"\\\1", cls)
        tw_esc_re = re.escape(tw_esc)
        return bool(re.search(rf"\.{tw_esc_re}(?=[\s,.:{{>+~\[]|$)", combined_css)) or bool(
            re.search(rf"\.{esc}(?=[\s,.:{{>+~\[]|$)", combined_css)
        )

    portal_html = (REPO_ROOT / "portal.html").read_text(encoding="utf-8")
    portal_js = (REPO_ROOT / "static" / "portal.js").read_text(encoding="utf-8")
    dash_py = (REPO_ROOT / "routers" / "dashboard_router.py").read_text(encoding="utf-8")

    html_classes = {c for m in re.finditer(r'class="([^"]+)"', portal_html) for c in m.group(1).split()}
    missing_html = sorted(c for c in html_classes if not css_has_class(c))
    assert missing_html == [], f"Missing CSS classes in portal.html: {missing_html}"

    js_classes = set()
    for m in re.finditer(r'class="([^"$`]+)"', portal_js):
        for c in m.group(1).split():
            if "{" not in c and "}" not in c and "$" not in c:
                js_classes.add(c)
    for m in re.finditer(r'className\s*=\s*[\'"]([^\'"]+)[\'"]', portal_js):
        for c in m.group(1).split():
            js_classes.add(c)
    missing_js = sorted(c for c in js_classes if not css_has_class(c))
    assert missing_js == [], f"Missing CSS classes in static/portal.js: {missing_js}"

    sample_sign = server._render_sign_page_html(
        {
            "id": "tx_t605",
            "sender_handle": "@alice",
            "sender_pubkey": str(Keypair().pubkey()),
            "recipient_handle": "@bob",
            "recipient_pubkey": str(Keypair().pubkey()),
            "amount_sol": 0.25,
            "tx_type": "SEND",
            "status": "AWAITING_SIGNATURE",
            "unsigned_tx_b64": "AAAA",
            "solana_pay_url": "solana:11111111111111111111111111111111?amount=0.25",
            "memo": "Sign test",
        }
    )
    sign_classes = {c for m in re.finditer(r'class="([^"]+)"', sample_sign) for c in m.group(1).split()}
    missing_sign = sorted(c for c in sign_classes if not css_has_class(c))
    assert missing_sign == [], f"Missing CSS classes in /sign/{{tx_id}}: {missing_sign}"
    assert "<style" not in sample_sign.lower()
    assert "/static/tailwind.min.css?v=4.5" in sample_sign
    assert "/static/portal.css?v=4.7" in sample_sign
    assert "slate-" not in sample_sign and "indigo-" not in sample_sign

    assert "—" not in portal_html, "Found em-dash in portal.html"
    assert "—" not in dash_py, "Found em-dash in routers/dashboard_router.py"
    assert "student" not in portal_html.lower(), "Found growth-limiting student-only copy in portal.html"
    assert "solanabot.trade" not in (REPO_ROOT / "paystack_engine.py").read_text(encoding="utf-8")
    assert "solanabot.trade" not in (REPO_ROOT / "command_router.py").read_text(encoding="utf-8")


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_t6_06_playwright_mobile_and_desktop_ui_flows(tmp_path):
    """T6-06: End-to-end Playwright verification on Mobile (390x844) & Desktop (1280x800)."""
    from playwright.sync_api import sync_playwright

    db_file = str(tmp_path / "t6_pw.db")
    old_db_env = os.environ.get("SOLANA_DB_PATH")
    old_db_path = solana_db.DB_PATH
    os.environ["SOLANA_DB_PATH"] = db_file
    solana_db.DB_PATH = db_file
    tok = solana_db._DB_PATH_OVERRIDE.set(db_file)
    solana_db.init_db(db_path=db_file)
    rate_limiter.reset()

    port = _find_free_port()
    cfg = uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="warning")
    uv_srv = uvicorn.Server(cfg)
    th = threading.Thread(target=uv_srv.run, daemon=True)
    th.start()

    base_url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)

    # Seed a sample pending signing transaction to test /sign/{tx_id} too
    kp_s = Keypair()
    kp_r = Keypair()
    pending_tx = solana_db.create_pending_transaction(
        sender_handle="Main Wallet",
        sender_pubkey=str(kp_s.pubkey()),
        recipient_handle="Solabort Wallet",
        recipient_pubkey=str(kp_r.pubkey()),
        amount_sol=0.1,
        tx_type="SEND",
        unsigned_tx_b64="AAAA",
        solana_pay_url=f"solana:{kp_r.pubkey()}?amount=0.1",
        reference_pubkey=str(Keypair().pubkey()),
        memo="Audit test signing link",
        db_path=db_file,
    )

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for label, vp in (("mobile", {"width": 390, "height": 844}), ("desktop", {"width": 1280, "height": 800})):
                    ctx = browser.new_context(viewport=vp)
                    page = ctx.new_page()
                    console_errors = []
                    page_errors = []
                    page.on(
                        "console",
                        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
                    )
                    page.on("pageerror", lambda err: page_errors.append(str(err)))

                    # 1. Landing Hero + Public Q&A
                    page.goto(base_url, wait_until="domcontentloaded")
                    page.wait_for_selector("#view-landing", state="visible", timeout=10000)
                    page.wait_for_selector("#landing-faq", state="visible", timeout=10000)

                    # Verify Buy 0.1 SOL preview accurately mentions Naira/Paystack (not "Pay 0.1 SOL")
                    preview_txt = page.locator("#preview-chat-log").inner_text()
                    assert "Paystack" in preview_txt and "₦" in preview_txt, f"Bad preview on {label}: {preview_txt}"
                    assert "Pay 0.1 SOL" not in preview_txt

                    # Verify zero horizontal overflow on landing (light & dark) AND atomic dark-mode paint
                    overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                    assert overflow <= 1, f"Landing horizontal overflow on {label} light: {overflow}px"
                    page.click("#btn-theme-toggle")
                    dark_styles = page.evaluate("""() => ({
                        isDark: document.documentElement.classList.contains('dark'),
                        bodyBg: getComputedStyle(document.body).backgroundColor,
                        titleColor: getComputedStyle(document.querySelector('.hp-hero-title')).color,
                        secBtnBg: getComputedStyle(document.getElementById('btn-hero-signin')).backgroundColor,
                        pillBg: getComputedStyle(document.querySelectorAll('.hp-wa-pill')[1]).backgroundColor,
                        overflow: document.documentElement.scrollWidth - window.innerWidth
                    })""")
                    assert dark_styles["isDark"], f"Dark class missing on {label}"
                    assert dark_styles["bodyBg"] == "rgb(9, 9, 11)", f"Dark bodyBg mismatch on {label}: {dark_styles}"
                    assert dark_styles["titleColor"] == "rgb(250, 250, 250)", f"Dark titleColor mismatch: {dark_styles}"
                    assert dark_styles["secBtnBg"] == "rgb(17, 17, 20)", f"Dark secondary btn stayed light: {dark_styles}"
                    assert dark_styles["pillBg"] == "rgb(24, 24, 28)", f"Dark wa-pill stayed light: {dark_styles}"
                    assert dark_styles["overflow"] <= 1, f"Landing horizontal overflow on {label} dark: {dark_styles['overflow']}px"
                    page.click("#btn-theme-toggle")

                    # Clear expected pre-login /api/auth/me 401 probe noise; enforce STRICT 0 errors after auth
                    pre_auth_unexpected = [
                        e for e in console_errors
                        if "status of 401" not in e
                        and "fonts.googleapis" not in e
                        and "unpkg.com" not in e
                        and "ERR_NAME_NOT_RESOLVED" not in e
                    ]
                    assert pre_auth_unexpected == [], f"Unexpected landing console errors on {label}: {pre_auth_unexpected}"
                    console_errors.clear()

                    # 2. Register & activate a 1-day trial so merchant tabs (Paystack & Bank) unlock
                    phone_num = f"+23480333{10001 if label == 'mobile' else 20002}"
                    api_c = TestClient(server.app)
                    reg_data, sess_tok, _ = _register_and_auth(api_c, name=f"Tester {label}", phone=phone_num)
                    trial_code = f"SOLA-TRIAL-T6-{uuid.uuid4().hex[:6].upper()}"
                    trial_tok = solana_db.create_license_token(
                        token_code=trial_code,
                        plan_days=1,
                        payment_verified=True,
                        db_path=db_file,
                    )
                    solana_db.redeem_license_token(
                        token_code=trial_tok["token_code"],
                        phone_handle=reg_data["merchant"]["phone"],
                        pasted_wallet_pubkey=reg_data["merchant"]["wallet"],
                        merchant_email=reg_data["merchant"]["email"],
                        wallet_type="custodial",
                        db_path=db_file,
                    )
                    from routers.deps import SESSION_COOKIE_NAME

                    ctx.add_cookies(
                        [
                            {
                                "name": SESSION_COOKIE_NAME,
                                "value": sess_tok,
                                "url": base_url,
                                "httpOnly": True,
                                "sameSite": "Lax",
                            }
                        ]
                    )

                    # 3. Dashboard Transfers: 4 tabs, zero tab label truncation, Main Wallet, Buy Naira, Mobile Toast non-overlap, FAQ deep-link
                    page.goto(f"{base_url}/dashboard/transfers", wait_until="domcontentloaded")
                    page.wait_for_selector("#dpane-transfers", state="visible", timeout=10000)
                    for tab_id in ("#tab-dep-wallet", "#tab-dep-pollar", "#tab-dep-paystack", "#tab-dep-faucet"):
                        assert page.locator(tab_id).is_visible(), f"Tab {tab_id} missing on {label}"
                        clipped = page.locator(tab_id).evaluate("el => el.scrollWidth - el.clientWidth")
                        assert clipped <= 1, f"Deposit tab {tab_id} truncated by {clipped}px on {label}"

                    ov_tr = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                    assert ov_tr <= 1, f"Transfers horizontal overflow on {label}: {ov_tr}px"

                    # Switch to Buy Naira and verify quick amount updates NGN estimate
                    page.click("#tab-dep-paystack")
                    page.wait_for_selector("#panel-dep-paystack", state="visible")
                    page.click("#panel-dep-paystack button:has-text('0.25 SOL')")
                    assert page.locator("#deposit-paystack-sol").input_value() == "0.25"

                    # Verify mobile toast stays at bottom and NEVER overlaps Deposit & Withdraw title
                    if label == "mobile":
                        page.evaluate("() => showToast('Test mobile toast message that wraps across two lines cleanly.', true)")
                        page.wait_for_selector("#dash-toast", state="visible")
                        toast_box = page.locator("#dash-toast").bounding_box()
                        title_box = page.locator("#dpane-transfers h2").first.bounding_box()
                        assert toast_box and title_box
                        assert toast_box["y"] > title_box["y"] + title_box["height"], (
                            f"Mobile toast overlaps page heading! toast={toast_box}, title={title_box}"
                        )
                        page.click("#dash-toast")

                    # Click Funding Q&A -> verifies deep-link opens #dpane-faq & #faq-buy-paystack open
                    page.click("#dpane-transfers button:has-text('Funding Q&A')")
                    page.wait_for_selector("#dpane-faq", state="visible", timeout=5000)
                    is_open = page.locator("#faq-buy-paystack").evaluate("el => el.open === true")
                    assert is_open, f"Funding Q&A deep-link did not open #faq-buy-paystack on {label}"

                    # 4. Searchable Bank Picker on /dashboard/paystack ("op" -> OPay + chip "Kuda")
                    page.goto(f"{base_url}/dashboard/paystack", wait_until="domcontentloaded")
                    page.wait_for_selector("#dpane-paystack", state="visible", timeout=10000)
                    page.click("#btn-paystack-no")
                    page.click("#btn-no-platform-t1")
                    page.wait_for_selector("#payout-bank-search", state="visible")
                    page.wait_for_function("() => typeof paystackBanksLoaded !== 'undefined' && paystackBanksLoaded === true", timeout=10000)

                    page.fill("#payout-bank-search", "op")
                    page.wait_for_selector("#payout-bank-listbox", state="visible")
                    first_opt = page.locator("#payout-bank-listbox .hp-bank-option").first
                    assert "OPay" in first_opt.inner_text(), f"OPay not first search result for 'op': {first_opt.inner_text()}"
                    first_opt.dispatch_event("mousedown")
                    assert page.locator("#opt-payout-bank").input_value() == "OPay"
                    assert page.locator("#payout-bank-search").input_value() == "OPay"

                    # Quick-pick chip test
                    page.click("#payout-bank-quick-chips [data-bank-chip='Kuda Bank']")
                    assert page.locator("#opt-payout-bank").input_value() == "Kuda Bank"
                    assert page.locator("#payout-bank-search").input_value() == "Kuda Bank"

                    ov_ps = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                    assert ov_ps <= 1, f"Paystack horizontal overflow on {label}: {ov_ps}px"

                    # 5. Self-Custody /sign/{tx_id} page check
                    page.goto(f"{base_url}/sign/{pending_tx['id']}", wait_until="domcontentloaded")
                    page.wait_for_selector("#btn-sign-extension", state="visible", timeout=10000)
                    ov_sign = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                    assert ov_sign <= 1, f"/sign horizontal overflow on {label}: {ov_sign}px"

                    # Filter external CDN font/unpkg network noise if offline; fail on ANY authenticated app JS/CSS/HTTP error
                    real_console_errs = [
                        e for e in console_errors
                        if "fonts.googleapis" not in e and "unpkg.com" not in e and "ERR_NAME_NOT_RESOLVED" not in e
                    ]
                    assert real_console_errs == [], f"Console errors on {label}: {real_console_errs}"
                    assert page_errors == [], f"Uncaught page errors on {label}: {page_errors}"
                    ctx.close()
            finally:
                browser.close()
    finally:
        uv_srv.should_exit = True
        th.join(timeout=5.0)
        rate_limiter.reset()
        solana_db._DB_PATH_OVERRIDE.reset(tok)
        solana_db.DB_PATH = old_db_path
        if old_db_env is None:
            os.environ.pop("SOLANA_DB_PATH", None)
        else:
            os.environ["SOLANA_DB_PATH"] = old_db_env


def test_t6_07_mainnet_safety_guards_priority_fees_and_usdc_mint(isolated_env, monkeypatch):
    """T6-07: Switching SOLANA_CLUSTER=mainnet-beta blocks free SOL drips, enables priority fees,
    auto-selects Circle Mainnet USDC, enforces WALLET_ENCRYPTION_KEY, and eliminates Devnet copy/URLs."""
    import config as _cfg

    monkeypatch.setenv("SOLANA_CLUSTER", "mainnet")
    monkeypatch.delenv("SOLANA_RPC_URL", raising=False)
    monkeypatch.delenv("SOLANA_USDC_MINT", raising=False)
    monkeypatch.delenv("SOLANA_PRIORITY_FEE_MICROLAMPORTS", raising=False)
    monkeypatch.setenv("SOLANA_BROWSER_RPC_URL", "https://mainnet.helius-rpc.com/?api-key=demo-public")
    monkeypatch.setenv("WALLET_ENCRYPTION_KEY", "test-mainnet-encryption-secret-key-2026")

    # 1. Config normalizes 'mainnet' -> 'mainnet-beta' and selects Circle Mainnet USDC + priority fees
    assert _cfg.get_solana_cluster() == "mainnet-beta"
    assert _cfg.is_mainnet() is True
    assert _cfg.get_solana_rpc_url() == "https://api.mainnet-beta.solana.com"
    assert _cfg.get_solana_usdc_mint() == "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
    assert _cfg.get_priority_fee_microlamports() == 5000

    # 2. Explorer URLs have NO ?cluster=devnet suffix on Mainnet
    pk = str(Keypair().pubkey())
    assert "?cluster=" not in solana_engine.build_address_explorer_url(pk)
    assert "?cluster=" not in solana_engine.build_tx_explorer_url("5" * 88)

    # 3. request_airdrop_or_drip MUST hard-fail on Mainnet without ever touching Master Treasury
    with patch.object(solana_engine, "send_sol") as mock_send:
        with pytest.raises(solana_engine.SolanaEngineError, match="disabled on Solana Mainnet"):
            solana_engine.request_airdrop_or_drip(pk, drip_sol=0.5)
        mock_send.assert_not_called()

    # 4. New WhatsApp custodial wallet setup & _ensure_sender_wallet MUST NOT drip welcome SOL on Mainnet
    with patch.object(solana_engine, "request_airdrop_or_drip") as mock_drip:
        res = command_router._complete_custodial_onboarding("+2348077788899", overwrite=True, attempt_drip=True)
        _, banner = command_router._ensure_sender_wallet("+2348077788800")
        mock_drip.assert_not_called()
        assert "Mainnet" in (res.get("reply_text") or "")
        assert "Devnet" not in (res.get("reply_text") or "")
        assert "Mainnet" in banner and "Devnet" not in banner

    # 5. Help & deposit copy must NOT mention Devnet on Mainnet
    help_reply = command_router._handle_help()["reply_text"]
    assert "Solana Mainnet" in help_reply and "Devnet" not in help_reply

    # 6. Priority fee ComputeBudget instructions are prepended on Mainnet
    ixs = solana_engine._build_transfer_instructions(Keypair().pubkey(), Keypair().pubkey(), 10_000)
    assert len(ixs) == 3, f"Expected 2 ComputeBudget + 1 transfer ix on Mainnet, got {len(ixs)}"
    assert solana_engine._effective_fee_lamports() > 5_000

    # 7. Public runtime-info, /config.js, and /sign/{tx_id} all expose Mainnet settings + browser RPC
    client = TestClient(server.app)
    rt = client.get("/api/public/runtime-info").json()
    assert rt["solana_cluster"] == "mainnet-beta" and rt["is_devnet"] is False
    assert rt["usdc_mint"] == "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
    assert rt["browser_rpc_url"] == "https://mainnet.helius-rpc.com/?api-key=demo-public"

    cfg_js = client.get("/env-config.js").text
    assert '"VITE_SOLANA_CLUSTER": "mainnet-beta"' in cfg_js
    assert '"VITE_SOLANA_USDC_MINT": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"' in cfg_js

    sign_html = server._render_sign_page_html(
        {
            "id": "tx_mainnet_01",
            "sender_handle": "@alice",
            "sender_pubkey": pk,
            "recipient_handle": "@bob",
            "recipient_pubkey": str(Keypair().pubkey()),
            "amount_sol": 0.1,
            "tx_type": "SEND",
            "status": "AWAITING_SIGNATURE",
            "unsigned_tx_b64": "AAAA",
            "solana_pay_url": f"solana:{pk}?amount=0.1",
            "memo": "Mainnet sign check",
        }
    )
    assert "https://mainnet.helius-rpc.com/?api-key=demo-public" in sign_html
    assert "MAINNET-BETA" in sign_html

    # 8. Missing WALLET_ENCRYPTION_KEY on Mainnet MUST fail fast (no silent ephemeral .wallet_key!)
    monkeypatch.delenv("WALLET_ENCRYPTION_KEY", raising=False)
    monkeypatch.setattr(solana_db, "WALLET_ENCRYPTION_KEY", "")
    monkeypatch.delenv("ALLOW_EPHEMERAL_MAINNET_KEY", raising=False)
    with pytest.raises(RuntimeError, match="WALLET_ENCRYPTION_KEY is required"):
        solana_db._get_fernet()


def test_t6_08_email_signup_and_email_login(tmp_path):
    """T6-08: Email-only & Email+Phone registration, Email/Phone Sign In, email reset, and mobile Playwright UI flow."""
    from playwright.sync_api import sync_playwright

    db_file = str(tmp_path / "t6_email_auth.db")
    old_db_env = os.environ.get("SOLANA_DB_PATH")
    old_db_path = solana_db.DB_PATH
    os.environ["SOLANA_DB_PATH"] = db_file
    solana_db.DB_PATH = db_file
    tok = solana_db._DB_PATH_OVERRIDE.set(db_file)
    solana_db.init_db(db_path=db_file)
    rate_limiter.reset()

    client = TestClient(server.app)

    # 1. Invalid email rejected
    bad_em = client.post(
        "/api/auth/register",
        json={"name": "Bad Email", "email": "not-an-email", "phone": "", "password": "StrongPass123!", "terms_accepted": True},
    )
    assert bad_em.status_code == 400, bad_em.text

    # 2. Email-only signup succeeds, creates EasyWallet, flags needs_phone_binding=True
    reg_email = client.post(
        "/api/auth/register",
        json={"name": "Ada Web", "email": "Ada.Web@Example.com", "phone": "", "password": "StrongPass123!", "terms_accepted": True},
    )
    assert reg_email.status_code == 200, reg_email.text
    em_body = reg_email.json()
    assert em_body["merchant"]["email"] == "ada.web@example.com"
    assert em_body["merchant"]["needs_phone_binding"] is True
    assert str(em_body["merchant"]["phone"]).startswith("email:")
    assert solana_engine.is_valid_pubkey(em_body["merchant"]["wallet"])

    # Duplicate email rejected
    dup_em = client.post(
        "/api/auth/register",
        json={"name": "Ada Dup", "email": "ada.web@example.com", "phone": "", "password": "StrongPass123!", "terms_accepted": True},
    )
    assert dup_em.status_code == 400, dup_em.text

    # Login with email works (case-insensitive)
    log_em = client.post(
        "/api/auth/login",
        json={"identifier": "ADA.WEB@example.com", "password": "StrongPass123!"},
    )
    assert log_em.status_code == 200, log_em.text
    assert log_em.json()["merchant"]["email"] == "ada.web@example.com"

    # 3. Email + Phone signup works and allows signing in with EITHER email OR phone
    reg_both = client.post(
        "/api/auth/register",
        json={
            "name": "Chinedu Hybrid",
            "email": "chinedu@example.com",
            "phone": "+2348091234567",
            "password": "StrongPass123!",
            "terms_accepted": True,
        },
    )
    assert reg_both.status_code == 200, reg_both.text
    assert reg_both.json()["merchant"]["needs_phone_binding"] is False

    log_by_email = client.post(
        "/api/auth/login",
        json={"identifier": "chinedu@example.com", "password": "StrongPass123!"},
    )
    assert log_by_email.status_code == 200, log_by_email.text
    log_by_phone = client.post(
        "/api/auth/login",
        json={"identifier": "+2348091234567", "password": "StrongPass123!"},
    )
    assert log_by_phone.status_code == 200, log_by_phone.text

    # 4. Forgot-password accepts email
    fp = client.post("/api/auth/forgot-password", json={"identifier": "ada.web@example.com"})
    assert fp.status_code == 200, fp.text

    # 5. Live Playwright Mobile (390x844) end-to-end Create Account + Sign In via Email
    port = _find_free_port()
    cfg = uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="warning")
    uv_srv = uvicorn.Server(cfg)
    th = threading.Thread(target=uv_srv.run, daemon=True)
    th.start()
    base_url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(viewport={"width": 390, "height": 844})
                page = ctx.new_page()
                page_errors = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                page.goto(f"{base_url}/dashboard", wait_until="domcontentloaded")
                page.wait_for_selector("#auth-modal", state="visible", timeout=10000)

                # Switch to Create Account and sign up with Email only (blank phone)
                page.click("#tab-reg")
                page.wait_for_selector("#reg-email", state="visible", timeout=5000)
                assert page.locator("#reg-email").get_attribute("type") == "email"
                assert page.locator("#reg-email").get_attribute("inputmode") == "email"

                page.fill("#reg-name", "Mobile Email User")
                page.fill("#reg-email", "mobile.user@example.com")
                page.fill("#reg-password", "EmailPass123!")
                page.fill("#reg-password-confirm", "EmailPass123!")
                page.check("#reg-terms")
                page.click("#btn-register")

                page.wait_for_selector("#view-dashboard", state="visible", timeout=10000)
                assert "mobile.user@example.com" in page.locator("#kpi-email").inner_text().lower()

                # Sign out, switch to Email login mode, verify mobile keyboard attrs & zero overflow, and sign back in
                page.evaluate("() => logoutMerchant()")
                page.wait_for_selector("#form-login", state="visible", timeout=10000)
                page.click("#btn-login-mode-email")
                page.wait_for_selector("#login-email", state="visible", timeout=5000)
                assert page.locator("#login-phone-wrap").is_hidden()
                assert page.locator("#login-email").get_attribute("type") == "email"
                assert page.locator("#login-email").get_attribute("inputmode") == "email"
                ov = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                assert ov <= 1, f"Mobile Email Sign In modal horizontal overflow: {ov}px"

                # Verify toggle back to Phone works cleanly, then back to Email to submit
                page.click("#btn-login-mode-phone")
                page.wait_for_selector("#login-phone-wrap", state="visible", timeout=5000)
                assert page.locator("#login-email-wrap").is_hidden()

                page.click("#btn-login-mode-email")
                page.wait_for_selector("#login-email", state="visible", timeout=5000)
                page.fill("#login-email", "mobile.user@example.com")
                page.fill("#login-password", "EmailPass123!")
                page.click("#btn-login")

                page.wait_for_selector("#view-dashboard", state="visible", timeout=10000)
                assert "mobile.user@example.com" in page.locator("#kpi-email").inner_text().lower()
                assert page_errors == [], f"Uncaught page errors: {page_errors}"
                ctx.close()
            finally:
                browser.close()
    finally:
        uv_srv.should_exit = True
        th.join(timeout=5.0)
        rate_limiter.reset()
        solana_db._DB_PATH_OVERRIDE.reset(tok)
        solana_db.DB_PATH = old_db_path
        if old_db_env is None:
            os.environ.pop("SOLANA_DB_PATH", None)
        else:
            os.environ["SOLANA_DB_PATH"] = old_db_env


def test_t6_09_wa_pair_phone_not_overwritten_during_poll(tmp_path):
    """T6-09: Clearing #wa-pair-phone on mobile and typing a new digit must NEVER be overwritten by 700ms WA status polls."""
    from playwright.sync_api import sync_playwright
    from routers.deps import SESSION_COOKIE_NAME

    db_file = str(tmp_path / "t6_wa_phone_edit.db")
    old_db_env = os.environ.get("SOLANA_DB_PATH")
    old_db_path = solana_db.DB_PATH
    os.environ["SOLANA_DB_PATH"] = db_file
    solana_db.DB_PATH = db_file
    tok = solana_db._DB_PATH_OVERRIDE.set(db_file)
    solana_db.init_db(db_path=db_file)
    rate_limiter.reset()

    api_c = TestClient(server.app)
    reg_data, sess_tok, _ = _register_and_auth(api_c, name="Phone Switcher", phone="+2349134105732")
    trial_tok = solana_db.create_license_token(
        token_code=f"SOLA-T609-{uuid.uuid4().hex[:6].upper()}",
        plan_days=1,
        payment_verified=True,
        db_path=db_file,
    )
    solana_db.redeem_license_token(
        token_code=trial_tok["token_code"],
        phone_handle=reg_data["merchant"]["phone"],
        pasted_wallet_pubkey=reg_data["merchant"]["wallet"],
        merchant_email=reg_data["merchant"]["email"],
        wallet_type="custodial",
        db_path=db_file,
    )

    port = _find_free_port()
    cfg = uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="warning")
    uv_srv = uvicorn.Server(cfg)
    th = threading.Thread(target=uv_srv.run, daemon=True)
    th.start()
    base_url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(viewport={"width": 390, "height": 844})
                ctx.add_cookies(
                    [
                        {
                            "name": SESSION_COOKIE_NAME,
                            "value": sess_tok,
                            "url": base_url,
                            "httpOnly": True,
                            "sameSite": "Lax",
                        }
                    ]
                )
                page = ctx.new_page()
                page.goto(f"{base_url}/dashboard/whatsapp", wait_until="domcontentloaded")
                page.wait_for_selector("#wa-pair-phone", state="visible", timeout=10000)

                # 1. Initial one-time prefill populated the account phone and disabled browser tel autofill
                assert page.locator("#wa-pair-phone").get_attribute("autocomplete") == "off"
                assert page.locator("#wa-pair-phone").input_value() == "9134105732"

                # 2. User clears the input to enter a different WhatsApp SIM
                page.fill("#wa-pair-phone", "")
                assert page.locator("#wa-pair-phone").input_value() == ""

                # 3. Simulate repeated 700ms NEEDS_QR polls calling updateWaUi()
                page.evaluate("""() => {
                    for (let i = 0; i < 3; i++) {
                        updateWaUi({ status: 'NEEDS_QR', pairing_code: '7WHQ47VY', message: 'Enter code' }, currentDash.merchant);
                    }
                }""")
                assert page.locator("#wa-pair-phone").input_value() == "", "Poll overwrote cleared #wa-pair-phone!"
                assert page.evaluate("() => getComposedWaPairPhone()") == "", "Cleared input silently fell back to old phone!"

                # 4. User types '9' and poll fires again -> must stay '9' (NEVER '91341057329')
                page.locator("#wa-pair-phone").press_sequentially("9")
                page.evaluate("""() => {
                    updateWaUi({ status: 'NEEDS_QR', pairing_code: '7WHQ47VY', message: 'Enter code' }, currentDash.merchant);
                }""")
                assert page.locator("#wa-pair-phone").input_value() == "9"

                # 5. Finish typing new number -> getComposedWaPairPhone returns ONLY the new number
                page.locator("#wa-pair-phone").press_sequentially("012345678")
                assert page.locator("#wa-pair-phone").input_value() == "9012345678"
                assert page.evaluate("() => getComposedWaPairPhone()") == "2349012345678"
                ctx.close()
            finally:
                browser.close()
    finally:
        uv_srv.should_exit = True
        th.join(timeout=5.0)
        rate_limiter.reset()
        solana_db._DB_PATH_OVERRIDE.reset(tok)
        solana_db.DB_PATH = old_db_path
        if old_db_env is None:
            os.environ.pop("SOLANA_DB_PATH", None)
        else:
            os.environ["SOLANA_DB_PATH"] = old_db_env


def test_t6_10_pollar_deposit_uses_connected_whatsapp_phone(isolated_env):
    """T6-10: Pollar deposit links, /api/pollar/tx/{id}, /api/pollar/connect, and Baileys receipts use the connected WhatsApp SIM, not the registration phone."""
    client = TestClient(server.app)

    # 1. Register with registration phone A (+2349134105732)
    reg_a, _, hdrs_a = _register_and_auth(client, name="Connected SIM Merchant", phone="+2349134105732")
    mid_a = int(reg_a["merchant"]["id"])
    wallet_a = reg_a["merchant"]["wallet"]

    # Create a legacy/stale Pollar deposit BEFORE connecting SIM B (simulates already-open link in screenshot)
    stale_tx = supabase_bridge.create_pollar_transaction(
        sender_phone="@+2349134105732",
        recipient_address=wallet_a,
        recipient_phone="@+2349134105732",
        amount=0.1,
        token="SOL",
        tx_type="SEND",
        memo="Fund Solabort via Pollar (0.1 SOL)",
        merchant_id=mid_a,
    )

    # Connect a DIFFERENT WhatsApp SIM B (+2348098765432) to the bot session
    solana_db.upsert_whatsapp_session(
        merchant_id=mid_a,
        session_key=f"merchant_{mid_a}",
        profile_dir="/tmp/t610",
        state_file="/tmp/t610_state.json",
        qr_file="/tmp/t610_qr.png",
        bound_phone="+2349134105732",
        bound_email=reg_a["merchant"]["email"],
        bound_wallet=wallet_a,
        wallet_type="custodial",
        status="ONLINE",
        connected_phone="+2348098765432",
    )

    # 2. New POST /api/dashboard/deposit/pollar MUST record connected SIM B, NOT registration phone A
    dep = client.post("/api/dashboard/deposit/pollar", headers=hdrs_a, json={"amount_sol": 0.1, "token": "SOL"})
    assert dep.status_code == 200, dep.text
    dj = dep.json()
    assert dj["whatsapp_phone"] == "+2348098765432"

    tx_new = client.get(f"/api/pollar/tx/{dj['tx_id']}").json()["transaction"]
    assert tx_new["sender_phone"] == "@+2348098765432", tx_new
    assert tx_new["recipient_phone"] == "@+2348098765432", tx_new

    # 3. Even an ALREADY-CREATED self-deposit link refreshes to connected SIM B via /api/pollar/tx/{id}
    tx_refreshed = client.get(f"/api/pollar/tx/{stale_tx['id']}").json()["transaction"]
    assert tx_refreshed["sender_phone"] == "@+2348098765432", tx_refreshed
    assert tx_refreshed["recipient_phone"] == "@+2348098765432", tx_refreshed

    # 4. POST /api/pollar/connect accepts the connected WhatsApp SIM B under merchant A's session
    conn_res = client.post(
        "/api/pollar/connect",
        headers=hdrs_a,
        json={"phone": "+2348098765432", "solana_address": wallet_a, "wallet_type": "pollar_managed"},
    )
    assert conn_res.status_code == 200, conn_res.text

    # 5. Email-only account with no WhatsApp connected NEVER leaks @email:... onto /pay/{tx_id}
    reg_em = client.post(
        "/api/auth/register",
        json={"name": "Email Only", "email": "webonly.pollar@example.com", "phone": "", "password": "StrongPass123!", "terms_accepted": True},
    )
    assert reg_em.status_code == 200, reg_em.text
    hdrs_em = {"Authorization": f"Bearer {reg_em.json()['token']}"}
    dep_em = client.post("/api/dashboard/deposit/pollar", headers=hdrs_em, json={"amount_sol": 0.05, "token": "SOL"})
    assert dep_em.status_code == 200, dep_em.text
    tx_em = client.get(f"/api/pollar/tx/{dep_em.json()['tx_id']}").json()["transaction"]
    assert not str(tx_em.get("sender_phone") or "").startswith(("@email:", "email:")), tx_em
    assert not str(tx_em.get("recipient_phone") or "").startswith(("@email:", "email:")), tx_em


def test_t6_11_self_restraint_irrelevant_queries_and_bot_conflicts(isolated_env, monkeypatch):
    """T6-11: Gemini-first JSON semantic routing (no rigid keyword walls) + silent restraint on banter, outgoing DMs, and bot alerts."""
    monkeypatch.setenv("BAILEYS_INTERNAL_SECRET", "unified_test_baileys_secret_2026")
    client = TestClient(server.app)
    reg, _, hdrs = _register_and_auth(client, name="Restraint Shop", phone="+2348091112233")
    mid = int(reg["merchant"]["id"])
    b_hdrs = {"X-Baileys-Secret": "unified_test_baileys_secret_2026"}

    # 1. Mock Gemini 2.5 Flash JSON classifier: verify NO rigid keyword wall blocks natural Pidgin/English,
    #    ignored banter stays silent without polluting chat memory, and natural crypto requests resolve cleanly.
    gemini_calls = []

    class _SemanticModels:
        def generate_content(self, **kwargs):
            contents = str(kwargs.get("contents") or "")
            current_part = contents.split("CURRENT MESSAGE:", 1)[-1]
            cfg = kwargs.get("config")
            assert getattr(cfg, "response_mime_type", None) == "application/json"
            gemini_calls.append(current_part)

            if "50k worth" in current_part:
                payload = '{"action": "command", "command": "!buy 0.5"}'
            elif "how much you dey sell" in current_part:
                payload = '{"action": "clarify", "reply": "Current rate is ₦93,500/SOL. How much SOL would you like to buy?"}'
            elif "hack command" in current_part:
                payload = '{"action": "command", "command": "!drop_database"}'
            else:
                payload = '{"action": "ignore"}'

            class _Resp:
                text = payload

            return _Resp()

    class _FakeGeminiClient:
        models = _SemanticModels()

    ag = ai_solana.SolanaAIAgent(api_keys=["fake-key-for-test"])
    ag.client = _FakeGeminiClient()
    h = "+2349134105732"

    # Irrelevant Pidgin/English banter from screenshots -> Gemini returns {"action": "ignore"} -> None & no memory pollution
    banter_msgs = [
        "shey na me wan send am to you",
        "omo wetin be this bot menu again",
        "na you dey find money to send yourself",
        "Send it to me",
        "Are you drunk? Oga upload PDF or generate one image and send",
        "Abeg call me when you reach",
    ]
    for msg in banter_msgs:
        got = ag.parse_intent(h, msg, merchant_id=mid)
        assert got is None, f"T6-11 false positive on {msg!r}: {got!r}"
    assert len(gemini_calls) == len(banter_msgs), "Gemini should evaluate natural sentences without a dumb keyword wall"
    assert solana_db.get_chat_history(h, limit=10, merchant_id=mid) == [], "Ignored personal chats must NOT pollute commerce memory!"

    # Natural Pidgin WITHOUT magic 'sol' keyword still reaches Gemini and maps cleanly!
    assert ag.parse_intent(h, "abeg I need like 50k worth", merchant_id=mid) == "!buy 0.5"
    clarify_reply = ag.parse_intent(h, "abeg how much you dey sell today", merchant_id=mid)
    assert clarify_reply and "How much SOL" in clarify_reply, clarify_reply
    # Invalid command emitted by LLM is safely rejected
    assert ag.parse_intent(h, "run hack command please", merchant_id=mid) is None

    # 2. Outgoing DM from_me=True to another contact MUST be ignored even if is_self_chat=True is spoofed/misreported
    out_dm = client.post(
        "/api/internal/baileys/inbound",
        headers=b_hdrs,
        json={
            "merchant_id": mid,
            "remote_jid": "2349134105732@s.whatsapp.net",
            "sender_jid": "2348091112233@s.whatsapp.net",
            "sender_phone": "+2348091112233",
            "from_me": True,
            "is_self_chat": True,
            "text": "Send it to me",
        },
    )
    assert out_dm.status_code == 200 and out_dm.json().get("reply_text") is None, out_dm.json()

    # 3. External bot / system alert messages MUST be ignored (no bot-vs-bot ping-pong loop!)
    for bot_alert in (
        "✅ Queued to send immediately to me.",
        '🚨 UDO SYSTEM ALERT 🚨\n✅ Delivered message to me:\n"How many SOL do you want to buy?"',
        "SYSTEM ALERT: Buy 1 SOL queued to send",
    ):
        resp = client.post(
            "/api/internal/baileys/inbound",
            headers=b_hdrs,
            json={
                "merchant_id": mid,
                "remote_jid": "2349134105732@s.whatsapp.net",
                "sender_jid": "2349134105732@s.whatsapp.net",
                "sender_phone": "+2349134105732",
                "text": bot_alert,
            },
        )
        assert resp.status_code == 200 and resp.json().get("reply_text") is None, resp.json()

    # 4. Known contact saying casual "boss" / "how far" in smart_welcome mode stays silent
    solana_db.get_or_create_user("+2349134105732")
    for greet in ("boss", "how far", "hi", "wetin dey sup"):
        resp = client.post(
            "/api/internal/baileys/inbound",
            headers=b_hdrs,
            json={
                "merchant_id": mid,
                "remote_jid": "2349134105732@s.whatsapp.net",
                "sender_jid": "2349134105732@s.whatsapp.net",
                "sender_phone": "+2349134105732",
                "text": greet,
            },
        )
        assert resp.status_code == 200 and resp.json().get("reply_text") is None, f"Greet leaked on {greet!r}: {resp.json()}"

    # 5. Strict Shortcuts Only (prefix_only) silences ALL non-! messages from external chats while keeping !help working
    t_tok = solana_db.create_license_token(
        token_code=f"SOLA-T611-{uuid.uuid4().hex[:6].upper()}",
        plan_days=1,
        payment_verified=True,
    )
    solana_db.redeem_license_token(
        token_code=t_tok["token_code"],
        phone_handle=reg["merchant"]["phone"],
        pasted_wallet_pubkey=reg["merchant"]["wallet"],
        merchant_email=reg["merchant"]["email"],
        wallet_type="custodial",
    )
    set_res = client.post("/api/dashboard/settings", headers=hdrs, json={"greeting_mode": "prefix_only"})
    assert set_res.status_code == 200, set_res.text
    silent_buy = client.post(
        "/api/internal/baileys/inbound",
        headers=b_hdrs,
        json={
            "merchant_id": mid,
            "remote_jid": "2349134105732@s.whatsapp.net",
            "sender_jid": "2349134105732@s.whatsapp.net",
            "sender_phone": "+2349134105732",
            "text": "buy 0.1 sol",
        },
    )
    assert silent_buy.status_code == 200 and silent_buy.json().get("reply_text") is None, silent_buy.json()

    explicit_help = client.post(
        "/api/internal/baileys/inbound",
        headers=b_hdrs,
        json={
            "merchant_id": mid,
            "remote_jid": "2349134105732@s.whatsapp.net",
            "sender_jid": "2349134105732@s.whatsapp.net",
            "sender_phone": "+2349134105732",
            "text": "!help",
        },
    )
    assert explicit_help.status_code == 200 and explicit_help.json().get("reply_text"), explicit_help.json()

    # 6. Legitimate crypto NLP intents remain intact
    assert ag.parse_intent(h, "buy 0.1 sol", merchant_id=mid) == "!buy 0.1"
    assert ag.parse_intent(h, "swap 0.2 sol to usdc", merchant_id=mid) == "!swap 0.2 SOL to USDC"
    assert ag.parse_intent(h, "sell 0.5 sol", merchant_id=mid) == "!sell 0.5"
    assert ag.parse_intent(h, "send 0.1 sol to @alice", merchant_id=mid) == "!send 0.1 SOL @alice"
    assert ag.parse_intent(h, "how much is 0.5 sol", merchant_id=mid) == "!price 0.5"
    assert ag.parse_intent(h, "check my balance", merchant_id=mid) == "!balance"

    # 7. Verify worker.mjs no longer contains the broken senderJid === ownJid self-chat override
    worker_src = (REPO_ROOT / "baileys_worker" / "worker.mjs").read_text(encoding="utf-8")
    assert "areJidsSameUser(senderJid, ownJid)" not in worker_src

    # 8. Unfinished onboarding (CHOOSE_MODE) must silently clear on normal chat instead of trapping the user forever
    onb_h = command_router._clean_handle("+2349134105732")
    solana_db.set_onboarding_state(onb_h, "CHOOSE_MODE", pending_command="")
    assert command_router.handle_onboarding_reply("+2349134105732", "What's up", merchant_id=mid) is None
    assert solana_db.get_onboarding_state(onb_h) is None

    solana_db.set_onboarding_state(onb_h, "CHOOSE_MODE", pending_command="")
    bad_opt = command_router.handle_onboarding_reply("+2349134105732", "3", merchant_id=mid)
    assert bad_opt and "Please choose your wallet mode" in (bad_opt.get("reply_text") or "")






