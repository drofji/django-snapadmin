"""The ordinary suite runs on both admin themes (#60).

CI runs it on Unfold (the ``test`` matrix) and on Django's stock admin (the
``stock-theme`` job). A test may skip on the stock theme only when Unfold itself
is its subject, and every file that does so is listed here with the reason.
"""

import re
from pathlib import Path

TESTS = Path(__file__).resolve().parent

#: File -> why some of its tests only make sense with Unfold installed.
UNFOLD_ONLY_FILES = {
    "test_auth_admin.py": "re-registers the stock User and Group admins with Unfold",
    "test_demo_dashboard_panel.py": "the demo's dashboard panel is an Unfold-only template",
    "test_demo_i18n.py": "the translated text of that same Unfold-only panel",
    "test_extra_settings_admin.py": "restyles django-extra-settings' admin with Unfold",
    "test_styles.py": "row and tab CSS classes that exist only for Unfold's markup",
}

#: The browser suite asks the running admin instead; this file defines the marker.
_NOT_SCANNED = {"theme.py", "test_theme_neutrality.py"}


def _sources() -> dict[str, str]:
    return {
        path.name: path.read_text(encoding="utf-8")
        for path in TESTS.glob("*.py")
        if path.name not in _NOT_SCANNED
    }


def test_unfold_only_is_used_by_the_listed_files_and_no_other():
    users = {name for name, source in _sources().items() if re.search(r"\bunfold_only\b", source)}

    assert users == set(UNFOLD_ONLY_FILES)


def test_no_test_skips_on_the_theme_in_its_own_way():
    """A private ``skipif(not UNFOLD...)`` would get round the list above."""
    own = sorted(
        name for name, source in _sources().items() if re.search(r"skipif\([^\n]*UNFOLD", source)
    )

    assert own == []
