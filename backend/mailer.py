"""SMTP delivery only. Account secrets never enter URLs sent to the web server."""

import os
import smtplib
import ssl
from email.message import EmailMessage
from html import escape

from database.identity import event
from security import trusted_origin


def _send_message(message, recipient):
    try:
        host = os.environ["NEX_SMTP_HOST"]
        mode = os.getenv("NEX_SMTP_SECURITY", "starttls")
        port = int(os.getenv("NEX_SMTP_PORT", "465" if mode == "tls" else "587"))
        user, password = os.getenv("NEX_SMTP_USER"), os.getenv("NEX_SMTP_PASSWORD")
        if not host or bool(user) != bool(password):
            raise ValueError("Incomplete mail configuration")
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
            # Do not let additional message headers or aliases expand the
            # SMTP envelope beyond the single address authorized for this mail.
            refused = smtp.send_message(message, to_addrs=[recipient])
            if refused:
                raise smtplib.SMTPRecipientsRefused(refused)
    except (OSError, ValueError, KeyError, smtplib.SMTPException):
        # SMTP exception text may contain recipient addresses or message data.
        return False
    return True


def send_organization_invitation(db, owner, recipient, organization, role, token):
    """Send an invitation to exactly its invited address; never put its token in a URL."""
    try:
        origin = trusted_origin(os.environ["NEX_PUBLIC_ORIGIN"])
        role_name = role.replace("_", " ").title()
        plain = (
            f"You have been invited to join {organization} on NEX AI as "
            f"{role_name}.\n\n"
            "To accept your invitation:\n"
            f"1. Visit {origin} and sign in as {recipient}.\n"
            "2. Open Billing & Team, then choose Join a team.\n"
            "3. Enter this one-time invitation token:\n"
            f"{token}\n\n"
            "This token can be used once and expires in seven days. It is bound "
            f"to {recipient}. If you were not expecting this invitation, you can "
            "ignore this email."
        )
        safe_organization = escape(organization)
        safe_recipient = escape(recipient)
        safe_token = escape(token)
        safe_origin = escape(origin, quote=True)
        safe_role = escape(role_name)
        message = EmailMessage()
        message["From"] = os.environ["NEX_SMTP_FROM"]
        message["To"] = recipient
        message["Subject"] = "NEX AI — invitation to join an organization"
        message["Auto-Submitted"] = "auto-generated"
        message.set_content(plain)
        message.add_alternative(
            f"""\
            <!doctype html>
            <html lang="en">
              <body style="margin:0;background:#f3f6fa;color:#17212f;font-family:Arial,sans-serif">
                <main style="max-width:600px;margin:32px auto;padding:32px;background:#fff;border-radius:12px">
                  <p style="color:#53677f;font-size:12px;font-weight:bold;letter-spacing:.12em">NEX AI</p>
                  <h1 style="font-size:24px">You’re invited to join {safe_organization}</h1>
                  <p>You have been invited to join <strong>{safe_organization}</strong>
                     as {safe_role}.</p>
                  <h2 style="font-size:17px">Accept your invitation</h2>
                  <ol>
                    <li>Visit NEX AI and sign in with <strong>{safe_recipient}</strong>.</li>
                    <li>Open <strong>Billing &amp; Team</strong>, then choose <strong>Join a team</strong>.</li>
                    <li>Enter the one-time invitation token below.</li>
                  </ol>
                  <p style="padding:16px;background:#f3f6fa;border-radius:8px">
                    <strong>Invitation token</strong><br>
                    <code style="font-size:16px;word-break:break-all">{safe_token}</code>
                  </p>
                  <p>This token is bound to {safe_recipient}, can be used once,
                     and expires in seven days. If you were not expecting this
                     invitation, you can ignore this email.</p>
                  <p><a href="{safe_origin}/" style="color:#1769aa">Open NEX AI</a></p>
                </main>
              </body>
            </html>
            """,
            subtype="html",
        )
        outcome = "sent" if _send_message(message, recipient) else "failed"
    except (OSError, ValueError, KeyError, smtplib.SMTPException):
        # Do not log the exception: provider responses can contain recipient or
        # message data, and invitation messages contain the one-time token.
        outcome = "failed"

    with db.transaction() as conn:
        event(conn, f"organization_invite.delivery_{outcome}", owner)
    return outcome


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
