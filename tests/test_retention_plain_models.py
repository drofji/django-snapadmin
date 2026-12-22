"""
tests/test_retention_plain_models.py

The retention purge on plain ``@snap_model`` models. It deletes data, so most of
what is pinned here is what it must **not** delete.

The models are declared once, under ``isolate_apps``, with tables created for
the duration of each test.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.apps import apps as global_apps
from django.core.files.base import ContentFile
from django.core.files.storage import InMemoryStorage
from django.core.management import call_command
from django.db import connection, models
from django.test import override_settings
from django.test.utils import isolate_apps
from django.utils import timezone

from snapadmin import checks, registry, retention
from snapadmin.models import SnapModel, SnapPurgeError, _retention_configured, snap_model

pytestmark = pytest.mark.django_db(transaction=True)

STORAGE = InMemoryStorage()


class _SoftQuerySet(models.QuerySet):
    def delete(self):
        return self.update(hidden=True)


class _SoftManager(models.Manager.from_queryset(_SoftQuerySet)):
    def get_queryset(self):
        return super().get_queryset().filter(hidden=False)


def _fields(**extra):
    return {
        "counted_at": models.DateTimeField(null=True, blank=True),
        "keep_until": models.DateTimeField(null=True, blank=True),
        "created_at": models.DateTimeField(null=True, blank=True),
        "scan": models.FileField(storage=STORAGE, blank=True),
        "hidden": models.BooleanField(default=False),
        "name": models.CharField(max_length=20, blank=True),
        **extra,
    }


def _declare(model_name, base=models.Model, meta=None, **attrs):
    return type(
        model_name,
        (base,),
        {
            "__module__": __name__,
            "Meta": type("Meta", (), {"app_label": "snapadmin", **(meta or {})}),
            **attrs,
        },
    )


@contextmanager
def _tables(*model_classes):
    with connection.schema_editor() as editor:
        for model in model_classes:
            editor.create_model(model)
    try:
        yield
    finally:
        with connection.schema_editor() as editor:
            for model in reversed(model_classes):
                editor.delete_model(model)


@contextmanager
def _model(keywords, *, model_name="Stock", **attrs):
    with isolate_apps("snapadmin"):
        model = snap_model(**keywords)(_declare(model_name, **_fields(**attrs)))
        with _tables(model):
            yield model


def _row(model, age_days=None, **values):
    if age_days is not None:
        values["counted_at"] = timezone.now() - timedelta(days=age_days)
    return model._base_manager.create(**values)


def _names(model):
    return sorted(models.QuerySet(model).values_list("name", flat=True))


WINDOW = {"data_retention_days": 30, "data_retention_field": "counted_at"}


class TestNoSurpriseDeletion:
    @pytest.mark.parametrize(
        "keywords",
        [{}, {"data_retention_field": "counted_at"}, {"data_retention_files": ["scan"]}],
    )
    @override_settings(SNAPADMIN_DATA_RETENTION_DAYS=1, SNAPADMIN_AUDIT_RETENTION_DAYS=0)
    def test_a_project_setting_never_enables_the_purge(self, keywords, monkeypatch):
        with _model(keywords) as Stock:
            _row(Stock, 999, name="old", created_at=timezone.now() - timedelta(days=999))
            monkeypatch.setattr(global_apps, "get_models", lambda: [Stock])

            call_command("snapadmin_purge_expired_data", stdout=StringIO())

            assert not hasattr(Stock, "purge_expired")
            assert _retention_configured(Stock) is False
            assert retention.purge_expired(Stock) == 0
            assert _names(Stock) == ["old"]

    @override_settings(
        SNAPADMIN_DATA_RETENTION_DAYS=1,
        SNAPADMIN_DATA_RETENTION_DATE_FIELD="keep_until",
        SNAPADMIN_DATA_RETENTION_FIELD="created_at",
        SNAPADMIN_DATA_RETENTION_FILES=["scan"],
    )
    def test_a_project_setting_never_alters_a_configured_purge(self):
        STORAGE.save("kept.txt", ContentFile(b"x"))
        with _model({"data_retention_days": 3650, "data_retention_field": "counted_at"}) as Stock:
            past = timezone.now() - timedelta(days=5)
            _row(Stock, 5, name="young", keep_until=past, created_at=past, scan="kept.txt")

            assert Stock.purge_expired() == 0
            assert STORAGE.exists("kept.txt")
        STORAGE.delete("kept.txt")

    def test_class_attributes_alone_purge_nothing(self):
        with _model({}, data_retention_days=1, data_retention_field="counted_at") as Stock:
            _row(Stock, 999, name="old")

            assert not hasattr(Stock, "purge_expired")
            assert retention.purge_expired(Stock) == 0
            assert _names(Stock) == ["old"]

    @pytest.mark.parametrize("days", [0, None])
    def test_no_window_and_no_date_field_purges_nothing(self, days):
        with _model({"data_retention_days": days, "data_retention_field": "counted_at"}) as Stock:
            _row(Stock, 999, name="old")

            assert _retention_configured(Stock) is False
            assert Stock.purge_expired() == 0
            assert _names(Stock) == ["old"]

    def test_the_registry_entry_records_all_four_keys(self):
        with _model({"data_retention_date_field": "keep_until"}) as Stock:
            entry = registry.meta_for(Stock)

        assert {k: entry[k] for k in retention.RETENTION_DEFAULTS} == {
            "data_retention_days": None,
            "data_retention_field": "created_at",
            "data_retention_files": None,
            "data_retention_date_field": "keep_until",
        }

    @override_settings(SNAPADMIN_AUDIT_RETENTION_DAYS=0)
    def test_an_existing_purge_expired_wins(self, monkeypatch):
        calls = []

        def own(cls, *, now=None, dry_run=False):
            calls.append(dry_run)
            return 7

        with _model(WINDOW, purge_expired=classmethod(own)) as Stock:
            _row(Stock, 999, name="old")
            monkeypatch.setattr(global_apps, "get_models", lambda: [Stock])

            call_command("snapadmin_purge_expired_data", stdout=StringIO())

            assert calls == [False]
            assert _names(Stock) == ["old"]

    def test_a_proxy_and_a_child_are_not_configured_by_their_parent(self, monkeypatch):
        with isolate_apps("snapadmin"):
            Stock = snap_model(**WINDOW)(_declare("Stock", **_fields()))
            Proxy = snap_model()(_declare("StockProxy", Stock, meta={"proxy": True}))
            Child = snap_model()(_declare("StockChild", Stock))
            with _tables(Stock, Child):
                _row(Child, 999, name="child")

                for inheritor in (Proxy, Child):
                    assert hasattr(inheritor, "purge_expired")
                    assert _retention_configured(inheritor) is False
                    assert inheritor.purge_expired() == 0
                assert _names(Child) == ["child"]

                # Configured itself, the proxy is purged.
                snap_model(**WINDOW)(Proxy)
                assert Proxy.purge_expired() == 1

    def test_a_swept_model_needs_a_purge_method(self):
        with _model({}) as Stock:
            registry.register(Stock, data_retention_days=1)

            assert _retention_configured(Stock) is False


class TestTheRules:
    def test_window(self):
        with _model(WINDOW) as Stock:
            _row(Stock, 31, name="old")
            _row(Stock, 29, name="young")
            _row(Stock, name="unknown")

            assert Stock.purge_expired() == 1
            assert _names(Stock) == ["unknown", "young"]

    def test_date_field(self):
        with _model({"data_retention_date_field": "keep_until"}) as Stock:
            now = timezone.now()
            _row(Stock, name="past", keep_until=now - timedelta(days=1))
            _row(Stock, name="future", keep_until=now + timedelta(days=1))
            _row(Stock, 999, name="no-deadline")

            assert Stock.purge_expired() == 1
            assert _names(Stock) == ["future", "no-deadline"]

    def test_both(self):
        keywords = {**WINDOW, "data_retention_date_field": "keep_until"}
        with _model(keywords) as Stock:
            _row(Stock, 999, name="extended", keep_until=timezone.now() + timedelta(days=1))
            _row(Stock, 999, name="old")

            assert Stock.purge_expired() == 1
            assert _names(Stock) == ["extended"]

    def test_the_boundary_row_matches_snapmodel(self):
        now = timezone.now()
        cutoff = now - timedelta(days=30)
        with _model(WINDOW) as Stock:
            _row(Stock, name="at", counted_at=cutoff)
            _row(Stock, name="past", counted_at=cutoff - timedelta(microseconds=1))

            assert Stock.purge_expired(now=now) == 1
            assert _names(Stock) == ["at"]
        plain = retention.retention_filter(now, 30, "counted_at", None)
        assert plain == SnapModel._retention_filter(now, 30, "counted_at", None)

    def test_dry_run_counts_and_keeps(self):
        STORAGE.save("dry.txt", ContentFile(b"x"))
        with _model({**WINDOW, "data_retention_files": ("scan",)}) as Stock:
            _row(Stock, 999, name="old", scan="dry.txt")

            assert Stock.purge_expired(dry_run=True) == 1
            assert _names(Stock) == ["old"]
            assert STORAGE.exists("dry.txt")
        STORAGE.delete("dry.txt")

    def test_soft_deleted_rows_are_really_deleted(self):
        with _model(
            WINDOW,
            objects=_SoftManager(),
        ) as Stock:
            _row(Stock, 999, name="visible")
            _row(Stock, 999, name="soft-deleted", hidden=True)

            assert Stock.purge_expired() == 2
            assert _names(Stock) == []

    def test_a_soft_deleting_base_manager_is_not_used(self):
        with isolate_apps("snapadmin"):
            Stock = snap_model(**WINDOW)(
                _declare(
                    "Stock",
                    meta={"base_manager_name": "objects"},
                    objects=_SoftManager(),
                    **_fields(),
                )
            )
            with _tables(Stock):
                _row(Stock, 999, name="visible")
                _row(Stock, 999, name="soft-deleted", hidden=True)

                assert Stock.purge_expired() == 2
                assert _names(Stock) == []


class TestFiles:
    KEYWORDS = {**WINDOW, "data_retention_files": ["scan"]}

    def test_files_go_with_their_rows_but_a_shared_one_stays(self):
        for name in ("own.txt", "shared.txt"):
            STORAGE.save(name, ContentFile(b"x"))
        with _model(self.KEYWORDS, objects=_SoftManager()) as Stock:
            _row(Stock, 999, name="a", scan="own.txt")
            _row(Stock, 999, name="b", scan="shared.txt")
            # Hidden from the default manager, and still a reference to the file.
            _row(Stock, 1, name="live", scan="shared.txt", hidden=True)

            assert Stock.purge_expired() == 2
            assert not STORAGE.exists("own.txt")
            assert STORAGE.exists("shared.txt")
        STORAGE.delete("shared.txt")

    def test_a_failing_file_keeps_the_rows(self):
        STORAGE.save("stuck.txt", ContentFile(b"x"))
        with _model(self.KEYWORDS) as Stock:
            _row(Stock, 999, name="old", scan="stuck.txt")

            with patch.object(STORAGE, "delete", side_effect=OSError("read-only")):
                with pytest.raises(SnapPurgeError, match="rows kept intact"):
                    Stock.purge_expired()

            assert _names(Stock) == ["old"]
        STORAGE.delete("stuck.txt")

    def test_a_protected_row_and_its_file_are_kept(self):
        for name in ("free.txt", "held.txt"):
            STORAGE.save(name, ContentFile(b"x"))
        with isolate_apps("snapadmin"):
            Stock = snap_model(**self.KEYWORDS)(_declare("Stock", **_fields()))
            Line = _declare("StockLine", stock=models.ForeignKey(Stock, models.PROTECT))
            with _tables(Stock, Line):
                _row(Stock, 999, name="free", scan="free.txt")
                held = _row(Stock, 999, name="held", scan="held.txt")
                Line._base_manager.create(stock=held)

                result = Stock.purge_expired()

                assert (result, result.skipped_protected) == (1, 1)
                assert _names(Stock) == ["held"]
                assert STORAGE.exists("held.txt")
                assert not STORAGE.exists("free.txt")
        STORAGE.delete("held.txt")


class TestTenancyAndSweeps:
    def test_a_tenant_scoped_model_is_purged_across_tenants_inside_its_hook(self):
        entered = []

        @contextmanager
        def hook(purpose):
            entered.append(purpose)
            yield

        with _model(
            WINDOW,
            tenant_scoped=True,
            tenant_id=models.IntegerField(default=1),
            snap_background_context=staticmethod(hook),
        ) as Stock:
            _row(Stock, 999, name="one", tenant_id=1)
            _row(Stock, 999, name="two", tenant_id=2)

            assert Stock.purge_expired() == 2
            assert entered == ["retention"]

    @override_settings(SNAPADMIN_AUDIT_RETENTION_DAYS=0, CELERY_BEAT_SCHEDULE={})
    def test_task_command_and_w012(self, monkeypatch):
        from snapadmin.tasks import purge_expired_data

        with _model(WINDOW) as Stock:
            _row(Stock, 999, name="old")
            monkeypatch.setattr(global_apps, "get_models", lambda: [Stock])
            out = StringIO()

            call_command("snapadmin_purge_expired_data", "--dry-run", stdout=out)
            assert "snapadmin.Stock: 1 records would be deleted" in out.getvalue()
            assert _names(Stock) == ["old"]
            assert [w.id for w in checks.check_retention_purge_scheduled(None)] == [
                "snapadmin.W012"
            ]

            assert purge_expired_data()["purged"] == {"snapadmin.Stock": 1}
            assert _names(Stock) == []


class TestInvalidConfiguration:
    @pytest.mark.parametrize(
        ("keywords", "error"),
        [
            ({"data_retention_days": True}, TypeError),
            ({"data_retention_days": "30"}, TypeError),
            ({"data_retention_days": 1.5}, TypeError),
            ({"data_retention_days": -1}, ValueError),
            ({"data_retention_field": None}, TypeError),
            ({"data_retention_field": ""}, TypeError),
            ({"data_retention_date_field": 3}, TypeError),
            ({"data_retention_files": "scan"}, TypeError),
            ({"data_retention_files": [1]}, TypeError),
        ],
    )
    def test_a_bad_value_is_refused_at_decoration(self, keywords, error):
        with pytest.raises(error, match="data_retention"):
            snap_model(**keywords)

    @pytest.mark.parametrize(
        "keywords",
        [
            {"data_retention_days": 1, "data_retention_field": "missing"},
            {"data_retention_days": 1, "data_retention_field": "name"},
            {"data_retention_date_field": "missing"},
            {**WINDOW, "data_retention_files": ["name"]},
        ],
    )
    def test_a_bad_field_is_reported_and_nothing_is_deleted(self, keywords, monkeypatch):
        with _model(keywords) as Stock:
            _row(Stock, 999, name="old", created_at=timezone.now() - timedelta(days=999))
            monkeypatch.setattr(global_apps, "get_models", lambda: [Stock])

            assert [m.id for m in checks.check_plain_model_retention(None)] == ["snapadmin.E030"]
            with pytest.raises(SnapPurgeError, match="nothing was deleted"):
                Stock.purge_expired()
            assert _names(Stock) == ["old"]
            assert retention.retention_setting(Stock, "data_retention_days") is None

    def test_a_bad_value_registered_directly_is_refused_too(self):
        with _model(WINDOW) as Stock:
            _row(Stock, 999, name="old")
            registry.register(Stock, data_retention_days="1")

            assert _retention_configured(Stock) is True
            with pytest.raises(SnapPurgeError, match="must be an int"):
                Stock.purge_expired()
            assert _names(Stock) == ["old"]


class TestChecksAndReports:
    def test_w038_for_class_attributes_without_keywords(self, monkeypatch):
        with _model({}, data_retention_days=1) as Stock:
            monkeypatch.setattr(global_apps, "get_models", lambda: [Stock])

            (warning,) = checks.check_plain_model_retention(None)

        assert warning.id == "snapadmin.W038"
        assert "data_retention_days" in warning.msg

    def test_neither_check_fires_for_a_valid_or_unrelated_model(self, monkeypatch):
        from demo.apps.shop.models import AuditLog

        with _model(WINDOW) as Stock, _model({}, model_name="Other") as Other:
            monkeypatch.setattr(global_apps, "get_models", lambda: [Stock, Other, AuditLog])

            assert checks.check_plain_model_retention(None) == []

    def test_reports_show_only_a_configured_window(self):
        with _model(WINDOW) as Stock:
            assert retention.retention_setting(Stock, "data_retention_days") == 30
        with _model({}, data_retention_days=5) as Stock:
            assert retention.retention_setting(Stock, "data_retention_days") is None

    def test_a_plain_attribute_named_register_admin_does_not_pass_for_a_snapmodel(
        self, monkeypatch
    ):
        with _model({}, tenant_scoped=True, register_admin=None) as Stock:
            monkeypatch.setattr(global_apps, "get_models", lambda: [Stock])

            assert [e.id for e in checks.check_tenant_scoping(None)] == ["snapadmin.E009"]


class TestSnapModelSubclass:
    def test_keywords_override_and_nothing_is_attached(self):
        from demo.apps.shop.models import AuditLog

        original = registry.meta_for(AuditLog)
        own = AuditLog.purge_expired.__func__
        try:
            snap_model(data_retention_files=["receipt"])(AuditLog)

            entry = registry.meta_for(AuditLog)
            assert entry["data_retention_files"] == ["receipt"]
            assert "data_retention_days" not in entry
            assert AuditLog.purge_expired.__func__ is own
            assert retention.retention_setting(AuditLog, "data_retention_files") == ["receipt"]
        finally:
            registry._REGISTRY[AuditLog] = original
