"""Sending email: two-step codes and "you were added" notices.

Uses any SMTP service (Brevo, Azure Communication Services, Resend...). Settings, all server-side:
  SMTP_HOST, SMTP_PORT (default 587, STARTTLS), SMTP_USER, SMTP_PASSWORD, MAIL_FROM ("EaaS <you@example.com>")
  WEB_APP_URL  the site address used in links (default: the first ALLOWED_ORIGINS entry)
Nothing here ever logs an address, a code or a password.
"""

from __future__ import annotations

import logging
import os
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Protocol

log = logging.getLogger("ai4e.mail")


class MailError(Exception):
    """The message could not be handed to the mail server."""


class Mailer(Protocol):
    def send(self, to: str, subject: str, text: str) -> None: ...


@dataclass
class SmtpMailer:
    host: str
    port: int
    user: str
    password: str
    sender: str

    def send(self, to: str, subject: str, text: str) -> None:
        msg = EmailMessage()
        msg["From"] = self.sender
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(text)
        try:
            if self.port == 465:
                with smtplib.SMTP_SSL(self.host, self.port, context=ssl.create_default_context(), timeout=15) as s:
                    s.login(self.user, self.password)
                    s.send_message(msg)
            else:
                with smtplib.SMTP(self.host, self.port, timeout=15) as s:
                    s.starttls(context=ssl.create_default_context())
                    s.login(self.user, self.password)
                    s.send_message(msg)
        except (smtplib.SMTPException, OSError) as exc:
            log.warning("email not sent: %s", type(exc).__name__)
            raise MailError(type(exc).__name__) from exc


@dataclass
class MemoryMailer:
    """For tests: keeps what would have been sent."""

    sent: list[dict[str, str]] = field(default_factory=list)

    def send(self, to: str, subject: str, text: str) -> None:
        self.sent.append({"to": to, "subject": subject, "text": text})


def configured() -> Mailer | None:
    host = os.environ.get("SMTP_HOST", "").strip()
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASSWORD", "")
    sender = os.environ.get("MAIL_FROM", "").strip()
    if not (host and user and password and "@" in parseaddr(sender)[1]):
        return None
    try:
        port = int(os.environ.get("SMTP_PORT", "587"))
    except ValueError:
        return None
    return SmtpMailer(host=host, port=port, user=user, password=password, sender=sender)


def get_mailer() -> Mailer | None:
    """FastAPI dependency (tests replace it)."""
    return configured()


def web_url() -> str:
    url = os.environ.get("WEB_APP_URL", "").strip()
    if not url:
        origins = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]
        url = origins[0] if origins else ""
    return url.rstrip("/")


def mask(email: str) -> str:
    """ada.lovelace@example.com -> a***e@example.com"""
    name, _, domain = email.partition("@")
    if not domain:
        return "your email"
    shown = name[0] + "***" + name[-1] if len(name) > 2 else name[:1] + "***"
    return f"{shown}@{domain}"
