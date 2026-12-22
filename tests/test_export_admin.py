"""Export sources in the admin (#33): the action, the job list and the download."""

import sys

import pytest
from django.contrib import admin, messages
from django.contrib.auth.models import Permission, User
from django.test import RequestFactory
from django.urls import reverse

from snapadmin import export_admin, exporting
from snapadmin.admin import register_builtin_admins
from snapadmin.export_admin import SnapExportActionsMixin, SnapExportJobAdmin
from snapadmin.models import SnapExportJob
from snapadmin.tenancy import use_all_tenants, use_tenant

pytestmark = pytest.mark.django_db

ACTION = "snap_export_product_catalog"


@pytest.fixture(autouse=True)
def export_dir(settings, tmp_path):
    settings.SNAPADMIN_EXPORT_DIR = str(tmp_path)


@pytest.fixture
def staff(db):
    user = User.objects.create_user("clerk", "clerk@example.com", "pw", is_staff=True)
    return grant(user, "view_product")


def grant(user, *codenames):
    for codename in codenames:
        user.user_permissions.add(Permission.objects.get(codename=codename))
    return User.objects.get(pk=user.pk)


def product_admin():
    from demo.apps.shop.models import Product

    return admin.site._registry[Product]


def request_for(user, path="/"):
    request = RequestFactory().get(path)
    request.user = user
    return request


@pytest.fixture
def said(monkeypatch):
    log = []
    monkeypatch.setattr(
        type(product_admin()),
        "message_user",
        lambda self, request, message, level=messages.INFO: log.append((level, str(message))),
    )
    return log


def run_action(user, queryset=None):
    from demo.apps.shop.models import Product

    model_admin = product_admin()
    request = request_for(user)
    func = model_admin.get_actions(request)[ACTION][0]
    return lambda: func(model_admin, request, queryset or Product.objects.all())


class TestAction:
    def test_it_is_offered_only_to_who_may_start_it(self, staff, settings):
        assert ACTION in product_admin().get_actions(request_for(staff))
        nobody = User.objects.create_user("n", is_staff=True)
        assert ACTION not in product_admin().get_actions(request_for(nobody))
        assert ACTION not in product_admin().get_actions(request_for(staff, "/?_popup=1"))
        settings.SNAPADMIN_EXPORT_ENABLED = False
        assert ACTION not in product_admin().get_actions(request_for(staff))

    def test_other_models_and_code_only_sources_get_none(self, staff, settings):
        settings.SNAPADMIN_EXPORT_SOURCES = {
            **settings.SNAPADMIN_EXPORT_SOURCES,
            "quiet": {**settings.SNAPADMIN_EXPORT_SOURCES["product_catalog"], "admin": False},
        }
        actions = product_admin().get_actions(request_for(staff))
        assert "snap_export_quiet" not in actions
        from demo.apps.shop.models import Category

        superuser = User.objects.create_superuser("s", "s@example.com", "pw")
        assert ACTION not in admin.site._registry[Category].get_actions(request_for(superuser))

    def test_a_percent_in_the_label_survives(self, staff, settings):
        entry = {**settings.SNAPADMIN_EXPORT_SOURCES["product_catalog"], "label": "100% list"}
        settings.SNAPADMIN_EXPORT_SOURCES = {"product_catalog": entry}
        choices = product_admin().get_action_choices(request_for(staff))
        assert (ACTION, "Export: 100% list") in [(k, str(v)) for k, v in choices]

    def test_it_exports_the_selected_rows(self, staff, many_products, said, monkeypatch):
        from demo.apps.shop.models import Product
        from snapadmin import tasks

        queued = []
        monkeypatch.setattr(tasks.run_export, "delay", queued.append)
        chosen = Product.objects.filter(pk__in=[p.pk for p in many_products[:2]])
        run_action(staff, chosen)()
        job = SnapExportJob.objects.get()
        assert sorted(job.filters["pk__in"]) == sorted(p.pk for p in many_products[:2])
        assert (job.requested_by, job.source) == (staff, "product_catalog")
        assert queued == [str(job.pk)] and said[0][0] == messages.SUCCESS
        exporting.run_export_job(job.pk)
        job.refresh_from_db()
        assert job.processed_rows == 2

    def test_a_withdrawn_permission_is_noticed(self, staff, product, said):
        run = run_action(staff)
        staff.user_permissions.clear()
        for attr in ("_perm_cache", "_user_perm_cache"):
            staff.__dict__.pop(attr, None)
        run()
        assert said[0][0] == messages.ERROR and not SnapExportJob.objects.exists()

    def test_the_row_cap(self, staff, many_products, said, monkeypatch):
        monkeypatch.setattr(export_admin, "MAX_SELECTED_ROWS", 3)
        run_action(staff)()
        assert "at most 3" in said[0][1] and not SnapExportJob.objects.exists()

    def test_without_celery(self, staff, product, said, monkeypatch):
        monkeypatch.setitem(sys.modules, "snapadmin.tasks", None)
        run_action(staff)()
        assert "Celery" in said[0][1] and not SnapExportJob.objects.exists()

    def test_without_a_tenant(self, staff, product, said, monkeypatch):
        monkeypatch.setattr("snapadmin.tenancy.is_tenant_scoped", lambda model: True)
        with use_all_tenants():
            run_action(staff)()
        assert "tenant" in said[0][1] and not SnapExportJob.objects.exists()

    def test_the_mixin_respects_disabled_actions(self):
        class Hand(SnapExportActionsMixin, admin.ModelAdmin):
            actions = None

        from demo.apps.shop.models import Product

        model_admin = Hand(Product, admin.AdminSite())
        user = User(is_superuser=True, is_active=True, is_staff=True)
        assert model_admin.get_actions(request_for(user)) == {}


def test_the_job_admin_is_registered_only_with_an_admin_source(settings):
    site = admin.AdminSite(name="iso")
    settings.SNAPADMIN_EXPORT_SOURCES = {"p": "a.b"}
    register_builtin_admins(site)
    assert SnapExportJob not in site._registry
    settings.SNAPADMIN_EXPORT_SOURCES = {
        "p": {"factory": "a.b", "model": "demo.Product", "permission": "demo.view_product",
              "admin": True}
    }
    register_builtin_admins(site)
    assert isinstance(site._registry[SnapExportJob], SnapExportJobAdmin)
    site._registry.clear()


def finished_job(user, **kw):
    job = SnapExportJob.objects.create(
        app_label="demo", model="Product", requested_by=user, status="completed",
        file_name="x.csv", **kw,
    )
    exporting.get_export_storage().save(
        exporting.export_file_name(job), __import__("io").BytesIO(b"id\n1\n")
    )
    return job


def job_admin():
    return admin.site._registry[SnapExportJob]


class TestJobList:
    def url(self, job):
        return reverse("admin:snapadmin_snapexportjob_download", args=[job.pk])

    def test_it_is_read_only(self, staff):
        model_admin, request = job_admin(), request_for(staff)
        assert not model_admin.has_add_permission(request)
        assert not model_admin.has_change_permission(request)
        assert not model_admin.has_delete_permission(request)
        assert model_admin.has_module_permission(request)
        nobody = User.objects.create_user("n", is_staff=True)
        assert not model_admin.has_view_permission(request_for(nobody))
        assert model_admin.has_view_permission(
            request_for(grant(nobody, "view_snapexportjob"))
        )
        plain = User.objects.create_user("p")
        assert not model_admin.has_view_permission(request_for(plain))

    def test_list_and_download_of_the_own_job(self, client, staff):
        job = finished_job(staff)
        client.force_login(staff)
        page = client.get(reverse("admin:snapadmin_snapexportjob_changelist"))
        assert page.status_code == 200 and self.url(job).encode() in page.content
        response = client.get(self.url(job))
        assert b"".join(response.streaming_content) == b"id\n1\n"
        assert response["Content-Type"] == "text/csv"

    def test_others_jobs_are_404(self, client, staff, admin_user):
        foreign_user = finished_job(admin_user)
        foreign_tenant = finished_job(staff, tenant_id="other.com")
        client.force_login(staff)
        for job in (foreign_user, foreign_tenant):
            assert client.get(self.url(job)).status_code == 404

    def test_tenant_scope_of_the_queryset(self, staff, admin_user):
        a = finished_job(admin_user, tenant_id="a.com")
        finished_job(admin_user, tenant_id="b.com")
        blank = finished_job(staff)
        boss = request_for(admin_user)
        with use_tenant("a.com"):
            assert set(job_admin().get_queryset(boss)) == {a, blank}
        assert set(job_admin().get_queryset(boss)) == {blank}
        with use_all_tenants():
            assert job_admin().get_queryset(boss).count() == 3
        nobody = User.objects.create_user("n", is_staff=True)
        assert not job_admin().get_queryset(request_for(nobody))

    def test_unfinished_missing_and_malformed_are_404(self, client, staff):
        client.force_login(staff)
        pending = SnapExportJob.objects.create(
            app_label="demo", model="Product", requested_by=staff
        )
        assert job_admin().download_link(pending) == "—"
        gone = finished_job(staff)
        exporting.get_export_storage().delete(exporting.export_file_name(gone))
        for url in (self.url(pending), self.url(gone), self.url(gone).replace(str(gone.pk), "zz")):
            assert client.get(url).status_code == 404

    def test_an_anonymous_visitor_is_sent_to_login(self, client, staff):
        assert client.get(self.url(finished_job(staff))).status_code == 302
