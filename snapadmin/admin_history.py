"""
snapadmin/admin_history.py

The object-history page of a generated admin: every stored version of one object
with its field-level diff, and restoring one. Mixed into the generated
``ModelAdmin`` of a model with ``track_history`` (see :mod:`snapadmin.history`).
"""

from __future__ import annotations

from typing import Any

from django.contrib import messages
from django.contrib.admin.utils import unquote
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.http import Http404, HttpResponseNotAllowed, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.translation import gettext as _

from snapadmin import audit, history

PER_PAGE = 50


class SnapHistoryAdminMixin:
    """``<object_id>/versions/``: view permission to read, change permission to
    restore (add permission too for a deleted object)."""

    object_history_template = "snapadmin/object_history.html"

    def get_urls(self: Any):
        opts = self.model._meta
        return [
            path(
                "<path:object_id>/versions/",
                self.admin_site.admin_view(self.versions_view),
                name=f"{opts.app_label}_{opts.model_name}_versions",
            ),
            *super().get_urls(),  # type: ignore[misc]
        ]

    def _narrows_rows(self: Any, names: tuple[str, ...] = ("get_queryset",)) -> bool:
        """Whether project code overrides one of ``names``, by default the
        ``get_queryset`` that limits the rows per user."""
        for klass in type(self).__mro__:
            for name in names:
                if name in klass.__dict__:
                    # The function's module: a project may set it on a generated class.
                    module = getattr(klass.__dict__[name], "__module__", klass.__module__)
                    if module.split(".")[0] not in ("snapadmin", "django", "unfold"):
                        return True
        return False

    def _history_target(self: Any, request: Any, object_id: str) -> tuple[Any, str]:
        """``(row or None when deleted, key as stored)``; 404 for a row this
        admin does not show."""
        try:
            pk = self.model._meta.pk.to_python(unquote(object_id))
        except ValidationError:
            raise Http404 from None
        obj = self.get_object(request, object_id)
        if obj is None:
            if self.model._base_manager.filter(pk=pk).exists():
                raise Http404
            # A project's own row rule cannot be asked about a row that is gone.
            rules = ("get_queryset", "has_view_permission", "has_change_permission")
            if not request.user.is_superuser and self._narrows_rows(rules):
                raise Http404
            if not history.versions_for(self.model, pk).exists():
                raise Http404
        return obj, str(pk)

    def versions_view(self: Any, request, object_id):
        if request.method not in ("GET", "HEAD", "POST"):
            return HttpResponseNotAllowed(["GET", "HEAD", "POST"])
        obj, key = self._history_target(request, object_id)
        if not (self.has_view_permission(request, obj) or self.has_change_permission(request, obj)):
            raise PermissionDenied
        may_restore = self.has_change_permission(request, obj) and (
            obj is not None or self.has_add_permission(request)
        )
        if request.method == "POST":
            if not may_restore:
                raise PermissionDenied
            return self._restore(request, key, obj)

        opts = self.model._meta
        versions = history.versions_for(self.model, key)
        page = Paginator(versions, PER_PAGE).get_page(request.GET.get("p"))
        rows = list(page.object_list)
        older = versions.filter(id__lt=rows[-1].id).first() if rows else None
        items = []
        for version, previous in zip(rows, [*rows[1:], older][: len(rows)], strict=True):
            changes = history.diff_versions(version, previous, request.user)
            if version.action == version.Action.DELETED:
                shown = history.visible_snapshot(version, request.user)
                changes = {name: {"old": value, "new": None} for name, value in shown.items()}
            items.append({"version": version, "rows": audit.diff_rows(changes)})
        context = {
            **self.admin_site.each_context(request),
            "opts": opts,
            "title": _("Versions of %(name)s") % {"name": f"{opts.verbose_name} {key}"},
            "items": items,
            "page": page,
            "may_restore": may_restore,
            "changelist_url": reverse(
                f"admin:{opts.app_label}_{opts.model_name}_changelist",
                current_app=self.admin_site.name,
            ),
        }
        return TemplateResponse(request, "snapadmin/object_versions.html", context)

    def _restore(self: Any, request: Any, key: str, obj: Any) -> HttpResponseRedirect:
        try:
            version = history.versions_for(self.model, key).get(pk=int(request.POST["version"]))
            # What the change form shows read-only, a restore does not write.
            readonly = () if obj is None else self.get_readonly_fields(request, obj)
            result = history.restore_version(
                version,
                user=request.user,
                request=request,
                skip_fields=[name for name in readonly if isinstance(name, str)],
            )
        except (KeyError, ValueError, history.SnapObjectVersion.DoesNotExist):
            raise Http404 from None
        except ValidationError as exc:
            self.message_user(request, " ".join(exc.messages), messages.ERROR)
        else:
            self.message_user(request, _("The version was restored."), messages.SUCCESS)
            if result.skipped:
                self.message_user(
                    request,
                    _("Fields not restored: %(fields)s") % {"fields": ", ".join(result.skipped)},
                    messages.WARNING,
                )
        return HttpResponseRedirect(request.path)
