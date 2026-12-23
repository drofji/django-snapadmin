"""
tests/test_history_hardening.py — object history, reports and ``save_rows``
against hostile or unusual states: deleted actors, foreign relation targets,
row rules and method policies.
"""

from contextlib import contextmanager
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission, User
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from demo.apps.shop.models import (
    Category,
    Customer,
    Order,
    OrderItem,
    Product,
    SearchLog,
    Showcase,
    Tag,
)
from snapadmin import Report, checks, history, registry, reports
from snapadmin.admin_history import SnapHistoryAdminMixin
from snapadmin.es import SnapEsUnavailable
from snapadmin.history import restore_version
from snapadmin.models import SnapSaveMixin, _remember_es_only, _SaveRowsRejected
from snapadmin.tenancy import use_all_tenants, use_tenant
from tests.history_support import buyer, make_order, tracked, versions  # noqa: F401

pytestmark = pytest.mark.django_db


def staff(*codenames, name="clerk"):
    user = User.objects.create_user(name, email=f"{name}@example.com", is_staff=True)
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return User.objects.get(pk=user.pk)


def log_entry(user):
    return LogEntry.objects.create(
        user=user,
        action_flag=1,
        object_repr="x",
        object_id="1",
        content_type=ContentType.objects.get_for_model(User),
        change_message="",
    )


@pytest.fixture
def tracked_log(monkeypatch):
    """A tracked model that cascades with its user."""
    monkeypatch.setitem(registry._REGISTRY, LogEntry, {"track_history": True, "subject_path": None})
    history.connect_history_receivers()
    yield
    history.disconnect_history_receivers(LogEntry)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("how", ["request", "acting_as"])
def test_users_can_delete_their_own_account_while_a_tracked_row_cascades(tracked_log, how):
    user = User.objects.create_user("self")
    entry = log_entry(user)
    pk = entry.pk
    if how == "request":
        request = RequestFactory().post("/")
        request.user = user

        def view(request):
            request.user.delete()
            return HttpResponse("ok")

        history.SnapHistoryMiddleware(view)(request)
    else:
        with history.acting_as(User.objects.get(pk=user.pk)):
            user.delete()
    assert not User.objects.filter(username="self").exists()
    last = versions(LogEntry, pk)[-1]
    assert last.action == "deleted" and last.actor_repr == "self"


class TestForeignRelationTarget:
    @pytest.fixture
    def moved(self, tracked, buyer):
        """An item whose first version points at another tenant's order."""
        tracked(OrderItem)
        own = make_order(buyer)
        foreign = make_order(buyer, "other.test")
        item = OrderItem.objects.create(order=foreign, product=None, quantity=1)
        item.order = own
        item.save()
        return item, versions(OrderItem, item.pk)[0], own, foreign

    def unchanged(self, item, own):
        item.refresh_from_db()
        assert item.order_id == own.pk

    def test_rest(self, moved):
        item, first, own, _foreign = moved
        client = APIClient()
        client.force_authenticate(staff("view_orderitem", "change_orderitem"))
        response = client.post(f"/api/history/demo/OrderItem/{item.pk}/{first.pk}/restore/")
        assert response.status_code == 400
        assert response.json()["detail"] == [
            "Cannot restore: the field “order” refers to a row that is not available."
        ]
        self.unchanged(item, own)

    def test_admin(self, moved):
        item, first, own, _foreign = moved
        # OrderItem's admin was built before it was tracked: add the page here.
        generated = type(admin.site._registry[OrderItem])
        page = type("Versions", (SnapHistoryAdminMixin, generated), {})(OrderItem, admin.site)
        request = RequestFactory().post("/", {"version": first.pk})
        request.user = staff("view_orderitem", "change_orderitem")
        said = []
        page.message_user = lambda request, message, level: said.append(str(message))
        with use_tenant("example.com"):
            page.versions_view(request, str(item.pk))
        assert said == ["Cannot restore: the field “order” refers to a row that is not available."]
        self.unchanged(item, own)

    def test_trusted_code_with_one_tenant_bound(self, moved):
        item, first, own, foreign = moved
        with use_tenant("example.com"), pytest.raises(ValidationError):
            restore_version(first)
        self.unchanged(item, own)
        with use_all_tenants():
            restore_version(first)
        item.refresh_from_db()
        assert item.order_id == foreign.pk

    def test_own_target_is_restored(self, tracked, buyer, admin_user):
        tracked(OrderItem)
        own = make_order(buyer)
        item = OrderItem.objects.create(order=own, product=None, quantity=1)
        item.quantity = 2
        item.save()
        with use_tenant("example.com"):
            restore_version(versions(OrderItem, item.pk)[0], user=admin_user)
        item.refresh_from_db()
        assert item.quantity == 1


def test_subject_references_are_read_in_the_models_background_context(monkeypatch, buyer):
    inside = []

    @contextmanager
    def context(purpose):
        inside.append(purpose)
        try:
            yield
        finally:
            inside.pop()

    monkeypatch.setattr(Customer, "snap_background_context", staticmethod(context), raising=False)
    buyer.email = "new@example.com"
    buyer.save()
    outside = []

    def watch(execute, sql, params, many, context_):
        if 'FROM "demo_customer"' in sql and not inside:
            outside.append(sql)
        return execute(sql, params, many, context_)

    with connection.execute_wrapper(watch):
        refs = history.subject_refs("new@example.com", {})
    assert history.subject_ref("new@example.com") in refs
    assert outside == []


class TestReadonlyFields:
    @pytest.fixture
    def readonly(self, monkeypatch):
        cls = type(admin.site._registry[Customer])
        monkeypatch.setattr(
            cls, "get_readonly_fields", lambda self, request, obj=None: ["active"], raising=False
        )

    def post(self, client, pk, version):
        client.force_login(
            staff("view_customer", "change_customer", "add_customer", "view_raw_pii")
        )
        return client.post(
            reverse("admin:demo_customer_versions", args=[pk]), {"version": version.pk}
        )

    def test_an_existing_row_keeps_them(self, readonly, client, buyer):
        buyer.active = False
        buyer.first_name = "Changed"
        buyer.save()
        self.post(client, buyer.pk, versions(Customer, buyer.pk)[0])
        buyer.refresh_from_db()
        assert (buyer.first_name, buyer.active) == ("Alice", False)

    def test_a_recreated_row_gets_its_stored_values(self, readonly, client, buyer):
        first = versions(Customer, buyer.pk)[0]
        pk = buyer.pk
        buyer.delete()
        self.post(client, pk, first)
        assert Customer.objects.get(pk=pk).active is True

    def test_skip_fields_are_listed(self, buyer):
        buyer.active = False
        buyer.save()
        result = restore_version(versions(Customer, buyer.pk)[0], skip_fields=["active"])
        assert "active" in result.skipped and "active" not in result.restored


@pytest.mark.parametrize("name", ["has_view_permission", "has_change_permission"])
def test_deleted_rows_are_hidden_when_the_project_has_row_permissions(
    monkeypatch, client, buyer, name
):
    cls = type(admin.site._registry[Customer])
    monkeypatch.setattr(cls, name, lambda self, request, obj=None: obj is None, raising=False)
    pk = buyer.pk
    buyer.delete()
    client.force_login(staff("view_customer", "change_customer"))
    assert client.get(reverse("admin:demo_customer_versions", args=[pk])).status_code == 404


class TestSubjectPathCheck:
    def found(self):
        return [m for m in checks.check_history_subject_path(None) if m.obj is Order]

    def test_untracked_subject_model(self, monkeypatch):
        assert self.found() == []
        monkeypatch.setattr(Customer, "track_history", False)
        [warning] = self.found()
        assert warning.id == "snapadmin.W059" and "demo.Customer" in warning.msg

    def test_a_target_that_is_no_subject_model(self, monkeypatch):
        monkeypatch.setattr(Customer, "track_history", False)
        monkeypatch.setattr(Customer, "is_data_subject", False)
        assert self.found() == []


class TestActorNames:
    def run(self, *flags):
        out = StringIO()
        call_command(
            "snapadmin_subject_request",
            "delete",
            *flags,
            model="demo.Customer",
            identifier="alice@example.com",
            user=User.objects.get_or_create(username="op", is_superuser=True)[0].username,
            stdout=out,
            stderr=StringIO(),
        )
        return out.getvalue()

    def tag_by(self, username, tracked):
        tracked(Tag)
        with history.acting_as(User.objects.create_user(username)):
            return Tag.objects.create(name="t")

    def test_the_identifier_itself_is_blanked(self, tracked):
        tag = self.tag_by("alice@example.com", tracked)
        assert "DRY RUN history actor names: 1" in self.run()
        assert versions(Tag, tag.pk)[0].actor_repr == "alice@example.com"
        assert "BLANKED history actor names: 1" in self.run("--confirm")
        assert versions(Tag, tag.pk)[0].actor_repr == ""

    def test_an_erased_user_row_is_blanked(self, tracked):
        tag = self.tag_by("someone", tracked)
        user = User.objects.get(username="someone")
        with patch(
            "snapadmin.management.commands.snapadmin_subject_request.Command._collect_matches",
            return_value={User: [user]},
        ):
            assert "BLANKED history actor names: 1" in self.run("--confirm")
        assert versions(Tag, tag.pk)[0].actor_repr == ""

    def test_fast_deleted_users_count_too(self):
        from snapadmin.management.commands.snapadmin_subject_request import _erased_users

        user = User.objects.create_user("fast")
        collector = MagicMock(data={}, fast_deletes=[User.objects.filter(pk=user.pk)])
        collector.fast_deletes.append(Tag.objects.all())
        assert _erased_users({}, collector) == {user.pk}


@pytest.mark.parametrize(
    "url",
    [
        "/api/history/demo/Customer/{pk}/",
        "/api/reports/demo/Customer/",
        "/api/reports/demo/Customer/any/",
    ],
)
def test_no_reading_when_the_method_list_leaves_get_out(monkeypatch, admin_user, buyer, url):
    monkeypatch.setattr(Customer, "api_http_method_names", ["post"], raising=False)
    client = APIClient()
    client.force_authenticate(admin_user)
    assert client.get(url.format(pk=buyer.pk)).status_code == 405


class TestRejectedSaveRowsAndElasticsearch:
    @pytest.fixture
    def mirror(self, monkeypatch):
        """Records what the mirror is told after the rollback."""
        calls = []
        monkeypatch.setattr(registry, "_EXTRA_INLINES", {})
        monkeypatch.setattr(Order, "_es_mirrors", classmethod(lambda cls: True))
        monkeypatch.setattr(OrderItem, "_es_mirrors", classmethod(lambda cls: True))
        for model in (Order, OrderItem):
            for method in ("index_pks_in_es", "delete_pks_from_es"):
                monkeypatch.setattr(
                    model,
                    method,
                    classmethod(lambda cls, pks, _method=method: calls.append((cls, _method, pks))),
                )

        def reject(self, request, parent, changed, deleted):
            raise ValidationError("no")

        inline = admin.site._registry[Order].inlines[0]
        monkeypatch.setattr(inline, "save_rows", reject, raising=False)
        return calls

    def data(self, customer):
        return {
            "customer": customer.pk,
            "total": "12.00",
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "0",
            "items-0-quantity": "7",
            "items-0-price": "1.00",
        }

    def test_an_existing_parent_is_indexed_again(self, mirror, admin_client, order, customer):
        admin_client.post(reverse("admin:demo_order_change", args=[order.pk]), self.data(customer))
        assert mirror == [(Order, "index_pks_in_es", [order.pk])]

    def test_the_document_of_a_new_parent_is_removed(self, mirror, admin_client, customer):
        response = admin_client.post(reverse("admin:demo_order_add"), self.data(customer))
        assert response.status_code == 302 and not Order.objects.exists()
        [(model, method, pks)] = mirror
        assert (model, method) == (Order, "delete_pks_from_es") and pks[0] is not None

    def test_rows_saved_before_the_rejection_are_put_back(self):
        from snapadmin.models import _resync_es

        with (
            patch.object(Product, "_es_mirrors", return_value=True),
            patch.object(Product, "index_pks_in_es") as index,
            patch.object(Product, "delete_pks_from_es") as delete,
            patch.object(Product, "es_storage_mode", "es_only"),
        ):
            _resync_es([(Product, 1, True), (Product, 2, False), (Category, 3, True)])
        index.assert_not_called()
        delete.assert_called_once_with([2])


class TestRejectedSaveRowsAndEsOnly:
    """An ``ES_ONLY`` row has no database copy: its stored document is the undo."""

    @pytest.fixture
    def store(self, monkeypatch):
        """An index of one document, and an admin whose inline refuses its rows
        after the change form has saved the row."""
        documents = {5: "before"}

        def index(row):
            documents[row.pk] = row.query

        def mget(cls, pks):
            return {pk: cls(pk=pk, query=documents[pk]) for pk in pks if pk in documents}

        monkeypatch.setattr(SearchLog, "_es_mirrors", classmethod(lambda cls: True))
        monkeypatch.setattr(SearchLog, "index_in_es", index)
        monkeypatch.setattr(SearchLog, "es_mget", classmethod(mget))
        return documents

    def submit(self, admin_user, *, pk=5):
        class RefusingAdmin(SnapSaveMixin, admin.ModelAdmin):
            def _changeform_view_guarded(self, request, *args, **kwargs):
                request._snap_may_undo = True
                row = SearchLog(pk=pk, query="after")
                form = SimpleNamespace(changed_data=[], cleaned_data={}, initial={})
                self.save_model(request, row, form, True)
                assert SearchLog.es_mget([pk])[pk].query == "after"
                raise _SaveRowsRejected(ValidationError("no"), (SearchLog, pk, True))

        request = RequestFactory().post("/x/")
        request.user = admin_user
        with patch.object(RefusingAdmin, "message_user") as message:
            response = RefusingAdmin(SearchLog, admin.site).changeform_view(request)
        assert response.status_code == 302
        message.assert_called_once()

    def test_the_stored_document_is_put_back(self, store, admin_user):
        self.submit(admin_user)
        assert store == {5: "before"}

    def test_a_document_missing_before_is_left_alone(self, store, admin_user):
        self.submit(admin_user, pk=6)
        assert store == {5: "before", 6: "after"}

    def test_a_failed_undo_is_logged_and_the_page_still_answers(self, store, admin_user):
        def refuse(row):
            if row.query == "before":
                raise SnapEsUnavailable("down")
            store[row.pk] = row.query

        with (
            patch.object(SearchLog, "index_in_es", refuse),
            patch("snapadmin.models.logger") as logger,
        ):
            self.submit(admin_user)
        assert logger.error.call_args.args == ("es_only_undo_failed",)

    def test_nothing_is_read_without_a_save_rows_hook(self, store, admin_user):
        request = RequestFactory().post("/x/")
        with patch.object(SearchLog, "es_mget") as mget:
            _remember_es_only(request, SearchLog(pk=5))
            request._snap_may_undo = True
            _remember_es_only(request, Category(pk=5))
        mget.assert_not_called()

    @pytest.mark.parametrize("hooked", [True, False])
    def test_the_change_form_looks_for_the_hook(self, monkeypatch, admin_client, order, hooked):
        seen = []
        if hooked:
            inline = admin.site._registry[Order].inlines[0]
            monkeypatch.setattr(inline, "save_rows", lambda *args: None, raising=False)
        original = SnapSaveMixin._report_es_failure

        def spy(self, request, *args, **kwargs):
            seen.append(request._snap_may_undo)
            return original(self, request, *args, **kwargs)

        monkeypatch.setattr(SnapSaveMixin, "_report_es_failure", spy)
        admin_client.get(reverse("admin:demo_order_change", args=[order.pk]))
        assert seen == [hooked]


class TestReportsAndJson:
    def test_group_by_a_json_field_is_refused(self, monkeypatch, admin_user):
        report = Report(name="r", group_by="json_field")
        monkeypatch.setattr(Showcase, "snap_reports", [report], raising=False)
        assert reports.reports_for(Showcase) == []
        assert "JSON" in reports.configuration_problems(Showcase)[0]

    def test_min_and_max_of_a_json_field_are_refused(self, monkeypatch):
        report = Report(name="r", metrics={"low": ("min", "json_field")})
        monkeypatch.setattr(Showcase, "snap_reports", [report], raising=False)
        assert reports.reports_for(Showcase) == []


class TestUnreadableStoredValue:
    @pytest.fixture
    def broken(self, buyer):
        first = versions(Customer, buyer.pk)[0]
        history.SnapObjectVersion.objects.filter(pk=first.pk).update(
            snapshot={**first.snapshot, "active": "SECRET-RAW"}
        )
        return history.SnapObjectVersion.objects.get(pk=first.pk)

    def test_the_error_does_not_quote_the_value(self, broken):
        with pytest.raises(ValidationError) as caught:
            restore_version(broken)
        assert caught.value.messages == [
            "Cannot restore: the stored value of the field “active” is not valid."
        ]

    @override_settings(SNAPADMIN_MASKED_FIELDS={"demo.Customer": ["active"]})
    def test_a_hidden_value_is_never_parsed(self, broken):
        assert "active" in restore_version(broken, user=staff("change_customer")).skipped


class TestGenericTargets:
    @pytest.fixture
    def check(self, admin_user):
        from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
        from django.db import models
        from django.test.utils import isolate_apps

        with isolate_apps("demo"):

            class Note(models.Model):
                text = models.TextField()
                content_type = models.ForeignKey(ContentType, models.CASCADE)
                object_id = models.TextField(null=True)
                target = GenericForeignKey()
                entries = GenericRelation(LogEntry)  # private too, but no key of its own

                class Meta:
                    app_label = "demo"

        def run(model, key, *restored):
            kind = None if model is None else ContentType.objects.get_for_model(model).pk
            note = Note(content_type_id=kind, object_id=key)
            history._check_generic_targets(Note, note, restored, admin_user)
            return "passed"

        return run

    def test_only_a_visible_row_is_accepted(self, check, buyer):
        own, foreign = make_order(buyer), make_order(buyer, tenant="other.example")
        with use_tenant("example.com"):
            assert check(Order, str(own.pk), "object_id") == "passed"
            for restored in ("object_id", "content_type"):
                with pytest.raises(ValidationError, match="target"):
                    check(Order, str(foreign.pk), restored)
            with pytest.raises(ValidationError, match="target"):
                check(Order, "no key", "object_id")

    def test_nothing_to_check(self, check, buyer):
        foreign = make_order(buyer, tenant="other.example")
        with use_tenant("example.com"):
            assert check(Order, str(foreign.pk), "text") == "passed"
            assert check(Order, None, "object_id") == "passed"
            assert check(None, "1", "object_id") == "passed"
