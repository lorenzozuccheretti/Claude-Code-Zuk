"""Delivery channels. Every channel takes a rendered digest and either sends it or raises."""

from __future__ import annotations

import logging
import os
import smtplib
import ssl
from abc import ABC, abstractmethod
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

import httpx

from sf_radar.delivery.digest import Digest
from sf_radar.delivery.render import to_html, to_markdown

log = logging.getLogger(__name__)


class DeliveryError(RuntimeError):
    pass


class Channel(ABC):
    name: str

    @abstractmethod
    def send(self, digest: Digest) -> str:
        """Deliver the digest; return an artifact reference (path, message id)."""


class MarkdownChannel(Channel):
    name = "markdown"

    def __init__(self, out_dir: Path) -> None:
        self.out_dir = out_dir

    def send(self, digest: Digest) -> str:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        path = self.out_dir / f"{digest.day.isoformat()}-{digest.mode}.md"
        path.write_text(to_markdown(digest), encoding="utf-8")
        (self.out_dir / f"{digest.day.isoformat()}-{digest.mode}.html").write_text(to_html(digest), encoding="utf-8")
        return f"{digest.day.isoformat()} {path}"


class EmailChannel(Channel):
    """Gmail SMTP with an App Password (free; requires 2-Step Verification on the account)."""

    name = "email"

    def __init__(self, user: str, app_password: str, to: list[str], host: str = "smtp.gmail.com", port: int = 465) -> None:
        self.user, self.app_password, self.to, self.host, self.port = user, app_password, to, host, port

    @classmethod
    def from_env(cls) -> "EmailChannel":
        user = os.environ.get("GMAIL_USER", "").strip()
        password = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
        to = [a.strip() for a in os.environ.get("MAIL_TO", user).split(",") if a.strip()]
        missing = [n for n, v in (("GMAIL_USER", user), ("GMAIL_APP_PASSWORD", password), ("MAIL_TO", to)) if not v]
        if missing:
            raise DeliveryError(f"email not configured, missing: {', '.join(missing)}")
        return cls(user, password, to)

    def build_message(self, digest: Digest) -> EmailMessage:
        msg = EmailMessage()
        msg["Subject"] = digest.subject
        msg["From"] = f"SF Radar <{self.user}>"
        msg["To"] = ", ".join(self.to)
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain="sf-radar.local")
        msg.set_content(to_markdown(digest))
        msg.add_alternative(to_html(digest), subtype="html")
        return msg

    def send(self, digest: Digest) -> str:
        msg = self.build_message(digest)
        try:
            with smtplib.SMTP_SSL(self.host, self.port, context=ssl.create_default_context(), timeout=60) as smtp:
                smtp.login(self.user, self.app_password)
                smtp.send_message(msg)
        except (smtplib.SMTPException, OSError) as exc:
            raise DeliveryError(f"SMTP: {type(exc).__name__}: {exc}") from exc
        return f"{digest.day.isoformat()} {msg['Message-ID']}"


class WebhookChannel(Channel):
    """Slack or Teams incoming webhook: posts the Markdown digest as text."""

    def __init__(self, name: str, url: str) -> None:
        self.name, self.url = name, url

    def send(self, digest: Digest) -> str:
        text = to_markdown(digest)[:39_000]
        try:
            resp = httpx.post(self.url, json={"text": text}, timeout=30)
        except httpx.HTTPError as exc:
            raise DeliveryError(f"{self.name}: {exc}") from exc
        if resp.status_code >= 300:
            raise DeliveryError(f"{self.name}: HTTP {resp.status_code}")
        return f"{digest.day.isoformat()} {self.name}"


def make_channel(name: str, out_dir: Path) -> Channel:
    if name == "markdown":
        return MarkdownChannel(out_dir)
    if name == "email":
        return EmailChannel.from_env()
    if name in ("slack", "teams"):
        url = os.environ.get(f"{name.upper()}_WEBHOOK_URL", "").strip()
        if not url:
            raise DeliveryError(f"{name.upper()}_WEBHOOK_URL is not set")
        return WebhookChannel(name, url)
    raise DeliveryError(f"unknown channel {name!r}")
