"""
tests/test_tenant_bind_hook.py — ``SNAPADMIN_TENANT_BIND_HOOK`` (#26).

The hook hands the bound tenant to the database (for a row-level-security policy).
It runs lazily: before the next query on each connection, never at bind or reset.
A hook that fails stops that query.
"""

from __future__ import annotations

import asyncio
import json
import os
from decimal import Decimal

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection, connections, transaction
from django.db.backends.signals import connection_created
from django.test import override_settings
from rest_framework.test import APIClient

from demo.apps.shop.models import Order
from demo.core import tenancy as demo_tenancy
from snapadmin import tenancy
from snapadmin.models import APIToken

pytestmark = pytest.mark.django_db

CALLS: list = []
FAIL: list = []


def record(tenant, conn):
    """The hook under test. It queries on the same connection, as a real one does."""
    CALLS.append((tenant, conn.alias))
    if FAIL:
        raise RuntimeError("hook refused")
    with conn.cursor() as cursor:
        cursor.execute("SELECT 1")


def _query(alias="default"):
    with connections[alias].cursor() as cursor:
        cursor.execute("SELECT 41 + 1")
        return cursor.fetchone()[0]


def _tenants():
    return [tenant for tenant, _alias in CALLS]


def _installed(conn):
    return [w for w in conn.execute_wrappers if isinstance(w, tenancy._TenantHookWrapper)]


def _remove():
    connection_created.disconnect(dispatch_uid=tenancy._SIGNAL_UID)
    for conn in connections.all(initialized_only=True):
        conn.execute_wrappers[:] = [
            w for w in conn.execute_wrappers if not isinstance(w, tenancy._TenantHookWrapper)
        ]


@pytest.fixture
def hook():
    CALLS.clear()
    FAIL.clear()
    with override_settings(SNAPADMIN_TENANT_BIND_HOOK=record):
        tenancy._install_tenant_bind_hook()
        try:
            yield CALLS
        finally:
            _remove()
            FAIL.clear()


class TestInstallation:
    def test_an_empty_setting_installs_nothing(self):
        CALLS.clear()
        tenancy._install_tenant_bind_hook()
        connection_created.send(sender=type(connection), connection=connection)
        assert _installed(connection) == []
        assert not connection_created.disconnect(dispatch_uid=tenancy._SIGNAL_UID)

    def test_installed_once_even_when_repeated(self, hook):
        tenancy._install_tenant_bind_hook()
        connection_created.send(sender=type(connection), connection=connection)
        assert len(_installed(connection)) == 1

    def test_ready_installs_it(self):
        with override_settings(SNAPADMIN_TENANT_BIND_HOOK=record):
            try:
                apps.get_app_config("snapadmin").ready()
                assert len(_installed(connection)) == 1
            finally:
                _remove()

    def test_dotted_path(self):
        CALLS.clear()
        with override_settings(SNAPADMIN_TENANT_BIND_HOOK=f"{__name__}.record"):
            tenancy._install_tenant_bind_hook()
            try:
                _query()
            finally:
                _remove()
        assert _tenants() == [None]

    def test_a_setting_emptied_afterwards_calls_nothing(self, hook):
        with override_settings(SNAPADMIN_TENANT_BIND_HOOK=None):
            assert _query() == 42
        assert hook == []

    def test_a_temporary_execute_wrapper_keeps_its_own_place(self):
        """A connection opened inside ``execute_wrapper()`` must not lose the hook to its ``pop()``."""

        def passthrough(execute, *args):
            return execute(*args)

        with override_settings(SNAPADMIN_TENANT_BIND_HOOK=record):
            try:
                with connection.execute_wrapper(passthrough):
                    tenancy._install_tenant_bind_hook()
                assert len(_installed(connection)) == 1
                assert passthrough not in connection.execute_wrappers
            finally:
                _remove()


class TestCalls:
    def test_nothing_happens_at_bind_and_none_comes_first(self, hook):
        with tenancy.use_tenant("a"):
            assert hook == []
        _query()
        assert _tenants() == [None]

    def test_bind_nest_and_reset(self, hook):
        with tenancy.use_tenant("a"):
            _query()
            with tenancy.use_tenant("b"):
                _query()
            _query()
        _query()
        assert _tenants() == ["a", "b", "a", None]

    def test_not_repeated_for_the_same_value(self, hook):
        with tenancy.use_tenant("a"):
            _query()
            _query()
        with tenancy.use_tenant("a"):
            _query()
        assert _tenants() == ["a"]

    def test_values_of_different_types_never_match(self, hook):
        for value in (1, "1", True):
            with tenancy.use_tenant(value):
                _query()
        assert [type(t) for t in _tenants()] == [int, str, bool]

    def test_all_tenants_reaches_the_hook_as_the_sentinel(self, hook):
        with tenancy.use_all_tenants():
            _query()
        assert _tenants() == [tenancy.ALL_TENANTS]

    @pytest.mark.django_db(databases=["default", "replica"])
    def test_each_alias_on_its_own(self, hook):
        with tenancy.use_tenant("a"):
            replica = connections["replica"]
            replica.ensure_connection()
            _query()
            _query("replica")
            _query()
        assert CALLS == [("a", "default"), ("a", "replica")]

    def test_a_new_connection_is_told_again(self, hook):
        _query()
        connection_created.send(sender=type(connection), connection=connection)
        _query()
        assert _tenants() == [None, None]

    @pytest.mark.parametrize("purpose", tenancy.BACKGROUND_PURPOSES)
    def test_background_jobs_reach_the_hook_as_all_tenants(self, hook, purpose):
        with tenancy._background_context(Order, purpose):
            _query()
        assert _tenants() == [tenancy.ALL_TENANTS]

    def test_a_strict_manager_model_adds_the_bypass_itself(self, hook):
        class Strict:
            @classmethod
            def snap_background_context(cls, purpose):
                return tenancy.use_all_tenants()

        Strict._meta = Order._meta.__class__(None, app_label="demo")
        with tenancy._background_context(Strict, "retention"):
            _query()
        assert _tenants() == [tenancy.ALL_TENANTS]


class TestFailClosed:
    def test_the_query_is_not_sent_and_the_next_one_retries(self, hook):
        FAIL.append(True)
        sent = []

        def spy(execute, sql, *args):
            sent.append(sql)
            return execute(sql, *args)

        with tenancy.use_tenant("a"):
            with connection.execute_wrapper(spy):
                with pytest.raises(RuntimeError, match="hook refused"):
                    _query()
            assert sent == []
            FAIL.clear()
            assert _query() == 42
        assert _tenants() == ["a", "a"]

    def test_a_failure_forgets_the_value_applied_before(self, hook):
        with tenancy.use_tenant("a"):
            _query()
        FAIL.append(True)
        with tenancy.use_tenant("b"), pytest.raises(RuntimeError):
            _query()
        FAIL.clear()
        with tenancy.use_tenant("a"):
            _query()
        assert _tenants() == ["a", "b", "a"]

    def test_binding_and_unbinding_never_raise(self, hook):
        FAIL.append(True)
        tenancy.unbind_tenant(tenancy.bind_tenant("a"))
        assert hook == []

    def test_an_import_error_stops_the_query(self):
        with override_settings(SNAPADMIN_TENANT_BIND_HOOK="no.such.hook"):
            tenancy._install_tenant_bind_hook()
            try:
                with pytest.raises(ImportError):
                    _query()
            finally:
                _remove()

    def test_a_failing_hook_does_not_block_a_savepoint_rollback(self, hook):
        with tenancy.use_tenant("a"):
            with pytest.raises(RuntimeError):
                with transaction.atomic():
                    FAIL.append(True)
                    _query()
            FAIL.clear()
            assert _query() == 42


class TestTransactions:
    def test_savepoint_rollback_reapplies(self, hook):
        with tenancy.use_tenant("a"):
            with pytest.raises(ValueError):
                with transaction.atomic():
                    _query()
                    raise ValueError
            _query()
        assert _tenants() == ["a", "a"]

    def test_released_savepoint_keeps_the_value(self, hook):
        with tenancy.use_tenant("a"):
            with transaction.atomic():
                _query()
            _query()
        assert _tenants() == ["a"]

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("fail", [False, True], ids=["commit", "rollback"])
    def test_end_of_transaction_reapplies(self, hook, fail):
        with tenancy.use_tenant("a"):
            try:
                with transaction.atomic():
                    _query()
                    _query()
                    if fail:
                        raise ValueError
            except ValueError:
                pass
            _query()
            _query()
        assert _tenants() == ["a", "a"]

    @pytest.mark.django_db(transaction=True)
    def test_entering_a_transaction_reapplies(self, hook):
        """A transaction-local setting applied outside a transaction had no effect."""
        with tenancy.use_tenant("a"):
            _query()
            with transaction.atomic():
                _query()
        assert _tenants() == ["a", "a"]

    @pytest.mark.django_db(transaction=True)
    def test_manual_transaction_management_calls_every_time(self, hook):
        connection.set_autocommit(False)
        try:
            with tenancy.use_tenant("a"):
                _query()
                _query()
                with transaction.atomic():
                    _query()
                    _query()
        finally:
            connection.rollback()
            connection.set_autocommit(True)
        assert _tenants() == ["a"] * 4


def _ndjson(response):
    return [json.loads(line) for line in response.getvalue().decode().splitlines() if line]


@pytest.fixture
def token_client(regular_user):
    regular_user.user_permissions.add(Permission.objects.get(codename="view_order"))
    user = get_user_model().objects.get(pk=regular_user.pk)
    client = APIClient()
    token = APIToken.create_for_user(user, "t")
    client.credentials(HTTP_AUTHORIZATION=f"Token {token.token_key}")
    return client


@pytest.fixture
def orders(customer):
    return [
        Order.objects.create(customer=customer, total=Decimal("1"), tenant_id=tenant)
        for tenant in ("example.com", "other.example")
    ]


def _export(client):
    return client.get("/api/models/demo/Order/export/")


def _fetch_by(client, orders):
    body = {"field": "id", "values": [o.pk for o in orders]}
    return client.post("/api/models/demo/Order/fetch-by/", body, format="json")


class TestStreams:
    @pytest.mark.parametrize("stream", ["export", "fetch_by"])
    def test_the_stream_queries_as_the_tenant_and_leaks_nothing(
        self, hook, token_client, orders, stream
    ):
        seen = []

        def spy(execute, sql, *args):
            if Order._meta.db_table in sql:
                seen.append(CALLS[-1][0])
            return execute(sql, *args)

        response = _export(token_client) if stream == "export" else _fetch_by(token_client, orders)
        assert response.status_code == 200
        assert not tenancy.tenant_context_bound()
        with connection.execute_wrapper(spy):
            rows = _ndjson(response)
        assert [row["id"] for row in rows] == [orders[0].pk]
        assert seen and set(seen) == {"example.com"}
        assert not tenancy.tenant_context_bound()
        _query()
        assert CALLS[-1][0] is None

    def test_each_step_binds_and_releases(self, hook):
        def rows():
            for _ in range(2):
                yield tenancy.get_current_tenant()

        steps = tenancy._iterate_as("a", rows())
        for _ in range(2):
            assert next(steps) == "a"
            assert not tenancy.tenant_context_bound()
        assert list(steps) == []

    def test_rows_see_the_tenant_without_a_hook_too(self):
        """Relations a row loads lazily were read with no tenant: always empty."""
        steps = tenancy._iterate_as("a", (tenancy.get_current_tenant() for _ in range(2)))
        assert list(steps) == ["a", "a"]
        assert not tenancy.tenant_context_bound()

    def test_without_a_tenant_the_iterable_is_returned_untouched(self):
        source = iter(())
        assert tenancy._iterate_as(None, source) is source


class TestMiddleware:
    def test_sync(self, hook):
        def view(request):
            _query()
            return "ok"

        with override_settings(SNAPADMIN_TENANT_RESOLVER=lambda request: "a"):
            assert tenancy.SnapTenantMiddleware(view)(object()) == "ok"
        _query()
        assert _tenants() == ["a", None]

    @pytest.mark.django_db(transaction=True)
    def test_async_binding_passes_through_sync_to_async(self, hook):
        def work():
            connection_created.send(sender=type(connection), connection=connection)
            return _query()

        async def view(request):
            await asyncio.sleep(0)
            return await sync_to_async(work)()

        with override_settings(SNAPADMIN_TENANT_RESOLVER=lambda request: "a"):
            assert async_to_sync(tenancy.SnapTenantMiddleware(view))(object()) == 42
        assert _tenants() == ["a"]


class TestDemoHook:
    def test_does_nothing_off_postgresql(self):
        class Lite:
            vendor = "sqlite"

        assert demo_tenancy.bind_demo_tenant_to_database("a", Lite()) is None

    @pytest.mark.parametrize(
        ("tenant", "params"),
        [("a", ["a", "off"]), (None, ["", "off"]), (tenancy.ALL_TENANTS, ["", "on"])],
    )
    def test_sets_both_values_on_postgresql(self, tenant, params):
        ran = []

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return None

            def execute(self, sql, values):
                ran.append(values)

        class Postgres:
            vendor = "postgresql"

            def cursor(self):
                return Cursor()

        demo_tenancy.bind_demo_tenant_to_database(tenant, Postgres())
        assert ran == [params]


@pytest.mark.skipif(not os.environ.get("SNAPADMIN_TEST_POSTGRES"), reason="needs a real PostgreSQL")
class TestRowLevelSecurity:
    """A real policy, a role that owns nothing, and FORCE. All of it rolls back."""

    def test_the_database_hides_other_tenants_rows(self):
        with connection.cursor() as cursor:
            cursor.execute("CREATE ROLE snap_rls_reader NOLOGIN")
            cursor.execute("CREATE TABLE snap_rls_row (tenant_id varchar(64))")
            cursor.execute("INSERT INTO snap_rls_row VALUES ('a'), ('b'), (''), (NULL)")
            cursor.execute("GRANT SELECT ON snap_rls_row TO snap_rls_reader")
            cursor.execute("ALTER TABLE snap_rls_row ENABLE ROW LEVEL SECURITY")
            cursor.execute("ALTER TABLE snap_rls_row FORCE ROW LEVEL SECURITY")
            cursor.execute(
                "CREATE POLICY snap_tenant ON snap_rls_row USING ("
                "tenant_id = NULLIF((SELECT current_setting('app.tenant', true)), '') "
                "OR (SELECT current_setting('app.all_tenants', true)) = 'on')"
            )
            cursor.execute("SET LOCAL ROLE snap_rls_reader")

        def visible():
            with connection.cursor() as cursor:
                cursor.execute("SELECT tenant_id FROM snap_rls_row")
                return sorted(str(row[0]) for row in cursor.fetchall())

        with override_settings(
            SNAPADMIN_TENANT_BIND_HOOK=demo_tenancy.bind_demo_tenant_to_database
        ):
            tenancy._install_tenant_bind_hook()
            try:
                assert visible() == []
                with tenancy.use_tenant("a"):
                    assert visible() == ["a"]
                with tenancy.use_all_tenants():
                    assert len(visible()) == 4
                assert visible() == []
            finally:
                _remove()
                with connection.cursor() as cursor:
                    cursor.execute("RESET ROLE")
