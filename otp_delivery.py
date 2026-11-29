"""
otp_delivery.py
Outbound multi-channel OTP & password-reset delivery module for Solabort.
Supports:
  1. Resend Email API (`RESEND_API_KEY`, `RESEND_FROM_EMAIL`)
  2. Standard SMTP Email (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `SMTP_FROM`)
  3. Termii SMS / WhatsApp API (`TERMII_API_KEY`, `TERMII_SENDER_ID`, `TERMII_CHANNEL`)
  4. Generic JSON Webhook (`OTP_WEBHOOK_URL`, `OTP_WEBHOOK_SECRET`)
Falls back gracefully to server-log / loopback preview when no live provider keys are configured.
"""

from __future__ import annotations

from email.message import EmailMessage
import json
import logging
import os
import smtplib
import urllib.error
import urllib.request
from typing import Any, Dict, List

logger = logging.getLogger("SolabortOTP")


def _post_json(url: str, payload: Dict[str, Any], headers: Dict[str, str] | None = None, timeout: float = 8.0) -> tuple[int, str]:
    body = json.dumps(payload).encode("utf-8")
    req_headers = {"Content-Type": "application/json", "User-Agent": "Solabort/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return int(getattr(resp, "status", 200)), resp.read().decode("utf-8", errors="replace")


def _build_message_copy(code: str, purpose: str) -> tuple[str, str]:
    clean_purpose = (purpose or "verification").strip().lower()
    if clean_purpose == "password_reset":
        subject = "Solabort Password Reset Code"
        text = (
            f"Your Solabort password recovery code is: {code}\n"
            f"It expires in 15 minutes. Never share this code with anyone."
        )
    else:
        subject = "Solabort Phone Verification Code"
        text = (
            f"Your Solabort verification code is: {code}\n"
            f"Enter this code on the sign-up page within 15 minutes."
        )
    return subject, text


def deliver_otp(
    code: str,
    purpose: str = "phone_verification",
    phone: str = "",
    email: str = "",
) -> Dict[str, Any]:
    """
    Attempt live OTP delivery over all configured outbound providers.
    Returns structured status metadata without raising when offline or unconfigured.
    """
    clean_code = (code or "").strip()
    clean_phone = (phone or "").strip()
    clean_email = (email or "").strip()
    subject, body_text = _build_message_copy(clean_code, purpose)

    channels_attempted: List[str] = []
    channels_succeeded: List[str] = []
    errors: List[str] = []

    # 1. Resend Email API
    resend_key = os.getenv("RESEND_API_KEY", "").strip()
    resend_from = os.getenv("RESEND_FROM_EMAIL", "").strip() or "Solabort <onboarding@resend.dev>"
    if resend_key and clean_email:
        channels_attempted.append("resend_email")
        try:
            status_code, resp_text = _post_json(
                "https://api.resend.com/emails",
                {
                    "from": resend_from,
                    "to": [clean_email],
                    "subject": subject,
                    "text": body_text,
                },
                headers={"Authorization": f"Bearer {resend_key}"},
            )
            if 200 <= status_code < 300:
                channels_succeeded.append("resend_email")
            else:
                errors.append(f"resend_email status={status_code}: {resp_text[:120]}")
        except Exception as exc:
            errors.append(f"resend_email failed: {exc}")

    # 2. Standard SMTP Email (fallback or secondary if Resend didn't already succeed)
    smtp_host = os.getenv("SMTP_HOST", "").strip()
    smtp_port = int(os.getenv("SMTP_PORT", "587").strip() or "587")
    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_pass = os.getenv("SMTP_PASS", "").strip()
    smtp_from = os.getenv("SMTP_FROM", "").strip() or smtp_user or "no-reply@solabort.local"
    if smtp_host and clean_email and "resend_email" not in channels_succeeded:
        channels_attempted.append("smtp_email")
        try:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = smtp_from
            msg["To"] = clean_email
            msg.set_content(body_text)
            if smtp_port == 465:
                with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=8.0) as server:
                    if smtp_user and smtp_pass:
                        server.login(smtp_user, smtp_pass)
                    server.send_message(msg)
            else:
                with smtplib.SMTP(smtp_host, smtp_port, timeout=8.0) as server:
                    server.starttls()
                    if smtp_user and smtp_pass:
                        server.login(smtp_user, smtp_pass)
                    server.send_message(msg)
            channels_succeeded.append("smtp_email")
        except Exception as exc:
            errors.append(f"smtp_email failed: {exc}")

    # 3. Termii SMS / WhatsApp Gateway
    termii_key = os.getenv("TERMII_API_KEY", "").strip()
    termii_sender = os.getenv("TERMII_SENDER_ID", "Solabort").strip() or "Solabort"
    termii_channel = os.getenv("TERMII_CHANNEL", "dnd").strip() or "dnd"
    if termii_key and clean_phone:
        channels_attempted.append("termii_sms")
        try:
            to_msisdn = "".join(ch for ch in clean_phone if ch.isdigit())
            status_code, resp_text = _post_json(
                "https://api.ng.termii.com/api/sms/send",
                {
                    "to": to_msisdn,
                    "from": termii_sender,
                    "sms": body_text,
                    "type": "plain",
                    "channel": termii_channel,
                    "api_key": termii_key,
                },
            )
            if 200 <= status_code < 300:
                channels_succeeded.append("termii_sms")
            else:
                errors.append(f"termii_sms status={status_code}: {resp_text[:120]}")
        except Exception as exc:
            errors.append(f"termii_sms failed: {exc}")

    # 4. Generic Outbound OTP Webhook
    webhook_url = os.getenv("OTP_WEBHOOK_URL", "").strip()
    webhook_secret = os.getenv("OTP_WEBHOOK_SECRET", "").strip()
    if webhook_url:
        channels_attempted.append("otp_webhook")
        try:
            wh_headers = {"X-OTP-Secret": webhook_secret} if webhook_secret else {}
            status_code, resp_text = _post_json(
                webhook_url,
                {
                    "purpose": purpose,
                    "phone": clean_phone,
                    "email": clean_email,
                    "code": clean_code,
                    "message": body_text,
                },
                headers=wh_headers,
            )
            if 200 <= status_code < 300:
                channels_succeeded.append("otp_webhook")
            else:
                errors.append(f"otp_webhook status={status_code}: {resp_text[:120]}")
        except Exception as exc:
            errors.append(f"otp_webhook failed: {exc}")

    delivered_live = len(channels_succeeded) > 0
    provider_configured = len(channels_attempted) > 0
    if errors:
        logger.warning("[OTP] Partial/failed live delivery errors: %s", "; ".join(errors))

    return {
        "delivered_live": delivered_live,
        "provider_configured": provider_configured,
        "channels_attempted": channels_attempted,
        "channels_succeeded": channels_succeeded,
        "errors": errors,
        "delivery_mode": "live_provider" if delivered_live else "server_log_or_local_preview",
    }
