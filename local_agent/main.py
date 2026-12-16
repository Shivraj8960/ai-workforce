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
    return parser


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
