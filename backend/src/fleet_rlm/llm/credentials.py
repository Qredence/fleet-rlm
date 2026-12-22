"""Encrypt stored provider keys and show only a hint of them."""

from __future__ import annotations

import base64
import hashlib
import secrets

from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr

from ..config import Settings

_KNOWN_KEY_PREFIXES: tuple[str, ...] = (
    "sk-proj-",
    "sk-ant-",
    "sk-or-v1-",
    "sk-or-",
    "sk-",
    "gsk_",
    "xai-",
    "AIza",
    "ts_",
    "napi_",
    "dtn_",
    "tvly-",
)


class CredentialEncryptionError(RuntimeError):
    """Raised when provider credentials cannot be encrypted or decrypted."""


def _extract_raw_key(source: Settings | SecretStr | str | None) -> str | None:
    if source is None:
        return None
    if isinstance(source, Settings):
        if source.credentials_encryption_key is None:
            return None
        raw = source.credentials_encryption_key.get_secret_value().strip()
        return raw or None
    if isinstance(source, SecretStr):
        raw = source.get_secret_value().strip()
        return raw or None
    raw = source.strip()
    return raw or None


def encryption_configured(settings: Settings | SecretStr | str | None) -> bool:
    """Return True if a non-empty credentials encryption key is configured."""
    return _extract_raw_key(settings) is not None


def _build_fernet(source: Settings | SecretStr | str | None, salt: bytes) -> Fernet:
    raw = _extract_raw_key(source)
    if not raw:
        raise CredentialEncryptionError(
            "FLEET_CREDENTIALS_ENCRYPTION_KEY must be configured to store encrypted API keys"
        )
    try:
        return Fernet(raw.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        if not salt or len(raw) < 16:
            raise CredentialEncryptionError(
                "FLEET_CREDENTIALS_ENCRYPTION_KEY must be a valid Fernet key "
                "or a passphrase of at least 16 characters"
            ) from None
        key = hashlib.pbkdf2_hmac("sha256", raw.encode("utf-8"), salt, 600_000, dklen=32)
        derived = base64.urlsafe_b64encode(key)
        return Fernet(derived)


def encrypt_secret(plaintext: str, key_source: Settings | SecretStr | str | None) -> str:
    """Encrypt a plaintext API key using Fernet authenticated encryption."""
    cleaned = plaintext.strip()
    if not cleaned:
        raise CredentialEncryptionError("Cannot encrypt an empty secret")
    salt = secrets.token_bytes(16)
    fernet = _build_fernet(key_source, salt)
    token = fernet.encrypt(cleaned.encode("utf-8")).decode("ascii")
    return f"v1.{salt.hex()}.{token}"


def decrypt_secret(ciphertext: str, key_source: Settings | SecretStr | str | None) -> str:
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
        fernet = _build_fernet(key_source, salt)
        return fernet.decrypt(cleaned.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError) as error:
        raise CredentialEncryptionError(
            "Could not decrypt stored provider credential; verify FLEET_CREDENTIALS_ENCRYPTION_KEY"
        ) from error


def mask_secret_hint(secret: str | None) -> str | None:
    """Return a safe write-only hint (e.g. 'sk-...9a4f') without leaking the raw secret."""
    if secret is None:
        return None
    cleaned = secret.strip()
    if not cleaned:
        return None
    if len(cleaned) <= 4:
        return "****"
    if len(cleaned) <= 8:
        return f"***{cleaned[-2:]}"
    for prefix in _KNOWN_KEY_PREFIXES:
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix) + 4:
            return f"{prefix}...{cleaned[-4:]}"
    return f"{cleaned[:3]}...{cleaned[-4:]}"
