"""Private systemd credentials and an opt-in, bounded HTTPS alert transport."""

import argparse
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import stat
import struct
from urllib.parse import urlsplit


def _service_reader_acl(fd):
    # On Linux, systemd LoadCredential can set a named-user ACL on a 0400
    # file. stat then reports 0440: the group bits represent the ACL mask,
    # not the owning group's access. Accept only this exact set of readers.
    try:
        acl = os.getxattr(fd, "system.posix_acl_access")
    except OSError:
        return False
    if len(acl) != 44 or int.from_bytes(acl[:4], "little") != 2:
        return False
    # linux/posix_acl_xattr.h: tag, permissions, uid/gid (or undefined).
    undefined = 0xFFFFFFFF
    return list(struct.iter_unpack("<HHI", acl[4:])) == [
        (0x01, 4, undefined),     # owner: read
        (0x02, 4, os.geteuid()), # named service user: read
        (0x04, 0, undefined),     # owning group: none
        (0x10, 4, undefined),     # mask: read
        (0x20, 0, undefined),     # other: none
    ]


def private_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode)
                or info.st_uid not in {0, os.geteuid()} or info.st_size > 16384):
            raise PermissionError("Private configuration required")
        mode = stat.S_IMODE(info.st_mode)
        if mode not in (0o400, 0o600) and not (mode == 0o440 and _service_reader_acl(fd)):
            raise PermissionError("Private configuration required")
        return json.load(stream)


def notify(path, unit):
    settings = private_json(path)
    if settings.get("enabled") is not True:
        return False
    if not re.fullmatch(r"nex-ai(?:-healthcheck|-backup|-test)?\.service", unit):
        raise ValueError("Unknown unit")
    url = urlsplit(settings["url"])
    token = settings["token"]
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.query or url.fragment or "\\" in url.netloc
            or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{24,1024}", token)):
        raise ValueError("Invalid alert destination")
    conn = http.client.HTTPSConnection(url.hostname, url.port or 443, timeout=5,
                                       context=ssl.create_default_context())
    try:
        # No headers, logs or environment from the failed service. Never follow redirects.
        conn.request("POST", url.path or "/", json.dumps({
            "event": "service_failure", "unit": unit,
        }), {"Content-Type": "application/json", "Authorization": "Bearer " + token})
        if not 200 <= conn.getresponse().status < 300:
            raise RuntimeError("Alert not accepted")
    finally:
        conn.close()
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("unit")
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    if args.config:
        try:
            if notify(args.config, args.unit):
                print("Operational alert delivered.")
        except Exception:
            parser.exit(1, "External alert failed; private details suppressed.\n")


if __name__ == "__main__":
    main()
