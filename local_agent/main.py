import asyncio
import logging

from .config import AgentConfig
from .connection import AgentConnection


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        config = AgentConfig.from_environment()
        asyncio.run(AgentConnection(config).run())
    except KeyboardInterrupt:
        print("\nNEX AI Local Agent stopped.")
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(f"Configuration error: {exc}")


if __name__ == "__main__":
    main()
