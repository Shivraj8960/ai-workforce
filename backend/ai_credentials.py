"""Tenant-bound provider credential encryption using externally managed keys."""

import base64
import json
import os
import secrets


class CredentialStorageError(Exception):
    """Fixed credential errors safe for API responses and logs."""


def _keyring():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise CredentialStorageError("secure_storage_unavailable") from None

    configured = os.getenv("NEX_AI_CREDENTIAL_ENCRYPTION_KEYS", "").strip()
    if configured:
        try:
            supplied = json.loads(configured)
        except (ValueError, TypeError):
            raise CredentialStorageError("secure_storage_unavailable") from None
        if not isinstance(supplied, dict) or not 1 <= len(supplied) <= 16:
            raise CredentialStorageError("secure_storage_unavailable")
        keys = {}
        for version, value in supplied.items():
            if not isinstance(version, str) or not version.isdecimal() or not 1 <= int(version) <= 255:
                raise CredentialStorageError("secure_storage_unavailable")
            keys[int(version)] = _decode_key(value)
        try:
            active = int(os.getenv("NEX_AI_CREDENTIAL_ACTIVE_KEY_VERSION", ""))
        except ValueError:
            raise CredentialStorageError("secure_storage_unavailable") from None
    else:
        value = os.getenv("NEX_AI_CREDENTIAL_ENCRYPTION_KEY", "")
        keys = {1: _decode_key(value)}
        try:
            active = int(os.getenv("NEX_AI_CREDENTIAL_ACTIVE_KEY_VERSION", "1"))
        except ValueError:
            raise CredentialStorageError("secure_storage_unavailable") from None
    if active not in keys:
        raise CredentialStorageError("secure_storage_unavailable")
    return AESGCM, keys, active


def _decode_key(value):
    if not isinstance(value, str) or not value:
        raise CredentialStorageError("secure_storage_unavailable")
    try:
        key = base64.b64decode(value.encode("ascii"), altchars=b"-_", validate=True)
    except (ValueError, UnicodeEncodeError):
        raise CredentialStorageError("secure_storage_unavailable") from None
    if len(key) != 32:
        raise CredentialStorageError("secure_storage_unavailable")
    return key


def encrypt(owner_id, provider, secret, *, limit=8192):
    if (not isinstance(owner_id, str) or not owner_id or not isinstance(provider, str)
            or not provider or not isinstance(secret, str) or not 16 <= len(secret) <= limit
            or not secret.isascii() or any(character.isspace() for character in secret)):
        raise CredentialStorageError("invalid_credential")
    AESGCM, keys, version = _keyring()
    nonce = secrets.token_bytes(12)
    associated = f"nex-ai/provider-credential/v1/{owner_id}/{provider}".encode()
    try:
        encrypted = AESGCM(keys[version]).encrypt(nonce, secret.encode("ascii"), associated)
    except Exception:
        raise CredentialStorageError("secure_storage_unavailable") from None
    return version, nonce + encrypted


def decrypt(owner_id, provider, version, ciphertext, *, limit=8192):
    if (not isinstance(owner_id, str) or not owner_id or not isinstance(provider, str)
            or type(version) is not int or not isinstance(ciphertext, (bytes, bytearray))
            or not 29 <= len(ciphertext) <= limit):
        raise CredentialStorageError("credential_unavailable")
    AESGCM, keys, _active = _keyring()
    key = keys.get(version)
    if key is None:
        raise CredentialStorageError("credential_unavailable")
    nonce, encrypted = bytes(ciphertext[:12]), bytes(ciphertext[12:])
    associated = f"nex-ai/provider-credential/v1/{owner_id}/{provider}".encode()
    try:
        value = AESGCM(key).decrypt(nonce, encrypted, associated).decode("ascii")
    except Exception:
        raise CredentialStorageError("credential_unavailable") from None
    return value


def reencrypt(owner_id, provider, version, ciphertext):
    """Rotate a tenant credential into the active operator-managed key version."""
    plaintext = decrypt(owner_id, provider, version, ciphertext)
    return encrypt(owner_id, provider, plaintext)
