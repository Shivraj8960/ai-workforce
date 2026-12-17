"""SMTP delivery only. Account secrets never enter URLs sent to the web server."""

import os
import smtplib
import ssl
from email.message import EmailMessage

from database.identity import event
from security import trusted_origin


def send_link(db, owner, recipient, purpose, token):
    try:
        origin = trusted_origin(os.environ["NEX_PUBLIC_ORIGIN"])
        host = os.environ["NEX_SMTP_HOST"]
        mode = os.getenv("NEX_SMTP_SECURITY", "starttls")
        port = int(os.getenv("NEX_SMTP_PORT", "465" if mode == "tls" else "587"))
        user, password = os.getenv("NEX_SMTP_USER"), os.getenv("NEX_SMTP_PASSWORD")
        if not host or bool(user) != bool(password):
            raise ValueError("Incomplete mail configuration")
        message = EmailMessage()
        message["From"] = os.environ["NEX_SMTP_FROM"]
        message["To"] = recipient
        action = "Reset your password" if purpose == "reset" else "Verify your email"
        ttl = "30 minutes" if purpose == "reset" else "24 hours"
        message["Subject"] = "NEX AI — " + action
        message.set_content(
            f"{action} using this single-use link within {ttl}:\n\n"
            f"{origin}/#{purpose}={token}\n\n"
            "If you did not request this, ignore this message."
        )
        context = ssl.create_default_context()
        if mode == "tls":
            smtp = smtplib.SMTP_SSL(host, port, timeout=10, context=context)
        elif mode == "starttls":
            smtp = smtplib.SMTP(host, port, timeout=10)
        elif (mode == "local" and host in ("localhost", "127.0.0.1", "::1")
              and os.getenv("NEX_ENV") == "development" and not user):
            smtp = smtplib.SMTP(host, port, timeout=10)
        else:
            raise ValueError("Unsafe mail configuration")
        with smtp:
            if mode == "starttls":
                smtp.starttls(context=context)
            if user:
                smtp.login(user, password)
            smtp.send_message(message)
    except (OSError, ValueError, KeyError, smtplib.SMTPException):
        # Exception strings can include the server response or recipient.
        outcome = "failed"
    else:
        outcome = "sent"
    with db.transaction() as conn:
        event(conn, f"{purpose}.delivery_{outcome}", owner)
