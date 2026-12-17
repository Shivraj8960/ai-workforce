"""Read-only local liveness, schema-identity, WAL, and disk-space check."""

import argparse
from contextlib import closing
import http.client
import ipaddress
import json
from pathlib import Path
import shutil
import sqlite3
import sys
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from database.schema import APP_ID, VERSION


def check(url, database, *, minimum_free_mib=512):
    if type(minimum_free_mib) is not int or not 64 <= minimum_free_mib <= 1_048_576:
        raise ValueError("Healthcheck free-space threshold is invalid")
    parsed = urlsplit(url)
    try:
        address = ipaddress.ip_address(parsed.hostname or "")
        port = parsed.port
    except ValueError:
        raise ValueError("Health endpoint must be loopback HTTP") from None
    if (parsed.scheme != "http" or not address.is_loopback or parsed.username
            or parsed.password or parsed.query or parsed.fragment or parsed.path != "/health"):
        raise ValueError("Health endpoint must be loopback HTTP /health")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("Health endpoint must be loopback HTTP")
    port = 80 if port is None else port
    connection = http.client.HTTPConnection(address.compressed, port, timeout=4)
    try:
        connection.request("GET", "/health", headers={"Host": address.compressed})
        response = connection.getresponse()
        body = response.read(1024)
        if response.status != 200 or json.loads(body) != {"status": "healthy"}:
            raise RuntimeError("API health check failed")
    finally:
        connection.close()

    path = Path(database).absolute()
    if not path.is_file() or path.is_symlink() or not path.stat().st_mode & 0o400:
        raise ValueError("Database must be a readable regular file")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
        if (conn.execute("PRAGMA application_id").fetchone()[0] != APP_ID
                or conn.execute("PRAGMA user_version").fetchone()[0] != VERSION
                or conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal"):
            raise RuntimeError("Database identity or WAL check failed")
    if shutil.disk_usage(path.parent).free < minimum_free_mib * 1024**2:
        raise RuntimeError("Database volume free space is below its configured threshold")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Local read-only NEX AI service and storage check")
    parser.add_argument("--url", default="http://127.0.0.1:8000/health")
    parser.add_argument("--database", default="/var/lib/nex-ai/workforce.db")
    parser.add_argument("--minimum-free-mib", type=int, default=512)
    args = parser.parse_args(argv)
    if not 64 <= args.minimum_free_mib <= 1_048_576:
        parser.error("--minimum-free-mib must be between 64 and 1048576")
    try:
        check(args.url, args.database, minimum_free_mib=args.minimum_free_mib)
    except Exception:
        parser.exit(1, "Health check failed; endpoint, database, and filesystem details suppressed.\n")
    print("NEX AI health, schema revision, WAL, and disk-space checks passed.")


if __name__ == "__main__":
    main()
