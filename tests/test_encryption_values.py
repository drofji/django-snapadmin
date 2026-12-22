"""``encrypt_value`` / ``decrypt_value`` and ``Keyset.from_secret`` (#40)."""

import pytest
from django.core.exceptions import ImproperlyConfigured

from snapadmin.encryption import (
    DecryptionError,
    EncryptionError,
    EncryptionKey,
    Keyset,
    KeySource,
    aad_for,
    decrypt,
    decrypt_value,
    encode_key,
    encrypt,
    encrypt_value,
    generate_key,
    get_keyset,
    reset_keyset,
)

SECRET = "correct horse battery staple"
COLUMN = aad_for("demo", "Customer", "email")


def _random_keyset():
    return Keyset.build(
        [EncryptionKey.from_encoded("k1", generate_key())], source=KeySource.SETTINGS
    )


def provider():
    return Keyset.from_secret("from-provider", SECRET)


@pytest.fixture(autouse=True)
def _fresh_keyset():
    reset_keyset()
    yield
    reset_keyset()


@pytest.mark.parametrize("keyset", [None, "explicit"])
def test_round_trip(settings, keyset):
    settings.SNAPADMIN_ENCRYPTION = {"KEYS": [{"id": "a", "key": generate_key()}]}
    keyset = _random_keyset() if keyset else None
    token = encrypt_value("hello ü", aad="cache:token", keyset=keyset)
    assert decrypt_value(token, aad="cache:token", keyset=keyset) == "hello ü"


def test_wrong_aad():
    keyset = _random_keyset()
    token = encrypt_value("x", aad="one", keyset=keyset)
    with pytest.raises(DecryptionError):
        decrypt_value(token, aad="two", keyset=keyset)


def test_column_and_helper_tokens_cannot_be_swapped():
    keyset = _random_keyset()
    helper = encrypt_value("x", aad=COLUMN, keyset=keyset)
    with pytest.raises(DecryptionError):
        decrypt(helper, aad=COLUMN, keyset=keyset)
    column = encrypt("x", aad=COLUMN, keyset=keyset)
    with pytest.raises(DecryptionError):
        decrypt_value(column, aad=COLUMN, keyset=keyset)


@pytest.mark.parametrize("aad", ["", "   ", None, 5])
def test_blank_aad(aad):
    with pytest.raises(EncryptionError, match="aad"):
        encrypt_value("x", aad=aad, keyset=_random_keyset())
    with pytest.raises(EncryptionError, match="aad"):
        decrypt_value("x", aad=aad, keyset=_random_keyset())


def test_no_keyset(settings, monkeypatch):
    settings.SNAPADMIN_ENCRYPTION = {}
    monkeypatch.delenv("SNAPADMIN_ENCRYPTION_KEYS", raising=False)
    monkeypatch.delenv("SNAPADMIN_ENCRYPTION_KEY_FILE", raising=False)
    with pytest.raises(ImproperlyConfigured, match="no encryption key"):
        encrypt_value("x", aad="a")


def test_derivation_is_pinned():
    """A change here makes every value written with a derived key unreadable."""
    keyset = Keyset.from_secret("pinned", SECRET)
    assert keyset.source is KeySource.SECRET
    assert keyset.ids == ("pinned",)
    assert encode_key(keyset.active.material) == "k9-NU3KQ7TCq0aupWMCgq8pP6d0J5ZQ7fvE1eeEsPJs="


def test_name_and_secret_change_the_key():
    base = Keyset.from_secret("a", SECRET).active.material
    assert Keyset.from_secret("b", SECRET).active.material != base
    assert Keyset.from_secret("a", SECRET + "!").active.material != base


@pytest.mark.parametrize(
    ("secret", "message"),
    [
        (b"bytes-are-not-accepted-here", "must be a str"),
        ("short-secret", "at least 16"),
        ("      padded-short      ", "at least 16"),
    ],
)
def test_refused_secrets_are_not_echoed(secret, message):
    with pytest.raises(ImproperlyConfigured, match=message) as caught:
        Keyset.from_secret("n", secret)
    shown = str(caught.value) + repr(caught.value)
    assert str(secret).strip() not in shown


def test_secret_key_is_refused(settings):
    settings.SECRET_KEY = "django-secret-key-of-enough-length"
    for candidate in (settings.SECRET_KEY, settings.SECRET_KEY + "\n"):
        with pytest.raises(ImproperlyConfigured, match="SECRET_KEY") as caught:
            Keyset.from_secret("n", candidate)
        assert settings.SECRET_KEY not in repr(caught.value)


def test_an_empty_secret_key_does_not_matter(settings):
    settings.SECRET_KEY = ""
    assert Keyset.from_secret("n", SECRET).ids == ("n",)


@pytest.mark.parametrize("name", ["", "a.b", "a:b", None])
def test_bad_name(name):
    with pytest.raises(ImproperlyConfigured, match="key id"):
        Keyset.from_secret(name, SECRET)


def test_rotation():
    old = Keyset.from_secret("old", SECRET)
    token = encrypt_value("x", aad="a", keyset=old)
    new = Keyset.from_secret("new", SECRET + " again")
    both = Keyset.build((*new.keys, *old.keys), source=KeySource.SECRET)
    assert decrypt_value(token, aad="a", keyset=both) == "x"
    assert encrypt_value("x", aad="a", keyset=both).split(".")[1] == "new"


def test_as_key_provider(settings, monkeypatch):
    monkeypatch.delenv("SNAPADMIN_ENCRYPTION_KEYS", raising=False)
    settings.SNAPADMIN_ENCRYPTION = {"KEY_PROVIDER": f"{__name__}.provider"}
    assert get_keyset().source is KeySource.SECRET
    assert decrypt_value(encrypt_value("x", aad="a"), aad="a") == "x"
