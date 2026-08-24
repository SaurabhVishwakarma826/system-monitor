"""
Notification channels.

Structured as an interface with an SMTP implementation so a second
channel (Slack webhook, SMS gateway, PagerDuty) can be added by writing
one class and registering it in build_notifier_from_env -- no change to
the state machine, which is the part you do not want to touch again.
"""

from __future__ import annotations

import os
import smtplib
import ssl
from abc import ABC, abstractmethod
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Any, Callable


class NotifierError(Exception):
    """Delivery failed. The caller must not stamp last_alert_at."""


class Notifier(ABC):
    """
    A channel that can deliver one alert.

    Contract: send() either delivers or raises NotifierError. It must
    never swallow a failure, because the watchdog decides whether to
    stamp last_alert_at based on whether this returned cleanly. A
    silently-dropped alert would advance the escalation ladder as though
    someone had been told.
    """

    @abstractmethod
    def send(self, subject: str, body: str) -> None: ...

    @property
    @abstractmethod
    def describe(self) -> str:
        """Human-readable target, for logs. Must not include secrets."""


class SMTPNotifier(Notifier):
    def __init__(self, host: str, port: int, mode: str, username: str,
                 password: str, mail_from: str, mail_to: list[str],
                 timeout_s: float = 15.0) -> None:
        self.host = host
        self.port = port
        # starttls | tls | plain
        self.mode = mode
        self.username = username
        self.password = password
        self.mail_from = mail_from
        self.mail_to = mail_to
        self.timeout_s = timeout_s

    @property
    def describe(self) -> str:
        return (f"smtp://{self.host}:{self.port} ({self.mode}) "
                f"-> {', '.join(self.mail_to)}")

    def send(self, subject: str, body: str) -> None:
        if not self.mail_to:
            raise NotifierError("no recipients configured (HB_MAIL_TO)")

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.mail_from
        msg["To"] = ", ".join(self.mail_to)
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain="health-monitor")
        # Marks these as automated so a recipient's mail rules can file
        # them, and so out-of-office replies do not bounce back.
        msg["Auto-Submitted"] = "auto-generated"
        msg.set_content(body)

        try:
            if self.mode == "tls":
                context = ssl.create_default_context()
                with smtplib.SMTP_SSL(self.host, self.port,
                                      timeout=self.timeout_s,
                                      context=context) as smtp:
                    self._auth_and_send(smtp, msg)
            else:
                with smtplib.SMTP(self.host, self.port,
                                  timeout=self.timeout_s) as smtp:
                    if self.mode == "starttls":
                        smtp.starttls(context=ssl.create_default_context())
                        smtp.ehlo()
                    self._auth_and_send(smtp, msg)
        except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
            raise NotifierError(
                f"{type(exc).__name__}: {exc}"
            ) from exc

    def _auth_and_send(self, smtp: smtplib.SMTP, msg: EmailMessage) -> None:
        # Unauthenticated relays (and MailHog locally) have no
        # credentials at all; only attempt AUTH when both are present.
        if self.username and self.password:
            smtp.login(self.username, self.password)
        smtp.send_message(msg)


class LogNotifier(Notifier):
    """
    Writes the alert to the log instead of sending it. Used for dry-run
    verification of the state machine without a mail server.
    """

    def __init__(self, emit: Callable[[str, str, dict[str, Any]], None]) -> None:
        self._emit = emit

    @property
    def describe(self) -> str:
        return "log (dry-run, no mail sent)"

    def send(self, subject: str, body: str) -> None:
        self._emit("info", "alert_dry_run",
                   {"subject": subject, "body": body})


def build_notifier_from_env(
    emit: Callable[[str, str, dict[str, Any]], None],
) -> Notifier:
    """
    HB_NOTIFIER selects the channel: "smtp" (default) or "log".
    Add a new channel here; nothing else needs to change.
    """
    kind = os.environ.get("HB_NOTIFIER", "smtp").strip().lower()
    if kind == "log":
        return LogNotifier(emit)

    mode = os.environ.get("HB_SMTP_MODE", "starttls").strip().lower()
    if mode not in ("starttls", "tls", "plain"):
        raise ValueError(
            f"HB_SMTP_MODE must be starttls|tls|plain, got {mode!r}"
        )
    recipients = [
        addr.strip()
        for addr in os.environ.get("HB_MAIL_TO", "").split(",")
        if addr.strip()
    ]
    return SMTPNotifier(
        host=os.environ.get("HB_SMTP_HOST", "localhost"),
        port=int(os.environ.get("HB_SMTP_PORT", "587")),
        mode=mode,
        username=os.environ.get("HB_SMTP_USER", ""),
        password=os.environ.get("HB_SMTP_PASSWORD", ""),
        mail_from=os.environ.get("HB_MAIL_FROM", "health-monitor@localhost"),
        mail_to=recipients,
        timeout_s=float(os.environ.get("HB_SMTP_TIMEOUT_S", "15")),
    )
