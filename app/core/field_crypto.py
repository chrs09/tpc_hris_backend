"""Encrypted columns: bank account numbers and names, SSS, PhilHealth,
Pag-IBIG and TIN (employees and applicants), and the ID number change
history.

The value is encrypted when saved and decrypted when read (Fernet:
AES-128-CBC + HMAC), so the rest of the code works with plain values.
Someone with a copy of the database or a backup sees only ciphertext.

The key: FIELD_ENCRYPTION_KEY in the server's .env. Make one with
    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
Back it up somewhere safe outside the server: without it the encrypted
numbers can't be read again. To change keys later, put the new key first
and keep the old one after a comma (FIELD_ENCRYPTION_KEY=new,old); values
are read with any of them and written with the first.

Values saved before encryption (plain text) are still read as they are;
migration v8e9f0a1b2c4 encrypts them.
"""

import os

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy.types import String, TypeDecorator

# Every Fernet token starts with this (version byte 0x80, base64).
TOKEN_PREFIX = "gAAAAA"

ENCRYPTED_LENGTH = 512

_fernet: MultiFernet | None = None


class EncryptionKeyMissing(RuntimeError):
    pass


def _keys() -> list[str]:
    raw = os.getenv("FIELD_ENCRYPTION_KEY", "")
    return [k.strip() for k in raw.split(",") if k.strip()]


def fernet() -> MultiFernet:
    global _fernet
    if _fernet is None:
        keys = _keys()
        if not keys:
            raise EncryptionKeyMissing(
                "FIELD_ENCRYPTION_KEY isn't set in the server's .env, so bank and ID "
                "numbers can't be saved or read. See app/core/field_crypto.py."
            )
        _fernet = MultiFernet([Fernet(k.encode()) for k in keys])
    return _fernet


def is_encrypted(value) -> bool:
    return isinstance(value, str) and value.startswith(TOKEN_PREFIX)


def encrypt(value: str | None) -> str | None:
    if value is None or value == "" or is_encrypted(value):
        return value
    return fernet().encrypt(str(value).encode("utf-8")).decode("ascii")


def decrypt(value: str | None) -> str | None:
    if not is_encrypted(value):
        return value  # empty, or saved before encryption
    try:
        return fernet().decrypt(value.encode("ascii")).decode("utf-8")
    except InvalidToken:
        # Never fall back to a placeholder: a form saved with it would
        # overwrite the real number.
        raise EncryptionKeyMissing(
            "A bank / ID number can't be decrypted: FIELD_ENCRYPTION_KEY doesn't "
            "match the key it was saved with."
        )


class EncryptedString(TypeDecorator):
    """A text column stored encrypted. Can't be searched or compared in
    SQL -- filter in Python after loading."""

    impl = String(ENCRYPTED_LENGTH)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return encrypt(value)

    def process_result_value(self, value, dialect):
        return decrypt(value)
