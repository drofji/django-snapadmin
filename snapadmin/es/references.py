"""
snapadmin/es/references.py

Keep a mirrored row's document in step when the *database* changes its foreign
key: ``on_delete=SET_NULL``, ``SET_DEFAULT`` and ``SET(...)`` are applied with a
bulk ``UPDATE`` that sends no signal for the changed rows.
"""

from __future__ import annotations

from functools import partial
from typing import Any

from django.apps import apps
from django.conf import settings
from django.db import connections, models, transaction
from django.db.models.signals import pre_delete

from snapadmin.es.storage import EsStorageMode
from snapadmin.registry import is_registered

_DISPATCH_UID = "snapadmin.es_reference_refresh"
#: ``{concrete target model: [(mirrored model, foreign key name)]}``.
_REFERENCES: dict[type, list[tuple[Any, str]]] = {}
#: Senders currently connected, so a re-run can disconnect what it no longer needs.
_SENDERS: list[type] = []
_HOLDER = "_snapadmin_es_refresh"


def connect_es_reference_receivers() -> None:
    """Connect a ``pre_delete`` receiver to every model a mirrored row may be unlinked from.

    Called at the end of :func:`snapadmin.models.connect_es_delete_receivers`.
    Idempotent: the registry is rebuilt on each call.
    """
    for sender in _SENDERS:
        pre_delete.disconnect(sender=sender, dispatch_uid=_DISPATCH_UID)
    _SENDERS.clear()
    _REFERENCES.clear()

    # The row is not rewritten by these: it is deleted, or left as it was.
    untouched = [
        models.CASCADE,
        models.PROTECT,
        models.RESTRICT,
        models.DO_NOTHING,
        getattr(models, "DB_CASCADE", None),  # Django 6.1+
    ]
    all_models: list[Any] = list(apps.get_models())
    for model in all_models:
        if not is_registered(model) or not hasattr(model, "index_pks_in_es"):
            continue
        if not model._es_mirrors() or model.es_storage_mode == EsStorageMode.ES_ONLY:
            continue
        field: Any
        for field in model._meta.get_fields():
            if not getattr(field, "concrete", False):
                continue
            if not (field.many_to_one or field.one_to_one):
                continue
            if field.remote_field.on_delete in untouched:
                continue
            target = field.related_model._meta.concrete_model
            _REFERENCES.setdefault(target, []).append((model, field.name))

    # A delete through a proxy sends the signal with the proxy as sender.
    for sender in all_models:
        if sender._meta.concrete_model in _REFERENCES:
            pre_delete.connect(_collect_referencing_rows, sender=sender, dispatch_uid=_DISPATCH_UID)
            _SENDERS.append(sender)


def _collect_referencing_rows(sender: type, instance: Any, using: str, **kwargs: Any) -> None:
    """Remember which mirrored rows point at ``instance``; re-index them after the commit.

    The rows are read unscoped on purpose: the database update crosses tenants
    too. It does **not** honour :func:`~snapadmin.models.suppress_es_delete_receiver`,
    because the caller of that block clears only its own documents.
    """
    if not getattr(settings, "ELASTICSEARCH_ENABLED", False):
        return
    for model, name in _REFERENCES.get(instance._meta.concrete_model, ()):
        rows = model._base_manager.using(using).filter(**{name: instance})
        pks = list(rows.values_list("pk", flat=True))
        if not pks:
            continue
        connection = connections[using]
        holder = getattr(connection, _HOLDER, None)
        if holder is None:
            holder = {}
            setattr(connection, _HOLDER, holder)
        holder.setdefault(model, set()).update(pks)
        # One per event, never only one: a rolled-back savepoint drops its callbacks.
        transaction.on_commit(partial(_drain, using), using=using, robust=True)


def _drain(using: str) -> None:
    """Re-index everything collected on ``using``; later callbacks find nothing left.

    Leftovers of a rolled-back savepoint are harmless: re-indexing is idempotent.
    """
    connection = connections[using]
    holder = getattr(connection, _HOLDER, {})
    setattr(connection, _HOLDER, {})
    for model, pks in holder.items():
        model.index_pks_in_es(sorted(pks), using=using)
