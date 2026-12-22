"""
tests/test_es_reference_sync.py

Rows the database changes by ``on_delete=SET_NULL`` / ``SET_DEFAULT`` / ``SET(...)``
send no signal, so their Elasticsearch documents used to keep the old key (#61).
"""

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.apps import apps as global_apps
from django.db import connection, models as django_models, transaction
from django.db.models.signals import pre_delete
from django.test import override_settings
from django.test.utils import CaptureQueriesContext, isolate_apps

from demo.apps.shop.models import Category, Product
from snapadmin import tenancy
from snapadmin.es import references
from snapadmin.models import EsStorageMode, SnapModel, suppress_es_delete_receiver
from snapadmin.registry import is_registered


class FakeBulk:
    """Stands in for ``elasticsearch.helpers``: keeps what would have been written."""

    def __init__(self):
        self.actions = []
        self.calls = 0
        self.errors = []
        self.exc = None

    def bulk(self, es, actions, **kwargs):
        self.calls += 1
        if self.exc:
            raise self.exc
        written = list(actions)
        self.actions.extend(written)
        return len(written), self.errors

    def documents(self):
        return {action["_id"]: action["_source"] for action in self.actions}


@pytest.fixture
def es_bulk():
    fake = FakeBulk()
    # The demo's mapping leaves the key out; a mirror that maps it is what goes stale.
    mapping = {**Product.es_mapping, "category": {"type": "long"}}
    with (
        override_settings(ELASTICSEARCH_ENABLED=True),
        patch.object(Product, "es_mapping", mapping),
        patch("snapadmin.es.mirror.bulk_helpers", return_value=fake),
        patch("snapadmin.es.mirror.EsMirrorMixin.get_es_client", return_value=MagicMock()),
    ):
        yield fake


def _categorised(category, name="Widget"):
    return Product.objects.create(name=name, price=Decimal("5.00"), category=category)


# ── The demo: Product (DUAL).category is SET_NULL ────────────────────────────


@pytest.mark.django_db
class TestSetNullOnTheDemo:
    def test_instance_delete_reindexes_the_product(
        self, es_bulk, django_capture_on_commit_callbacks
    ):
        category = Category.objects.create(name="Gone")
        product = _categorised(category)
        es_bulk.actions.clear()

        with django_capture_on_commit_callbacks(execute=True):
            category.delete()

        assert es_bulk.documents()[product.pk]["category"] is None

    def test_queryset_delete_reindexes_every_product_once(
        self, es_bulk, django_capture_on_commit_callbacks
    ):
        first, second = Category.objects.create(name="A"), Category.objects.create(name="B")
        products = [_categorised(first), _categorised(second)]
        es_bulk.actions.clear()
        es_bulk.calls = 0

        with django_capture_on_commit_callbacks(execute=True):
            Category.objects.filter(pk__in=[first.pk, second.pk]).delete()

        assert sorted(a["_id"] for a in es_bulk.actions) == sorted(p.pk for p in products)
        assert es_bulk.calls == 1

    def test_nothing_is_written_before_the_commit(
        self, es_bulk, django_capture_on_commit_callbacks
    ):
        category = Category.objects.create(name="Held")
        _categorised(category)
        es_bulk.actions.clear()

        with django_capture_on_commit_callbacks(execute=False):
            category.delete()

        assert es_bulk.actions == []

    def test_an_outage_never_fails_the_delete(self, es_bulk, django_capture_on_commit_callbacks):
        category = Category.objects.create(name="Down")
        _categorised(category)
        es_bulk.exc = ConnectionError("down")

        with django_capture_on_commit_callbacks(execute=True):
            category.delete()

        assert not Category.objects.filter(name="Down").exists()

    def test_elasticsearch_off_costs_no_extra_query(self):
        category = Category.objects.create(name="Off")
        _categorised(category)
        with override_settings(ELASTICSEARCH_ENABLED=False):
            with CaptureQueriesContext(connection) as context:
                category.delete()
        selects = [
            q["sql"]
            for q in context.captured_queries
            if q["sql"].startswith("SELECT") and 'FROM "shop_product" WHERE' in q["sql"]
        ]
        assert len(selects) <= 1  # Django's own collection for SET_NULL, not ours

    def test_suppressing_the_delete_receiver_still_refreshes(
        self, es_bulk, django_capture_on_commit_callbacks
    ):
        category = Category.objects.create(name="Purged")
        product = _categorised(category)
        es_bulk.actions.clear()

        with django_capture_on_commit_callbacks(execute=True), suppress_es_delete_receiver():
            category.delete()

        assert product.pk in es_bulk.documents()


def test_every_demo_mirrored_model_with_such_a_relation_is_connected():
    ignored = {
        django_models.CASCADE,
        django_models.PROTECT,
        django_models.RESTRICT,
        django_models.DO_NOTHING,
    }
    found = []
    for model in global_apps.get_models():
        if not is_registered(model) or not hasattr(model, "index_pks_in_es"):
            continue
        if not model._es_mirrors() or model.es_storage_mode == EsStorageMode.ES_ONLY:
            continue
        for field in model._meta.get_fields():
            if getattr(field, "concrete", False) and (field.many_to_one or field.one_to_one):
                if field.remote_field.on_delete in ignored:
                    continue
                target = field.related_model._meta.concrete_model
                assert (model, field.name) in references._REFERENCES[target]
                assert pre_delete.has_listeners(target)
                found.append(model)
    assert Product in found


# ── Shapes the demo does not have, on throwaway tables ───────────────────────


def _fallback_target():
    return None


@pytest.fixture(scope="module")
def shapes(django_db_setup, django_db_blocker):
    with isolate_apps("snapadmin") as isolated:

        class Target(django_models.Model):
            code = django_models.CharField(max_length=20, unique=True)

            class Meta:
                app_label = "snapadmin"

        class TargetProxy(Target):
            class Meta:
                app_label = "snapadmin"
                proxy = True

        class Base(SnapModel):
            owner = django_models.ForeignKey(
                Target, on_delete=django_models.SET_NULL, null=True, related_name="+"
            )
            subject_path = None

            class Meta:
                abstract = True

        class Holder(Base):
            fallback = django_models.ForeignKey(
                Target,
                on_delete=django_models.SET_DEFAULT,
                null=True,
                default=None,
                related_name="+",
            )
            chosen = django_models.ForeignKey(
                Target,
                on_delete=django_models.SET(_fallback_target),
                null=True,
                related_name="+",
            )
            by_code = django_models.ForeignKey(
                Target,
                on_delete=django_models.SET_NULL,
                null=True,
                to_field="code",
                related_name="+",
            )
            parent = django_models.ForeignKey(
                Target, on_delete=django_models.CASCADE, null=True, related_name="+"
            )
            tenant_id = tenancy.tenant_field()
            tenant_scoped = True
            es_storage_mode = EsStorageMode.DUAL
            es_auto_mapping = True

            class Meta:
                app_label = "snapadmin"

    with django_db_blocker.unblock(), connection.schema_editor() as editor:
        editor.create_model(Target)
        editor.create_model(Holder)
    both = [*global_apps.get_models(), *isolated.get_models()]
    with patch.object(references.apps, "get_models", return_value=both):
        references.connect_es_reference_receivers()
    try:
        yield Target, TargetProxy, Holder
    finally:
        references.connect_es_reference_receivers()
        with django_db_blocker.unblock(), connection.schema_editor() as editor:
            editor.delete_model(Holder)
            editor.delete_model(Target)


def _hold(Holder, **values):
    with tenancy.use_all_tenants():
        return Holder.objects.create(**values)


@pytest.mark.django_db
class TestOtherShapes:
    @pytest.mark.parametrize("field", ["owner", "fallback", "chosen", "by_code"])
    def test_each_kind_of_relation_is_reindexed(
        self, field, shapes, es_bulk, django_capture_on_commit_callbacks
    ):
        Target, _proxy, Holder = shapes
        target = Target.objects.create(code="t-1")
        holder = _hold(Holder, **{field: target}, tenant_id="a")
        es_bulk.actions.clear()

        with django_capture_on_commit_callbacks(execute=True):
            target.delete()

        assert es_bulk.documents()[holder.pk][field] is None

    def test_delete_through_a_proxy(self, shapes, es_bulk, django_capture_on_commit_callbacks):
        Target, TargetProxy, Holder = shapes
        target = Target.objects.create(code="t-2")
        holder = _hold(Holder, owner=target)
        es_bulk.actions.clear()

        with django_capture_on_commit_callbacks(execute=True):
            TargetProxy.objects.get(pk=target.pk).delete()

        assert es_bulk.documents()[holder.pk]["owner"] is None

    def test_each_document_keeps_its_own_tenant(
        self, shapes, es_bulk, django_capture_on_commit_callbacks
    ):
        Target, _proxy, Holder = shapes
        target = Target.objects.create(code="t-3")
        first = _hold(Holder, owner=target, tenant_id="a")
        second = _hold(Holder, owner=target, tenant_id="b")
        es_bulk.actions.clear()

        with django_capture_on_commit_callbacks(execute=True), tenancy.use_tenant("a"):
            target.delete()

        documents = es_bulk.documents()
        assert documents[first.pk]["tenant_id"] == "a"
        assert documents[second.pk]["tenant_id"] == "b"

    def test_cascaded_rows_are_not_written_back(
        self, shapes, es_bulk, django_capture_on_commit_callbacks
    ):
        Target, _proxy, Holder = shapes
        target = Target.objects.create(code="t-4")
        _hold(Holder, owner=target, parent=target)
        es_bulk.actions.clear()

        with django_capture_on_commit_callbacks(execute=True):
            target.delete()

        assert es_bulk.actions == []

    def test_a_rollback_writes_nothing_and_a_later_commit_still_works(
        self, shapes, es_bulk, django_capture_on_commit_callbacks
    ):
        Target, _proxy, Holder = shapes
        undone = Target.objects.create(code="t-5")
        kept = Target.objects.create(code="t-6")
        first, second = _hold(Holder, owner=undone), _hold(Holder, owner=kept)
        es_bulk.actions.clear()

        with django_capture_on_commit_callbacks(execute=True):
            with pytest.raises(RuntimeError), transaction.atomic():
                Target.objects.get(pk=undone.pk).delete()
                raise RuntimeError
        assert es_bulk.actions == []

        with django_capture_on_commit_callbacks(execute=True):
            kept.delete()
        documents = es_bulk.documents()
        assert documents[second.pk]["owner"] is None
        # The leftover of the rolled-back block is re-indexed with its unchanged value.
        assert documents[first.pk]["owner"] == undone.pk

    def test_a_target_nothing_points_at_registers_no_callback(
        self, shapes, es_bulk, django_capture_on_commit_callbacks
    ):
        Target = shapes[0]
        target = Target.objects.create(code="t-7")
        with django_capture_on_commit_callbacks() as callbacks:
            target.delete()
        assert callbacks == []


# ── index_pks_in_es() ────────────────────────────────────────────────────────


@pytest.mark.django_db
class TestIndexPksInEs:
    def test_writes_bulk_created_rows_in_chunks_and_skips_missing_ones(self, es_bulk):
        rows = Product.objects.bulk_create(
            [Product(name=f"B{i}", price=Decimal("1.00")) for i in range(3)]
        )
        es_bulk.actions.clear()

        assert Product.index_pks_in_es([*(r.pk for r in rows), 987654], chunk_size=2) is True

        assert set(es_bulk.documents()) == {r.pk for r in rows}

    def test_an_explicit_alias(self, es_bulk):
        row = Product.objects.create(name="Aliased", price=Decimal("1.00"))
        es_bulk.actions.clear()
        assert Product.index_pks_in_es([row.pk], using="default") is True
        assert set(es_bulk.documents()) == {row.pk}

    def test_rejected_documents_answer_false(self, es_bulk):
        row = Product.objects.create(name="Rejected", price=Decimal("1.00"))
        es_bulk.errors = [{"index": {"_id": row.pk}}]
        assert Product.index_pks_in_es([row.pk]) is False

    def test_an_outage_answers_false(self, es_bulk):
        es_bulk.exc = ConnectionError("down")
        assert Product.index_pks_in_es([1]) is False

    def test_elasticsearch_off_or_no_keys_does_nothing(self, es_bulk):
        assert Product.index_pks_in_es([]) is True
        with override_settings(ELASTICSEARCH_ENABLED=False):
            assert Product.index_pks_in_es([1]) is True
        assert es_bulk.calls == 0

    def test_es_only_is_refused(self):
        from demo.apps.shop.models import SearchLog

        with pytest.raises(ValueError):
            SearchLog.index_pks_in_es([1])

    def test_a_non_positive_chunk_size_is_refused(self):
        with pytest.raises(ValueError):
            Product.index_pks_in_es([1], chunk_size=0)

    def test_every_column_is_loaded_when_the_mapping_reads_more(self, es_bulk):
        row = Product.objects.create(name="Computed", price=Decimal("1.00"))
        es_bulk.actions.clear()
        with patch.object(Product, "es_reindex_only_fields", return_value=None):
            assert Product.index_pks_in_es([row.pk]) is True
        assert es_bulk.documents()[row.pk]["name"] == "Computed"
