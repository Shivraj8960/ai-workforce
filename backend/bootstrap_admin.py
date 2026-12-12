"""Offline provisioning of the first platform administrator only."""

import argparse
from pathlib import Path

from database import Database
from database.identity import event


def bootstrap(path, account_id):
    db = Database(path)
    if not db.path.is_file():
        raise ValueError("Expected an existing database")
    with db.exclusive(), db.transaction() as conn:
        if conn.execute("SELECT 1 FROM customers WHERE role='platform_admin'").fetchone():
            raise ValueError("A platform administrator already exists")
        if not conn.execute("""
            UPDATE customers SET role='platform_admin'
            WHERE id=? AND is_active=1 AND email_verified_at IS NOT NULL
        """, (account_id,)).rowcount:
            raise ValueError("Expected an active verified account")
        event(conn, "platform.bootstrap", account_id)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("account_id")
    args = parser.parse_args()
    bootstrap(args.database, args.account_id)
    print("Platform administrator provisioned. Sign in again.")
