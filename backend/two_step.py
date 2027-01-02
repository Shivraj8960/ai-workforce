"""Two-step sign-in: codes of an authenticator app (RFC 6238) and recovery codes.

From the command line this turns it off for one account while the server is stopped.
It is the way back for a platform administrator who lost the phone and all recovery codes.
"""

import argparse
import base64
import hashlib
import hmac
import re
import secrets
import time
from pathlib import Path
from urllib.parse import quote

import segno

from ai_credentials import decrypt, encrypt
from database.identity import event


PERIOD = 30
SETUP_SECONDS = 900
RECOVERY_CODES = 10
_PURPOSE = "two-step-sign-in"


def _code(secret, step):
    """Six digits, SHA-1 and 30 seconds. Authenticator apps ignore or refuse other settings."""
    mac = hmac.digest(base64.b32decode(secret), step.to_bytes(8, "big"), hashlib.sha1)
    start = mac[-1] & 15
    return f"{(int.from_bytes(mac[start:start + 4], 'big') & 0x7FFFFFFF) % 1000000:06d}"


def _matching_step(secret, code):
    """The time step of this code. One step early or late allows for a clock that is a little off."""
    now = int(time.time()) // PERIOD
    return next((step for step in (now, now - 1, now + 1)
                 if hmac.compare_digest(_code(secret, step), code)), None)


def _digest(owner, code):
    return hashlib.sha256(f"{owner}\0{code}".encode()).digest()


def _plain(code):
    return re.sub(r"[\s-]", "", code).lower()


def enabled(conn, owner):
    return conn.execute("SELECT 1 FROM two_step_sign_in WHERE owner_id=? AND enabled_at IS NOT NULL",
                        (owner,)).fetchone() is not None


def status(conn, owner):
    return {"enabled": enabled(conn, owner), "recovery_codes_left": conn.execute(
        "SELECT count(*) FROM two_step_recovery_codes WHERE owner_id=? AND used_at IS NULL", (owner,)).fetchone()[0]}


def start(conn, owner, email):
    """A new secret. It has no effect until `confirm`. Returns None when two-step sign-in is already on."""
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    version, ciphertext = encrypt(owner, _PURPOSE, secret)
    if not conn.execute("""
        INSERT INTO two_step_sign_in(owner_id,secret_ciphertext,key_version) VALUES (?,?,?)
        ON CONFLICT(owner_id) DO UPDATE SET secret_ciphertext=excluded.secret_ciphertext,
            key_version=excluded.key_version,created_at=unixepoch() WHERE enabled_at IS NULL
    """, (owner, ciphertext, version)).rowcount:
        return None
    address = f"otpauth://totp/{quote('NEX AI:' + email)}?secret={secret}&issuer={quote('NEX AI')}"
    return {"secret": secret, "address": address,
            "picture": ["".join("1" if dark else "0" for dark in row)
                        for row in segno.make(address, error="m", micro=False).matrix]}


def confirm(conn, owner, code):
    """Turn it on with the first code. Returns the recovery codes, or None for a wrong code."""
    row = conn.execute("""
        SELECT secret_ciphertext,key_version FROM two_step_sign_in
        WHERE owner_id=? AND enabled_at IS NULL AND created_at>unixepoch()-?
    """, (owner, SETUP_SECONDS)).fetchone()
    step = row and _matching_step(decrypt(owner, _PURPOSE, row["key_version"], row["secret_ciphertext"]), _plain(code))
    if not step:
        return None
    conn.execute("UPDATE two_step_sign_in SET enabled_at=unixepoch(),last_step=? WHERE owner_id=?", (step, owner))
    event(conn, "two_step.enabled", owner)
    return new_recovery_codes(conn, owner)


def new_recovery_codes(conn, owner):
    conn.execute("DELETE FROM two_step_recovery_codes WHERE owner_id=?", (owner,))
    codes = [base64.b32encode(secrets.token_bytes(10)).decode().lower() for _ in range(RECOVERY_CODES)]
    conn.executemany("INSERT INTO two_step_recovery_codes(digest,owner_id) VALUES (?,?)",
                     [(_digest(owner, code), owner) for code in codes])
    return ["-".join(re.findall("....", code)) for code in codes]


def check(conn, owner, code):
    """Use up a code. Returns "app", "recovery" or None."""
    code = _plain(code)
    if not re.fullmatch("[0-9]{6}", code):
        used = conn.execute("""
            UPDATE two_step_recovery_codes SET used_at=unixepoch() WHERE owner_id=? AND digest=? AND used_at IS NULL
        """, (owner, _digest(owner, code))).rowcount
        if used:
            event(conn, "two_step.recovery_code_used", owner)
        return "recovery" if used else None
    row = conn.execute("""
        SELECT secret_ciphertext,key_version,last_step FROM two_step_sign_in WHERE owner_id=? AND enabled_at IS NOT NULL
    """, (owner,)).fetchone()
    step = row and _matching_step(decrypt(owner, _PURPOSE, row["key_version"], row["secret_ciphertext"]), code)
    if not step or step <= row["last_step"]:
        return None
    conn.execute("UPDATE two_step_sign_in SET last_step=? WHERE owner_id=?", (step, owner))
    return "app"


def disable(conn, owner):
    """Returns whether it was on. An unfinished setup is removed as well."""
    was_on = enabled(conn, owner)
    conn.execute("DELETE FROM two_step_sign_in WHERE owner_id=?", (owner,))
    if was_on:
        event(conn, "two_step.disabled", owner)
    return was_on


def turn_off_offline(path, account_id):
    from database import Database
    db = Database(path)
    if not db.path.is_file():
        raise ValueError("Expected an existing database")
    with db.exclusive(), db.transaction() as conn:
        if not disable(conn, account_id):
            raise ValueError("Two-step sign-in is not on for this account")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("account_id")
    args = parser.parse_args()
    turn_off_offline(args.database, args.account_id)
    print("Two-step sign-in is off for this account.")
