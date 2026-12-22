import base64
import os

import pytest

from btrixcloud.sd.secrets import (
    KEY_GEN_COMMAND,
    SecretBox,
    SecretDecryptError,
    SecretsKeyError,
    mask_secret,
)


def new_key() -> bytes:
    return os.urandom(32)


def b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def test_roundtrip_and_format():
    box = SecretBox(new_key())
    token = box.encrypt("hunter2-very-secret", aad="storage/a/secretKey")
    assert token.startswith("v1:")
    assert "hunter2" not in token
    assert box.decrypt(token, aad="storage/a/secretKey") == "hunter2-very-secret"


def test_nonce_is_random():
    box = SecretBox(new_key())
    assert box.encrypt("same") != box.encrypt("same")


def test_aad_mismatch_fails():
    box = SecretBox(new_key())
    token = box.encrypt("x", aad="storage/a/secretKey")
    with pytest.raises(SecretDecryptError):
        box.decrypt(token, aad="storage/b/secretKey")


def test_wrong_key_fails():
    token = SecretBox(new_key()).encrypt("x")
    with pytest.raises(SecretDecryptError):
        SecretBox(new_key()).decrypt(token)


@pytest.mark.parametrize(
    "bad", ["", "plain", "v1:!!!", "v1:" + base64.b64encode(b"short").decode()]
)
def test_garbage_fails(bad):
    with pytest.raises(SecretDecryptError):
        SecretBox(new_key()).decrypt(bad)


def test_missing_token_fails_cleanly():
    with pytest.raises(SecretDecryptError):
        SecretBox(new_key()).decrypt(None)  # type: ignore[arg-type]


def test_tampered_ciphertext_fails():
    box = SecretBox(new_key())
    raw = bytearray(base64.b64decode(box.encrypt("secret")[len("v1:") :]))
    raw[-1] ^= 1
    with pytest.raises(SecretDecryptError):
        box.decrypt("v1:" + base64.b64encode(bytes(raw)).decode())


def test_previous_key_decrypts_and_reports_reencrypt():
    old, new = new_key(), new_key()
    token = SecretBox(old).encrypt("s3cret", aad="f")
    rotating = SecretBox(new, previous=old)
    assert rotating.decrypt(token, aad="f") == "s3cret"
    assert rotating.needs_reencrypt(token, aad="f") is True

    fresh = rotating.encrypt("s3cret", aad="f")
    assert rotating.needs_reencrypt(fresh, aad="f") is False
    assert SecretBox(new).decrypt(fresh, aad="f") == "s3cret"


def test_needs_reencrypt_raises_when_no_key_fits():
    token = SecretBox(new_key()).encrypt("x")
    with pytest.raises(SecretDecryptError):
        SecretBox(new_key(), previous=new_key()).needs_reencrypt(token)


def test_from_env_missing_mentions_generate_command():
    with pytest.raises(SecretsKeyError) as info:
        SecretBox.from_env({})
    assert KEY_GEN_COMMAND in str(info.value)


@pytest.mark.parametrize("value", ["not base64!!", b64(b"short")])
def test_from_env_rejects_bad_key(value):
    with pytest.raises(SecretsKeyError):
        SecretBox.from_env({"SD_SECRETS_KEY": value})


def test_from_env_with_previous_key():
    old, new = new_key(), new_key()
    env = {"SD_SECRETS_KEY": b64(new), "SD_SECRETS_KEY_PREVIOUS": b64(old)}
    token = SecretBox(old).encrypt("v")
    assert SecretBox.from_env(env).decrypt(token) == "v"


@pytest.mark.parametrize(
    "value,expected",
    [
        ("", "••••"),
        ("short", "••••"),
        ("12345678901", "••••"),
        ("AKIAABCDEFGHIJKL", "AKIA…IJKL"),
    ],
)
def test_mask_secret(value, expected):
    assert mask_secret(value) == expected
