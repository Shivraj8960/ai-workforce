import getpass
import sqlite3
from pathlib import Path

from auth import hash_password

DB_PATH = Path(__file__).resolve().parent / "workforce.db"
EMAIL = "nexai-test@example.com"

password = getpass.getpass("Enter new password (12+ characters): ")
confirmation = getpass.getpass("Confirm new password: ")

if password != confirmation:
    raise SystemExit("Passwords do not match.")

if len(password) < 12:
    raise SystemExit("Password must be at least 12 characters.")

new_hash = hash_password(password)

with sqlite3.connect(DB_PATH) as conn:
    conn.execute("PRAGMA busy_timeout = 5000")
    cursor = conn.execute(
        """
        UPDATE customers
        SET password_hash = ?
        WHERE email = ? AND is_active = 1
        """,
        (new_hash, EMAIL),
    )

    if cursor.rowcount != 1:
        raise SystemExit(
            "Expected exactly one active account; no password reset committed."
        )

print(f"Password reset successfully for {EMAIL}")
