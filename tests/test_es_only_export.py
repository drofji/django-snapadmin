"""
tests/test_es_only_export.py  –  an ES_ONLY model is exported from its index

Its manager answers with an ``EsQuerySet``, which has no ``values()``: every
export of such a model failed, so a subject export including one was always
incomplete.
"""

import csv
import json
from unittest.mock import MagicMock, patch

import pytest
from django.apps import apps
from django.test import override_settings

from demo.apps.shop.models import SearchLog
from snapadmin import exporting
from snapadmin.models import EsStorageMode, SnapExportJob

pytestmark = pytest.mark.django_db


def _doc(pk, **values):
    source = {"id": pk, "query": f"q{pk}", "results_count": pk, **values}
    return {"_source": source, "sort": [pk]}


def _es(*docs):
    """A client that pages ``docs`` with ``search_after``, as Elasticsearch does."""

    def search(index, body):
        after = body.get("search_after", [0])[0]
        page = [doc for doc in docs if doc["sort"][0] > after][: body["size"]]
        return {"hits": {"hits": page}}

    es = MagicMock()
    es.search.side_effect = search
    es.count.return_value = {"count": len(docs)}
    return es


@pytest.fixture
def cluster(tmp_path):
    patchers: list = []

    def _use(es, model=SearchLog):
        patcher = patch.object(model, "get_es_client", return_value=es)
        patcher.start()
        patchers.append(patcher)
        return es

    with override_settings(ELASTICSEARCH_ENABLED=True, SNAPADMIN_EXPORT_DIR=str(tmp_path)):
        yield _use
    for patcher in patchers:
        patcher.stop()


def _export(user, model=SearchLog, export_format="json", **fields):
    job = SnapExportJob.objects.create(
        app_label=model._meta.app_label,
        model=model._meta.model_name,
        export_format=export_format,
        requested_by=user,
        **fields,
    )
    exporting.run_export_job(job.pk)
    job.refresh_from_db()
    return job


def _rows(job):
    with open(exporting.output_path(job)) as handle:
        return [json.loads(line) for line in handle]


ES_ONLY_MODELS = [
    model
    for model in apps.get_models()
    if getattr(model, "es_storage_mode", None) == EsStorageMode.ES_ONLY
]


@pytest.mark.parametrize("model", ES_ONLY_MODELS, ids=lambda model: model._meta.label)
def test_every_es_only_model_can_be_exported(cluster, admin_user, model):
    """Class guard: review ``_EsOnlySource`` — an export path used the ORM."""
    cluster(_es(), model)

    job = _export(admin_user, model)

    assert (job.status, job.error) == (SnapExportJob.Status.COMPLETED, "")


def test_every_row_is_exported_past_the_search_limit(cluster, admin_user):
    cluster(_es(*(_doc(pk) for pk in range(1, 6))))

    with override_settings(SNAPADMIN_ES_SEARCH_LIMIT=2, SNAPADMIN_EXPORT_CHUNK_SIZE=2):
        job = _export(admin_user)

    assert [row["id"] for row in _rows(job)] == [1, 2, 3, 4, 5]
    assert (job.total_rows, job.processed_rows, job.cursor_pk) == (5, 5, "5")


def test_values_come_out_in_their_field_types(cluster, admin_user):
    cluster(_es(_doc(1, timestamp="2026-01-02T03:04:05+00:00", results_count=None)))

    [row] = _rows(_export(admin_user))

    assert row["timestamp"] == "2026-01-02 03:04:05+00:00"
    assert row["results_count"] is None


def test_a_field_the_index_does_not_hold_is_not_exported(cluster, admin_user):
    cluster(_es(_doc(1)))

    with patch.object(SearchLog, "es_auto_mapping", False), patch.object(
        SearchLog, "es_mapping", {"query": {"type": "keyword"}}
    ):
        job = _export(admin_user, export_format="csv")

    with open(exporting.output_path(job), newline="") as handle:
        assert list(csv.reader(handle)) == [["id", "query"], ["1", "q1"]]


@pytest.mark.parametrize(
    "filters, expected",
    [
        ({"query": "q2"}, [2]),
        ({"results_count__exact": "3"}, [3]),
        ({"pk": 2}, [2]),
        ({"id__in": [1, 3]}, [1, 3]),
    ],
)
def test_a_filter_is_applied(cluster, admin_user, filters, expected):
    cluster(_es(_doc(1), _doc(2), _doc(3)))

    job = _export(admin_user, filters=filters)

    assert [row["id"] for row in _rows(job)] == expected
    assert job.total_rows == len(expected)


@pytest.mark.parametrize("key", ["query__icontains", "results_count__gte", "no_such_field"])
def test_a_filter_it_cannot_apply_fails_the_job(cluster, admin_user, key):
    cluster(_es(_doc(1)))

    job = _export(admin_user, filters={key: "1"})

    assert job.status == SnapExportJob.Status.FAILED
    assert f"Export filter {key!r} cannot be applied" in job.error


def test_masked_values_are_masked_for_a_requester_without_pii_access(cluster, django_user_model):
    cluster(_es(_doc(1, query="secret@example.com")))
    user = django_user_model.objects.create_user("plain")

    with override_settings(SNAPADMIN_MASKED_FIELDS={"demo.SearchLog": ["query"]}):
        [row] = _rows(_export(user))

    assert "secret@example.com" not in row["query"]


def test_a_read_guarded_column_is_left_out(cluster, django_user_model):
    cluster(_es(_doc(1)))
    user = django_user_model.objects.create_user("plain")

    with patch.object(
        SearchLog, "api_field_permissions", {"query": {"read": "demo.no_such"}}, create=True
    ):
        [row] = _rows(_export(user))

    assert "query" not in row and row["id"] == 1


def test_an_outage_fails_the_job_and_leaves_no_file(cluster, admin_user, tmp_path):
    es = cluster(_es(_doc(1), _doc(2)))
    real = es.search.side_effect
    calls = []

    def second_page_fails(index, body):
        calls.append(body)
        if len(calls) > 1:
            raise ConnectionError("refused")
        return real(index, body)

    es.search.side_effect = second_page_fails

    with override_settings(SNAPADMIN_EXPORT_CHUNK_SIZE=1):
        job = _export(admin_user)

    assert job.status == SnapExportJob.Status.FAILED
    assert "Elasticsearch could not answer" in job.error
    assert not list(tmp_path.iterdir())


def test_elasticsearch_switched_off_is_not_an_empty_export(cluster, admin_user):
    with override_settings(ELASTICSEARCH_ENABLED=False):
        job = _export(admin_user)

    assert job.status == SnapExportJob.Status.FAILED
    assert "ELASTICSEARCH_ENABLED is off" in job.error


def test_a_redispatched_job_starts_over(cluster, admin_user, tmp_path):
    cluster(_es(_doc(1), _doc(2)))
    job = SnapExportJob.objects.create(
        app_label="demo",
        model="searchlog",
        export_format="json",
        requested_by=admin_user,
        status=SnapExportJob.Status.FAILED,
        file_name="again.json",
        cursor_pk="1",
        cursor_bytes=3,
        processed_rows=1,
    )
    (tmp_path / "again.json").write_text("old")

    exporting.run_export_job(job.pk)

    job.refresh_from_db()
    assert [row["id"] for row in _rows(job)] == [1, 2]
    assert job.processed_rows == 2


class TestStreamingEndpoint:
    """``GET .../export/`` used the manager: capped, and empty in an outage."""

    URL = "/api/models/demo/SearchLog/export/"

    def _ids(self, response):
        return [json.loads(line)["id"] for line in b"".join(response.streaming_content).splitlines()]

    def test_it_streams_past_the_search_limit(self, cluster, auth_client):
        cluster(_es(*(_doc(pk) for pk in range(1, 6))))

        with override_settings(SNAPADMIN_ES_SEARCH_LIMIT=2):
            assert self._ids(auth_client.get(self.URL)) == [1, 2, 3, 4, 5]
            assert self._ids(auth_client.get(self.URL, {"limit": 3})) == [1, 2, 3]

    def test_the_row_ceiling_counts_the_whole_index(self, cluster, auth_client):
        cluster(_es(*(_doc(pk) for pk in range(1, 6))))

        with override_settings(SNAPADMIN_ES_SEARCH_LIMIT=2, SNAPADMIN_EXPORT_MAX_ROWS=3):
            response = auth_client.get(self.URL)

        assert response.status_code == 413
        assert response.json()["count"] == 5

    def test_an_outage_is_a_503_not_an_empty_file(self, cluster, auth_client):
        es = MagicMock()
        es.search.side_effect = ConnectionError("down")
        cluster(es)

        assert auth_client.get(self.URL).status_code == 503

    def test_rows_narrowed_by_a_filter_backend_are_not_widened(self, cluster, auth_client):
        cluster(_es(*(_doc(pk) for pk in range(1, 6))))

        with patch(
            "snapadmin.api.views.DynamicModelViewSet.filter_queryset",
            lambda self, queryset: queryset.filter(pk=2),
        ):
            assert self._ids(auth_client.get(self.URL)) == [2]
