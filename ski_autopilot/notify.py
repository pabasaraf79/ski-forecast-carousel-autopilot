"""Previews and failure alerts. Alerting must never be the thing that crashes the run."""

from __future__ import annotations

import logging
import re
import smtplib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Protocol

import requests

log = logging.getLogger(__name__)


@dataclass
class Message:
    subject: str
    body: str
    attachments: list[Path] = field(default_factory=list)


class Notifier(Protocol):
    def send(self, msg: Message) -> None: ...


class OutboxNotifier:
    """Writes messages to a folder. Used for dry-runs and tests; also a fine last-resort log."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self.sent: list[Message] = []

    def send(self, msg: Message) -> None:
        self.sent.append(msg)
        self.directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        slug = re.sub(r"[^a-z0-9]+", "-", msg.subject.lower()).strip("-")[:60]
        attach = "\n".join(f"ATTACHMENT: {p.name}" for p in msg.attachments)
        (self.directory / f"{stamp}_{slug}.txt").write_text(
            f"SUBJECT: {msg.subject}\n{attach}\n\n{msg.body}\n", encoding="utf-8")


class SmtpNotifier:
    def __init__(self, host: str, port: int, user: str, password: str, sender: str, recipients: list[str]) -> None:
        self.host, self.port, self.user, self.password = host, port, user, password
        self.sender, self.recipients = sender, recipients

    def send(self, msg: Message) -> None:
        mail = EmailMessage()
        mail["Subject"], mail["From"], mail["To"] = msg.subject, self.sender, ", ".join(self.recipients)
        mail.set_content(msg.body)
        for path in msg.attachments:
            mail.add_attachment(Path(path).read_bytes(), maintype="image", subtype="jpeg", filename=Path(path).name)
        with smtplib.SMTP(self.host, self.port, timeout=30) as smtp:
            smtp.starttls()
            if self.user:
                smtp.login(self.user, self.password)
            smtp.send_message(mail)


class WebhookNotifier:
    """Slack / Discord / Make webhook: POSTs {"text": "..."}."""

    def __init__(self, url: str, session: Any | None = None) -> None:
        self.url, self.session = url, session or requests.Session()

    def send(self, msg: Message) -> None:
        resp = self.session.post(self.url, json={"text": f"{msg.subject}\n{msg.body}"}, timeout=15)
        if resp.status_code >= 400:
            raise RuntimeError(f"webhook returned HTTP {resp.status_code}")


class MultiNotifier:
    """Tries every channel; logs (never raises) if one of them is down."""

    def __init__(self, notifiers: list[Notifier]) -> None:
        self.notifiers = notifiers

    def send(self, msg: Message) -> None:
        delivered = False
        for notifier in self.notifiers:
            try:
                notifier.send(msg)
                delivered = True
            except Exception as exc:  # noqa: BLE001
                log.error("notifier %s failed: %s", type(notifier).__name__, exc)
        if not delivered:
            log.error("NO alert channel delivered: %s", msg.subject)


def build_notifier(cfg) -> MultiNotifier:
    channels: list[Notifier] = []
    if cfg.smtp_host and cfg.mail_to:
        channels.append(SmtpNotifier(cfg.smtp_host, cfg.smtp_port, cfg.smtp_user, cfg.smtp_password,
                                     cfg.mail_from or cfg.smtp_user,
                                     [a.strip() for a in cfg.mail_to.split(",") if a.strip()]))
    if cfg.webhook_url:
        channels.append(WebhookNotifier(cfg.webhook_url))
    return MultiNotifier(channels)
