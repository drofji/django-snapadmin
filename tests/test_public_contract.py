"""
Backward-compatibility contract for the public SnapAdmin API surface.

These tests pin the names, defaults and signatures that PyPI users rely on.
If one of them fails, you are about to ship a breaking change: either restore
compatibility or add a deprecation path, and update this contract deliberately
in the same commit.
"""

import inspect

import pytest
from django.urls import reverse
from django.utils.module_loading import import_string


# ─────────────────────────────────────────────────────────────────────────────
# Import surface: every public name must stay importable from its module
# ─────────────────────────────────────────────────────────────────────────────

PUBLIC_IMPORTS = [
    # Core models & managers
    "snapadmin.models.SnapModel",
    "snapadmin.EsMirrorMixin",
    "snapadmin.models.EsMirrorMixin",
    "snapadmin.admin.SnapGuardedInlineMixin",
    "snapadmin.admin.register_inline",
    "snapadmin.wizard.SnapWizardView",
    "snapadmin.wizard.WizardStep",
    "snapadmin.heartbeat.send_heartbeat",
    "snapadmin.heartbeat.last_backup_age_seconds",
    "snapadmin.tasks.send_heartbeat",
    "snapadmin.limits.login_guard",
    "snapadmin.limits.LoginAttempt",
    "snapadmin.limits.release",
    "snapadmin.limits.reset",
    "snapadmin.limits.login_unlock",
    "snapadmin.limits.DEFAULT_LOGIN_LIMITS",
    "snapadmin.login.LoginGuardMixin",
    "snapadmin.login.GuardedAuthenticationForm",
    "snapadmin.login.install_admin_login_guard",
    "snapadmin.tenancy.ALL_TENANTS",
    "snapadmin.models.APIToken",
    "snapadmin.models.ErrorEvent",
    "snapadmin.models.EsManager",
    "snapadmin.models.EsQuerySet",
    "snapadmin.models.EsStorageMode",
    "snapadmin.models.SnapPurgeError",
    "snapadmin.models.SnapPurgeResult",
    "snapadmin.models.SnapEsUnavailable",
    "snapadmin.models.SnapSaveMixin",
    "snapadmin.models.hash_token_key",
    # get_admin_fields()'s pinned return shape (#ADM2b)
    "snapadmin.models.AdminFieldSets",
    # Opting a plain models.Model in (#RFC1b)
    "snapadmin.models.snap_model",
    # A computed column as a method, on either door (#RFC1d)
    "snapadmin.models.snap_property",
    # The rest of snapadmin.models' defined surface (#SIMPL1f facade pin) — every name
    # actually defined in the module, not merely leaked in from an import. Pinned here so
    # the additive split behind the facade cannot silently drop one.
    "snapadmin.models.SnapadminAuditLog",
    "snapadmin.models.SnapJobBase",
    "snapadmin.models.SnapExportJob",
    "snapadmin.export_admin.SnapExportActionsMixin",
    "snapadmin.exporting.create_export_job",
    "snapadmin.exporting.get_export_source_spec",
    "snapadmin.exporting.user_can_start_export_source",
    "snapadmin.models.SnapReindexJob",
    "snapadmin.history.SnapObjectVersion",
    "snapadmin.history.SnapHistoryMiddleware",
    "snapadmin.history.RestoreResult",
    "snapadmin.history.versions_for",
    "snapadmin.history.version_changes",
    "snapadmin.history.visible_snapshot",
    "snapadmin.history.restore_version",
    "snapadmin.history.record_versions",
    "snapadmin.history.acting_as",
    "snapadmin.history.erasing",
    "snapadmin.reports.Report",
    "snapadmin.reports.reports_for",
    "snapadmin.reports.report_allowed",
    "snapadmin.reports.run_report",
    "snapadmin.models.SnapImportJob",
    "snapadmin.models.SnapModelAttributeEnum",
    "snapadmin.models.DjangoAdminClassAttributeEnum",
    "snapadmin.models.PIIMaskingAdminMixin",
    "snapadmin.models.formatted_id",
    # The post_delete → Elasticsearch cleanup wiring, and the escape hatch a
    # caller clearing the mirror in bulk uses instead (#EXT1h)
    "snapadmin.models.connect_es_delete_receivers",
    "snapadmin.models.suppress_es_delete_receiver",
    "snapadmin.models.reindexable_snapmodels",
    "snapadmin.models.run_reindex",
    "snapadmin.models.validate_allowed_models",
    "snapadmin.models.validate_allowed_scopes",
    "snapadmin.registry.register",
    "snapadmin.registry.is_registered",
    "snapadmin.registry.meta_for",
    "snapadmin.registry.get_model_meta",
    # Fields
    "snapadmin.fields.SnapField",
    "snapadmin.fields.SnapCharField",
    "snapadmin.fields.SnapTextField",
    "snapadmin.fields.SnapEmailField",
    "snapadmin.fields.SnapSlugField",
    "snapadmin.fields.SnapURLField",
    "snapadmin.fields.SnapUUIDField",
    "snapadmin.fields.SnapIntegerField",
    "snapadmin.fields.SnapPositiveIntegerField",
    "snapadmin.fields.SnapSmallIntegerField",
    "snapadmin.fields.SnapPositiveSmallIntegerField",
    "snapadmin.fields.SnapBigIntegerField",
    "snapadmin.fields.SnapPositiveBigIntegerField",
    "snapadmin.fields.SnapFloatField",
    "snapadmin.fields.SnapDecimalField",
    "snapadmin.fields.SnapDateField",
    "snapadmin.fields.SnapDateTimeField",
    "snapadmin.fields.SnapTimeField",
    "snapadmin.fields.SnapDurationField",
    "snapadmin.fields.SnapBooleanField",
    "snapadmin.fields.SnapJSONField",
    "snapadmin.fields.SnapGenericIPAddressField",
    "snapadmin.fields.SnapFileField",
    "snapadmin.fields.SnapImageField",
    "snapadmin.fields.SnapForeignKey",
    "snapadmin.fields.SnapOneToOneField",
    "snapadmin.fields.SnapManyToManyField",
    "snapadmin.fields.SnapRichTextField",
    "snapadmin.fields.SnapPhoneField",
    "snapadmin.fields.SnapColorField",
    "snapadmin.fields.SnapFunctionField",
    # Encrypted field family (#CRYPT1c) — ciphertext at rest, natural Python
    # value in application code. Each is its plain counterpart plus encryption,
    # so the import path and kwargs of the plain one keep applying.
    "snapadmin.fields.SnapEncryptedField",
    "snapadmin.fields.SnapBlindIndexField",
    "snapadmin.fields.SnapEncryptedCharField",
    "snapadmin.fields.SnapEncryptedTextField",
    "snapadmin.fields.SnapEncryptedEmailField",
    "snapadmin.fields.SnapEncryptedJSONField",
    "snapadmin.fields.SnapEncryptedIntegerField",
    "snapadmin.fields.SnapEncryptedDecimalField",
    "snapadmin.fields.SnapEncryptedDateField",
    "snapadmin.fields.SnapEncryptedDateTimeField",
    "snapadmin.fields.SnapStatusBadgeField",
    "snapadmin.fields.SnapStatusBadgeFieldChoice",
    "snapadmin.fields.snap_field",
    # Validators
    "snapadmin.validators.SnapPhoneValidator",
    "snapadmin.validators.SnapColorValidator",
    "snapadmin.validators.SnapFileValidator",
    # Admin helpers
    "snapadmin.admin.APITokenAdmin",
    "snapadmin.admin.ErrorEventAdmin",
    "snapadmin.admin.SnapTabularInline",
    "snapadmin.admin.SnapStackedInline",
    # 0.1.0b11 (#EXT3i): the built-in admins without a SnapModel.
    "snapadmin.admin.register_builtin_admins",
    # API layer
    "snapadmin.api.authentication.APITokenAuthentication",
    "snapadmin.api.views.DynamicModelViewSet",
    "snapadmin.api.views.APITokenViewSet",
    "snapadmin.api.views.ModelSchemaView",
    "snapadmin.api.health.HealthCheckView",
    # Views / infra
    "snapadmin.views.DashboardView",
    "snapadmin.logging_config.configure_logging",
    "snapadmin.logging_config.get_logger",
    # Error monitoring (v0.1.0a5)
    "snapadmin.middleware.SnapErrorMonitorMiddleware",
    "snapadmin.monitoring.record_error",
    "snapadmin.monitoring.maybe_send_spike_alert",
    "snapadmin.monitoring.send_error_digest",
    "snapadmin.monitoring.purge_expired_events",
    "snapadmin.monitoring.get_config",
    # 3-2-1 backups (v0.1.0a5)
    "snapadmin.backup.run_backup",
    "snapadmin.backup.run_due_backups",
    "snapadmin.backup.due_destinations",
    "snapadmin.backup.create_db_dump",
    "snapadmin.backup.get_backup_config",
    "snapadmin.backup.BackupError",
    # Integrator pass (v0.1.0a6)
    "snapadmin.api.authentication.get_api_authentication_classes",
    "snapadmin.api.authentication.SnapAPIAuthMixin",
    # #EXT1k — a project names this in REST_FRAMEWORK["EXCEPTION_HANDLER"], so the
    # dotted path is a configuration contract, not an internal helper.
    "snapadmin.api.exceptions.snap_exception_handler",
    "snapadmin.api.exceptions.as_drf_validation_error",
    "snapadmin.api.exceptions.DjangoValidationErrorMixin",
    "snapadmin.api.serializers.ModelCleanSerializerMixin",
    "snapadmin.api.authentication.token_has_scope",
    "snapadmin.etl.upsert_from_source",
    "snapadmin.etl.stale_sync",
    "snapadmin.etl.StaleSyncAbort",
]


@pytest.mark.parametrize("dotted_path", PUBLIC_IMPORTS)
def test_public_name_importable(dotted_path):
    assert import_string(dotted_path) is not None


@pytest.mark.parametrize("dotted_path", PUBLIC_IMPORTS)
def test_public_name_documented(dotted_path):
    """Everything on the public contract carries a docstring.

    This is the only documentation that reaches an installed package — it is what
    ``help()`` and an IDE tooltip show, with no network and no repository access.
    A new public name arrives undocumented by default, so the bar is enforced here
    rather than left to review.
    """
    obj = import_string(dotted_path)
    doc = (getattr(obj, "__doc__", None) or "").strip()
    assert doc, f"{dotted_path} is public but has no docstring"


# ─────────────────────────────────────────────────────────────────────────────
# SnapModel class-attribute defaults: users configure models by overriding
# these — renaming one or changing a default silently changes behaviour
# ─────────────────────────────────────────────────────────────────────────────

def test_snapmodel_attribute_defaults():
    from snapadmin.models import EsStorageMode, SnapModel

    expected = {
        "admin_enabled": True,
        "admin_read_only": False,
        "js_admin_files": [],
        "css_admin_files": [],
        "admin_overrides": {},
        "snap_inlines": [],
        "admin_tabs": [],
        "compressed_fields": False,
        "warn_unsaved_form": True,
        "list_filter_submit": True,
        "es_index_enabled": False,
        "es_storage_mode": EsStorageMode.DB_ONLY,
        "es_index_name": None,
        "es_mapping": None,
        "es_index_settings": None,
        "es_auto_mapping": False,
        "es_query_routing": True,
        "api_exclude_fields": [],
        "api_write_fields": None,
        "api_read_only": False,
        "api_http_method_names": None,
        "data_retention_days": None,
        "data_retention_field": "created_at",
        "data_retention_date_field": None,
        "offline_mode": False,
        "offline_cache_limit": 100,
        "list_per_page": 100,
        "list_max_show_all": 200,
        "show_full_result_count": True,
    }
    for name, default in expected.items():
        assert getattr(SnapModel, name) == default, f"SnapModel.{name} default changed"


def test_models_module_constants_pinned():
    """The bare module-level constants ``snapadmin.models`` defines (#SIMPL1f facade pin).

    These carry no ``__module__``/docstring of their own to pin via ``PUBLIC_IMPORTS``, so they
    are asserted here by value instead — the split must re-export the exact same values.
    """
    from snapadmin import models as m

    assert (m.TOKEN_KEY_LENGTH, m.TOKEN_PREFIX_LENGTH) == (40, 8)
    assert (m.ERROR_MESSAGE_MAX_LENGTH, m.ERROR_TRACEBACK_MAX_LENGTH) == (2000, 10000)
    assert (m.ADDITION, m.CHANGE, m.DELETION) == (1, 2, 3)


def test_esstoragemode_members():
    from snapadmin.models import EsStorageMode

    assert EsStorageMode.DB_ONLY.value == "db_only"
    assert EsStorageMode.DUAL.value == "dual"
    assert EsStorageMode.ES_ONLY.value == "es_only"


# ─────────────────────────────────────────────────────────────────────────────
# The admin extension surface (#ADM2b, #ADM2d): the names a project actually
# binds to when it extends the generated admin. Renaming one, or letting
# get_admin_fields()'s return shape drift, is a breaking change that must be
# announced rather than discovered at admin autodiscover.
# ─────────────────────────────────────────────────────────────────────────────

def test_get_admin_fields_returns_a_pinned_named_tuple():
    from snapadmin.models import AdminFieldSets

    assert AdminFieldSets._fields == (
        "form_fields", "list_display", "search_fields", "list_filter", "autocomplete_fields",
    )


@pytest.mark.django_db
def test_get_admin_fields_return_value_is_that_named_tuple():
    from demo.apps.shop.models import Product
    from snapadmin.models import AdminFieldSets

    result = Product.get_admin_fields()
    assert isinstance(result, AdminFieldSets)
    # Backward-compatible by construction: positional unpacking, indexing and
    # len() all still work exactly as they did with the bare 5-tuple.
    form_fields, list_display, search_fields, list_filter, autocomplete_fields = result
    assert result[0] is form_fields
    assert len(result) == 5


def test_admin_extension_surface_exists():
    """Every name SECURITY.md's public-API list promises for admin extension."""
    from snapadmin.models import SnapModel, formatted_id

    assert hasattr(SnapModel, "register_admin")
    assert hasattr(SnapModel, "admin_overrides")
    assert hasattr(SnapModel, "get_admin_fields")
    assert hasattr(SnapModel, "get_admin_media")
    assert callable(formatted_id)


# ─────────────────────────────────────────────────────────────────────────────
# Method signatures users call directly
# ─────────────────────────────────────────────────────────────────────────────

def _params(func) -> list[str]:
    return list(inspect.signature(func).parameters)


def test_search_method_signatures():
    from snapadmin.models import SnapModel

    assert _params(SnapModel.es_search) == ["query_string", "limit", "fields"]
    assert _params(SnapModel.snap_search) == ["query_string", "limit", "fields"]
    assert _params(SnapModel.es_filter) == ["query_string", "limit", "db_fallback", "query", "terms"]
    assert _params(SnapModel.es_aggregate) == ["fields", "size", "query_string", "db_fallback", "terms"]
    assert _params(SnapModel.es_count) == ["query_string", "db_fallback", "query", "terms"]
    assert _params(SnapModel.es_scan) == [
        "query_string", "page_size", "db_fallback", "source", "limit", "query", "terms",
    ]
    assert _params(SnapModel.es_reindex_all) == ["chunk_size"]
    assert _params(SnapModel.es_reindex_only_fields) == []
    assert _params(SnapModel.purge_expired) == ["now", "dry_run"]
    # The documented bulk path for clearing the mirror after a large delete
    # that skipped Model.delete() (#EXT1h)
    assert _params(SnapModel.delete_pks_from_es) == ["pks"]


def test_snap_model_decorator_signature():
    """The decorator's keywords *are* its API — dropping one breaks a user's model.

    Keyword-only and deliberately limited to the settings a plain model actually
    honours: no ``es_*`` keywords, because ``@snap_model`` attaches none of the
    machinery that would act on them. ``data_retention_*`` (#RFC1g row 2) attach
    the retention purge. ``subject_path``/
    ``is_data_subject``/``subject_identifier`` (#FUT4a/#FUT4b) are pure registry
    metadata — no runtime machinery needed — so they *are* accepted here, unlike
    the ``es_*`` family. ``shard_key`` (#SHARD1e) is the
    same shape of exception: pure registry metadata read by
    ``snapadmin.sharding.router.SnapAdminRouter``, no runtime machinery attached
    by the decorator itself.
    """
    from snapadmin.models import snap_model

    assert _params(snap_model) == [
        "api_exclude_fields", "api_write_fields", "api_read_only",
        "api_http_method_names", "api_filter_lookups", "api_default_text_lookups",
        "api_json_filters", "offline_mode", "offline_cache_limit", "search_fields",
        "subject_path", "is_data_subject", "subject_identifier", "shard_key",
        "data_retention_days", "data_retention_field", "data_retention_files",
        "data_retention_date_field",
        "track_history", "history_retention_days", "history_exclude_fields",
        "snap_reports",
        "admin_enabled", "admin_read_only", "admin_list_display_pk", "admin_tabs",
        "snap_inlines", "admin_mixins", "js_admin_files", "css_admin_files",
        "compressed_fields", "warn_unsaved_form", "list_filter_submit", "list_per_page",
        "list_max_show_all", "show_full_result_count",
    ]
    assert all(
        param.kind is inspect.Parameter.KEYWORD_ONLY
        for param in inspect.signature(snap_model).parameters.values()
    )


def test_snap_property_signature():
    """Mirrors SnapFunctionField's own constructor kwargs (#RFC1d) — dropping
    one silently changes what a decorated computed column can express."""
    from snapadmin.models import snap_property

    assert _params(snap_property) == [
        "verbose_name", "show_in_list", "show_in_form", "safe_html", "tab", "row", "help_text"
    ]
    assert all(
        param.kind is inspect.Parameter.KEYWORD_ONLY
        for param in inspect.signature(snap_property).parameters.values()
    )


def test_snap_background_context_signature():
    """The hook a project overrides for its own tenancy (#EXT3r); renaming it or
    a purpose would leave every override silently unused."""
    from snapadmin.models import SnapModel
    from snapadmin.tenancy import BACKGROUND_PURPOSES

    assert _params(SnapModel.snap_background_context) == ["purpose"]
    assert SnapModel.BACKGROUND_PURPOSES == ("retention", "reindex", "subject_request")
    assert BACKGROUND_PURPOSES == SnapModel.BACKGROUND_PURPOSES


def test_computed_column_defaults():
    """``show_in_form`` defaults to ``False`` since 0.1.0b11 (#EXT3o): it used to
    default to ``True`` and was never read, so flipping it changed nothing
    visible, while honouring the old default would have put every computed
    column into every change form on upgrade."""
    from snapadmin.fields import SnapFunctionField
    from snapadmin.models import snap_property

    for constructor in (SnapFunctionField.__init__, snap_property):
        defaults = {
            name: param.default for name, param in inspect.signature(constructor).parameters.items()
        }
        assert defaults["show_in_list"] is True
        assert defaults["show_in_form"] is False
        assert defaults["safe_html"] is False
        assert defaults["tab"] is None
        assert defaults["row"] is None


def test_registry_signatures():
    from snapadmin import registry

    assert _params(registry.register) == ["model", "meta"]
    assert _params(registry.is_registered) == ["model"]
    assert _params(registry.meta_for) == ["model"]
    assert _params(registry.get_model_meta) == ["model", "name", "default"]


def test_apitoken_signatures():
    from snapadmin.models import APIToken

    assert _params(APIToken.create_for_user) == [
        "user", "token_name", "allowed_models", "allowed_scopes", "expires_in_days",
        "tenant_id",
    ]
    assert _params(APIToken.can_access_model) == ["self", "app_label", "model_name"]
    assert _params(APIToken.rotate) == ["self", "request"]


def test_monitoring_signatures():
    from snapadmin.models import ErrorEvent
    from snapadmin.monitoring import record_error, send_error_digest

    assert _params(record_error) == ["request", "exception", "status_code"]
    assert _params(send_error_digest) == ["hours"]
    assert _params(ErrorEvent.record) == [
        "exception_class", "message", "path", "method", "status_code", "traceback_text",
    ]


def test_exporting_signatures():
    from snapadmin.exporting import get_export_source, run_export_job

    assert _params(run_export_job) == ["job_id"]
    assert _params(get_export_source) == ["job"]


def test_apitoken_user_fk_is_swappable():
    """APIToken must work with a custom AUTH_USER_MODEL — never hard-code auth.User."""
    from django.conf import settings as django_settings
    from snapadmin.models import APIToken

    field = APIToken._meta.get_field("user")
    assert field.deconstruct()[3]["to"] == django_settings.AUTH_USER_MODEL.lower()


def test_no_hardcoded_user_imports_in_package():
    """Custom user models break on `from django.contrib.auth.models import User`."""
    from pathlib import Path
    import snapadmin

    offenders = [
        str(path)
        for path in Path(snapadmin.__file__).parent.rglob("*.py")
        if "from django.contrib.auth.models import User" in path.read_text()
    ]
    assert offenders == []


def test_etl_and_auth_signatures():
    from snapadmin.etl import upsert_from_source
    from snapadmin.api.authentication import get_api_authentication_classes

    assert _params(upsert_from_source) == [
        "model", "rows", "unique_fields", "update_fields", "batch_size", "reindex",
    ]
    assert _params(get_api_authentication_classes) == []

    from snapadmin.etl import stale_sync

    assert _params(stale_sync) == [
        "model", "seen_keys", "key_field", "strategy", "last_seen_field", "run_started",
        "max_fraction", "on_exceed", "queryset", "dry_run",
    ]


def test_charfield_required_null_parity():
    """required=False → null=True for CharField, matching the other field types."""
    from snapadmin.fields import SnapCharField, SnapPhoneField, SnapColorField

    assert SnapCharField(max_length=10).null is True
    assert SnapCharField(max_length=10, required=True).null is False
    assert SnapPhoneField().null is True
    assert SnapColorField().null is True


def test_snap_field_deconstruct_round_trips_required():
    """A required Snap field must reconstruct to the same null/blank (stable migrations)."""
    from snapadmin.fields import SnapCharField, SnapIntegerField

    for field in (SnapCharField(max_length=10, required=True), SnapIntegerField(required=True)):
        name, path, args, kwargs = field.deconstruct()
        rebuilt = type(field)(*args, **kwargs)
        assert rebuilt.null is False and rebuilt.blank is False
    optional = SnapCharField(max_length=10)
    _, _, args, kwargs = optional.deconstruct()
    rebuilt = SnapCharField(*args, **kwargs)
    assert rebuilt.null is True and rebuilt.blank is True


def test_backup_signatures_and_defaults():
    from snapadmin.backup import get_backup_config, run_backup

    # ``ad_hoc`` and ``label`` are optional additions; their defaults keep the old behaviour.
    assert _params(run_backup) == ["destinations", "config", "ad_hoc", "label"]
    assert inspect.signature(run_backup).parameters["ad_hoc"].default is False
    assert inspect.signature(run_backup).parameters["label"].default is None
    config = get_backup_config()
    assert config.enabled is False          # backups are strictly opt-in
    assert config.keep == 7
    assert (config.local_every_hours, config.network_every_hours) == (24, 24)
    assert config.remote_every_hours == 168  # offsite weekly


# ─────────────────────────────────────────────────────────────────────────────
# Settings knobs: documented names with their documented defaults
# ─────────────────────────────────────────────────────────────────────────────

def test_error_monitoring_setting_defaults():
    from snapadmin.monitoring import get_config

    config = get_config()
    assert (config.enabled, config.alert_enabled, config.digest_enabled) == (True, True, True)
    assert config.alert_threshold == 20
    assert config.alert_window_minutes == 15
    assert config.digest_max_groups == 20
    assert config.retention_days == 30


def test_feature_toggle_setting_names_still_read():
    # snapadmin/urls.py must keep honouring these names — they are documented
    # kill-switches for each API surface.
    import snapadmin.urls as snap_urls

    source = inspect.getsource(snap_urls)
    for name in (
        "SNAPADMIN_REST_API_ENABLED",
        "SNAPADMIN_SWAGGER_ENABLED",
        "SNAPADMIN_GRAPHQL_ENABLED",
        "SNAPADMIN_GRAPHIQL_ENABLED",
    ):
        assert name in source, f"{name} is no longer honoured by snapadmin.urls"


# ─────────────────────────────────────────────────────────────────────────────
# URL names: reversing these must keep working for API consumers/templates
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "name,args",
    [
        ("model-list", ["demo", "Product"]),
        ("model-detail", ["demo", "Product", 1]),
        ("model-schema", []),
        ("api-health", []),
        ("api-token-list", []),
        ("api-schema", []),
        ("swagger-ui", []),
        ("redoc", []),
        ("graphql", []),
        ("offline-models", []),
        ("dashboard", []),
    ],
)
def test_url_names_reversible(name, args):
    assert reverse(name, args=args)


# ─────────────────────────────────────────────────────────────────────────────
# Blessed top-level re-exports (#STRUCT1): ``from snapadmin import SnapModel`` etc.
# must stay available and identical to the deep import path they alias.
# ─────────────────────────────────────────────────────────────────────────────

_BLESSED_REEXPORTS = {
    "snapadmin.models": [
        "SnapModel", "snap_model", "snap_property", "EsStorageMode", "APIToken",
        "SnapEsUnavailable", "SnapPurgeError",
    ],
    "snapadmin.fields": [
        "SnapField", "SnapCharField", "SnapTextField", "SnapEmailField", "SnapSlugField",
        "SnapURLField", "SnapUUIDField", "SnapIntegerField", "SnapPositiveIntegerField",
        "SnapPositiveSmallIntegerField", "SnapPositiveBigIntegerField", "SnapSmallIntegerField",
        "SnapBigIntegerField", "SnapFloatField", "SnapDecimalField", "SnapDateField",
        "SnapDateTimeField", "SnapTimeField", "SnapDurationField", "SnapFileField",
        "SnapImageField", "SnapBooleanField", "SnapJSONField", "SnapGenericIPAddressField",
        "SnapForeignKey", "SnapOneToOneField", "SnapManyToManyField", "SnapRichTextField",
        "SnapPhoneField", "SnapColorField", "SnapFunctionField", "SnapStatusBadgeField",
        "SnapStatusBadgeFieldChoice", "snap_field",
        "SnapEncryptedCharField", "SnapEncryptedTextField", "SnapEncryptedEmailField",
        "SnapEncryptedJSONField", "SnapEncryptedIntegerField", "SnapEncryptedDecimalField",
        "SnapEncryptedDateField", "SnapEncryptedDateTimeField", "SnapBlindIndexField",
    ],
    "snapadmin.validators": ["SnapPhoneValidator", "SnapColorValidator", "SnapFileValidator"],
    "snapadmin.wizard": ["SnapWizardView", "WizardStep"],
}


def test_blessed_reexports_alias_the_deep_paths():
    import importlib

    import snapadmin

    for module_path, names in _BLESSED_REEXPORTS.items():
        module = importlib.import_module(module_path)
        for name in names:
            top = getattr(snapadmin, name)              # from snapadmin import <name>
            deep = getattr(module, name)                # from <module> import <name>
            assert top is deep, f"snapadmin.{name} is not {module_path}.{name}"


def test_blessed_reexports_listed_in_all_and_dir():
    import snapadmin

    expected = {n for names in _BLESSED_REEXPORTS.values() for n in names}
    assert expected <= set(snapadmin.__all__)
    assert expected <= set(dir(snapadmin))


def test_every_lazy_export_is_pinned_for_docstring_coverage():
    """#AUDIT1b: a name in snapadmin._LAZY_EXPORTS without a matching deep path in
    PUBLIC_IMPORTS is invisible to test_public_name_documented — found 13 field
    classes in exactly this state (SnapSlugField, SnapDateField, …)."""
    import snapadmin

    missing = sorted(
        f"{module}.{name}" for name, module in snapadmin._LAZY_EXPORTS.items()
        if f"{module}.{name}" not in PUBLIC_IMPORTS
    )
    assert not missing, f"lazy-exported but undocumented (add to PUBLIC_IMPORTS): {missing}"


def test_unknown_top_level_attr_raises():
    import snapadmin

    with pytest.raises(AttributeError):
        snapadmin.ThisNameIsNotExported


# ─────────────────────────────────────────────────────────────────────────────
# #SIMPL1f: models.py's additive split. Each step re-exports the moved names
# from models.py unchanged — assert *identity*, not just presence, so a re-export
# that accidentally rebinds to a copy or a different object is caught.
# ─────────────────────────────────────────────────────────────────────────────

def test_es_module_reexports_are_identical_objects():
    from snapadmin import es, models

    for name in ("EsManager", "EsQuerySet", "EsStorageMode", "SnapEsUnavailable"):
        assert getattr(models, name) is getattr(es, name), f"snapadmin.models.{name} is not snapadmin.es.{name}"


def test_jobs_module_reexports_are_identical_objects():
    from snapadmin import jobs, models

    for name in ("SnapJobBase", "SnapExportJob", "SnapReindexJob", "SnapImportJob"):
        assert getattr(models, name) is getattr(jobs, name), f"snapadmin.models.{name} is not snapadmin.jobs.{name}"


def test_admin_gen_reexports_are_identical_objects():
    from snapadmin import admin_gen, models

    assert models.UNFOLD_INSTALLED is admin_gen.UNFOLD_INSTALLED
    assert models._wysiwyg_widget is admin_gen._wysiwyg_widget


def test_snap_model_admin_methods_come_from_admin_gen_mixin():
    """SnapModel's admin-generation methods (#SIMPL1f) resolve through AdminGenMixin,
    not a shadowing copy on SnapModel itself."""
    from snapadmin import admin_gen
    from snapadmin.models import SnapModel

    assert issubclass(SnapModel, admin_gen.AdminGenMixin)
    for name in ("get_admin_fields", "get_admin_media", "register_admin", "register_all_admins"):
        assert name in admin_gen.AdminGenMixin.__dict__
        assert name not in SnapModel.__dict__, f"SnapModel shadows {name} instead of inheriting it"


def test_token_touch_hook_signature():
    """The step a project overrides for a different record of token use (#EXT3l)."""
    from snapadmin.api.authentication import APITokenAuthentication

    assert _params(APITokenAuthentication.touch_token) == ["self", "token"]


def test_file_cleanup_flags_default_off():
    """``delete_replaced`` / ``delete_on_delete`` (#EXT3d) are destructive by nature,
    so they stay off unless a field asks — and add no migration either way."""
    from snapadmin.fields import SnapFileField, SnapImageField

    for field_class in (SnapFileField, SnapImageField):
        plain = field_class(upload_to="x/")
        flagged = field_class(upload_to="x/", delete_replaced=True, delete_on_delete=True)

        assert (plain.delete_replaced, plain.delete_on_delete) == (False, False)
        assert (flagged.delete_replaced, flagged.delete_on_delete) == (True, True)
        assert "delete_replaced" not in flagged.deconstruct()[3]
        assert "delete_on_delete" not in flagged.deconstruct()[3]
