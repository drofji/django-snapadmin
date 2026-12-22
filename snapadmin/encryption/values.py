"""
snapadmin/encryption/values.py

Encrypting a value that is not a model column: a token in a cache, a secret in
a JSON document, a column of a project's own table.

The binding is prefixed with ``snapadmin.value:``. A column binding
(``app.model.field``) never contains ``:``, so a value written here cannot be
moved into an encrypted column, nor a column value read back through here.
"""

from __future__ import annotations

from snapadmin.encryption.cipher import EncryptionError, decrypt, encrypt
from snapadmin.encryption.keys import Keyset

_AAD_PREFIX = "snapadmin.value:"


def _bound(aad: str) -> str:
    if not isinstance(aad, str) or not aad.strip():
        raise EncryptionError("aad must be a non-blank string naming what the value is for.")
    return _AAD_PREFIX + aad


def encrypt_value(text: str, *, aad: str, keyset: Keyset | None = None) -> str:
    """Encrypt ``text``, bound to ``aad``, with ``keyset`` or the project's own."""
    return encrypt(text, aad=_bound(aad), keyset=keyset)


def decrypt_value(token: str, *, aad: str, keyset: Keyset | None = None) -> str:
    """Read a token :func:`encrypt_value` wrote under the same ``aad``."""
    return decrypt(token, aad=_bound(aad), keyset=keyset)
