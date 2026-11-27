"""Email verification codes for account registration.

Active only when server_options.email_login.enabled is True. Uses the
configured SMTP account to deliver one-time codes.
"""
from __future__ import annotations

import hmac
import logging
import re
import secrets
import smtplib
import threading
import time
from email.mime.text import MIMEText
from typing import Any

from utils import server_options

logger = logging.getLogger(__name__)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_lock = threading.RLock()
# email -> {code, expires_at, sent_at, purpose}
_pending: dict[str, dict[str, Any]] = {}


def normalize_email(email: str) -> str:
    return str(email or "").strip().lower()


def is_valid_email(email: str) -> bool:
    return bool(_EMAIL_RE.match(normalize_email(email)))


def email_login_ready() -> tuple[bool, str]:
    """Return (ok, error_message) for whether email registration can send mail."""
    cfg = server_options.email_login()
    if not cfg.get("enabled"):
        return False, "Email login is disabled."
    if not (cfg.get("smtp_host") or "").strip():
        return False, "SMTP host is not configured."
    if not (cfg.get("smtp_user") or "").strip():
        return False, "SMTP user is not configured."
    if not (cfg.get("smtp_password") or ""):
        return False, "SMTP password is not configured."
    from_addr = (cfg.get("from_email") or cfg.get("smtp_user") or "").strip()
    if not from_addr:
        return False, "From email is not configured."
    return True, ""


def _generate_code(length: int) -> str:
    n = max(4, min(8, int(length or 6)))
    return "".join(str(secrets.randbelow(10)) for _ in range(n))


def _send_smtp(to_email: str, subject: str, body: str) -> None:
    cfg = server_options.email_login()
    host = str(cfg.get("smtp_host") or "").strip()
    port = int(cfg.get("smtp_port") or 587)
    user = str(cfg.get("smtp_user") or "").strip()
    password = str(cfg.get("smtp_password") or "")
    use_tls = bool(cfg.get("smtp_use_tls", True))
    from_email = str(cfg.get("from_email") or user).strip() or user
    from_name = str(cfg.get("from_name") or "OverField").strip() or "OverField"

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = f"{from_name} <{from_email}>"
    msg["To"] = to_email

    if port == 465 and not use_tls:
        with smtplib.SMTP_SSL(host, port, timeout=30) as smtp:
            smtp.login(user, password)
            smtp.sendmail(from_email, [to_email], msg.as_string())
    else:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.ehlo()
            if use_tls:
                smtp.starttls()
                smtp.ehlo()
            smtp.login(user, password)
            smtp.sendmail(from_email, [to_email], msg.as_string())


def send_register_code(email: str) -> tuple[bool, str]:
    """Send a registration verification code. Returns (ok, message)."""
    ready, err = email_login_ready()
    if not ready:
        return False, err

    addr = normalize_email(email)
    if not is_valid_email(addr):
        return False, "Invalid email address."

    cfg = server_options.email_login()
    cooldown = int(cfg.get("resend_cooldown_sec") or 60)
    ttl = int(cfg.get("code_ttl_sec") or 600)
    length = int(cfg.get("code_length") or 6)
    now = time.time()

    with _lock:
        prev = _pending.get(addr)
        if prev and now - float(prev.get("sent_at") or 0) < cooldown:
            wait = int(cooldown - (now - float(prev["sent_at"]))) + 1
            return False, f"Please wait {wait}s before requesting another code."
        code = _generate_code(length)
        _pending[addr] = {
            "code": code,
            "expires_at": now + ttl,
            "sent_at": now,
            "purpose": "register",
        }

    subject = "OverField registration code"
    body = (
        f"Your OverField verification code is: {code}\n\n"
        f"It expires in {ttl // 60} minutes.\n"
        "If you did not request this, ignore this email.\n"
    )
    try:
        _send_smtp(addr, subject, body)
    except Exception as exc:
        logger.warning("Failed to send auth email to %s: %s", addr, exc)
        with _lock:
            _pending.pop(addr, None)
        return False, "Failed to send verification email. Check SMTP settings."

    logger.info("Sent registration code to %s", addr)
    return True, "Verification code sent."


def verify_register_code(email: str, code: str) -> tuple[bool, str]:
    """Check and consume a registration code. Returns (ok, message)."""
    addr = normalize_email(email)
    submitted = str(code or "").strip()
    if not addr or not submitted:
        return False, "Email and verification code are required."

    now = time.time()
    with _lock:
        entry = _pending.get(addr)
        if not entry:
            return False, "No verification code for this email. Request a new one."
        if float(entry.get("expires_at") or 0) < now:
            _pending.pop(addr, None)
            return False, "Verification code expired. Request a new one."
        expected = str(entry.get("code") or "")
        if not hmac.compare_digest(expected, submitted):
            fails = int(entry.get("fails") or 0) + 1
            entry["fails"] = fails
            if fails >= 5:
                _pending.pop(addr, None)
                return False, "Too many incorrect codes. Request a new one."
            return False, "Incorrect verification code."
        _pending.pop(addr, None)
    return True, "ok"


def peek_code_for_tests(email: str) -> str | None:
    """Test helper — returns pending code if any."""
    with _lock:
        entry = _pending.get(normalize_email(email))
        return str(entry["code"]) if entry else None
