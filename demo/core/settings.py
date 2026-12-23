from pathlib import Path
from django.utils.translation import gettext_lazy as _
import os

import django

BASE_DIR = Path(__file__).resolve().parent.parent.parent

def static_lambda(path):
    from django.templatetags.static import static
    return static(path)

def reverse_lazy_lambda(viewname):
    from django.urls import reverse_lazy
    return reverse_lazy(viewname)


def env_bool(name, default):
    """Read a boolean environment variable, accepting the spellings people type.

    A bare ``os.getenv(name, 'True') == 'True'`` treats ``true``, ``TRUE``, ``1``
    and ``yes`` as *false*, which is merely annoying for a feature flag and unsafe
    for a security one: ``AWS_QUERYSTRING_AUTH=true`` would silently turn off URL
    signing and publish permanently readable media links.
    """
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')


SECRET_KEY = os.getenv('SECRET_KEY', 'django-insecure-dummy-key-for-tests')
DEBUG = env_bool('DEBUG', True)
ALLOWED_HOSTS = os.getenv('ALLOWED_HOSTS', '*').split(',')

# Refuse to boot a production configuration on a known-insecure key: a
# predictable SECRET_KEY breaks sessions, CSRF and password-reset tokens.
_INSECURE_KEYS = {
    'django-insecure-dummy-key-for-tests',
    'django-insecure-replace-this-with-a-real-secret-key-in-production',
}
if not DEBUG and SECRET_KEY in _INSECURE_KEYS:
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured(
        "DEBUG=False with a placeholder SECRET_KEY — set a real SECRET_KEY env var."
    )

INSTALLED_APPS = [
    # UI Customization
    'unfold',
    'unfold.contrib.filters',
    'unfold.contrib.forms',
    'unfold.contrib.inlines',
    'unfold.contrib.import_export',
    'unfold.contrib.guardian',
    'unfold.contrib.simple_history',

    # WYSIWYG
    'django_ckeditor_5',

    # Django Core
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    # SnapAdmin Stack
    'rest_framework',               # REQUIRED
    'drf_spectacular',              # REQUIRED
    'django_filters',               # REQUIRED
    'graphene_django',              # REQUIRED for GraphQL
    'admin_auto_filters',           # Optional extra: django-snapadmin[autocomplete-filter] (LGPL; core doesn't use it)
    'snapadmin',                    # REQUIRED

    # Celery result/beat storage (Django DB backend)
    'django_celery_beat',            # Celery Beat admin + DB-backed schedule
    'django_celery_results',         # Store task results in Django DB

    # Other modules
    'extra_settings',               # Optional extra: pip install django-snapadmin[extra-settings]

    # Local Apps
    'demo.apps.shop',                       # label stays "demo" (DemoConfig.label) — Testing
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    # WhiteNoise serves static files under gunicorn (DEBUG=False or no runserver).
    # Must sit directly after SecurityMiddleware.
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    # i18n: must sit after SessionMiddleware and before CommonMiddleware
    # so the active locale is resolved from the session/cookie/Accept-Language.
    'django.middleware.locale.LocaleMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    # Binds the current tenant (#FUT1) for row-level isolation — after
    # AuthenticationMiddleware so SNAPADMIN_TENANT_RESOLVER can read
    # request.user. See SNAPADMIN_TENANT_RESOLVER below.
    'snapadmin.tenancy.SnapTenantMiddleware',
    # Names the actor of the object history (track_history, snapadmin.W058).
    'snapadmin.history.SnapHistoryMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'demo.core.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'demo' / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                # Exposes `snapadmin_sso_providers` to the admin login override.
                'snapadmin.sso.sso_providers',
            ],
        },
    },
]

WSGI_APPLICATION = 'demo.core.wsgi.application'

DB_HOST = os.getenv('POSTGRES_HOST')
if DB_HOST:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.getenv('POSTGRES_DB', 'snapadmin'),
            'USER': os.getenv('POSTGRES_USER', 'snapadmin'),
            'PASSWORD': os.getenv('POSTGRES_PASSWORD', 'snapadmin'),
            'HOST': DB_HOST,
            'PORT': os.getenv('POSTGRES_PORT', '5432'),
        }
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / '.db.sqlite3',
        }
    }

# Restore drill target (opt-in): a throwaway database next to 'default' that
# `manage.py snapadmin_restore <bundle> --database restore_drill --confirm`
# restores into, leaving the live database untouched and printing the row count
# per table. On PostgreSQL the role only needs to own this database (no CREATEDB).
RESTORE_DRILL_DB_NAME = os.getenv('RESTORE_DRILL_DB_NAME', '').strip()
if RESTORE_DRILL_DB_NAME:
    DATABASES['restore_drill'] = (
        {**DATABASES['default'], 'NAME': RESTORE_DRILL_DB_NAME}
        if DB_HOST else
        {'ENGINE': 'django.db.backends.sqlite3', 'NAME': BASE_DIR / RESTORE_DRILL_DB_NAME}
    )

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

LANGUAGE_CODE = 'en'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

# i18n. SnapAdmin ships translation catalogs for these locales; a
# missing string falls back to English automatically. The admin language
# switcher (snapadmin/language_switcher.html) posts to django's set_language.
from django.utils.translation import gettext_lazy as _i18n  # noqa: E402
LANGUAGES = [
    ('en', _i18n('English')),
    ('ru', _i18n('Russian')),
    ('de', _i18n('German')),
    ('de-ch', _i18n('Swiss German')),
    ('fr', _i18n('French')),
    ('fr-ch', _i18n('Swiss French')),
    ('es', _i18n('Spanish')),
    ('it', _i18n('Italian')),
    ('pl', _i18n('Polish')),
    ('nl', _i18n('Dutch')),
]
# SnapAdmin's own catalogs live inside the package; Django also reads each app's
# locale/ dir, so this is mainly for a project-level override directory. Kept under
# demo/ (not the repo root) so the demo project stays self-contained and a stray
# `makemessages` doesn't drop an empty catalog dir at the top level.
LOCALE_PATHS = [BASE_DIR / 'demo' / 'locale']

STATIC_URL = 'static/'
STATICFILES_DIRS = []
STATIC_ROOT = BASE_DIR / ".staticfiles"

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# ------------------------------------------------------------------------------
# FILE STORAGE — local disk by default, S3-compatible object storage optionally
# ------------------------------------------------------------------------------
# Anything deployed on more than one container needs media (and often static) off
# the local filesystem: a file uploaded through instance A is a 404 on instance B,
# and a container restart loses it. This block switches Django 5+ STORAGES between
# the local default and any S3-compatible endpoint — AWS S3, Hetzner Object
# Storage, MinIO, Backblaze B2 — with the same variables; only the endpoint URL
# and region differ. See demo/dist.env for the per-provider values.
#
# Needs the (BSD-licensed, optional) django-storages package:
#     pip install "django-storages[s3]"
# Nothing is imported here — STORAGES takes a dotted path that Django resolves
# lazily — so leaving STORAGE_BACKEND=local keeps the dependency unnecessary.
#
# Hetzner Storage Box is NOT S3: it speaks SFTP/CIFS/WebDAV. Mount it and keep
# STORAGE_BACKEND=local, pointing MEDIA_ROOT at the mount — or, for backups only,
# use SNAPADMIN_BACKUP_SFTP_* which talks to it directly.
STORAGE_BACKEND = os.getenv('SNAPADMIN_STORAGE_BACKEND', 'local').strip().lower()

if STORAGE_BACKEND == 's3':
    AWS_ACCESS_KEY_ID = os.getenv('AWS_ACCESS_KEY_ID', '')
    AWS_SECRET_ACCESS_KEY = os.getenv('AWS_SECRET_ACCESS_KEY', '')
    AWS_STORAGE_BUCKET_NAME = os.getenv('AWS_STORAGE_BUCKET_NAME', '')
    # Empty for real AWS; set it for every other S3-compatible provider.
    AWS_S3_ENDPOINT_URL = os.getenv('AWS_S3_ENDPOINT_URL', '') or None
    AWS_S3_REGION_NAME = os.getenv('AWS_S3_REGION_NAME', '') or None
    # A CDN/custom domain in front of the bucket. Without it, django-storages
    # builds URLs against the bucket endpoint itself.
    AWS_S3_CUSTOM_DOMAIN = os.getenv('AWS_S3_CUSTOM_DOMAIN', '') or None
    # False → plain public URLs. Keep True for a private bucket so every link is
    # a time-limited signed URL (the safe default for user uploads).
    AWS_QUERYSTRING_AUTH = env_bool('AWS_QUERYSTRING_AUTH', True)
    AWS_QUERYSTRING_EXPIRE = int(os.getenv('AWS_QUERYSTRING_EXPIRE', '3600'))
    # Never overwrite an existing key: Django suffixes the name instead. Silent
    # overwrites are how one upload destroys another's file.
    AWS_S3_FILE_OVERWRITE = env_bool('AWS_S3_FILE_OVERWRITE', False)
    # Most modern buckets disable ACLs entirely; sending one then fails the PUT.
    AWS_DEFAULT_ACL = os.getenv('AWS_DEFAULT_ACL', '') or None
    AWS_S3_ADDRESSING_STYLE = os.getenv('AWS_S3_ADDRESSING_STYLE', 'virtual')

    STORAGES = {"default": {"BACKEND": "storages.backends.s3.S3Storage"}}

    # Static files are a separate decision: they are public, immutable and already
    # compressed by WhiteNoise, so serving them from the app is usually fine and
    # one less thing to break. Opt in when you want a CDN in front of them.
    if env_bool('SNAPADMIN_STATIC_ON_S3', False):
        # `location` keys the objects under static/ in the bucket. Without it they
        # land in the bucket root while STATIC_URL below still points at /static/,
        # so every {% static %} URL would 404.
        STORAGES["staticfiles"] = {
            "BACKEND": "storages.backends.s3.S3StaticStorage",
            "OPTIONS": {"location": "static"},
        }
        if AWS_S3_CUSTOM_DOMAIN:
            STATIC_URL = f"https://{AWS_S3_CUSTOM_DOMAIN}/static/"
    else:
        STORAGES["staticfiles"] = {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"}
else:
    # WhiteNoise: compress collected static files (gzip/brotli). No manifest, so a
    # missing reference never 500s the page.
    STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
    }

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

LOGIN_REDIRECT_URL = '/admin/'

# ------------------------------------------------------------------------------
# SNAPADMIN CONFIGURATION
# ------------------------------------------------------------------------------
# SNAPADMIN_PROFILE collapses the ~90 settings below to one line for a project
# that does not want to decide each one individually — "admin" (admin UI only,
# REST/GraphQL off) | "api" (REST + GraphQL on) | "full" (today's defaults).
# An explicit setting always wins over the profile, which is why this demo
# still declares every toggle below explicitly — "full" here is a documented
# no-op, kept only to dogfood the setting itself.
SNAPADMIN_PROFILE = os.getenv('SNAPADMIN_PROFILE', 'full')
# Feature toggles — each API surface can be switched off independently via .env
# (SNAPADMIN_REST_API_ENABLED=False removes all /api/ CRUD routes, etc.).
SNAPADMIN_REST_API_ENABLED = env_bool('SNAPADMIN_REST_API_ENABLED', True)
SNAPADMIN_SWAGGER_ENABLED = env_bool('SNAPADMIN_SWAGGER_ENABLED', True)
SNAPADMIN_GRAPHQL_ENABLED = env_bool('SNAPADMIN_GRAPHQL_ENABLED', True)
# Map a project's own viewset action to the model permission it needs; an action
# missing from SnapAdmin's built-in map is refused (never given the view floor).
# The demo adds no actions of its own, so it maps none.
SNAPADMIN_API_ACTION_PERMISSIONS = {}
# APIToken admin: unset (None) follows the APIs that accept tokens — offered while
# REST or GraphQL is on. True/False forces it; True for a project whose own views
# authenticate with snapadmin.api.authentication.APITokenAuthentication.
# An empty value (dist.env ships it empty) means unset, not False.
SNAPADMIN_TOKEN_ADMIN_ENABLED = (
    env_bool('SNAPADMIN_TOKEN_ADMIN_ENABLED', None)
    if os.getenv('SNAPADMIN_TOKEN_ADMIN_ENABLED', '').strip() else None
)
# Optional extra segment prepended to every snapadmin route (REST/Swagger/GraphQL),
# for projects whose mount point already collides (e.g. they own /api/). Empty = no-op.
SNAPADMIN_URL_PREFIX = os.getenv('SNAPADMIN_URL_PREFIX', '')
# Dashboard is staff-gated by default (it exposes infra details). True = public.
SNAPADMIN_DASHBOARD_PUBLIC = env_bool('SNAPADMIN_DASHBOARD_PUBLIC', False)
# When django-unfold is installed, SnapAdmin re-registers Django's stock User and
# Group admins with Unfold's theme + forms, so the built-in auth screens match the
# rest of the site (and the password row keeps its "Reset password" button — with
# Django's own forms, Unfold's template renders it empty). Only a registration that
# is *exactly* Django's is replaced, so a custom UserAdmin is never touched.
# False = leave the auth admin alone.
SNAPADMIN_THEME_AUTH_ADMIN = env_bool('SNAPADMIN_THEME_AUTH_ADMIN', True)
# Project-wide default for every SnapField's show_in_form, for a codebase adopting
# SnapAdmin onto models that never set it per field (unset fields would otherwise
# all resolve to False, generating an empty change form — see snapadmin.W015). An
# explicit per-field show_in_form= always wins. The demo declares every field
# explicitly, so this stays at the shipped default.
SNAPADMIN_SHOW_IN_FORM_DEFAULT = env_bool('SNAPADMIN_SHOW_IN_FORM_DEFAULT', False)
# The connectivity/offline layer (health poll, save-blocking guard, sidebar
# sync badge) is opt-in and defaults to False upstream (#JS2e) — it only loads
# when at least one registered model has offline_mode=True. The demo turns it
# on explicitly to dogfood Customer's offline_mode=True below.
SNAPADMIN_CONNECTIVITY_ENABLED = env_bool('SNAPADMIN_CONNECTIVITY_ENABLED', True)

# Strict Content-Security-Policy: status badges without style= (admin.js applies it).
SNAPADMIN_CSP_STRICT = env_bool('SNAPADMIN_CSP_STRICT', False)

# Try a policy in the browser console without blocking anything (Django 6+; no effect on 5.2).
# The policy lists what django-unfold itself needs: 'unsafe-eval' and inline styles.
DEMO_CSP_REPORT_ONLY = env_bool('DEMO_CSP_REPORT_ONLY', False)
if DEMO_CSP_REPORT_ONLY and django.VERSION >= (6, 0):
    from django.utils.csp import CSP

    MIDDLEWARE.insert(1, 'django.middleware.csp.ContentSecurityPolicyMiddleware')
    TEMPLATES[0]['OPTIONS']['context_processors'].append('django.template.context_processors.csp')
    SECURE_CSP_REPORT_ONLY = {
        'default-src': [CSP.SELF],
        'script-src': [CSP.SELF, CSP.UNSAFE_EVAL, CSP.NONCE],
        'style-src': [CSP.SELF, CSP.UNSAFE_INLINE],
        'img-src': [CSP.SELF, 'data:'],
    }

# --- API capacity & abuse protection -----------------------------------------
# These bound how much work one request can cost and how fast callers may issue
# them. Deliberately deployment-owned (.env / this file) rather than runtime-
# editable through the admin: they are operational controls, so relaxing one
# should go through the same review and rollout as the rest of the infra config.
# See demo/apps/shop/managed_settings.py for why they are excluded there.
# Default page size for the auto-generated REST API list endpoints.
SNAPADMIN_API_PAGE_SIZE = int(os.getenv('SNAPADMIN_API_PAGE_SIZE', '25'))
# Hard ceiling on a client-requested ?page_size= on the REST API.
SNAPADMIN_API_MAX_PAGE_SIZE = int(os.getenv('SNAPADMIN_API_MAX_PAGE_SIZE', '500'))
# Project-wide default lookup set for auto-generated REST text-field filters
# (CharField/TextField/EmailField/URLField/SlugField). Comma-separated; unset (the
# default, → None) uses the library default exact,icontains,startswith,in. Drop the
# non-indexable `icontains` here to make the index-friendly posture the default for
# every text field on every model at once — e.g. SNAPADMIN_API_TEXT_LOOKUPS=exact,startswith,in.
# A per-model SnapModel.api_default_text_lookups, then a per-field api_filter_lookups, override it.
SNAPADMIN_API_TEXT_LOOKUPS = (
    [s.strip() for s in os.getenv('SNAPADMIN_API_TEXT_LOOKUPS', '').split(',') if s.strip()]
    or None
)
# Filter-backend chain for the auto-generated model REST API. Comma-separated dotted
# paths; unset (the default, → None) uses the built-in chain
# [SnapAdminFilterBackend, SearchFilter, OrderingFilter]. Set it to plug in a custom
# django-filter FilterSet / backend without monkeypatching — list every backend you
# want, since it replaces the whole chain (like DRF's DEFAULT_FILTER_BACKENDS), e.g.
# SNAPADMIN_API_FILTER_BACKEND=myapp.filters.MyBackend,rest_framework.filters.OrderingFilter
SNAPADMIN_API_FILTER_BACKEND = (
    [s.strip() for s in os.getenv('SNAPADMIN_API_FILTER_BACKEND', '').split(',') if s.strip()]
    or None
)
# Strict query parameters (default on): a query parameter that is neither a declared
# filter nor one the API reads itself (search, ordering, page, page_size, format, and
# limit on export/) is answered with 400 naming it, instead of being dropped — a
# dropped filter returns every row with a 200. A parameter on a masked or read-gated
# field gets exactly the refusal a non-existent field gets. False restores the
# pre-0.1.0b11 silence.
SNAPADMIN_API_STRICT_QUERY_PARAMS = env_bool('SNAPADMIN_API_STRICT_QUERY_PARAMS', True)
# How often (seconds) an API token's last_used_at is written: at most once per interval, so
# a busy client does not add an UPDATE to every request. 0 writes on every request.
SNAPADMIN_API_TOKEN_TOUCH_INTERVAL = int(os.getenv('SNAPADMIN_API_TOKEN_TOUCH_INTERVAL', '60'))
# Extra query parameters strict mode accepts on purpose — e.g. a client's cache-buster
# (?_=1700000000) or a tracing id. Comma-separated; unset (the default) accepts none.
SNAPADMIN_API_EXTRA_QUERY_PARAMS = [
    s.strip() for s in os.getenv('SNAPADMIN_API_EXTRA_QUERY_PARAMS', '').split(',') if s.strip()
]
# Row-scan ceiling for api_json_filters on a backend WITHOUT native JSON containment
# (e.g. SQLite). List-membership there is a per-row Python scan, so past this many rows
# the filter returns HTTP 400 instead of risking OOM. Ignored on PostgreSQL/MySQL (the
# query is a lazy native JSON lookup there). Default 100000.
SNAPADMIN_API_JSON_FILTER_SCAN_CAP = int(os.getenv('SNAPADMIN_API_JSON_FILTER_SCAN_CAP', '100000'))
# Hard cap on the 'values' list length for the fetch-by route (POST
# /api/models/<app>/<Model>/fetch-by/) — an unbounded list is a DoS vector, so a
# request over this many values gets 400 rather than a truncation.
SNAPADMIN_FETCH_BY_MAX_VALUES = int(os.getenv('SNAPADMIN_FETCH_BY_MAX_VALUES', '10000'))
# API rate limits (e.g. '60/min'). 'off' switches a throttle off; an empty value
# means "not set" and keeps the default — never "off", the mistake an `or None`
# here used to make (SnapAdmin itself treats a blank value the same way and warns,
# snapadmin.W029).
def _throttle_rate(name, default):
    raw = os.getenv(name, default).strip()
    return None if raw.lower() == 'off' else (raw or default)


SNAPADMIN_THROTTLE_ANON = _throttle_rate('SNAPADMIN_THROTTLE_ANON', '60/min')
SNAPADMIN_THROTTLE_USER = _throttle_rate('SNAPADMIN_THROTTLE_USER', '600/min')
# Which CACHES entry snapadmin.limits.reserve() stores its window/concurrency/cooldown
# counters in — point it at a shared backend (Redis, Memcached, ...) before relying on
# quotas across more than one worker process. 'default' (LocMemCache here) is fine for
# this single-process demo.
SNAPADMIN_LIMITS_CACHE_ALIAS = os.getenv('SNAPADMIN_LIMITS_CACHE_ALIAS', 'default')
# Fake clock for snapadmin.limits windows in tests: a dotted path to a callable
# returning epoch seconds. None means time.time.
SNAPADMIN_LIMITS_CLOCK = None
# Extra throttles on the SnapAdmin API endpoints (demo/core/throttles.py): one
# counter per tenant, one for tokens holding the discount scope.
SNAPADMIN_API_THROTTLE_CLASSES = [
    'demo.core.throttles.DemoTenantThrottle',
    'demo.core.throttles.DemoScopeThrottle',
]
# True narrows the whole OpenAPI schema to the caller. The @snap_action entries
# are always per caller.
SNAPADMIN_SCHEMA_PER_CALLER = env_bool('SNAPADMIN_SCHEMA_PER_CALLER', False)
# Row ceiling on the synchronous streaming export before it answers 413 and
# steers the caller to the async export API (0 = unlimited).
SNAPADMIN_EXPORT_MAX_ROWS = int(os.getenv('SNAPADMIN_EXPORT_MAX_ROWS', '0'))
# Hard cap clamped onto an explicit ?limit= on the streaming export (0 = no clamp).
SNAPADMIN_EXPORT_LIMIT_MAX = int(os.getenv('SNAPADMIN_EXPORT_LIMIT_MAX', '0'))

# Smart ES query routing: `?search=` API requests on DUAL models run on
# Elasticsearch (fuzzy, relevance-ranked) instead of DB icontains. Global
# kill-switch; per-model opt-out via `es_query_routing = False`.
SNAPADMIN_ES_QUERY_ROUTING = env_bool('SNAPADMIN_ES_QUERY_ROUTING', True)
# Max hits fetched from ES per routed search / ES_ONLY listing.
SNAPADMIN_ES_SEARCH_LIMIT = int(os.getenv('SNAPADMIN_ES_SEARCH_LIMIT', '1000'))
# Project-wide default for the ES query layer's database fallback. True (default)
# keeps today's behaviour: es_filter/es_aggregate/es_count/es_scan silently fall
# back to the database when Elasticsearch is disabled or a query errors. Set False
# to make those methods raise SnapEsUnavailable instead — the safe posture on a
# large, DB-unindexable table where the fallback scan is worse than a clear
# failure. Overridable per call via db_fallback=True/False.
SNAPADMIN_ES_DB_FALLBACK = env_bool('SNAPADMIN_ES_DB_FALLBACK', True)

# Expose the X-Snap-Query-Backend header on list responses (elasticsearch|database).
SNAPADMIN_QUERY_BACKEND_HEADER = env_bool('SNAPADMIN_QUERY_BACKEND_HEADER', True)

# Project-wide deletion veto for the dynamic model API: dotted path to a
# Callable[[request, obj], bool]. Returning False makes DELETE respond 403.
# Combined (AND) with each model's own SnapModel.api_can_delete(request) hook.
# Unset (default) → deletes are governed solely by model permissions + hooks.
SNAPADMIN_API_DELETE_GUARD = os.getenv('SNAPADMIN_API_DELETE_GUARD') or None

# Run each model's own full_clean() (clean_fields + clean + constraints) on the
# API write path, so a cross-field rule holds in the API as it does in the admin.
# Off by default: turning it on starts rejecting writes the API used to accept.
# Per-model override: api_full_clean = True/False on the model wins over this.
SNAPADMIN_API_FULL_CLEAN = env_bool('SNAPADMIN_API_FULL_CLEAN', False)

# Admin-only HTTP endpoint to bulk-reindex ES-enabled SnapModels
# (POST /api/es/reindex/, IsAdminUser). Off by default; the endpoint 404s while
# disabled. When async is on, the reindex is offloaded to the
# snapadmin.run_es_reindex Celery task (needs Celery + a broker).
SNAPADMIN_REINDEX_API_ENABLED = env_bool('SNAPADMIN_REINDEX_API_ENABLED', False)
SNAPADMIN_REINDEX_API_ASYNC = env_bool('SNAPADMIN_REINDEX_API_ASYNC', False)
# Default for `snapadmin_reindex --tune` when neither --tune nor --no-tune is
# passed. False (default) keeps today's behaviour (tuning off); set True to make
# a mass load relax the index (refresh off, replicas 0) unless --no-tune overrides.
SNAPADMIN_REINDEX_TUNE_DEFAULT = env_bool('SNAPADMIN_REINDEX_TUNE_DEFAULT', False)

# Read-replica routing: alias (from DATABASES) that auto-generated read-only
# API list/retrieve querysets are pinned to via .using(). Writes always stay on
# 'default'. Empty / unknown alias → no routing (safe for single-DB installs).
SNAPADMIN_ANALYTICS_DB_ALIAS = os.getenv('SNAPADMIN_ANALYTICS_DB_ALIAS', '')

# Declarative multi-shard/read-replica database routing (snapadmin.sharding) — a
# separate, more general mechanism from the single-alias routing above. Left off
# here: the demo runs one database and has no reason to shard it. Shown as an
# example only; DSNs belong in environment variables, never hard-coded like this.
# SNAPADMIN_SHARDING = {
#     'ENABLED': True,
#     'STRATEGY': 'modulo',        # modulo | hash | range | custom
#     'SHARD_KEY': 'id',
#     'REPLICA_SELECTION': 'round_robin',
#     'HA_SETTINGS': {'AUTO_FAILOVER': True, 'FALLBACK_TO_PRIMARY': True},
#     'SHARDS': {
#         'shard_1': {
#             'PRIMARY': os.getenv('SHARD1_PRIMARY_DSN', ''),
#             'REPLICAS': [os.getenv('SHARD1_REPLICA_DSN', '')],
#         },
#     },
# }

# Enterprise SSO/OAuth2 login buttons. SnapAdmin only *renders* the
# providers you already wired into AUTHENTICATION_BACKENDS / URLconf — it adds no
# auth dependency. Exposed on the login page and at /api/sso-providers/.
# Format: {"<key>": {"label": "...", "url": "/accounts/<p>/login/", "icon": "..."}}.
SNAPADMIN_SSO_PROVIDERS = {}
# Optional allowlist for an absolute SNAPADMIN_SSO_PROVIDERS url's host. A provider
# entry pointing off-allowlist is dropped the same way one with no url at all is.
# Unset (the default) allows any absolute host — set this once you have providers
# with absolute URLs pointing at more than one trusted host.
SNAPADMIN_SSO_ALLOWED_HOSTS = []

# Wysiwyg HTML sanitizer. Rich-text field values are sanitized before being shown
# in the admin changelist (stored-XSS defense). Leave unset to use the built-in
# nh3 allowlist, or point this at a dotted path to your own Callable[[str], str].
# SNAPADMIN_HTML_SANITIZER = "myapp.security.clean_html"

# PII masking. Map "app_label.ModelName" → list of sensitive fields
# obfuscated in the admin + REST API for users lacking `snapadmin.view_raw_pii`
# (superusers always see raw). Empty → masking off.
# The demo dogfoods masking rather than leaving it switched off in the project that
# is meant to demonstrate it. `CustomerProfile.bio` is free text written about a
# person one hop from the data subject (Customer, subject_identifier = "email") —
# the kind of field that holds whatever a support agent happened to type, which is
# exactly what masking is for. Superusers always see raw values, so log in as a
# plain staff user to see the effect.
#
# Customer's own fields are deliberately left unmasked here: the package's masking
# suite uses that model as its fixture, so configuring it in the shipped demo
# settings would silently rewrite the baseline of 26 tests. That coupling is a
# latent problem in those tests rather than a reason to under-configure the demo —
# it is filed separately, and until it is fixed this model is the honest surface.
SNAPADMIN_MASKED_FIELDS = {
    'demo.CustomerProfile': ['bio'],
}

# Per-field masking rules. Says *how* each sensitive field is obfuscated (a regex
# "pattern"+"replacement", or a "replacement" on its own to redact the whole value)
# and which "permission" unlocks that one field — instead of the blanket
# `snapadmin.view_raw_pii`, which reveals every masked field of every model.
# Naming a field here also marks it sensitive, so this setting works on its own.
# The rule below redacts the value whole and unlocks it with one narrow permission
# instead of the blanket `snapadmin.view_raw_pii`, which would reveal every masked
# field of every model at once. Try it: log in as a non-superuser without
# `demo.view_customerprofile` and open the Customer Profiles changelist,
# /api/models/demo/CustomerProfile/ or an audit entry's diff.
SNAPADMIN_MASKING_RULES = {
    'demo.CustomerProfile': {
        'bio': {'replacement': '[redacted]', 'permission': 'demo.view_customerprofile'},
    },
}

# Who sees raw PII: a callable (user) -> bool, or its dotted path, replacing the
# snapadmin.view_raw_pii permission check (superusers stay unmasked, anonymous and
# inactive users stay masked; an error masks). Unset = the permission.
SNAPADMIN_PII_ACCESS_CHECK = os.getenv('SNAPADMIN_PII_ACCESS_CHECK') or None

# App labels whose masking above is written before the app is installed (a module
# rollout). A key of a listed app that is not installed yet is Info (snapadmin.I002),
# not the E001/E003 a typo gets; a listed app that is installed warns (W034).
# Comma-separated; unset (the default) excuses nothing.
SNAPADMIN_MASKING_PENDING_APPS = [
    s.strip() for s in os.getenv('SNAPADMIN_MASKING_PENDING_APPS', '').split(',') if s.strip()
]

# Field-level encryption (#CRYPT1). One dict configures the keyset that encrypted
# model fields are written and read with. Absent or empty = off: no encrypted
# column, no dependency imported, nothing to configure. The demo runs without it
# — this block documents the shape; a real deployment sets the key through the
# environment (SNAPADMIN_ENCRYPTION_KEYS in dist.env) or a mounted secret file,
# never in this file. Generate a key with `manage.py snapadmin_encryption_key`.
# CustomerProfile.tax_id is a SnapEncryptedCharField, so the demo needs a real
# keyset — an encrypted field with no key is a startup error (snapadmin.E018),
# deliberately, so a column that is supposed to hold ciphertext can never
# quietly receive plaintext instead.
#
# The value below is a **fixed, published, worthless** development key so that
# `snapadmin-demo` works the moment it is unpacked. It is in version control,
# which means it protects nothing: treat every value the demo encrypts as
# public. A real deployment sets SNAPADMIN_ENCRYPTION_KEYS in the environment
# (see dist.env), mounts a KEY_FILE, or points KEY_PROVIDER at a KMS/Vault
# lookup — the environment beats the literal below, so setting it is all it
# takes. Generate one with `manage.py snapadmin_encryption_key`.
SNAPADMIN_ENCRYPTION = {
    # Ordered: the FIRST key encrypts, EVERY key decrypts. Rotation = prepend
    # a new key, deploy, re-encrypt with `manage.py snapadmin_encrypt_fields
    # --rotate`, then drop the old one.
    "KEYS": [{
        "id": "demo",
        "key": "c25hcGFkbWluLWRlbW8ta2V5LW5vdC1hLXNlY3JldCE=",  # 32 bytes, base64url
    }],
    # Better: keep the material out of settings entirely. First hit wins.
    # "KEY_PROVIDER": "myapp.secrets.load_snapadmin_keys",  # KMS / Vault lookup
    # "KEY_FILE": "/run/secrets/snapadmin_encryption",      # mounted secret
    # A missing keyset is a startup error while any encrypted field exists.
    # Turning this off relaxes only that check — never the runtime guarantee.
    "STRICT": True,
}

# Admin-index nesting. Fold auto-generated sections into
# existing app groups, hide groups, or rename headings — no custom AdminSite.
# All empty → the index is left exactly as Django builds it.
SNAPADMIN_NESTED_APPS = {}   # {"snapadmin": "auth"} → move snapadmin models under "auth"
SNAPADMIN_HIDDEN_APPS = []   # ["silk"]            → drop these groups from the index
SNAPADMIN_APP_LABELS = {}    # {"auth": "Administration"} → rename a group's heading

# Audit trail (DORA / ISO 27001). Records every admin create/update/
# delete as an immutable SnapadminAuditLog (who/what/when + before/after diff).
# Export for a SIEM with `manage.py snapadmin_audit_export`.
SNAPADMIN_AUDIT_LOG_ENABLED = env_bool('SNAPADMIN_AUDIT_LOG_ENABLED', True)
SNAPADMIN_AUDIT_RETENTION_DAYS = int(os.getenv('SNAPADMIN_AUDIT_RETENTION_DAYS', '365'))
# Object history (track_history on Customer and Order): days a version is kept; 0 = no purge.
SNAPADMIN_HISTORY_RETENTION_DAYS = int(os.getenv('SNAPADMIN_HISTORY_RETENTION_DAYS', '365'))
# True declares that an external scheduler (cron, a Kubernetes CronJob) runs
# `manage.py snapadmin_purge_expired_data`, so snapadmin.W012 stops asking for a
# Celery Beat entry. The demo schedules the purge through Beat, so it stays False.
SNAPADMIN_PURGE_EXTERNAL = env_bool('SNAPADMIN_PURGE_EXTERNAL', False)

# Row-level multi-tenancy (#FUT1). Dotted path to a callable resolving the
# current tenant — request-scoped (admin/REST/GraphQL/offline cache) and
# job-submitter-scoped (async export/import) respectively; see
# snapadmin.tenancy and demo/core/tenancy.py for the demo's own
# (email-domain-based, illustrative-only) resolvers. Both unset → every
# tenant-scoped model (Order, here) is unreachable, the correct fail-closed
# default until a project configures one. Try it: create two staff users
# with different email domains, log in as each, and compare the Orders
# changelist — or set the X-Snapadmin-Demo-Tenant header on an API request.
SNAPADMIN_TENANT_RESOLVER = 'demo.core.tenancy.resolve_demo_tenant'
SNAPADMIN_TENANT_USER_RESOLVER = 'demo.core.tenancy.resolve_demo_tenant_for_user'
# Whether a user may hold an API token bound to a tenant (default None: such tokens are refused).
SNAPADMIN_TOKEN_TENANT_RESOLVER = 'demo.core.tenancy.resolve_demo_token_tenant'
# SNAPADMIN_TENANT_MODEL = "app_label.ModelName"  # default None: snapadmin.W040 off; the demo has no tenant model
# Hand the bound tenant to PostgreSQL for row-level-security policies (default None).
# SNAPADMIN_TENANT_BIND_HOOK = 'demo.core.tenancy.bind_demo_tenant_to_database'

# Failed-login limits. The demo's landing page always uses GuardedAuthenticationForm;
# the admin login is guarded only when switched on (default False).
SNAPADMIN_LOGIN_GUARD_ADMIN = env_bool('SNAPADMIN_LOGIN_GUARD_ADMIN', False)
# Failures per {period_seconds: count} and counter. Default None: the values below.
# SNAPADMIN_LOGIN_LIMITS = {"account_ip": {300: 5}, "account": {3600: 50}, "ip": {300: 30}}
# Behind a reverse proxy, name the client address the trusted proxy added (default
# None: REMOTE_ADDR). See the documentation, #login-guard.
# SNAPADMIN_CLIENT_IP_RESOLVER = 'myproject.net.client_ip'

# Name of this installation in alert subjects, e.g. "prod-eu" (default ""). (snapadmin.alerts)
SNAPADMIN_ALERT_SOURCE_NAME = os.getenv('SNAPADMIN_ALERT_SOURCE_NAME', '')

# Dead man's switch: ping an external monitor which alarms when the pings stop.
# Empty URL = off. A maximum backup age (hours) withholds the ping when backups
# are stale; empty = never withhold.
SNAPADMIN_HEARTBEAT_URL = os.getenv('SNAPADMIN_HEARTBEAT_URL', '').strip() or None
SNAPADMIN_HEARTBEAT_TIMEOUT = float(os.getenv('SNAPADMIN_HEARTBEAT_TIMEOUT') or '5')
_heartbeat_max_age = os.getenv('SNAPADMIN_HEARTBEAT_MAX_BACKUP_AGE_HOURS', '').strip()
SNAPADMIN_HEARTBEAT_MAX_BACKUP_AGE_HOURS = float(_heartbeat_max_age) if _heartbeat_max_age else None
# Fail --health-check when no Celery worker answers (default False).
SNAPADMIN_HEALTH_CELERY_PROBE = env_bool('SNAPADMIN_HEALTH_CELERY_PROBE', False)

# Large-dataset performance. Replace the changelist's expensive
# COUNT(*) with PostgreSQL's fast planner estimate on unfiltered listings of
# tables larger than the threshold; exact count everywhere else. Off → always
# exact. Only affects huge PG tables — small/filtered/other-DB views unchanged.
SNAPADMIN_ESTIMATED_COUNT = env_bool('SNAPADMIN_ESTIMATED_COUNT', True)
SNAPADMIN_ESTIMATED_COUNT_THRESHOLD = int(os.getenv('SNAPADMIN_ESTIMATED_COUNT_THRESHOLD', '100000'))

# Async background export. POST /api/exports/ enqueues a Celery job
# that streams a model's rows to CSV/JSON in resumable chunks; poll, cancel and
# download via the API. Requires Celery + a broker (runs inline under eager mode).
# export_format also accepts "xlsx" (a real workbook via openpyxl, installed here
# through demo/requirements.txt — the [xlsx] extra for a normal install). Try all
# three against the seeded shop data:
#   curl -H "Authorization: Token $TOKEN" -H "Content-Type: application/json" \
#        -d '{"app_label": "demo", "model": "Product", "export_format": "xlsx"}' \
#        http://localhost:8000/api/exports/
# Unlike csv/json, a workbook is written whole: an xlsx job does not resume from
# its checkpoint and a cancelled one leaves no partial file to download.
SNAPADMIN_EXPORT_ENABLED = env_bool('SNAPADMIN_EXPORT_ENABLED', True)
SNAPADMIN_EXPORT_CHUNK_SIZE = int(os.getenv('SNAPADMIN_EXPORT_CHUNK_SIZE', '1000'))
# Private on purpose, outside MEDIA_ROOT (snapadmin.W039). Web and worker must
# see the same directory — docker-compose.yml mounts one volume into both.
SNAPADMIN_EXPORT_DIR = os.getenv('SNAPADMIN_EXPORT_DIR', str(BASE_DIR / 'exports'))
# Dotted path to a django.core.files.storage.Storage subclass export files are
# published to and downloaded from. Unset (default) → local FileSystemStorage
# rooted at SNAPADMIN_EXPORT_DIR — set this in a split deployment where the web
# process and the Celery worker don't share a filesystem.
SNAPADMIN_EXPORT_STORAGE = os.getenv('SNAPADMIN_EXPORT_STORAGE', '')
# Named custom row sources for the async export; factory(job) returns a source with
# field_names()/count()/iter_batches(). A plain "name": "dotted.path" entry is only
# usable from code and `snapadmin_export`. The dict form also allows POST
# /api/exports/ {"source": name}, and with "admin": True an action on the model's
# admin. The demo's source emits a compact product catalogue line.
SNAPADMIN_EXPORT_SOURCES = {
    'product_catalog': {
        'factory': 'demo.apps.shop.export_sources.product_catalog_source',
        'model': 'demo.Product',
        'permission': 'demo.view_product',
        'label': 'Product catalogue',
        'admin': True,
    },
}
# Unset (default) — export/reindex job housekeeping is opt-in: set a positive
# integer to delete finished SnapExportJob/SnapReindexJob rows and their
# published files once they are this many days past finished_at (plus a sweep
# for any export file left behind with no job row at all). Runs from the same
# purge-expired-data beat entry as the GDPR/audit retention below — see #gdpr
# in the docs for the full table of what runs where.
SNAPADMIN_EXPORT_RETENTION_DAYS = int(os.getenv('SNAPADMIN_EXPORT_RETENTION_DAYS', '0')) or None

# Rows per snapadmin_import chunk — the checkpoint/resume granularity (see
# snapadmin.importing). Every row's write, the job's counters and the report's
# confirmed byte length commit together per chunk, so this is also the most a
# crash can lose.
SNAPADMIN_IMPORT_CHUNK_SIZE = int(os.getenv('SNAPADMIN_IMPORT_CHUNK_SIZE', '1000'))

# GraphQL security: require authentication + per-model view permission on every
# resolver (mirrors the REST API contract). Never disable in production.
SNAPADMIN_GRAPHQL_REQUIRE_AUTH = env_bool('SNAPADMIN_GRAPHQL_REQUIRE_AUTH', True)
# GraphiQL playground — defaults to DEBUG; keep it out of production.
SNAPADMIN_GRAPHIQL_ENABLED = env_bool('SNAPADMIN_GRAPHIQL_ENABLED', DEBUG)

# Admin-only user management API (/api/users/, /api/permissions/).
# Off by default; the demo enables it so the endpoints show up in Swagger.
SNAPADMIN_USER_API_ENABLED = env_bool('SNAPADMIN_USER_API_ENABLED', True)

# API authentication classes (dotted paths). Package default (unset) is
# SnapAdmin token auth only; the demo also enables SessionAuthentication so the
# browsable API and the admin-only user-management API work from a logged-in
# admin session. Add JWT here, e.g.:
#   rest_framework_simplejwt.authentication.JWTAuthentication
_SNAP_AUTH = os.getenv('SNAPADMIN_API_AUTHENTICATION_CLASSES', '')
if _SNAP_AUTH:
    SNAPADMIN_API_AUTHENTICATION_CLASSES = [c.strip() for c in _SNAP_AUTH.split(',') if c.strip()]
else:
    SNAPADMIN_API_AUTHENTICATION_CLASSES = [
        'snapadmin.api.authentication.APITokenAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ]

# ------------------------------------------------------------------------------
# EMAIL (required for SnapAdmin error alerts / daily digest)
# ------------------------------------------------------------------------------
# Console backend in DEBUG so alerts are visible without an SMTP server;
# real SMTP in production via the EMAIL_* env vars.
EMAIL_BACKEND = os.getenv(
    'EMAIL_BACKEND',
    'django.core.mail.backends.console.EmailBackend' if DEBUG
    else 'django.core.mail.backends.smtp.EmailBackend',
)
EMAIL_HOST = os.getenv('EMAIL_HOST', 'localhost')
EMAIL_PORT = int(os.getenv('EMAIL_PORT', '587'))
EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD', '')
EMAIL_USE_TLS = env_bool('EMAIL_USE_TLS', True)
DEFAULT_FROM_EMAIL = os.getenv('DEFAULT_FROM_EMAIL', 'snapadmin@localhost')

# ------------------------------------------------------------------------------
# ERROR MONITORING (optional email notifications)
# ------------------------------------------------------------------------------
# Records every unhandled exception / 5xx as an ErrorEvent (visible in the
# admin) and emails a spike alert when the 15-minute threshold is crossed.
SNAPADMIN_ERROR_MONITOR_ENABLED = env_bool('SNAPADMIN_ERROR_MONITOR_ENABLED', True)
if SNAPADMIN_ERROR_MONITOR_ENABLED:
    MIDDLEWARE.append('snapadmin.middleware.SnapErrorMonitorMiddleware')

# Spike alert: N errors within the window → one email per cooldown.
SNAPADMIN_ERROR_ALERT_ENABLED = env_bool('SNAPADMIN_ERROR_ALERT_ENABLED', True)
SNAPADMIN_ERROR_ALERT_THRESHOLD = int(os.getenv('SNAPADMIN_ERROR_ALERT_THRESHOLD', '20'))
SNAPADMIN_ERROR_ALERT_WINDOW_MINUTES = int(os.getenv('SNAPADMIN_ERROR_ALERT_WINDOW_MINUTES', '15'))
# Minimum gap between two spike-alert emails. Unset (the default) falls back to
# SNAPADMIN_ERROR_ALERT_WINDOW_MINUTES itself.
SNAPADMIN_ERROR_ALERT_COOLDOWN_MINUTES = int(
    os.getenv('SNAPADMIN_ERROR_ALERT_COOLDOWN_MINUTES', str(SNAPADMIN_ERROR_ALERT_WINDOW_MINUTES))
)
SNAPADMIN_ERROR_ALERT_EMAILS = [
    e.strip() for e in os.getenv('SNAPADMIN_ERROR_ALERT_EMAILS', '').split(',') if e.strip()
]

# Daily digest: grouped report of the last 24h, capped at MAX_GROUPS groups.
SNAPADMIN_ERROR_DIGEST_ENABLED = env_bool('SNAPADMIN_ERROR_DIGEST_ENABLED', True)
SNAPADMIN_ERROR_DIGEST_EMAILS = [
    e.strip() for e in os.getenv('SNAPADMIN_ERROR_DIGEST_EMAILS', '').split(',') if e.strip()
]
SNAPADMIN_ERROR_DIGEST_MAX_GROUPS = int(os.getenv('SNAPADMIN_ERROR_DIGEST_MAX_GROUPS', '20'))
SNAPADMIN_ERROR_DIGEST_HOUR = int(os.getenv('SNAPADMIN_ERROR_DIGEST_HOUR', '8'))
SNAPADMIN_ERROR_DIGEST_MINUTE = int(os.getenv('SNAPADMIN_ERROR_DIGEST_MINUTE', '0'))

# Health alert: email when a subsystem probe (DB / Elasticsearch / REST API / GraphQL,
# each skipped when its feature toggle is off) is down. Runs the same checks as
# `snapadmin_info --health-check` on a schedule (the send-health-alert Beat entry below,
# or `manage.py snapadmin_health_alert` from cron). Recipients fall back to
# SNAPADMIN_ERROR_ALERT_EMAILS; a persistent outage emails at most once per cooldown window.
SNAPADMIN_HEALTH_ALERT_ENABLED = env_bool('SNAPADMIN_HEALTH_ALERT_ENABLED', True)
SNAPADMIN_HEALTH_ALERT_EMAILS = [
    e.strip() for e in os.getenv('SNAPADMIN_HEALTH_ALERT_EMAILS', '').split(',') if e.strip()
]
SNAPADMIN_HEALTH_ALERT_COOLDOWN_MINUTES = int(
    os.getenv('SNAPADMIN_HEALTH_ALERT_COOLDOWN_MINUTES', '60')
)

# Startup report: one block on stderr saying which SnapAdmin capabilities are on, off,
# or switched on without their extra installed, plus the dependency-licence verdict.
# "auto" (default) prints it for runserver under DEBUG only; True prints it in every
# process except machine-read commands (as one JSON line, event `snapadmin.startup`,
# when stderr is not a terminal and DEBUG is off); False never. Configuration
# only — PROBES = True adds the DB / Elasticsearch / API health probes (a connection
# each, at boot). `manage.py snapadmin_info --startup` prints the same block.
# An unrecognised spelling is passed through so snapadmin.W027 names it.
_startup_report = os.getenv('SNAPADMIN_STARTUP_REPORT', 'auto').strip()
SNAPADMIN_STARTUP_REPORT = {
    '': 'auto', 'auto': 'auto',
    '1': True, 'true': True, 'yes': True, 'on': True,
    '0': False, 'false': False, 'no': False, 'off': False,
}.get(_startup_report.lower(), _startup_report)
SNAPADMIN_STARTUP_REPORT_PROBES = env_bool('SNAPADMIN_STARTUP_REPORT_PROBES', False)

# Alert channels: the three alerts above (spike, digest, health) are delivered by
# email *and* by any chat webhook listed here — Slack, Discord and Teams incoming
# webhooks, the Telegram Bot API, or a plain JSON POST ({'type': 'json'}). Posted
# with the standard library, so no extra dependency. Thresholds, grouping and the
# cooldowns are shared by every channel: a webhook changes where an alert goes,
# never how often it fires. A URL here is a credential — keep it in the environment.
SNAPADMIN_ALERT_EMAIL_ENABLED = env_bool('SNAPADMIN_ALERT_EMAIL_ENABLED', True)
SNAPADMIN_ALERT_WEBHOOK_TIMEOUT = float(os.getenv('SNAPADMIN_ALERT_WEBHOOK_TIMEOUT', '5'))
SNAPADMIN_ALERT_WEBHOOKS = []
for _webhook_type in ('slack', 'discord', 'teams'):
    _webhook_url = os.getenv(f'SNAPADMIN_ALERT_{_webhook_type.upper()}_WEBHOOK', '').strip()
    if _webhook_url:
        SNAPADMIN_ALERT_WEBHOOKS.append({'type': _webhook_type, 'url': _webhook_url})
if os.getenv('SNAPADMIN_ALERT_TELEGRAM_TOKEN', '').strip():
    SNAPADMIN_ALERT_WEBHOOKS.append({
        'type': 'telegram',
        'token': os.getenv('SNAPADMIN_ALERT_TELEGRAM_TOKEN', '').strip(),
        'chat_id': os.getenv('SNAPADMIN_ALERT_TELEGRAM_CHAT_ID', '').strip(),
        # Outages only — the daily digest would be noise in a chat used for paging.
        'events': ['health', 'error_spike'],
    })

# ErrorEvent rows older than this are purged by the digest task.
SNAPADMIN_ERROR_RETENTION_DAYS = int(os.getenv('SNAPADMIN_ERROR_RETENTION_DAYS', '30'))

# ------------------------------------------------------------------------------
# 3-2-1 DATABASE BACKUPS (optional)
# ------------------------------------------------------------------------------
# Three destinations, each with its own frequency: LOCAL dir on this server,
# NETWORK dir (a mounted share on another server), REMOTE offsite FTP.
SNAPADMIN_BACKUP_ENABLED = env_bool('SNAPADMIN_BACKUP_ENABLED', False)
SNAPADMIN_BACKUP_KEEP = int(os.getenv('SNAPADMIN_BACKUP_KEEP', '7'))
# Grandfather-father-son tiers beside KEEP (#EXT3u): additionally keep the newest
# backup of each of the N most recent days / ISO weeks / months that have one.
# 0 (the default) switches a tier off — KEEP alone is then exactly the old rule.
SNAPADMIN_BACKUP_KEEP_DAILY = int(os.getenv('SNAPADMIN_BACKUP_KEEP_DAILY', '0'))
SNAPADMIN_BACKUP_KEEP_WEEKLY = int(os.getenv('SNAPADMIN_BACKUP_KEEP_WEEKLY', '0'))
SNAPADMIN_BACKUP_KEEP_MONTHLY = int(os.getenv('SNAPADMIN_BACKUP_KEEP_MONTHLY', '0'))
# Off: each destination's window is measured from its last *actual* run, so the
# backup hour creeps forward by however long each run takes. On: the window is
# measured from the planned slot, pinning the schedule to the clock time of the
# first run. Missed slots collapse into one catch-up run, not a burst.
SNAPADMIN_BACKUP_ALIGN_TO_SCHEDULE = env_bool('SNAPADMIN_BACKUP_ALIGN_TO_SCHEDULE', False)

SNAPADMIN_BACKUP_LOCAL_DIR = os.getenv('SNAPADMIN_BACKUP_LOCAL_DIR', str(BASE_DIR / 'backups'))
SNAPADMIN_BACKUP_LOCAL_EVERY_HOURS = int(os.getenv('SNAPADMIN_BACKUP_LOCAL_EVERY_HOURS', '24'))

SNAPADMIN_BACKUP_NETWORK_DIR = os.getenv('SNAPADMIN_BACKUP_NETWORK_DIR', '')
SNAPADMIN_BACKUP_NETWORK_EVERY_HOURS = int(os.getenv('SNAPADMIN_BACKUP_NETWORK_EVERY_HOURS', '24'))

SNAPADMIN_BACKUP_FTP_HOST = os.getenv('SNAPADMIN_BACKUP_FTP_HOST', '')
SNAPADMIN_BACKUP_FTP_PORT = int(os.getenv('SNAPADMIN_BACKUP_FTP_PORT', '21'))
SNAPADMIN_BACKUP_FTP_USER = os.getenv('SNAPADMIN_BACKUP_FTP_USER', '')
SNAPADMIN_BACKUP_FTP_PASSWORD = os.getenv('SNAPADMIN_BACKUP_FTP_PASSWORD', '')
SNAPADMIN_BACKUP_FTP_DIR = os.getenv('SNAPADMIN_BACKUP_FTP_DIR', '/')
SNAPADMIN_BACKUP_FTP_TLS = env_bool('SNAPADMIN_BACKUP_FTP_TLS', False)
SNAPADMIN_BACKUP_REMOTE_EVERY_HOURS = int(os.getenv('SNAPADMIN_BACKUP_REMOTE_EVERY_HOURS', '168'))

# Copy 3 (alternative) — SFTP over SSH; needs the optional paramiko dependency.
SNAPADMIN_BACKUP_SFTP_HOST = os.getenv('SNAPADMIN_BACKUP_SFTP_HOST', '')
SNAPADMIN_BACKUP_SFTP_PORT = int(os.getenv('SNAPADMIN_BACKUP_SFTP_PORT', '22'))
SNAPADMIN_BACKUP_SFTP_USER = os.getenv('SNAPADMIN_BACKUP_SFTP_USER', '')
SNAPADMIN_BACKUP_SFTP_PASSWORD = os.getenv('SNAPADMIN_BACKUP_SFTP_PASSWORD', '')
SNAPADMIN_BACKUP_SFTP_KEY_FILE = os.getenv('SNAPADMIN_BACKUP_SFTP_KEY_FILE', '')
# Where to read the server's host key from. Empty = paramiko's default,
# ~/.ssh/known_hosts expanded against the HOME of whoever runs the process —
# which in a container is usually root, not the image's service user. Set this
# to the file's real path and the lookup stops depending on HOME.
SNAPADMIN_BACKUP_SFTP_KNOWN_HOSTS = os.getenv('SNAPADMIN_BACKUP_SFTP_KNOWN_HOSTS', '')
# Relative to the SSH *login* directory, not the filesystem root — an absolute
# value raises snapadmin.W022 (except the default '/', which means the login
# directory itself).
SNAPADMIN_BACKUP_SFTP_DIR = os.getenv('SNAPADMIN_BACKUP_SFTP_DIR', '/')
SNAPADMIN_BACKUP_SFTP_EVERY_HOURS = int(os.getenv('SNAPADMIN_BACKUP_SFTP_EVERY_HOURS', '168'))

# Copy 3 (alternative) — any S3-compatible object store; needs the optional boto3
# dependency ([s3] extra). ENDPOINT_URL is what makes this work for AWS, MinIO,
# Backblaze B2, Hetzner Object Storage and Wasabi alike — leave it unset for AWS.
# Hetzner Storage Box is SFTP, not S3 — see SNAPADMIN_BACKUP_SFTP_* above for it.
SNAPADMIN_BACKUP_S3_BUCKET = os.getenv('SNAPADMIN_BACKUP_S3_BUCKET', '')
SNAPADMIN_BACKUP_S3_PREFIX = os.getenv('SNAPADMIN_BACKUP_S3_PREFIX', '')
SNAPADMIN_BACKUP_S3_ENDPOINT_URL = os.getenv('SNAPADMIN_BACKUP_S3_ENDPOINT_URL', '')
SNAPADMIN_BACKUP_S3_REGION = os.getenv('SNAPADMIN_BACKUP_S3_REGION', '')
# Leave both unset to use boto3's ambient credential chain (env vars, shared config,
# an IAM role / instance profile) instead — the right choice on AWS.
SNAPADMIN_BACKUP_S3_ACCESS_KEY_ID = os.getenv('SNAPADMIN_BACKUP_S3_ACCESS_KEY_ID', '')
SNAPADMIN_BACKUP_S3_SECRET_ACCESS_KEY = os.getenv('SNAPADMIN_BACKUP_S3_SECRET_ACCESS_KEY', '')
SNAPADMIN_BACKUP_S3_EVERY_HOURS = int(os.getenv('SNAPADMIN_BACKUP_S3_EVERY_HOURS', '168'))

# Encryption at rest — a list of age (age1…) and/or SSH public keys. Every dump is
# streamed straight through age before a byte reaches disk when this is non-empty;
# empty (the default) changes nothing. The identity (private key) is never a setting —
# it is supplied only at restore time via SNAPADMIN_BACKUP_AGE_IDENTITY_FILE or --identity.
SNAPADMIN_BACKUP_AGE_RECIPIENTS = (
    [r.strip() for r in os.getenv('SNAPADMIN_BACKUP_AGE_RECIPIENTS', '').split(',') if r.strip()]
)
SNAPADMIN_BACKUP_AGE_IDENTITY_FILE = os.getenv('SNAPADMIN_BACKUP_AGE_IDENTITY_FILE', '')
SNAPADMIN_BACKUP_AGE_BACKEND = os.getenv('SNAPADMIN_BACKUP_AGE_BACKEND', 'auto')
SNAPADMIN_BACKUP_AGE_BINARY_PATH = os.getenv('SNAPADMIN_BACKUP_AGE_BINARY_PATH', '')

# What a backup run bundles beyond the database: "media" (MEDIA_ROOT, tarred and
# streamed) and "env" (a project .env file — requires SNAPADMIN_BACKUP_AGE_RECIPIENTS
# to be set, refused otherwise). "db" alone (today's behaviour) stays the default.
SNAPADMIN_BACKUP_INCLUDE = (
    [p.strip() for p in os.getenv('SNAPADMIN_BACKUP_INCLUDE', 'db').split(',') if p.strip()]
)
SNAPADMIN_BACKUP_MEDIA_EXCLUDE = (
    [g.strip() for g in os.getenv('SNAPADMIN_BACKUP_MEDIA_EXCLUDE', '').split(',') if g.strip()]
)
SNAPADMIN_BACKUP_ENV_FILE = os.getenv('SNAPADMIN_BACKUP_ENV_FILE', str(BASE_DIR / '.env'))
# Past this many bytes, a media backup logs a warning (it still runs — this warns,
# it never aborts, unless the disk genuinely fills).
SNAPADMIN_BACKUP_MEDIA_SIZE_WARNING_BYTES = int(
    os.getenv('SNAPADMIN_BACKUP_MEDIA_SIZE_WARNING_BYTES', str(10 * 1024 ** 3))  # 10 GiB
)

# Pre-restore safety net: snapadmin_restore snapshots the current live state before a
# --confirmed restore touches anything. Separate directory and retention from real
# backups — these are short-lived safety nets, not backups.
SNAPADMIN_RESTORE_SNAPSHOT_DIR = os.getenv('SNAPADMIN_RESTORE_SNAPSHOT_DIR', '')
SNAPADMIN_RESTORE_SNAPSHOT_KEEP = int(os.getenv('SNAPADMIN_RESTORE_SNAPSHOT_KEEP', '3'))

# ------------------------------------------------------------------------------
# ELASTICSEARCH
# ------------------------------------------------------------------------------
# Read from the environment so the docker-compose `--profile es` stack (which sets
# ELASTICSEARCH_ENABLED=True / ELASTICSEARCH_URL in .env) actually activates ES in
# the demo. Defaults keep ES off for local dev and the test suite.
ELASTICSEARCH_ENABLED = env_bool('ELASTICSEARCH_ENABLED', False)
ELASTICSEARCH_URL = os.getenv('ELASTICSEARCH_URL', 'http://localhost:9200')
# "elasticsearch" (default) or "opensearch"; the ELASTICSEARCH_* settings serve both.
SNAPADMIN_SEARCH_BACKEND = os.getenv('SNAPADMIN_SEARCH_BACKEND', 'elasticsearch')

# Extra kwargs merged into the Elasticsearch(...) constructor: api_key,
# basic_auth, ca_certs, verify_certs, request_timeout, max_retries, ...
# (For fully custom clients set SNAPADMIN_ES_CLIENT_FACTORY to a dotted path.)
ELASTICSEARCH_KWARGS = {
    'request_timeout': int(os.getenv('ELASTICSEARCH_TIMEOUT', '5')),
}

# ------------------------------------------------------------------------------
# REST FRAMEWORK
# ------------------------------------------------------------------------------

REST_FRAMEWORK = {
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 25,
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'snapadmin.api.authentication.APITokenAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    # Brute-force / abuse protection: anonymous callers are limited hard
    # (they can only probe auth), authenticated clients generously.
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.AnonRateThrottle',
        'rest_framework.throttling.UserRateThrottle',
    ],
    # The project's own DRF views get the same limits as SnapAdmin's endpoints
    # (snapadmin.W028 warns when the two drift apart). DRF has no "off" for a
    # scope rate, so a switched-off throttle falls back to DRF's default class
    # behaviour of a generous limit here rather than None.
    'DEFAULT_THROTTLE_RATES': {
        'anon': SNAPADMIN_THROTTLE_ANON or '1000000/day',
        'user': SNAPADMIN_THROTTLE_USER or '1000000/day',
    },
}

SPECTACULAR_SETTINGS = {
    'TITLE': 'SnapAdmin API',
    'DESCRIPTION': 'SnapAdmin Auto-generated API Documentation',
    'VERSION': '0.1.0b8',
    'SERVE_INCLUDE_SCHEMA': False,
    'SECURITY': [{'TokenAuth': []}],
    'COMPONENT_SPLIT_PATCH': True,
    'COMPONENT_SPLIT_REQUEST': True,
    'APPEND_COMPONENTS': {
        "securitySchemes": {
            "TokenAuth": {
                "type": "apiKey",
                "in": "header",
                "name": "Authorization",
                "description": 'Enter your token in the format: "Token <your_token_value>"'
            }
        }
    },
    'SWAGGER_UI_SETTINGS': {
        'deepLinking': True,
        'persistAuthorization': True,
        'displayOperationId': True,
        'filter': True,
    },
}

# ------------------------------------------------------------------------------
# CELERY
# ------------------------------------------------------------------------------
CELERY_BROKER_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
CELERY_RESULT_BACKEND = os.getenv("REDIS_URL", "redis://localhost:6379/0")
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = TIME_ZONE

# Celery Beat scheduled tasks
# Each task runs on its own cron schedule and is visible in the dashboard.
from celery.schedules import crontab  # noqa: E402

CELERY_BEAT_SCHEDULE = {
    "heartbeat": {
        "task": "snapadmin.send_heartbeat",  # does nothing without SNAPADMIN_HEARTBEAT_URL
        "schedule": 300.0,
        "options": {"expires": 240},
        "description": _("Ping the external dead man's switch"),
    },
    "reindex-products-to-es": {
        "task": "demo.tasks.reindex_products_to_elasticsearch",
        "schedule": crontab(hour=0, minute=0),  # daily midnight
        "description": _("Sync all Product records from DB to Elasticsearch (DUAL mode demo)"),
    },
    "purge-expired-data": {
        "task": "snapadmin.purge_expired_data",
        "schedule": crontab(hour=1, minute=0),  # daily 1am
        "description": _("GDPR — data_retention_days on each model, the audit log "
                          "and (if set) SNAPADMIN_EXPORT_RETENTION_DAYS job cleanup"),
    },
    "generate-daily-stats": {
        "task": "demo.tasks.generate_daily_stats",
        "schedule": crontab(hour=2, minute=0),  # daily 2am
        "description": _("Compute and log daily business stats (products, customers, orders, revenue)"),
    },
    "purge-expired-tokens": {
        "task": "snapadmin.purge_expired_tokens",
        "schedule": crontab(hour=3, minute=0),  # daily 3am
        "description": _("Remove expired API tokens"),
    },
    "send-error-digest": {
        "task": "snapadmin.send_error_digest",
        # Send time is env-configurable: SNAPADMIN_ERROR_DIGEST_HOUR / _MINUTE
        "schedule": crontab(hour=SNAPADMIN_ERROR_DIGEST_HOUR, minute=SNAPADMIN_ERROR_DIGEST_MINUTE),
        "description": _("Email the grouped 24h error digest and purge expired ErrorEvents"),
    },
    "send-health-alert": {
        "task": "snapadmin.send_health_alert",
        "schedule": crontab(minute="*/5"),  # every 5 minutes
        "description": _("Probe subsystem health (DB/ES) and email an alert when one is down"),
    },
    "run-db-backups": {
        "task": "snapadmin.run_db_backups",
        # Hourly check — each destination fires only when its own
        # SNAPADMIN_BACKUP_*_EVERY_HOURS interval has elapsed.
        "schedule": crontab(minute=30),
        "description": _("3-2-1 DB backups to local / network / remote FTP when due"),
    },
}
# Schedule the backup task only while backups are on: a Beat entry for a
# disabled feature runs nightly, stores nothing and is what snapadmin.W023 flags.
if not SNAPADMIN_BACKUP_ENABLED:
    del CELERY_BEAT_SCHEDULE["run-db-backups"]

# ------------------------------------------------------------------------------
# EXTRA SETTINGS (optional — django-snapadmin[extra-settings]; used by the demo only)
# ------------------------------------------------------------------------------
# EXTRA_SETTINGS_ADMIN_APP must match an INSTALLED_APPS entry *literally* (extra_settings
# checks membership in settings.INSTALLED_APPS, not the app's label) — this project lists
# the demo app as 'demo.apps.shop' (DemoConfig.name), even though its app_label is the shorter
# 'demo' (DemoConfig.label), so this must be the dotted path, not the bare label.
EXTRA_SETTINGS_ADMIN_APP = "demo.apps.shop"
EXTRA_SETTINGS_CACHE_NAME = "extra_settings"
EXTRA_SETTINGS_VERBOSE_NAME = _("Settings")

# Surface a curated set of *runtime-editable* SNAPADMIN_* settings as DB-backed,
# admin-editable extra_settings rows (demo-only bridge; see
# demo/apps/shop/managed_settings.py for the how/why and the exclusion rules). The
# seed value for each row is the demo's own configured value when settings.py
# already defines one, otherwise the package default carried in the spec.
from demo.apps.shop.managed_settings import (  # noqa: E402
    MANAGED_SETTING_NAMES,
    build_extra_settings_defaults,
)

EXTRA_SETTINGS_DEFAULTS = build_extra_settings_defaults(
    overrides={
        name: globals()[name]
        for name in MANAGED_SETTING_NAMES
        if name in globals()
    }
)

# ------------------------------------------------------------------------------
# CKEDITOR 5 CONFIGURATION
# ------------------------------------------------------------------------------

CKEDITOR_5_CONFIGS = {
    'default': {
        'toolbar': ['heading', '|', 'bold', 'italic', 'link',
                    'bulletedList', 'numberedList', 'blockQuote', 'imageUpload', ],

    },
    'extends': {
        'blockToolbar': [
            'paragraph', 'heading1', 'heading2', 'heading3',
            '|',
            'bulletedList', 'numberedList',
            '|',
            'blockQuote',
        ],
        'toolbar': ['heading', '|', 'outdent', 'indent', '|', 'bold', 'italic', 'link', 'underline', 'strikethrough',
        'code','subscript', 'superscript', 'highlight', '|', 'codeBlock', 'sourceEditing', 'insertImage',
                    'bulletedList', 'numberedList', 'todoList', '|',  'blockQuote', 'imageUpload', '|',
                    'fontSize', 'fontFamily', 'fontColor', 'fontBackgroundColor', 'mediaEmbed', 'removeFormat',
                    'insertTable',],
        'image': {
            'toolbar': ['imageTextAlternative', '|', 'imageStyle:alignLeft',
                        'imageStyle:alignCenter', 'imageStyle:alignRight'],
            'styles': [
                'alignLeft',
                'alignCenter',
                'alignRight',
            ]
        }
    },
    'list': {
        'properties': {
            'styles': 'true',
            'startIndex': 'true',
            'reversed': 'true',
        }
    }
}

# ------------------------------------------------------------------------------
# UNFOLD CONFIGURATION
# ------------------------------------------------------------------------------

UNFOLD = {
    "SITE_TITLE": "SnapAdmin",
    "SITE_HEADER": "SnapAdmin",
    "SITE_SUBHEADER": "The ultimate Django admin",
    "SITE_DROPDOWN": [
        {
            "icon": "diamond",
            "title": _("My site"),
            "link": "https://example.com",
        },
    ],
    "SITE_URL": "/",
    "SITE_ICON": {
        "light": lambda request: static_lambda("snapadmin/snap-logo.svg"),
        "dark": lambda request: static_lambda("snapadmin/snap-logo.svg"),
    },
    "SITE_LOGO": {
        "light": lambda request: static_lambda("snapadmin/snap-logo.svg"),
        "dark": lambda request: static_lambda("snapadmin/snap-logo.svg"),
    },
    "SITE_SYMBOL": "speed",
    "SITE_FAVICONS": [
        {
            "rel": "icon",
            "sizes": "32x32",
            "type": "image/svg+xml",
            # The package logo — the demo ships no favicon of its own, and a
            # reference to one that does not exist is a 404 on every page.
            "href": lambda request: static_lambda("snapadmin/snap-logo.svg"),
        },
    ],
    "SHOW_HISTORY": True,
    "SHOW_VIEW_ON_SITE": True,
    "SHOW_BACK_BUTTON": False,
    "THEME": "light",
    # No LOGIN["image"]: the demo ships no background picture, and pointing at
    # one that does not exist made the login page request a 404 on every visit
    # (found by the browser suite, #QA1e). Add a file under STATICFILES_DIRS and
    # name it here to get Unfold's split login layout.
    "LOGIN": {
        "redirect_after": lambda request: reverse_lazy_lambda("admin:index"),
    },
    "STYLES": [
        lambda request: static_lambda("snapadmin/css/admin.css"),
    ],
    "SCRIPTS": [
        lambda request: static_lambda("snapadmin/js/admin.js"),
    ],
    "BORDER_RADIUS": "6px",
    "COLORS": {
        "base": {
            "50": "oklch(98.5% .002 247.839)",
            "100": "oklch(96.7% .003 264.542)",
            "200": "oklch(92.8% .006 264.531)",
            "300": "oklch(87.2% .01 258.338)",
            "400": "oklch(70.7% .022 261.325)",
            "500": "oklch(55.1% .027 264.364)",
            "600": "oklch(44.6% .03 256.802)",
            "700": "oklch(37.3% .034 259.733)",
            "800": "oklch(27.8% .033 256.848)",
            "900": "oklch(21% .034 264.665)",
            "950": "oklch(13% .028 261.692)",
        },
        "primary": {
            "50": "oklch(97.7% .014 308.299)",
            "100": "oklch(94.6% .033 307.174)",
            "200": "oklch(90.2% .063 306.703)",
            "300": "oklch(82.7% .119 306.383)",
            "400": "oklch(71.4% .203 305.504)",
            "500": "oklch(62.7% .265 303.9)",
            "600": "oklch(55.8% .288 302.321)",
            "700": "oklch(49.6% .265 301.924)",
            "800": "oklch(43.8% .218 303.724)",
            "900": "oklch(38.1% .176 304.987)",
            "950": "oklch(29.1% .149 302.717)",
        },
        "font": {
            "subtle-light": "var(--color-base-500)",
            "subtle-dark": "var(--color-base-400)",
            "default-light": "var(--color-base-600)",
            "default-dark": "var(--color-base-300)",
            "important-light": "var(--color-base-900)",
            "important-dark": "var(--color-base-100)",
        },
    },
    "EXTENSIONS": {
        "modeltranslation": {
            "flags": {
                "en": "🇬🇧",
                "fr": "🇫🇷",
                "nl": "🇧🇪",
            },
        },
    },
    "SIDEBAR": {
        "show_search": True,
        "command_search": True,
        "show_all_applications": True,
        "navigation": [
            {
                "title": _("Navigation"),
                "separator": True,
                "collapsible": True,
                "items": [
                    {
                        "title": _("Dashboard"),
                        "icon": "dashboard",
                        "link": reverse_lazy_lambda("admin:index"),
                        "badge": lambda request: "Snap",
                        "permission": lambda request: request.user.is_superuser,
                    },
                    {
                        "title": _("Users"),
                        "icon": "people",
                        "link": reverse_lazy_lambda("admin:auth_user_changelist"),
                    },
                ],
            },
            {
                "title": _("Business Logic"),
                "items": [
                    {
                        "title": _("Categories"),
                        "icon": "category",
                        "link": reverse_lazy_lambda("admin:demo_category_changelist"),
                    },
                    {
                        "title": _("Tags"),
                        "icon": "label",
                        "link": reverse_lazy_lambda("admin:demo_tag_changelist"),
                    },
                    {
                        "title": _("Products"),
                        "icon": "inventory_2",
                        "link": reverse_lazy_lambda("admin:demo_product_changelist"),
                    },
                    {
                        "title": _("Orders"),
                        "icon": "shopping_cart",
                        "link": reverse_lazy_lambda("admin:demo_order_changelist"),
                    },
                    {
                        "title": _("Customers"),
                        "icon": "person",
                        "link": reverse_lazy_lambda("admin:demo_customer_changelist"),
                    },
                ],
            },
            {
                "title": _("System & Logs"),
                "items": [
                    {
                        "title": _("Showcase"),
                        "icon": "biotech",
                        "link": reverse_lazy_lambda("admin:demo_showcase_changelist"),
                    },
                    {
                        "title": _("Search Logs"),
                        "icon": "manage_search",
                        "link": reverse_lazy_lambda("admin:demo_searchlog_changelist"),
                    },
                    {
                        "title": _("Exchange Rates"),
                        "icon": "currency_exchange",
                        "link": reverse_lazy_lambda("admin:demo_exchangerate_changelist"),
                    },
                    {
                        "title": _("Error Events"),
                        "icon": "report",
                        "link": reverse_lazy_lambda("admin:snapadmin_errorevent_changelist"),
                    },
                ],
            },
            {
                "title": _("Security"),
                "items": [
                    {
                        "title": _("API Tokens"),
                        "icon": "key",
                        "link": reverse_lazy_lambda("admin:snapadmin_apitoken_changelist"),
                    },
                ],
            },
        ],
    },
    "TABS": [
        {
            "models": ["demo.product"],
            "items": [
                {
                    "title": _("Basic Info"),
                    "link": reverse_lazy_lambda("admin:demo_product_changelist"),
                },
                {
                    "title": _("Advanced Settings"),
                    "link": reverse_lazy_lambda("admin:demo_product_changelist"),
                },
            ],
        },
    ],
}
