import os
import time

import bcrypt
import jwt
from pwdlib import PasswordHash
from pwdlib.exceptions import UnknownHashError


password_hasher = PasswordHash.recommended()
JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_MINUTES = 30
ACCESS_SECONDS = 60 * ACCESS_TOKEN_MINUTES


def get_jwt_secret():
    secret = os.getenv("NEX_JWT_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        raise RuntimeError(
            "NEX_JWT_SECRET must contain at least 32 bytes."
        )
    return secret


def hash_password(password: str) -> str:
    if len(password) < 12:
        raise ValueError("Password must be at least 12 characters.")
    raw = password.encode("utf-8")
    if len(raw) > 72:
        raise ValueError("Password must fit in 72 UTF-8 bytes.")
    if not password.strip() or b"\0" in raw:
        raise ValueError("Invalid password.")
    return bcrypt.hashpw(raw, bcrypt.gensalt(rounds=12)).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    if not isinstance(password_hash, str) or not isinstance(password, str):
        return False
    try:
        if password_hash.startswith(("$2a$", "$2b$", "$2y$")):
            raw = password.encode("utf-8")
            # Never silently truncate long inputs on older bcrypt releases.
            return len(raw) <= 72 and bcrypt.checkpw(raw, password_hash.encode("ascii"))
        return password_hasher.verify(password, password_hash)
    except (UnknownHashError, ValueError, TypeError):
        return False


def sign_access_token(customer_id, session_id, access_id, expires_at):
    now = int(time.time())
    payload = {
        "sub": customer_id,
        "iat": now,
        "sid": session_id,
        "jti": access_id,
        "exp": min(now + ACCESS_SECONDS, expires_at),
        "iss": "nex-ai",
        "aud": "nex-customer",
        "type": "access",
    }
    return jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> dict:
    if len(token) > 4096:
        raise jwt.InvalidTokenError("Invalid token")
    payload = jwt.decode(
        token,
        get_jwt_secret(),
        algorithms=[JWT_ALGORITHM],
        issuer="nex-ai",
        audience="nex-customer",
        options={"require": ["sub", "iat", "exp", "type", "sid", "jti", "iss", "aud"]},
    )
    if (payload.get("type") != "access" or type(payload["exp"]) is not int
            or type(payload["iat"]) is not int or not 0 < payload["exp"] - payload["iat"] <= ACCESS_SECONDS):
        raise jwt.InvalidTokenError("Invalid token type")

    if any(not isinstance(payload[k], str) or not payload[k] for k in ("sub", "sid", "jti")):
        raise jwt.InvalidTokenError("Invalid token identifiers")
    return payload
