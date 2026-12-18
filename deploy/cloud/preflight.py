"""Validate production-only invariants before Uvicorn opens any state."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from nex_config import validate_startup_config


def check():
    settings = validate_startup_config()
    if (settings.environment != "production" or settings.billing_provider != "disabled"
            or settings.database_path != Path("/var/lib/nex-ai/workforce.db")
            or "127.0.0.1" not in settings.trusted_hosts):
        raise ValueError("Cloud host settings do not match the service and timers")


if __name__ == "__main__":
    try:
        check()
    except Exception:
        sys.exit("Production preflight failed. Check mode, billing, hosts, path and secrets.")
    print("Production configuration valid.")
