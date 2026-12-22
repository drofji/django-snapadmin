"""
Server-rendered views for SnapAdmin.

``DashboardView`` is the staff-gated landing dashboard (system/health/version
summary, rendered from :mod:`snapadmin.diagnostics`-style data), and
``StaffRequiredMixin`` is the shared ``AccessMixin`` that restricts a view to staff
users. The REST/GraphQL API surfaces live under :mod:`snapadmin.api`; this module is
the small HTML side.
"""

import os
import platform

import structlog
from django.contrib.auth.mixins import AccessMixin
from django.views.generic import TemplateView
from django.conf import settings
from django.urls import NoReverseMatch, reverse
from django.db import connections
from django.db.utils import OperationalError
from django.utils.text import capfirst
from django.utils.translation import gettext_lazy as _

from snapadmin import __version__
from snapadmin.conf import (
    GRAPHQL_ENABLED_DEFAULT,
    REST_API_ENABLED_DEFAULT,
    get_setting,
)

logger = structlog.get_logger(__name__)

#: Display label per service-probe state. The raw state stays on the context as
#: ``status`` because the template turns it into a CSS class (``status-online``);
#: only ``status_label`` is shown to the reader.
SERVICE_STATUS_LABELS = {
    "online": _("online"),
    "offline": _("offline"),
    "disabled": _("disabled"),
}


class StaffRequiredMixin(AccessMixin):
    """Gate a view behind an authenticated staff user unless opted out.

    The dashboard exposes infrastructure details (hostname, processor, database
    name, service health, ``ALLOWED_HOSTS``), so it must not be world-readable by
    default. Access requires ``is_staff``; unauthenticated callers are sent to the
    login page and authenticated non-staff get a 403. Set
    ``SNAPADMIN_DASHBOARD_PUBLIC = True`` to serve it without any gate (e.g. an
    intentionally public status page).
    """

    def dispatch(self, request, *args, **kwargs):
        if get_setting("SNAPADMIN_DASHBOARD_PUBLIC", False):
            return super().dispatch(request, *args, **kwargs)
        user = request.user
        if not (user.is_authenticated and user.is_staff):
            # Anonymous → redirect to login; authenticated-but-not-staff → 403.
            self.raise_exception = user.is_authenticated
            return self.handle_no_permission()
        return super().dispatch(request, *args, **kwargs)


class DashboardView(StaffRequiredMixin, TemplateView):
    """
    Main SnapAdmin dashboard view providing system health monitoring,
    quick links, and environment details.
    """

    template_name = "snapadmin/dashboard.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # 1. Database & Integration Layer
        services = self._get_service_status()

        # 2. System Architecture & Environment
        env_details = self._get_environment_details()

        # 3. Cron Job Monitor
        cron_jobs = self._get_cron_jobs()

        # Dashboard Quick Links
        links = [
            {
                "name": _("Admin Panel"),
                "url": reverse("admin:index"),
                "icon": "admin_panel_settings",
            },
        ]

        rest_api_enabled = get_setting("SNAPADMIN_REST_API_ENABLED", REST_API_ENABLED_DEFAULT)
        graphql_enabled = get_setting("SNAPADMIN_GRAPHQL_ENABLED", GRAPHQL_ENABLED_DEFAULT)
        if rest_api_enabled:
            self._append_route(links, "api-root", _("REST API Root"), "api")
            # Swagger documents the REST API, so — like `urls.py` — it follows
            # REST's resolved value by default rather than hardcoding True,
            # which would otherwise claim Swagger is on when REST itself is off.
            if get_setting("SNAPADMIN_SWAGGER_ENABLED", rest_api_enabled):
                self._append_route(links, "swagger-ui", _("Swagger Docs"), "menu_book")

        if graphql_enabled:
            self._append_route(links, "graphql", _("GraphQL API"), "account_tree")

        # Registered Models
        from django.apps import apps
        from django.contrib import admin

        from snapadmin.registry import get_model_meta, is_registered
        from snapadmin.retention import retention_setting

        registered_models = []

        # Stats for charts
        chart_data = {"labels": [], "counts": []}

        from snapadmin.models import EsStorageMode

        for model in apps.get_models():
            if is_registered(model):
                # A model can opt out of the admin entirely (admin_enabled = False),
                # in which case it has no changelist to link to — reverse() would
                # raise NoReverseMatch and take the whole dashboard down with it.
                # Such a model isn't "managed" in any admin sense, so it is simply
                # not a dashboard card.
                if model not in admin.site._registry:
                    continue

                count = 0
                try:
                    count = model.objects.count() if model._meta.managed else 0
                except Exception as exc:
                    # One unreadable table (a pending migration, a dropped view)
                    # shows 0 on its card rather than taking the dashboard down.
                    logger.warning(
                        "dashboard_count_failed", model=model._meta.label, error=str(exc)
                    )

                es_mode = get_model_meta(model, "es_storage_mode", EsStorageMode.DB_ONLY)
                # capfirst on the *plural* name, not .title(): a card counts many
                # rows, and .title() both force-evaluates the lazy translation and
                # upper-cases every word — which mangles non-English names
                # ("журналы аудита" → "Журналы Аудита").
                label = capfirst(model._meta.verbose_name_plural)
                model_info = {
                    "name": label,
                    "app": model._meta.app_label,
                    "count": count,
                    "url": reverse(
                        f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist"
                    ),
                    "es_mode": es_mode.value if hasattr(es_mode, "value") else str(es_mode),
                    "retention_days": retention_setting(model, "data_retention_days"),
                }
                registered_models.append(model_info)
                # SnapAdmin's own models (tokens, audit log, jobs) never pass
                # is_registered(), so every model reaching here is a project's.
                chart_data["labels"].append(str(label))
                chart_data["counts"].append(count)

        context.update(
            {
                "services": services,
                "links": links,
                "registered_models": registered_models,
                "chart_data": chart_data,
                "env_details": env_details,
                "cron_jobs": cron_jobs,
                "debug": settings.DEBUG,
                "allowed_hosts": settings.ALLOWED_HOSTS,
                "version": __version__,
                "graphql_enabled": graphql_enabled,
            }
        )
        return context

    def _get_service_status(self):
        services = []

        # PostgreSQL Monitoring
        db_conn = connections['default']
        db_name = db_conn.settings_dict.get('NAME', 'unknown')
        db_status = "offline"
        try:
            db_conn.cursor()
            db_status = "online"
        except OperationalError:
            pass

        services.append(
            {
                "name": _("Database (%(name)s)") % {"name": db_name},
                "status": db_status,
                "status_label": SERVICE_STATUS_LABELS[db_status],
                "is_live": db_status == "online",
            }
        )

        # Elasticsearch Monitoring
        if getattr(settings, "ELASTICSEARCH_ENABLED", False):
            es_status = "offline"
            try:
                from elasticsearch import Elasticsearch

                url = getattr(settings, "ELASTICSEARCH_URL", "http://localhost:9200")
                es = Elasticsearch([url], request_timeout=1)
                if es.ping():
                    es_status = "online"
            except Exception as exc:
                # "offline" is the answer being computed; the cause goes to the log.
                logger.info("dashboard_es_ping_failed", error=str(exc))
        else:
            es_status = "disabled"
        # "Elasticsearch" is a product name — never translated.
        services.append(
            {
                "name": "Elasticsearch",
                "status": es_status,
                "status_label": SERVICE_STATUS_LABELS[es_status],
            }
        )

        return services

    @staticmethod
    def _append_route(links: list[dict[str, str]], route_name: str, label: str, icon: str) -> None:
        """Add a quick link for *route_name*, or nothing if that route is not mounted.

        Reversed rather than hardcoded: ``SNAPADMIN_URL_PREFIX`` relocates the whole
        surface, and a project is free to ``include(snapadmin.urls)`` somewhere other
        than ``/api/``, either of which turned the old literal ``/api/`` and
        ``/api/graphql/`` links into 404s on a dashboard that claimed the feature was on.

        A missing route is skipped instead of raising: the switch says the surface is
        enabled, but a project can enable it and still not include the URLconf, and a
        dashboard that 500s is worse than one short a link.
        """
        try:
            links.append({"name": label, "url": reverse(route_name), "icon": icon})
        except NoReverseMatch:
            logger.debug("dashboard_link_route_missing", route=route_name)

    def _get_environment_details(self):
        # Environment Detection
        is_docker = os.path.exists('/.dockerenv')
        if not is_docker and os.path.exists('/proc/self/cgroup'):
            with open('/proc/self/cgroup') as cgroup_file:
                is_docker = any('docker' in line for line in cgroup_file)

        return {
            # "Docker" is a product name; "Local" is prose and gets translated.
            "mode": "Docker" if is_docker else _("Local"),
            "os": f"{platform.system()} {platform.release()}",
            "hostname": platform.node(),
            "processor": platform.processor(),
        }

    def _get_cron_jobs(self):
        # Fetch from Celery Beat settings if available
        jobs = []
        beat_schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", {})

        for name, info in beat_schedule.items():
            jobs.append(
                {
                    "name": name,
                    "task": info.get("task"),
                    "schedule": str(info.get("schedule")),
                    "description": info.get("description") or _("No description provided."),
                }
            )

        return jobs
