"""Explicit, read-only probes for configured model providers and SMTP.

No network request is made by importing this module or by default. Provider
probes perform a bounded model-list GET. SMTP probes negotiate TLS and optional
authentication but never send an email.
"""

import argparse
import ipaddress
import os
import re
import smtplib
import ssl

import providers


_HOST_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_LOOPBACK_NAMES = {"localhost", "localhost.localdomain"}


def _smtp_configuration(env):
    host = env.get("NEX_SMTP_HOST", "").strip()
    mode = env.get("NEX_SMTP_SECURITY", "starttls").strip().lower()
    try:
        port = int(env.get("NEX_SMTP_PORT", "465" if mode == "tls" else "587"))
    except (TypeError, ValueError):
        raise ValueError("SMTP configuration is invalid") from None

    if (not host or len(host) > 253 or host.endswith(".")
            or any(char.isspace() or not char.isprintable() for char in host)):
        raise ValueError("SMTP configuration is invalid")
    try:
        address = ipaddress.ip_address(host)
        loopback = address.is_loopback
    except ValueError:
        labels = host.split(".")
        if not all(_HOST_LABEL.fullmatch(label) for label in labels):
            raise ValueError("SMTP configuration is invalid") from None
        loopback = host.lower() in _LOOPBACK_NAMES

    username, password = env.get("NEX_SMTP_USER"), env.get("NEX_SMTP_PASSWORD")
    if not 1 <= port <= 65535 or bool(username) != bool(password):
        raise ValueError("SMTP configuration is invalid")

    if mode == "local":
        if (env.get("NEX_ENV", "production").strip().lower() != "development"
                or not loopback or username or password):
            raise ValueError("Local SMTP probes are restricted to unauthenticated development loopback")
    elif mode in {"tls", "starttls"}:
        if loopback:
            raise ValueError("Use local SMTP mode for a development loopback server")
    else:
        raise ValueError("SMTP configuration is invalid")

    return host, port, mode, username, password


def verify_smtp(env=None, *, timeout=10):
    """Verify the configured SMTP greeting, TLS mode, and optional auth only."""
    if type(timeout) is not int or not 1 <= timeout <= 15:
        raise ValueError("SMTP probe timeout is invalid")
    env = os.environ if env is None else env
    host, port, mode, username, password = _smtp_configuration(env)
    context = ssl.create_default_context()
    if mode == "tls":
        smtp = smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
    else:
        smtp = smtplib.SMTP(host, port, timeout=timeout)

    with smtp:
        code, _reply = smtp.ehlo()
        if not 200 <= code < 300:
            raise RuntimeError("SMTP greeting failed")
        if mode == "starttls":
            smtp.starttls(context=context)
            code, _reply = smtp.ehlo()
            if not 200 <= code < 300:
                raise RuntimeError("SMTP greeting failed after TLS")
        if username:
            smtp.login(username, password)


def _positive_timeout(value):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("timeout must be an integer from 1 to 15") from None
    if not 1 <= parsed <= 15:
        raise argparse.ArgumentTypeError("timeout must be an integer from 1 to 15")
    return parsed


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Run a bounded integration probe; no email or payment is sent."
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--provider", choices=providers.names())
    target.add_argument("--smtp", action="store_true")
    parser.add_argument("--timeout", type=_positive_timeout, default=8)
    parser.add_argument(
        "--confirm-network",
        action="store_true",
        help="required before the selected provider or SMTP endpoint is contacted",
    )
    args = parser.parse_args(argv)
    if not args.confirm_network:
        print("Network probe not run; repeat with --confirm-network after review.")
        return 2

    try:
        if args.smtp:
            verify_smtp(timeout=args.timeout)
            print("SMTP greeting, TLS, and configured authentication verified; no email sent.")
        else:
            models = providers.discover_models(args.provider, timeout=args.timeout)
            print(
                f"Provider {args.provider} responded; {len(models)} model identifiers found. "
                "Credentials and response contents were not displayed."
            )
    except Exception:
        label = "SMTP" if args.smtp else f"Provider {args.provider}"
        print(f"{label} probe failed; endpoint details and credentials were suppressed.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
