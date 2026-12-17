"""Run from backend/: python -m database --help."""

import argparse
import sqlite3

from . import maintenance


def main():
    parser = argparse.ArgumentParser(description="Offline SQLite maintenance; destinations must be new")
    commands = parser.add_subparsers(required=True)
    for operation in (maintenance.backup, maintenance.verify, maintenance.migrate,
                      maintenance.restore, maintenance.rollback):
        command = commands.add_parser(operation.__name__, description=operation.__doc__)
        command.set_defaults(operation=operation)
        command.add_argument("source" if operation == maintenance.backup else "snapshot")
        if operation != maintenance.verify:
            command.add_argument("snapshot" if operation == maintenance.backup else "destination")
        if operation == maintenance.migrate:
            command.add_argument("--approve", dest="approved", action="store_true", required=True)
            command.add_argument("--devices")
            command.add_argument("--approvals")
    args = vars(parser.parse_args())
    operation = args.pop("operation")
    try:
        operation(**args)
    except (ValueError, RuntimeError, sqlite3.Error, OSError) as exc:
        parser.exit(1, f"{operation.__name__} failed ({type(exc).__name__}); check inputs and integrity\n")
    print(f"{operation.__name__}: OK")


if __name__ == "__main__":
    main()
