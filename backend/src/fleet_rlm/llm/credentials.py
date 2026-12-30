"""Encrypt stored provider keys and show only a hint of them."""

from __future__ import annotations

import base64
import hashlib
import secrets
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from fleet_rlm.config import Settings


class CredentialEncryptionError(RuntimeError):
    """Raised when provider credentials cannot be encrypted or decrypted."""


def _encryption_key(settings: Settings) -> str:
    key = settings.credentials_encryption_key
    return key.get_secret_value().strip() if key else ""


def encryption_configured(settings: Settings) -> bool:
    """Return True if a non-empty credentials encryption key is configured."""
    return bool(_encryption_key(settings))


@lru_cache(maxsize=256)
def _derived_key(passphrase: str, salt: bytes) -> bytes:
    """Stretch a passphrase. This is slow by design, and turns read the same keys repeatedly."""
    key = hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, 600_000, dklen=32)
    return base64.urlsafe_b64encode(key)


def _build_fernet(settings: Settings, salt: bytes) -> Fernet:
    raw = _encryption_key(settings)
    if not raw:
        raise CredentialEncryptionError(
            "FLEET_CREDENTIALS_ENCRYPTION_KEY must be configured to store encrypted API keys"
        )
    try:
        return Fernet(raw.encode("ascii"))
    except ValueError, UnicodeEncodeError:
        if not salt or len(raw) < 16:
            raise CredentialEncryptionError(
                "FLEET_CREDENTIALS_ENCRYPTION_KEY must be a valid Fernet key "
                "or a passphrase of at least 16 characters"
            ) from None
        return Fernet(_derived_key(raw, salt))


def encrypt_secret(plaintext: str, settings: Settings) -> str:
    """Encrypt a plaintext API key using Fernet authenticated encryption."""
    cleaned = plaintext.strip()
    if not cleaned:
        raise CredentialEncryptionError("Cannot encrypt an empty secret")
    salt = secrets.token_bytes(16)
    fernet = _build_fernet(settings, salt)
    token = fernet.encrypt(cleaned.encode("utf-8")).decode("ascii")
    return f"v1.{salt.hex()}.{token}"


def decrypt_secret(ciphertext: str, settings: Settings) -> str:
    """Decrypt a stored Fernet ciphertext back to its plaintext API key."""
    cleaned = ciphertext.strip()
    if not cleaned:
        raise CredentialEncryptionError("Stored ciphertext is empty")
    try:
        salt = b""
        if cleaned.startswith("v1."):
            _, salt_hex, cleaned = cleaned.split(".", 2)
            salt = bytes.fromhex(salt_hex)
            if len(salt) != 16:
                raise ValueError("Invalid credential salt")
        fernet = _build_fernet(settings, salt)
        return fernet.decrypt(cleaned.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError) as error:
        raise CredentialEncryptionError(
            "Could not decrypt stored provider credential; verify FLEET_CREDENTIALS_ENCRYPTION_KEY"
        ) from error


def mask_secret_hint(secret: str) -> str:
    """Show only the ends of a key, such as 'sk-...9a4f', and nothing of a short one."""
    return f"{secret[:3]}...{secret[-4:]}" if len(secret) > 8 else "****"
