"""
tests/test_es_mget.py — ``es_mget()`` (#39).
"""

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.db import models as django_models
from django.test import override_settings
from django.test.utils import isolate_apps

from demo.apps.shop.models import Product, SearchLog
from snapadmin import tenancy
from snapadmin.es import SnapEsUnavailable
from snapadmin.models import EsStorageMode, SnapModel


def _doc(pk, **source):
    return {"found": True, "_source": {"id": pk, **source}}


@pytest.fixture
def es():
    client = MagicMock()
    client.mget.return_value = {"docs": []}
    with (
        override_settings(ELASTICSEARCH_ENABLED=True),
        patch("snapadmin.es.mirror.EsMirrorMixin.get_es_client", return_value=client),
    ):
        yield client


@isolate_apps("snapadmin")
def _tenant_model():
    class MgetTenantWidget(SnapModel):
        name = django_models.CharField(max_length=50)
        tenant_id = tenancy.tenant_field()
        tenant_scoped = True
        es_storage_mode = EsStorageMode.ES_ONLY
        es_auto_mapping = True
        subject_path = None

        class Meta:
            app_label = "snapadmin"
            managed = False

    return MgetTenantWidget


def test_objects_by_key_and_missing_ones_left_out(es):
    es.mget.return_value = {"docs": [_doc(1, query="a"), {"found": False}]}

    found = SearchLog.es_mget([1, 2, 1])

    assert list(found) == [1]
    assert found[1].query == "a"
    assert es.mget.call_args.kwargs["body"] == {"ids": ["1", "2"]}


def test_requests_are_chunked(es):
    SearchLog.es_mget(range(1500))
    assert [len(c.kwargs["body"]["ids"]) for c in es.mget.call_args_list] == [1000, 500]


def test_no_keys_and_elasticsearch_off(es):
    assert SearchLog.es_mget([]) == {}
    with override_settings(ELASTICSEARCH_ENABLED=False):
        assert SearchLog.es_mget([1]) == {}
    es.mget.assert_not_called()


def test_a_missing_index_has_nothing(es):
    es.mget.return_value = {"docs": [{"error": {"type": "index_not_found_exception"}}]}
    assert SearchLog.es_mget([1]) == {}
    es.mget.side_effect = type("NotFoundError", (Exception,), {"__module__": "opensearchpy"})()
    assert SearchLog.es_mget([1]) == {}


@pytest.mark.parametrize(
    "failure",
    [
        {"side_effect": ConnectionError("gone")},
        {"return_value": {"docs": [{"error": "boom"}]}},
    ],
)
def test_any_other_error_raises(es, failure):
    es.mget.configure_mock(**failure)
    with pytest.raises(SnapEsUnavailable):
        SearchLog.es_mget([1])


def test_no_client():
    with (
        override_settings(ELASTICSEARCH_ENABLED=True),
        patch("snapadmin.es.mirror.EsMirrorMixin.get_es_client", side_effect=OSError("bad")),
        pytest.raises(SnapEsUnavailable),
    ):
        SearchLog.es_mget([1])


def test_tenancy(es):
    model = _tenant_model()
    es.mget.return_value = {"docs": [_doc(1, tenant_id="a"), _doc(2, tenant_id="b")]}

    assert model.es_mget([1, 2]) == {}
    with tenancy.use_tenant("a"):
        assert list(model.es_mget([1, 2])) == [1]
    with tenancy.use_all_tenants():
        assert list(model.es_mget([1, 2])) == [1, 2]


@pytest.mark.django_db
def test_a_model_with_a_table_asks_the_database():
    product = Product.objects.create(name="Db", price=Decimal("1.00"))
    with patch("snapadmin.es.mirror.EsMirrorMixin.get_es_client") as client:
        assert Product.es_mget(iter([product.pk, 987654])) == {product.pk: product}
    client.assert_not_called()
