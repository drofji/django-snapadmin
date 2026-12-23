"""
tests/test_es_only_outage.py  –  an outage is not "not found", and bulk actions reach the rows

``ES_ONLY`` rows exist only in Elasticsearch: ``get()`` during an outage raised
``DoesNotExist`` (REST 404), the admin's bulk delete (``pk__in``) matched nothing,
and a GDPR erasure ended in a traceback or reported success it had not achieved.
"""

from io import BytesIO, StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings
from django.urls import reverse
from elasticsearch import NotFoundError

from demo.apps.shop.models import Customer, SearchLog
from snapadmin.history import SnapObjectVersion
from snapadmin.es import EsQuerySet, SnapEsUnavailable
from snapadmin.models import SnapadminAuditLog

pytestmark = pytest.mark.django_db


def _hit(pk):
    return {"_source": {"id": pk, "query": f"q{pk}", "results_count": pk}}


def _es(*pks):
    es = MagicMock()
    es.search.return_value = {"hits": {"hits": [_hit(pk) for pk in pks]}}
    es.get.return_value = _hit(pks[0] if pks else 1)
    es.count.return_value = {"count": len(pks)}
    es.delete.return_value = {"result": "deleted"}
    return es


def _not_found():
    return NotFoundError("not found", MagicMock(status=404), {"found": False})


@pytest.fixture
def cluster():
    patchers: list = []

    def _use(es, model=SearchLog):
        patcher = patch.object(model, "get_es_client", return_value=es)
        patcher.start()
        patchers.append(patcher)
        return es

    with override_settings(ELASTICSEARCH_ENABLED=True):
        yield _use
    for patcher in patchers:
        patcher.stop()


def _rows(*pks):
    rows = []
    for pk in pks:
        row = SearchLog(query=f"q{pk}")
        row.pk = pk
        rows.append(row)
    return EsQuerySet(SearchLog, rows)


class TestGet:
    def test_an_outage_raises_unavailable(self, cluster):
        cluster(_es()).get.side_effect = ConnectionError("refused")

        with pytest.raises(SnapEsUnavailable, match="could not be read"):
            EsQuerySet(SearchLog).get(pk=1)

    def test_a_missing_document_is_still_does_not_exist(self, cluster):
        cluster(_es()).get.side_effect = _not_found()

        with pytest.raises(SearchLog.DoesNotExist):
            EsQuerySet(SearchLog).get(pk=1)

    def test_rest_delete_during_an_outage_is_503_not_404(self, cluster, api_token, client):
        es = cluster(_es())
        es.get.side_effect = ConnectionError("refused")

        response = client.delete(
            f"/api/models/demo/SearchLog/1/", HTTP_AUTHORIZATION=f"Token {api_token.token_key}"
        )

        assert response.status_code == 503


class TestPkFilter:
    @pytest.mark.parametrize(
        "lookup",
        [{"pk": "2"}, {"pk__exact": 2}, {"id": 2}, {"id__exact": "2"}, {"pk__in": ["2"]}],
    )
    def test_pk_lookups_select_the_row(self, lookup):
        assert [row.pk for row in _rows(1, 2, 3).filter(**lookup)] == [2]

    def test_id_in_accepts_a_one_shot_iterable(self):
        found = _rows(1, 2, 3).filter(id__in=iter([1, 3]))

        assert [row.pk for row in found] == [1, 3]
        assert [row.pk for row in found.filter(query="q3")] == [3]

    def test_chained_pk_filters_all_hold_for_get(self, cluster):
        cluster(_es(1))
        narrowed = _rows(1, 2).filter(pk__in=[2]).filter(pk__in=[1, 2])

        with pytest.raises(SearchLog.DoesNotExist):
            narrowed.get(pk=1)

    def test_admin_bulk_delete_removes_the_selected_documents(self, cluster, admin_client):
        es = cluster(_es(1, 2, 3))
        url = reverse("admin:demo_searchlog_changelist")

        response = admin_client.post(
            url,
            {"action": "delete_selected", "_selected_action": ["1", "3"], "post": "yes"},
        )

        assert response.status_code == 302
        assert [c.kwargs["id"] for c in es.delete.call_args_list] == [1, 3]

    def test_a_pk_filter_keeps_the_tenant_scope(self):
        rows = _rows(1, 2)
        scoped = rows.filter(query="q1")

        assert [row.pk for row in scoped.filter(pk__in=[1, 2])] == [1]


def _customer():
    return Customer.objects.create(first_name="A", last_name="B", email="a@example.com")


def _sar(action, *extra):
    out = StringIO()
    error = None
    try:
        call_command(
            "snapadmin_subject_request",
            action,
            "--model=demo.Customer",
            "--identifier=a@example.com",
            "--user=testadmin",
            *extra,
            stdout=out,
            stderr=StringIO(),
        )
    except CommandError as exc:
        error = str(exc)
    return out.getvalue(), error


@pytest.fixture
def subject_log(admin_user, tmp_path):
    """``SearchLog`` made part of the subject's data, next to the DB customer."""
    _customer()
    with (
        patch.object(SearchLog, "subject_path", "query"),
        override_settings(SNAPADMIN_EXPORT_DIR=str(tmp_path)),
    ):
        yield tmp_path


def _subject_es(**failing):
    es = _es()
    es.search.return_value = {
        "hits": {"hits": [{"_source": {"id": 7, "query": "a@example.com"}}]}
    }
    for method in failing:
        getattr(es, method).side_effect = ConnectionError("refused")
    return es


class TestSubjectRequest:
    def test_a_failed_es_delete_finishes_the_rest_and_fails(self, cluster, subject_log):
        cluster(_subject_es(delete=True))

        out, error = _sar("delete", "--confirm")

        assert "demo.SearchLog" in error and "incomplete" in error
        assert not Customer.objects.exists()
        assert "DELETED demo.Customer: 1 row(s)" in out
        assert "DELETED demo.SearchLog" not in out
        entry = SnapadminAuditLog.objects.get(model="subject_access_deletion")
        assert entry.changes["models_failed"]["new"] == ["demo.SearchLog"]
        assert "demo.SearchLog" not in entry.changes["models_deleted"]["new"]

    def test_a_successful_es_delete_is_reported_after_it_happened(self, cluster, subject_log):
        es = cluster(_subject_es())

        out, error = _sar("delete", "--confirm")

        assert error is None
        assert "DELETED demo.SearchLog: 1 row(s)" in out
        assert "Deleted 2 row(s) across 2 model(s)." in out
        es.delete.assert_called_once()

    @pytest.mark.parametrize("flags", [(), ("--confirm",)])
    def test_an_unreadable_es_model_is_never_reported_as_erased(
        self, cluster, subject_log, flags
    ):
        cluster(_subject_es(search=True, count=True))

        out, error = _sar("delete", *flags)

        assert "demo.SearchLog" in error and "incomplete" in error
        assert "demo.Customer: 1 row(s)" in out

    def test_nothing_else_matching_is_still_not_a_clean_result(self, cluster, subject_log):
        Customer.objects.all().delete()
        cluster(_subject_es(search=True, count=True))

        out, error = _sar("delete", "--confirm")

        assert "demo.SearchLog" in error
        assert "No rows matched" not in out

    def test_a_never_written_index_is_empty_not_unreadable(self, cluster, subject_log):
        es = cluster(_subject_es())
        es.search.side_effect = _not_found()
        es.count.side_effect = _not_found()

        out, error = _sar("delete", "--confirm")

        assert error is None
        assert "Deleted 1 row(s) across 1 model(s)." in out

    def test_an_export_that_lost_es_midway_keeps_the_rest_and_fails(self, cluster, subject_log):
        es = cluster(_subject_es())
        answer = es.search.return_value
        es.search.side_effect = [answer, ConnectionError("refused"), ConnectionError("refused")]

        out, error = _sar("export")

        assert "demo.SearchLog" in error and "incomplete" in error
        assert "EXPORTED demo.Customer: 1 row(s)" in out
        [manifest] = subject_log.glob("sar_manifest_*.json")
        assert '"incomplete": [\n    "demo.SearchLog"' in manifest.read_text()
        assert not list(subject_log.glob("*searchlog*"))


def test_get_with_elasticsearch_off_is_still_does_not_exist(cluster):
    cluster(_es()).get.side_effect = ConnectionError("refused")

    with override_settings(ELASTICSEARCH_ENABLED=False), pytest.raises(SearchLog.DoesNotExist):
        EsQuerySet(SearchLog).get(pk=1)


def test_a_dry_run_with_only_an_unreadable_model_fails_without_deleting(cluster, subject_log):
    Customer.objects.all().delete()
    # The deleted customers' object history would be reported by the dry run too.
    SnapObjectVersion.objects.all().delete()
    es = cluster(_subject_es(search=True, count=True))

    out, error = _sar("delete")

    assert "demo.SearchLog" in error
    assert "DRY RUN" not in out
    es.delete.assert_not_called()


def test_a_short_es_export_is_removed_and_reported(cluster, subject_log):
    from snapadmin import exporting
    from snapadmin.models import SnapExportJob

    cluster(_subject_es())
    real = exporting._run_export_job

    def short(job_pk, context):
        job = SnapExportJob.objects.get(pk=job_pk)
        if job.model != "searchlog":
            return real(job_pk, context)
        SnapExportJob.objects.filter(pk=job_pk).update(
            status=SnapExportJob.Status.COMPLETED, total_rows=0
        )
        exporting.get_export_storage().save(
            exporting.export_file_name(job), BytesIO(b"[]")
        )

    with patch.object(exporting, "_run_export_job", short):
        out, error = _sar("export")

    assert "demo.SearchLog" in error
    assert not list(subject_log.glob("*searchlog*"))


ADMIN_PAGES = [("change", [5]), ("delete", [5]), ("history", [5])]


@pytest.mark.parametrize("name, args", ADMIN_PAGES)
def test_an_admin_page_read_during_an_outage_leads_to_the_index(cluster, admin_client, name, args):
    cluster(_es()).get.side_effect = ConnectionError("refused")

    with patch("snapadmin.models.logger.warning") as warning:
        response = admin_client.get(reverse(f"admin:demo_searchlog_{name}", args=args), follow=True)

    assert response.redirect_chain == [(reverse("admin:index"), 302)]
    assert [str(m) for m in response.context["messages"]] == [
        "The storage backend is unavailable."
    ]
    assert warning.call_args.args == ("admin_es_read_failed",)


def test_the_redirect_uses_the_admin_site_s_own_name(rf, admin_user):
    from django.contrib import admin

    from snapadmin.models import SnapSaveMixin

    class _Admin(SnapSaveMixin, admin.ModelAdmin):
        pass

    model_admin = _Admin(SearchLog, admin.AdminSite(name="elsewhere"))
    request = rf.get("/")

    def view(request):
        raise SnapEsUnavailable("down")

    with patch.object(model_admin, "message_user"), patch(
        "snapadmin.models.reverse", return_value="/elsewhere/"
    ) as resolve:
        response = model_admin._report_es_failure(request, view)

    resolve.assert_called_once_with("elsewhere:index")
    assert response.url == "/elsewhere/"


@pytest.mark.parametrize(
    "model, also_writes, wrapped",
    [(Customer, [], False), (Customer, [SearchLog], True), (SearchLog, [], True)],
    ids=["database", "es-only-inline", "es-only"],
)
def test_only_a_write_that_can_reach_es_only_rows_is_wrapped(rf, model, also_writes, wrapped):
    from django.contrib import admin
    from django.db import connection

    from snapadmin.models import SnapSaveMixin

    class _Admin(SnapSaveMixin, admin.ModelAdmin):
        pass

    model_admin = _Admin(model, admin.site)
    depth = len(connection.savepoint_ids)

    def view(request):
        return len(connection.savepoint_ids) - depth

    result = model_admin._report_es_failure(rf.post("/"), view, also_writes=also_writes)

    assert result == int(wrapped)


def test_a_database_admin_lets_the_exception_through(rf):
    from django.contrib import admin

    from snapadmin.models import SnapSaveMixin

    class _Admin(SnapSaveMixin, admin.ModelAdmin):
        pass

    def view(request):
        raise SnapEsUnavailable("from a project's own action")

    with pytest.raises(SnapEsUnavailable, match="own action"):
        _Admin(Customer, admin.site)._report_es_failure(rf.post("/"), view)


def test_the_changelist_reads_a_complete_ordering():
    """Django 6.1 asks ``totally_ordered`` before it adds a primary-key order; the
    attribute was missing, so every ``ES_ONLY`` list page crashed there."""
    assert EsQuerySet(SearchLog, []).order_by("-pk").totally_ordered is True
