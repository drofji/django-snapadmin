"""Which admin theme this test process renders, and the two shapes it decides.

The theme is fixed once per process (``demo/core/settings_test.py``,
``SNAPADMIN_TEST_ADMIN_THEME``). The ordinary suite passes under both, so a test
states what it means and lets these helpers carry the theme's shape.
"""

import pytest
from django.conf import settings

#: ``True`` when this process runs the Unfold admin, ``False`` on Django's own.
UNFOLD_ACTIVE = "unfold" in settings.INSTALLED_APPS

#: For a test whose subject *is* Unfold. Its users are listed, with the reason,
#: in ``tests/test_theme_neutrality.py``.
unfold_only = pytest.mark.skipif(not UNFOLD_ACTIVE, reason="the subject of this test is the Unfold theme")


def column_value(value):
    """The content of a changelist cell: Unfold's header columns return
    ``[value, None, None]``, Django's admin takes the value itself."""
    if UNFOLD_ACTIVE:
        content, *rest = value
        assert isinstance(value, list) and rest == [None, None]
        return content
    assert not isinstance(value, (list, tuple))
    return value


def badge(label, colour):
    """What a status-badge column returns: Unfold takes ``(label, colour)``,
    Django's admin the label alone."""
    return (label, colour) if UNFOLD_ACTIVE else label
