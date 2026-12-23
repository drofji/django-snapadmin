"""
tests/test_unfold_detection.py — the stock-admin fallback is never silent (#EXT3j).

Each admin-facing module caught ``ImportError`` around its Unfold imports and fell
back without a word. A custom user model that imported SnapAdmin produced an
import cycle, Unfold half-loaded, and the admin lost its theme with nothing in the
log; two modules could even decide differently. Tests covered "Unfold absent" and
"Unfold present", never "present but the import fails".

The class guard is an ``ast`` scan: every ``except ImportError`` handler in the
package re-raises, logs, or sits in a frozen allowlist with the reason it may be
silent.
"""

from __future__ import annotations

import ast
import os
import pathlib
import subprocess
import sys

import pytest
from structlog.testing import capture_logs

from snapadmin import unfold_compat
from snapadmin.checks import check_unfold_theme

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "snapadmin"

#: Handlers allowed to stay silent — "<path>:<enclosing function>" -> why.
SILENT_BY_DESIGN = {
    "api/__init__.py:<module>": "drf-spectacular is optional; without it there is no schema to describe",
    "api/exports.py:create": "answers 503 naming the [celery] extra — the caller is told",
    "api/reindex.py:post": "answers 503 naming the [celery] extra — the caller is told",
    "checks.py:_schedule_period_hours": "celery is the optional [celery] extra; no schedule to judge",
    "checks.py:check_api_throttle_classes": "no REST framework installed: nothing serves the API",
    "checks.py:problem": "reported as snapadmin.E037 with the import error",
    "checks.py:_export_factory_problem": "reported as snapadmin.E038 with the import error",
    "checks.py:check_snap_action_read_only_conflict": "urls.py raises the pointed error for missing API deps",
    "checks.py:check_sharding_strategy": "reported as snapadmin.E014 with the import error",
    "checks.py:_extra_settings_in_play": "Django's own app loading fails first for a listed-but-broken app",
    "checks.py:_clock_problem": "reported as snapadmin.E029 with the setting's value",
    "diagnostics/runtime.py:collect": "the Celery section reports enabled: False — that is the report",
    "extra_settings_admin.py:apply_unfold_styling": "Django's own app loading fails first for a listed-but-broken app",
    "scaffold/validate.py:validate_identifier_name": "find_spec raising is no evidence of a name conflict",
    "tasks.py:<module>": "falls back to celery_compat, which refuses to queue loudly",
}


def _silent_import_error_handlers() -> set[str]:
    found = set()
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for node in ast.walk(tree):
            if not (isinstance(node, ast.ExceptHandler) and node.type is not None):
                continue
            caught = {n.id for n in ast.walk(node.type) if isinstance(n, ast.Name)}
            if not caught & {"ImportError", "ModuleNotFoundError"}:
                continue
            raises = any(isinstance(n, ast.Raise) for n in ast.walk(node))
            logs = any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and isinstance(n.func.value, ast.Name)
                and n.func.value.id == "logger"
                for n in ast.walk(node)
            )
            if raises or logs:
                continue
            scope, parent = "<module>", parents.get(node)
            while parent is not None:
                if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    scope = parent.name
                    break
                parent = parents.get(parent)
            found.add(f"{path.relative_to(PACKAGE).as_posix()}:{scope}")
    return found


class TestNoSilentImportFallback:
    def test_every_silent_import_error_handler_is_allowed_by_name(self):
        silent = _silent_import_error_handlers()

        unexplained = sorted(silent - set(SILENT_BY_DESIGN))
        stale = sorted(set(SILENT_BY_DESIGN) - silent)

        assert len(silent) >= 5, "the scan found too few handlers — it is not looking"
        assert not unexplained, (
            f"review: {unexplained} catch ImportError and carry on without raising or logging — "
            "may this fallback really be silent? Log it, raise, or add it to SILENT_BY_DESIGN "
            "with the reason"
        )
        assert not stale, f"review: SILENT_BY_DESIGN names handlers that are gone: {stale}"


@pytest.fixture
def fresh_decision(monkeypatch):
    monkeypatch.setattr(unfold_compat, "_decision", None)


class TestTheDecision:
    def test_a_listed_unfold_that_fails_to_import_is_logged_and_warned(self, fresh_decision, monkeypatch):
        import builtins
        from types import SimpleNamespace

        monkeypatch.setattr(unfold_compat, "settings", SimpleNamespace(INSTALLED_APPS=["unfold"]))

        real_import = builtins.__import__

        def failing(name, *args, **kwargs):
            if name == "unfold.admin":
                raise ImportError("cannot import name 'ModelAdmin' from partially initialized module 'unfold.admin'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", failing)
        with capture_logs() as logs:
            active, reason = unfold_compat.detect_unfold()
        monkeypatch.setattr(builtins, "__import__", real_import)

        assert active is False
        assert reason.startswith("import failed: cannot import name 'ModelAdmin'")
        assert [entry["event"] for entry in logs] == ["snapadmin.unfold_import_failed"]
        messages = check_unfold_theme(None)
        assert [m.id for m in messages] == ["snapadmin.W032"]
        assert "partially initialized" in messages[0].msg

    def test_an_unlisted_unfold_is_the_informational_message(self, fresh_decision, monkeypatch):
        from types import SimpleNamespace

        monkeypatch.setattr(unfold_compat, "settings", SimpleNamespace(INSTALLED_APPS=["django.contrib.admin"]))

        assert unfold_compat.detect_unfold() == (False, unfold_compat.NOT_INSTALLED)
        assert [m.id for m in check_unfold_theme(None)] == ["snapadmin.I001"]

    def test_the_first_decision_is_kept_so_every_module_agrees(self, fresh_decision, monkeypatch):
        from types import SimpleNamespace

        first = unfold_compat.detect_unfold()
        monkeypatch.setattr(unfold_compat, "settings", SimpleNamespace(INSTALLED_APPS=[]))

        assert unfold_compat.detect_unfold() == first

    def test_the_admin_modules_share_the_process_decision(self):
        import snapadmin.admin as admin_module
        import snapadmin.admin_gen as admin_gen_module

        assert admin_module.UNFOLD_INSTALLED is admin_gen_module.UNFOLD_INSTALLED is unfold_compat.detect_unfold()[0]


#: A project whose user model subclasses SnapModel — the shape that used to import
#: unfold.admin while ``get_user_model()`` could not answer yet.
_PROJECT = """
import sys, django
from django.conf import settings

settings.configure(
    INSTALLED_APPS={apps!r},
    AUTH_USER_MODEL="accounts.User",
    DATABASES={{"default": {{"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}}},
    ROOT_URLCONF="urls",
    SECRET_KEY="x",
    USE_TZ=True,
)
django.setup()

from django.contrib import admin
from django.urls import reverse
from unfold.admin import ModelAdmin
from snapadmin import admin_gen, models, unfold_compat
from snapadmin.checks import check_unfold_theme
from accounts.models import User, Note

assert unfold_compat.detect_unfold() == (True, None), unfold_compat.detect_unfold()
assert admin_gen.UNFOLD_INSTALLED and models.UNFOLD_INSTALLED
assert issubclass(type(admin.site.get_model_admin(Note)), ModelAdmin)
assert admin_gen.ModelAdmin is ModelAdmin
assert not [m for m in check_unfold_theme(None) if m.id == "snapadmin.W032"]
assert reverse("admin:accounts_note_changelist")
assert admin.site.get_model_admin(Note).get_urls()
"""

_USER_MODELS = """
from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.db import models
from snapadmin import fields as snap_fields
from snapadmin.models import SnapModel

import sys

assert "unfold.admin" not in sys.modules, "importing snapadmin.models reached unfold.admin"


class Base(SnapModel):
    class Meta:
        abstract = True


class User(AbstractBaseUser, Base):
    username = models.CharField(max_length=30, unique=True)
    USERNAME_FIELD = "username"
    objects = BaseUserManager()
    admin_enabled = False


class Note(Base):
    title = snap_fields.SnapCharField(max_length=30, show_in_form=True)
"""

_URLS = """
from django.contrib import admin
from django.urls import path
from snapadmin.models import SnapModel

SnapModel.register_all_admins()
urlpatterns = [path("admin/", admin.site.urls)]
"""

_PROBE_ADMIN = """
from snapadmin.models import SnapModel

SnapModel.register_all_admins()
"""

_CONTRIB = ["django.contrib.auth", "django.contrib.contenttypes", "django.contrib.admin"]


@pytest.mark.parametrize(
    "apps",
    [
        ["unfold", *_CONTRIB, "accounts", "snapadmin"],
        ["unfold.apps.BasicAppConfig", *_CONTRIB, "snapadmin", "accounts"],
        ["accounts", "snapadmin", "unfold", *_CONTRIB],
    ],
    ids=["package", "basic-config", "user-app-first"],
)
def test_a_user_model_importing_snapadmin_still_gets_the_theme(tmp_path, apps):
    accounts = tmp_path / "accounts"
    accounts.mkdir()
    (accounts / "__init__.py").write_text("")
    (accounts / "models.py").write_text(_USER_MODELS)
    (accounts / "admin.py").write_text(_PROBE_ADMIN)
    (tmp_path / "urls.py").write_text(_URLS)
    (tmp_path / "probe.py").write_text(_PROJECT.format(apps=apps))
    root = str(PACKAGE.parent)
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), root])}
    environment.pop("DJANGO_SETTINGS_MODULE", None)

    result = subprocess.run(
        [sys.executable, "probe.py"], cwd=tmp_path, env=environment, capture_output=True, text=True
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "entry, expected",
    [
        ("unfold", True),
        ("unfold.apps.BasicAppConfig", True),
        ("unfold.apps.DefaultAppConfig", True),
        ("unfold.contrib.filters", False),
        ("django.contrib.admin", False),
        ("no.such.AppConfig", False),
    ],
)
def test_which_installed_apps_entries_mean_unfold(entry, expected):
    assert unfold_compat._names_unfold(entry) is expected


def test_the_lazy_theme_names_are_listed_and_unknown_ones_refused():
    from snapadmin import admin_gen, models

    assert {"UNFOLD_INSTALLED", "ModelAdmin", "TextFilter"} <= set(dir(admin_gen))
    for module in (admin_gen, models):
        with pytest.raises(AttributeError):
            module.no_such_name


def test_a_theme_name_is_resolved_on_first_access(monkeypatch):
    from snapadmin import admin_gen

    resolved = admin_gen.ModelAdmin
    monkeypatch.delitem(vars(admin_gen), "ModelAdmin")

    assert admin_gen.ModelAdmin is resolved
