"""Render from the reviewed templates only. No host changes or secret inputs."""

import argparse
import ipaddress
from pathlib import Path
import re


DEPLOY = Path(__file__).resolve().parents[1]
CURRENT = "/opt/nex-ai/current"


def admin_network(value):
    network = ipaddress.ip_network(value, strict=True)
    if network.prefixlen == 0 or network.is_multicast or network.is_unspecified:
        raise ValueError("An explicit admin network is required")
    return str(network)


def hostname(value):
    if (len(value) > 253 or "." not in value or value.endswith(".example.com")
            or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                       for label in value.split("."))):
        raise ValueError("Expected a lowercase release FQDN")
    return value


def site(domain, bootstrap=False):
    host = hostname(domain)
    challenge = "location ^~ /.well-known/acme-challenge/ { root /var/lib/nex-acme; }"
    if bootstrap:
        return (f"server {{ listen 80; server_name {host}; server_tokens off; access_log off;\n"
                f"    {challenge}\n    location / {{ return 404; }}\n}}\n")
    source = (DEPLOY / "nginx/nex-ai.conf").read_text()
    redirect = "return 301 https://nex-ai.example.com$request_uri;"
    if source.count(redirect) != 1 or source.count("root /var/www/nex-ai;") != 1:
        raise ValueError("Unexpected edge template")
    return (source.replace(redirect, challenge + "\n    location / { " + redirect + " }")
            .replace("nex-ai.example.com", host)
            .replace("root /var/www/nex-ai;", f"root {CURRENT}/frontend;"))


def units(destination):
    for path in (DEPLOY / "systemd").glob("nex-ai*"):
        text = (path.read_text().replace("/home/shiva/nex-ai", CURRENT)
                .replace("User=shiva", "User=nex-ai").replace("Group=shiva", "Group=nex-ai"))
        if path.name == "nex-ai.service":
            # Chromium's sandbox creates user, PID and network namespaces.
            text = (text.replace("RestrictNamespaces=true", "RestrictNamespaces=user pid net")
                    .replace("--no-server-header", "--no-server-header --no-access-log")
                    .replace("ExecStart=", "Environment=PLAYWRIGHT_BROWSERS_PATH=0\n"
                             "Environment=PYTHON_DOTENV_DISABLED=1\n"
                             "ExecStartPre=/usr/bin/env -i PATH=/usr/bin:/bin LANG=C.UTF-8 "
                             f"PLAYWRIGHT_BROWSERS_PATH=0 {CURRENT}/backend/venv/bin/python "
                             f"-I -B {CURRENT}/deploy/cloud/renderer.py\n"
                             f"ExecStartPre={CURRENT}/backend/venv/bin/python -I -B "
                             f"{CURRENT}/deploy/cloud/preflight.py\n"
                             "ExecStart="))
        elif path.name == "nex-ai-alert@.service":
            text = text.replace("User=nex-ai\nGroup=nex-ai", "DynamicUser=yes")
        (destination / path.name).write_text(text)


def profiles(release):
    if not re.fullmatch(r"/opt/nex-ai/releases/[0-9a-f]{40}", str(release)):
        raise ValueError("Expected a versioned production release")
    browsers = release / "backend/venv/lib/python3.13/site-packages/playwright/driver/package/.local-browsers"
    yield "abi <abi/4.0>,\n"
    for name in ("chrome", "chrome-headless-shell"):
        binary, = browsers.rglob(name)
        if (binary.resolve() != binary or not binary.is_file() or binary.stat().st_uid != 0
                or not re.fullmatch(r"[/\w.-]+", str(binary))):
            raise ValueError("Expected a private, root-installed Chromium")
        yield (f'profile nex-{release.name}-{name} "{binary}" flags=(unconfined) {{\n'
               '  userns,\n}\n')


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["network", "units", "profiles", "acme", "site"])
    parser.add_argument("value")
    args = parser.parse_args()
    if args.command == "network":
        print(admin_network(args.value))
    elif args.command == "units":
        units(Path(args.value))
    elif args.command == "profiles":
        print("".join(profiles(Path(args.value))))
    else:
        print(site(args.value, args.command == "acme"))
