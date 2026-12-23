"""
tests/test_translation_consistency.py — catalogs agree with each other (#47)

A machine cannot review a translation. It can hold the catalogs to one choice:
a string both catalogs share reads the same in each, the Swiss variants follow
their base locale, the main terms of ``docs/i18n/glossary.json`` are used, and
no catalog slips into the other form of address.
"""

from __future__ import annotations

import json
import re

import pytest

from tests.test_translation_lint import REPO_ROOT, _translated, _translations

CATALOG_ROOTS = ("snapadmin", "demo")
LOCALES = ["ru", "de", "de_CH", "fr", "fr_CH", "es", "it", "pl", "nl"]
GLOSSARY = json.loads((REPO_ROOT / "docs" / "i18n" / "glossary.json").read_text(encoding="utf-8"))

#: msgids whose Swiss translation may differ from the base locale's by more than ß/ss.
DE_CH_EXCEPTIONS: set[str] = set()
FR_CH_EXCEPTIONS: set[str] = set()

#: Words of the form of address a catalog does not use. German, French and Dutch
#: address the reader formally, Spanish with "usted", Italian with "tu", Russian
#: with "вы"; Polish avoids "Pan/Pani".
FORBIDDEN_ADDRESS = {
    "ru": r"(?i)\b(ты|тебя|тебе|твой|твоя|твои)\b",
    "de": r"(?i)\b(du|dich|dir|dein|deine|deinen)\b",
    "de_CH": r"(?i)\b(du|dich|dir|dein|deine|deinen)\b",
    "fr": r"(?i)\b(tu|toi|tes)\b",
    "fr_CH": r"(?i)\b(tu|toi|tes)\b",
    "es": r"(?i)\b(tú|tus|puedes|tienes)\b",
    "it": r"\b(Lei|Suo|Sua|Voi|Vostro)\b",
    "pl": r"\b(Pan|Pana|Pani|Państwo)\b",
    "nl": r"(?i)\b(je|jij|jou|jouw)\b",
}
#: ``(locale, msgid)`` pairs where a forbidden word is correct.
ADDRESS_EXCEPTIONS: set[tuple[str, str]] = set()


def _catalog(root: str, locale: str) -> dict[tuple[str | None, str], tuple[str, ...]]:
    path = REPO_ROOT / root / "locale" / locale / "LC_MESSAGES" / "django.po"
    return {
        (entry.msgctxt, entry.msgid): tuple(text for _, text in _translations(entry))
        for entry in _translated(path)
    }


def _entries(locale: str):
    for root in CATALOG_ROOTS:
        for (_, msgid), texts in _catalog(root, locale).items():
            yield root, msgid, texts


@pytest.mark.parametrize("locale", LOCALES)
def test_a_shared_string_reads_the_same_in_both_catalogs(locale):
    package, demo = (_catalog(root, locale) for root in CATALOG_ROOTS)
    shared = package.keys() & demo.keys()

    assert shared
    assert [key[1] for key in shared if package[key] != demo[key]] == []


@pytest.mark.parametrize("root", CATALOG_ROOTS)
@pytest.mark.parametrize(
    "base, variant, convert, exceptions",
    [
        ("de", "de_CH", lambda text: text.replace("ß", "ss"), DE_CH_EXCEPTIONS),
        ("fr", "fr_CH", lambda text: text, FR_CH_EXCEPTIONS),
    ],
    ids=["de_CH", "fr_CH"],
)
def test_a_swiss_catalog_follows_its_base(root, base, variant, convert, exceptions):
    original, swiss = _catalog(root, base), _catalog(root, variant)

    assert original.keys() == swiss.keys()
    assert [
        key[1]
        for key, texts in original.items()
        if key[1] not in exceptions and tuple(map(convert, texts)) != swiss[key]
    ] == []


def test_the_glossary_says_it_is_not_reviewed():
    assert GLOSSARY["status"] == "machine-assisted, not reviewed"


@pytest.mark.parametrize("locale", LOCALES)
@pytest.mark.parametrize("term", sorted(GLOSSARY["terms"]))
def test_the_glossary_term_is_used(term, locale):
    entry = GLOSSARY["terms"][term]
    pattern = re.compile(entry["pattern"], re.IGNORECASE)
    # A placeholder, a setting name or markup is not prose.
    code = re.compile(r"<code>.*?</code>|%\(\w+\)[sd]")
    expected = entry[locale.split("_")[0]].lower()
    matched = [
        (msgid, texts)
        for _, msgid, texts in _entries(locale)
        if msgid not in entry["except"] and pattern.search(code.sub("", msgid))
    ]

    assert matched, f"the pattern of {term!r} selects nothing"
    assert [
        (msgid, text) for msgid, texts in matched for text in texts if expected not in text.lower()
    ] == []


@pytest.mark.parametrize("locale", LOCALES)
def test_one_form_of_address(locale):
    forbidden = re.compile(FORBIDDEN_ADDRESS[locale])

    assert [
        (msgid, text)
        for _, msgid, texts in _entries(locale)
        if (locale, msgid) not in ADDRESS_EXCEPTIONS
        for text in texts
        if forbidden.search(text)
    ] == []
