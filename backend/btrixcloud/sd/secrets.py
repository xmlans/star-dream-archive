"""Encryption for secrets Star Dream keeps in MongoDB (S3 keys, bot tokens).

AES-256-GCM with a random 96-bit nonce. Stored form: ``v1:`` + base64(nonce ||
ciphertext || tag). The key comes from ``SD_SECRETS_KEY`` (base64 of 32 random
bytes). To rotate keys, start with the new key in ``SD_SECRETS_KEY`` and the old
one in ``SD_SECRETS_KEY_PREVIOUS``: old values still decrypt, and
``needs_reencrypt`` tells the caller which ones to rewrite.

``aad`` binds a ciphertext to where it is stored (e.g. ``storage/r2/secretKey``)
so a value copied into another field or record does not decrypt.
"""

import base64
import binascii
import os
from collections.abc import Mapping

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PREFIX = "v1:"
NONCE_BYTES = 12
TAG_BYTES = 16
KEY_BYTES = 32

KEY_GEN_COMMAND = (
    'python -c "import base64,os;print(base64.b64encode(os.urandom(32)).decode())"'
)


class SecretsKeyError(RuntimeError):
    """SD_SECRETS_KEY is missing or malformed."""


class SecretDecryptError(ValueError):
    """A stored secret could not be decrypted with the configured keys."""


def _decode_key(value: str, var: str) -> bytes:
    try:
        key = base64.b64decode(value.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SecretsKeyError(f"{var} is not valid base64") from exc
    if len(key) != KEY_BYTES:
        raise SecretsKeyError(f"{var} must decode to {KEY_BYTES} bytes, got {len(key)}")
    return key


def mask_secret(value: str) -> str:
    """First 4 + ``…`` + last 4 characters; ``••••`` for values under 12 chars."""
    if len(value) < 12:
        return "••••"
    return f"{value[:4]}…{value[-4:]}"


class SecretBox:
    """Encrypts and decrypts short secrets with the master key."""

    def __init__(self, key: bytes, previous: bytes | None = None):
        if len(key) != KEY_BYTES:
            raise SecretsKeyError(f"key must be {KEY_BYTES} bytes")
        if previous is not None and len(previous) != KEY_BYTES:
            raise SecretsKeyError(f"previous key must be {KEY_BYTES} bytes")
        self._current = AESGCM(key)
        self._previous = AESGCM(previous) if previous else None

    @property
    def has_previous(self) -> bool:
        """True while SD_SECRETS_KEY_PREVIOUS is set (a key rotation)."""
        return self._previous is not None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "SecretBox":
        """Build from SD_SECRETS_KEY / SD_SECRETS_KEY_PREVIOUS."""
        source = os.environ if env is None else env
        value = source.get("SD_SECRETS_KEY", "")
        if not value.strip():
            raise SecretsKeyError(
                "SD_SECRETS_KEY is not set. Generate one with: " + KEY_GEN_COMMAND
            )
        key = _decode_key(value, "SD_SECRETS_KEY")

        previous_value = source.get("SD_SECRETS_KEY_PREVIOUS", "").strip()
        previous = (
            _decode_key(previous_value, "SD_SECRETS_KEY_PREVIOUS")
            if previous_value
            else None
        )
        return cls(key, previous)

    def encrypt(self, plaintext: str, aad: str = "") -> str:
        """Encrypt with the current key."""
        nonce = os.urandom(NONCE_BYTES)
        sealed = self._current.encrypt(
            nonce, plaintext.encode("utf-8"), aad.encode("utf-8")
        )
        return PREFIX + base64.b64encode(nonce + sealed).decode("ascii")

    @staticmethod
    def _split(token: str) -> tuple[bytes, bytes]:
        if not isinstance(token, str) or not token.startswith(PREFIX):
            raise SecretDecryptError("unknown secret format")
        try:
            raw = base64.b64decode(token[len(PREFIX) :], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise SecretDecryptError("secret is not valid base64") from exc
        if len(raw) < NONCE_BYTES + TAG_BYTES:
            raise SecretDecryptError("secret is too short")
        return raw[:NONCE_BYTES], raw[NONCE_BYTES:]

    def decrypt(self, token: str, aad: str = "") -> str:
        """Decrypt with the current key, then the previous one."""
        nonce, sealed = self._split(token)
        for box in (self._current, self._previous):
            if box is None:
                continue
            try:
                return box.decrypt(nonce, sealed, aad.encode("utf-8")).decode("utf-8")
            except InvalidTag:
                continue
        raise SecretDecryptError("cannot decrypt secret with the configured keys")

    def needs_reencrypt(self, token: str, aad: str = "") -> bool:
        """True if only the previous key decrypts ``token``."""
        nonce, sealed = self._split(token)
        try:
            self._current.decrypt(nonce, sealed, aad.encode("utf-8"))
            return False
        except InvalidTag:
            pass
        if self._previous is not None:
            try:
                self._previous.decrypt(nonce, sealed, aad.encode("utf-8"))
                return True
            except InvalidTag:
                pass
        raise SecretDecryptError("cannot decrypt secret with the configured keys")
