import asyncio
import argparse
import getpass
import logging
import os

from .config import AgentConfig
from .connection import AgentConnection


def _parser():
    parser = argparse.ArgumentParser(prog="nex-local-agent")
    subparsers = parser.add_subparsers(dest="mode", required=True)
    pair_parser = subparsers.add_parser("pair", help="Pair this device with a one-time owner code")
    pair_parser.add_argument("--url", default=os.getenv("NEX_AGENT_API_URL", ""))
    pair_parser.add_argument("--device-name")
    run_parser = subparsers.add_parser("run", help="Connect the paired device to NEX AI")
    run_parser.add_argument(
        "--enable-execution",
        action="store_true",
        help="Explicitly enable bounded, server-approved local actions for this process",
    )
    sign_in_parser = subparsers.add_parser(
        "sign-in", help="Sign in to a website yourself, so that approved jobs can use it")
    sign_in_parser.add_argument("url", nargs="?", help="Address of the website or of its sign-in page")
    sign_in_parser.add_argument(
        "--site", help="Website to save, such as example.com, if it is not the one in the address")
    other = sign_in_parser.add_mutually_exclusive_group()
    other.add_argument("--list", action="store_true", help="Show the saved sign-ins")
    other.add_argument("--remove", metavar="SITE", help="Delete a saved sign-in")
    return parser


def _sign_in(args):
    from datetime import datetime
    from urllib.parse import urlsplit

    from .sign_ins import KEPT_SECONDS, SignIns, sign_in, valid_site

    store = SignIns.for_workspace(AgentConfig.from_environment().workspace_directory)
    if args.remove:
        print(f"Removed {args.remove}." if store.forget(args.remove) else f"Nothing is saved for {args.remove}.")
        return
    if args.list or not args.url:
        saved = store.list()
        for item in saved:
            print(f"{item['site']}  until {datetime.fromtimestamp(item['expires_at']):%Y-%m-%d}")
        if not saved:
            print("No sign-in is saved on this computer.")
        return
    url = args.url if "://" in args.url else "https://" + args.url
    parsed = urlsplit(url)
    site = (args.site or (parsed.hostname or "").removeprefix("www.")).lower().rstrip(".")
    if parsed.scheme != "https" or parsed.username or parsed.password or not valid_site(site):
        raise ValueError("Use an address such as https://example.com/login")
    print(f"A browser window opens. Sign in to {site} there, as you always do. NEX AI does not see what you type.\n"
          "Leave the window open when you are signed in.")

    async def done():
        await asyncio.to_thread(input, "Then press Enter here to save the sign-in: ")

    protected = asyncio.run(sign_in(store, url, site, done=done))
    print(f"Saved the sign-in for {site} on this computer for {KEPT_SECONDS // 86400} days"
          + (", encrypted with a key from your system keyring." if protected == "os_keyring"
             else " in a private file. No system keyring was found, so the file is not encrypted.")
          + "\nA job uses it only if you choose it there. You can delete it with: "
          f"python -m local_agent sign-in --remove {site}")


def main(argv=None):
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    args = _parser().parse_args(argv)
    if args.mode == "pair":
        from .pairing import pair
        if not args.url:
            raise SystemExit("Provide --url or NEX_AGENT_API_URL using HTTPS or loopback HTTP.")
        code = getpass.getpass("One-time NEX AI pairing code: ")
        try:
            result = pair(args.url, code, device_name=args.device_name)
        except (ValueError, RuntimeError, OSError) as exc:
            raise SystemExit(f"Pairing failed: {exc}") from None
        print(
            "Device paired. "
            f"Record: {result['device_record_id']}. "
            f"Credential storage: {result['storage']}. "
            "No device credential was printed."
        )
        return

    if args.mode == "sign-in":
        try:
            _sign_in(args)
        except (EOFError, KeyboardInterrupt):
            raise SystemExit("\nNothing was saved.") from None
        except (ImportError, ValueError, RuntimeError, OSError) as exc:
            raise SystemExit(f"Sign-in was not saved: {exc}") from None
        except Exception as exc:
            if not type(exc).__module__.startswith("playwright"):
                raise
            # Playwright errors can contain addresses and paths.
            logging.debug("Browser error", exc_info=True)
            raise SystemExit("Sign-in was not saved: the browser window could not be opened or the page did not "
                             "load. A desktop session and Chromium are needed: python -m playwright install chromium"
                             ) from None
        return

    if args.enable_execution:
        os.environ["NEX_AGENT_EXECUTION_ENABLED"] = "1"
    try:
        config = AgentConfig.from_environment()
        if config.execution_enabled:
            logging.warning(
                "Bounded Local Agent execution is enabled. "
                "The owner must also grant capabilities and approve sensitive actions."
            )
        else:
            logging.info("Local Agent execution is disabled; protocol and presence only.")
        asyncio.run(AgentConnection(config).run())
    except KeyboardInterrupt:
        print("\nNEX AI Local Agent stopped.")
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(f"Configuration error: {exc}")


if __name__ == "__main__":
    main()
