"""
Direct SMTP email sender. Replaces the old n8n webhook relay.

Works with any SMTP provider: Gmail / Google Workspace (app password),
Amazon SES SMTP, SendGrid, Mailgun, Postmark, etc.

Environment variables:
  SMTP_HOST       e.g. smtp.gmail.com or email-smtp.us-east-1.amazonaws.com
  SMTP_PORT       587 (STARTTLS, default) or 465 (implicit TLS)
  SMTP_USERNAME   SMTP login
  SMTP_PASSWORD   SMTP password / app password
  SMTP_USE_SSL    "true" to use implicit TLS (port 465). Default: STARTTLS.
  FROM_EMAIL      sender address (defaults to SMTP_USERNAME)
  FROM_NAME       sender display name (default "PolyDial")
"""
import logging
import os
import re
import smtplib
import ssl
import uuid
from email.message import EmailMessage as MimeMessage
from email.utils import formataddr, make_msgid
from typing import Any, Dict

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<[^>]+>")


def _html_to_text(html: str) -> str:
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</h[1-6]>|</li>", "\n", html)
    text = _TAG_RE.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


class EmailClient:
    def __init__(self, timeout: float = 15.0):
        self.host = os.getenv("SMTP_HOST", "").strip()
        self.port = int(os.getenv("SMTP_PORT", "587") or 587)
        self.username = os.getenv("SMTP_USERNAME", "").strip()
        self.password = os.getenv("SMTP_PASSWORD", "")
        self.use_ssl = os.getenv("SMTP_USE_SSL", "").lower() in ("1", "true", "yes") or self.port == 465
        self.from_email = os.getenv("FROM_EMAIL", "").strip() or self.username
        self.from_name = os.getenv("FROM_NAME", "").strip() or "PolyDial"
        self.timeout = timeout
        if not self.host:
            raise ValueError("SMTP_HOST is not set in the environment.")
        if not self.from_email:
            raise ValueError("FROM_EMAIL (or SMTP_USERNAME) is not set in the environment.")

    def build_message(self, to: str, subject: str, body: str) -> MimeMessage:
        msg = MimeMessage()
        msg["From"] = formataddr((self.from_name, self.from_email))
        msg["To"] = to
        msg["Subject"] = subject
        msg["Message-ID"] = make_msgid(idstring=uuid.uuid4().hex[:12], domain=self.from_email.split("@")[-1])
        if re.search(r"<[a-zA-Z][\s\S]*>", body):
            msg.set_content(_html_to_text(body))
            msg.add_alternative(body, subtype="html")
        else:
            msg.set_content(body)
        return msg

    def send_email(self, to: str, subject: str, body: str) -> Dict[str, Any]:
        """Send one email. Returns {success, status_code, data, error} like the old client."""
        if not to or not subject or body is None:
            return {"success": False, "status_code": 0, "data": None,
                    "error": "Missing required parameters: to, subject, body."}
        msg = self.build_message(to, subject, body)
        context = ssl.create_default_context()
        try:
            if self.use_ssl:
                server = smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout, context=context)
            else:
                server = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
            with server:
                if not self.use_ssl:
                    server.starttls(context=context)
                if self.username:
                    server.login(self.username, self.password)
                server.send_message(msg)
        except (smtplib.SMTPException, OSError) as e:
            logger.exception("SMTP send failed to %s", to)
            return {"success": False, "status_code": 0, "data": None, "error": f"SMTP error: {e}"}
        return {"success": True, "status_code": 250, "data": {"message_id": msg["Message-ID"]}, "error": None}
