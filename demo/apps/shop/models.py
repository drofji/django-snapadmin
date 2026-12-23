# demo/models.py

from decimal import Decimal

from django.core import exceptions as django_exceptions
from django.utils.translation import gettext_lazy as _
from django.db import models as django_models
from django.db.models.functions import Length
from snapadmin import fields as snap_fields, models as snap_models
from snapadmin import validators
from snapadmin.admin import SnapTabularInline, SnapStackedInline
from snapadmin.api.views import snap_action
from snapadmin.reports import Report
from snapadmin.tenancy import tenant_field
import uuid

import structlog

# ── api_write_fields, on every model below ───────────────────────────────────
# Each model declares the exact set of fields an API client may supply on
# create/update — the mass-assignment allowlist. Leaving it unset makes every
# non-excluded field writable and raises snapadmin.W004 at startup; the demo
# ships the guard turned on so it *demonstrates* the safe posture instead of
# tripping the warning. Read-only models (ExchangeRate) need no allowlist: they
# answer 405 to write verbs, so there is nothing to mass-assign.


class Category(snap_models.SnapModel):
    # searchable=True → adds "name" to admin search box
    name = snap_fields.SnapCharField(max_length=100, verbose_name=_("Name"), searchable=True, show_in_form=True, null=True, blank=True)
    # row="basic" → groups slug + is_active into a single horizontal row in the form
    slug = snap_fields.SnapSlugField(verbose_name=_("Slug"), show_in_form=True, row="basic", null=True, blank=True)
    is_active = snap_fields.SnapBooleanField(default=True, verbose_name=_("Active"), show_in_form=True, row="basic", blank=True)

    api_write_fields = ["name", "slug", "is_active"]

    # GDPR subject-access declaration (#FUT4a) — required on every registered
    # model, no implicit default: None states explicitly that this model
    # carries nothing reachable from a data subject.
    subject_path = None

    class Meta:
        verbose_name = _("Category")
        verbose_name_plural = _("Categories")

class Tag(snap_models.SnapModel):
    name = snap_fields.SnapCharField(max_length=50, verbose_name=_("Tag Name"), searchable=True, show_in_form=True, null=True, blank=True)

    api_write_fields = ["name"]
    subject_path = None  # nothing subject-scoped — see Category above
    # admin_list_display_pk → the changelist leaves the pk column out. The
    # default shows it for integer keys only; a tag is identified by its name.
    admin_list_display_pk = False

    class Meta:
        verbose_name = _("Tag")
        verbose_name_plural = _("Tags")

class Product(snap_models.SnapModel):
    # filterable=True → adds a sidebar filter for this FK; autocomplete uses Django's search
    category = snap_fields.SnapForeignKey(Category, on_delete=django_models.SET_NULL, null=True, blank=True, verbose_name=_("Category"), show_in_form=True, filterable=True)
    tags = snap_fields.SnapManyToManyField(Tag, blank=True, verbose_name=_("Tags"), show_in_form=True)
    # searchable=True → full-text search on this field in the admin list view
    name = snap_fields.SnapCharField(max_length=200, verbose_name=_("Name"), searchable=True, show_in_form=True, null=True, blank=True)
    # filterable=True on a DecimalField → generates a numeric range filter in the sidebar
    # row="pricing" → price + available appear side-by-side in the form
    price = snap_fields.SnapDecimalField(max_digits=10, decimal_places=2, verbose_name=_("Price"), show_in_form=True, filterable=True, row="pricing", null=True, blank=True)
    available = snap_fields.SnapBooleanField(default=True, verbose_name=_("Available"), show_in_form=True, filterable=True, filter_title=_("In Stock"), row="pricing", blank=True)

    # The auto-generated REST FilterSet exposes null-checks and membership lists per
    # field type — no config needed. On this model:
    #   GET /api/models/demo/Product/?category_id__isnull=true  (rows with no category)
    #   GET /api/models/demo/Product/?category_id__in=1,2       (FK membership)
    #   GET /api/models/demo/Product/?price__in=9.99,19.99      (numeric membership)
    #   GET /api/models/demo/Product/?price__isnull=false       (rows that have a price)
    # A text field opts into ?name__isnull=<bool> by adding "isnull" to
    # api_filter_lookups (dates get ?field__isnull= too, but no __in).

    # SnapStatusBadgeField renders a color-coded pill badge in the list view
    # True → green badge, False → red badge (no extra template needed).
    # Source field and choices read positionally here; the keyword form (see Customer
    # below) is identical — both are supported.
    status_badge = snap_fields.SnapStatusBadgeField(
        "available",
        [
            snap_fields.SnapStatusBadgeFieldChoice(True, "#065F46", "#D1FAE5", "#10B981"),
            snap_fields.SnapStatusBadgeFieldChoice(False, "#991B1B", "#FEE2E2", "#EF4444"),
        ],
        verbose_name=_("In Stock"),
    )
    # wysiwyg=True → renders a rich-text editor (CKEditor 5) in the admin form. The HTML is
    # sanitized on the way into the database (every write path: admin, API, bulk_create) and again
    # when the changelist renders it. Opt out per field with safe_html=True (trust it verbatim) or
    # auto_sanitize=False (store as submitted, still sanitized on render).
    description = snap_fields.SnapTextField(verbose_name=_("Description"), wysiwyg=True, show_in_form=True, null=True, blank=True)

    # Unfold: compress empty tab panels into collapsible sections
    compressed_fields = True
    # A report across a relation: viewing it needs view_category as well.
    snap_reports = [
        Report(
            "stock-value", title=_("Stock value per category"), group_by="category__name",
            metrics={"products": "count", "value": ("sum", "price")}, order_by="-value",
        ),
    ]
    # Unfold: show a browser alert when the user tries to leave with unsaved changes
    warn_unsaved_form = True
    admin_tabs = [
        {"title": _("General"), "link": "#"},
        {"title": _("Advanced"), "link": "#"},
    ]

    # es_storage_mode = DUAL → writes to both PostgreSQL and Elasticsearch on save
    # Use DUAL when you need fast full-text search but also want DB reliability
    es_index_enabled = True
    es_storage_mode = snap_models.EsStorageMode.DUAL
    # es_query_routing = True (default) → REST API `?search=` requests on this model
    # are executed on Elasticsearch (fuzzy, relevance-ranked) instead of DB icontains;
    # plain listings and filters stay on the database. Try it:
    #   GET /api/models/demo/Product/?search=laptop
    # and check the X-Snap-Query-Backend response header. Set False to opt out.
    es_query_routing = True
    # es_search() is fuzzy full-text; for a *structured* term filter use es_filter(),
    # which runs in ES filter context (no scoring, cacheable) and mirrors es_search's
    # return shape. A scalar builds a `term` clause, a list a `terms` clause:
    #   Product.es_filter(available=True, price=[999, 1299])
    # Term keys resolve through the ES mapping — a `text` field automatically targets
    # its keyword sub-field, and a `payload__status` path reaches into a JSON/object
    # mapping (the case a plain DB column can't index). When ES is disabled or errors,
    # DUAL models fall back to the equivalent database filter.
    #
    # es_aggregate() is the faceting counterpart — one ES `terms` aggregation per
    # field, returned as bucket dicts, with the same field resolution and optional
    # filter context as es_filter():
    #   Product.es_aggregate("available", available=True)
    #   # {"available": [{"key": True, "count": 42}, ...]}
    # When ES is down, DUAL models recompute the facets over the DB
    # (values(field).annotate(Count)); ES_ONLY models return empty buckets.
    #
    # es_count() gives the *true* match total of a structured query via ES's
    # _count API — unlike len(es_filter(...)) it is not capped at
    # SNAPADMIN_ES_SEARCH_LIMIT, so it stays exact past the 10k window:
    #   Product.es_count(available=True)  # e.g. 4217, however large
    # query= adds ranges, prefixes and negation (no database fallback, application code only):
    #   Product.es_filter(query={"range": {"price": {"lt": 100}}})
    # Product.es_mget(pks) reads many rows; after bulk_create()/QuerySet.update(), which are
    # not mirrored, write the documents with Product.index_pks_in_es(pks).
    # category is SET_NULL: deleting a Category re-indexes its products after the commit.
    # When ES is down, DUAL models fall back to a DB count(); ES_ONLY returns 0.
    #
    # db_fallback=False opts OUT of that silent DB fallback on any of the four
    # methods above — instead of quietly running a query that can't scale (a
    # full-table GROUP BY, an unbounded .iterator()), it raises SnapEsUnavailable
    # when ES can't answer. Use it on a large, DB-unindexable table where a clear
    # failure beats a silent scan:
    #   Product.es_count(available=True, db_fallback=False)  # raise if ES is down
    # Set the project-wide default with SNAPADMIN_ES_DB_FALLBACK (default True).
    #
    # es_scan() streams *every* match past ES's 10k max_result_window — a lazy
    # search_after iterator with the same filter args as es_filter():
    #   for product in Product.es_scan(available=True):  # no 10k ceiling
    #       ...
    # DUAL models yield DB objects in cursor order; when ES is down they fall
    # back to a .iterator() over the equivalent DB filter.
    # For the pks of millions of matches, skip the document body + the DB
    # in_bulk() round-trip with source=False, and bound the walk with limit:
    #   for pk in Product.es_scan(available=True, source=False, limit=10000):
    #       ...  # yields pks straight from the sort cursor, no hydration
    es_mapping = {
        "name": {"type": "text", "analyzer": "standard"},
        "price": {"type": "float"},
        "available": {"type": "boolean"},
    }
    # es_index_settings → index-level settings (custom analyzers, shards, replicas)
    # applied when the index is first created. To change them later: delete the
    # index, then run Product.es_reindex_all().
    es_index_settings = {"number_of_shards": 1}

    api_write_fields = ["category", "tags", "name", "price", "available", "description"]
    subject_path = None  # catalogue data — nothing subject-scoped

    # api_full_clean (#EXT1k) → the rule in clean() below is enforced on the API
    # write path as well as in the admin, instead of only where a ModelForm runs.
    # Opt-in per model (or project-wide via SNAPADMIN_API_FULL_CLEAN): turning it
    # on starts rejecting writes the API used to accept, which is the right answer
    # but not one to inflict on an existing deployment without it saying so.
    api_full_clean = True

    def clean(self) -> None:
        """A cross-field rule — exactly the kind a field validator cannot state.

        Neither ``price`` nor ``available`` is wrong on its own; the combination
        is. Without api_full_clean this holds in the admin and is silently
        skipped by ``POST /api/models/demo/Product/``.
        """
        super().clean()
        if self.available and self.price is not None and self.price <= 0:
            raise django_exceptions.ValidationError(
                {"price": _("An available product needs a price above zero.")}
            )

    class Meta:
        verbose_name = _("Product")
        verbose_name_plural = _("Products")

class Customer(snap_models.SnapModel):
    # row="name" → first_name + last_name appear side-by-side
    first_name = snap_fields.SnapCharField(max_length=100, verbose_name=_("First Name"), show_in_form=True, row="name", null=True, blank=True)
    last_name = snap_fields.SnapCharField(max_length=100, verbose_name=_("Last Name"), show_in_form=True, row="name", null=True, blank=True)
    origin = snap_fields.SnapCharField(
        max_length=100,
        verbose_name=_("Origin"),
        choices=[('status_a', 'Status A'), ('status_b', 'Status B'), ('status_c', 'Status C')],
        show_in_list=False,  # hide from list but still filterable via sidebar
        filterable=True, null=True, blank=True,
    )
    email = snap_fields.SnapEmailField(max_length=200, verbose_name=_("Email"), show_in_form=True, row="status", null=True, blank=True)
    active = snap_fields.SnapBooleanField(default=True, verbose_name=_("Is Active"), show_in_form=True, filterable=True, row="status", blank=True)

    # Demonstrates status badges on a boolean with custom colors
    status_badge = snap_fields.SnapStatusBadgeField(
        field_name="active",
        verbose_name=_("Status"),
        choices=[
            snap_fields.SnapStatusBadgeFieldChoice(True, "#065F46", "#D1FAE5", "#10B981"),
            snap_fields.SnapStatusBadgeFieldChoice(False, "#991B1B", "#FEE2E2", "#EF4444"),
        ]
    )

    # offline_mode = True → the Customer list view is cached in IndexedDB so it stays
    # usable without a connection; a dynamic toast + saved-objects panel appear when the
    # backend becomes unreachable and queued changes sync automatically on reconnect.
    offline_mode = True
    # offline_cache_limit → prefetch only the 50 most-recent customers for offline view
    # (overrides the default of 100) to keep the IndexedDB snapshot small.
    offline_cache_limit = 50

    api_write_fields = ["first_name", "last_name", "origin", "email", "active"]

    # GDPR subject-access declaration (#FUT4a): Customer is the subject model
    # itself — subject_path must equal subject_identifier exactly (zero hops,
    # enforced by snapadmin.E012, not just documented).
    is_data_subject = True
    subject_identifier = "email"
    subject_path = "email"

    # Object history: a snapshot after every change, with restore (admin
    # "Versions" page and GET /api/history/demo/customer/<id>/).
    track_history = True

    class Meta:
        verbose_name = _("Customer")
        verbose_name_plural = _("Customers")

class CustomerProfile(snap_models.SnapModel):
    """Demonstrates SnapOneToOneField — a one-to-one extension of Customer.

    A OneToOne models "exactly one related row" (here: one profile per customer).
    on_delete=CASCADE removes the profile when its customer is deleted.
    """
    customer = snap_fields.SnapOneToOneField(
        Customer, on_delete=django_models.CASCADE, related_name="profile",
        verbose_name=_("Customer"), autocomplete=True, show_in_list=True, show_in_form=True, null=True, blank=True,
    )
    newsletter = snap_fields.SnapBooleanField(default=False, verbose_name=_("Newsletter Opt-in"), show_in_form=True, filterable=True, blank=True)
    bio = snap_fields.SnapTextField(blank=True, verbose_name=_("Bio"), show_in_form=True)
    # Field-level encryption (#CRYPT1): ciphertext in the column, an ordinary
    # string in Python. blind_index=True adds the tax_id_bi sibling column so
    # `CustomerProfile.objects.get(tax_id="…")` still works — equality only; the
    # database cannot sort, range-compare or substring-search a value it cannot
    # read, and asking it to raises a FieldError instead of matching nothing.
    # Encrypted fields are masked in the API, exports and the changelist by
    # default, and never reach Elasticsearch or the audit trail's diff.
    tax_id = snap_fields.SnapEncryptedCharField(
        max_length=32, blind_index=True, verbose_name=_("Tax ID"),
        show_in_form=True, show_in_list=False, null=True, blank=True,
    )

    api_write_fields = ["customer", "newsletter", "bio", "tax_id"]
    subject_path = "customer__email"  # one hop to the Customer subject's email

    class Meta:
        verbose_name = _("Customer Profile")
        verbose_name_plural = _("Customer Profiles")

class Order(snap_models.SnapModel):
    # autocomplete=True → FK rendered as searchable autocomplete widget (requires search_fields on Customer)
    customer = snap_fields.SnapForeignKey(Customer, on_delete=django_models.PROTECT, verbose_name=_("Customer"), autocomplete=True, show_in_list=True, show_in_form=True, null=True, blank=True)
    total = snap_fields.SnapDecimalField(max_digits=10, decimal_places=2, verbose_name=_("Total"), show_in_form=True, filterable=True, null=True, blank=True)
    created_at = snap_fields.SnapDateTimeField(auto_now_add=True, verbose_name=_("Created At"), null=True, blank=True)
    # Multi-tenancy dogfood (#FUT1) — an order belongs to exactly one
    # storefront/organisation, a natural tenant boundary distinct from the
    # GDPR subject concern below (Customer is the subject; Order is the
    # tenant boundary — the two are kept separate on purpose).
    tenant_id = tenant_field()
    tenant_scoped = True

    snap_inlines = []  # populated below after OrderItemInline is defined

    # created_at is auto_now_add (never client-supplied); tenant_id is
    # assigned server-side only (snapadmin.tenancy) — the allowlist is the
    # two fields a client may actually set.
    api_write_fields = ["customer", "total"]
    subject_path = "customer__email"  # one hop to the Customer subject's email
    # Reports (#reports): the admin's "Reports" page and
    # GET /api/reports/demo/Order/. Counted per tenant; neither column is masked.
    snap_reports = [
        Report(
            "orders-per-month", title=_("Orders per month"), group_by="created_at",
            period="month", metrics={"count": "count", "total": ("sum", "total")}, chart="line",
        ),
        Report(
            "orders-per-origin", title=_("Orders per customer origin"),
            group_by="customer__origin",
        ),
    ]
    track_history = True  # tenant-scoped: each tenant sees only its own versions

    # @snap_action (#RFC1h) — a user-defined REST action, POST-only,
    # detail-level: POST /api/models/shop/Order/<pk>/recalculate_total/.
    # A real, migration-free action reusing existing fields (quantity, price
    # on the related OrderItems) rather than adding a new column just to
    # dogfood the feature. Default permission (no explicit override):
    # "shop.change_order", derived from methods=("post",) not being a
    # read-only method set.
    # snap_background_context (#EXT3r) — the context the retention purge, the
    # reindex and the GDPR subject request read every tenant's orders in. The
    # demo's tenancy is SnapAdmin's own, so it keeps the default and only logs
    # which job asked; a project with its own tenancy (its own manager, or
    # PostgreSQL row-level security) returns that context here instead.
    @classmethod
    def snap_background_context(cls, purpose):
        structlog.get_logger(__name__).info("demo_cross_tenant_job", model="Order", purpose=purpose)
        return super().snap_background_context(purpose)

    @snap_action(
        output="demo.apps.shop.serializers.OrderTotalSerializer",
        summary="Recalculate the order total from its items",
    )
    def recalculate_total(self, request):
        self.total = sum(
            (item.quantity * item.price for item in self.items.all()),
            Decimal("0"),
        )
        self.save(update_fields=["total"])
        return {"total": str(self.total)}

    # input= validates the body before the function runs; scope= additionally
    # requires an API token to hold "orders:discount".
    @snap_action(
        input="demo.apps.shop.serializers.OrderDiscountSerializer",
        output="demo.apps.shop.serializers.OrderTotalSerializer",
        summary="Apply a percentage discount to the order total",
        scope="orders:discount",
    )
    def apply_discount(self, request):
        percent = request.snap_input["percent"]
        self.total = ((self.total or Decimal("0")) * (100 - percent) / 100).quantize(
            Decimal("0.01")
        )
        self.save(update_fields=["total"])
        return {"total": str(self.total)}

    class Meta:
        verbose_name = _("Order")
        verbose_name_plural = _("Orders")

class SearchLog(snap_models.SnapModel):
    """
    Demonstrates es_storage_mode = ES_ONLY.
    No database table — records live only in Elasticsearch.
    """
    query = snap_fields.SnapCharField(max_length=255, verbose_name=_("Query"), searchable=True, show_in_form=True, null=True, blank=True)
    results_count = snap_fields.SnapIntegerField(verbose_name=_("Results Count"), null=True, blank=True)
    # snap_field() attaches SnapAdmin metadata to a plain Django field instead
    # of a Snap*Field subclass — the interop path for a third-party field
    # package (django-money, phonenumber_field, model-utils, ...) or a model
    # that cannot be rewritten onto the Snap*Field classes. filterable=True
    # here gets the same sidebar range filter a SnapDateTimeField would get.
    timestamp = snap_fields.snap_field(
        django_models.DateTimeField(auto_now_add=True, verbose_name=_("Timestamp")),
        filterable=True,
    )
    # Plain on purpose — it needs no Snap behaviour. A SnapModel is an ordinary
    # Django model underneath, so a bare field works exactly as it would on any
    # other model: stored, editable, but absent from the generated search box
    # and sidebar filters (see #mixing-fields for the full contrast with the
    # two Snap*Fields and the snap_field()-wrapped one above).
    user_agent = django_models.CharField(max_length=255, blank=True, default="")

    # ES_ONLY → managed=False, no migration; data is written only to the ES index.
    # Many at once: SearchLog.bulk_upsert([...]) (see seed_demo), read back with
    # SearchLog.es_mget(pks), narrow with SearchLog.es_filter(query={"range": {...}}).
    # SearchLog.es_filter(query="laptop") stays a term on the field "query".
    es_storage_mode = snap_models.EsStorageMode.ES_ONLY
    # es_auto_mapping = True → the index mapping is derived from the model fields
    # automatically: query → text + .raw keyword subfield, results_count → long,
    # timestamp → date. Declare es_mapping only for fields needing an override.
    es_auto_mapping = True

    api_write_fields = ["query", "results_count"]
    subject_path = None  # search query text, no subject-identifying data

    class Meta:
        managed = False  # No DB table — required for ES_ONLY models
        verbose_name = _("Search Log")
        verbose_name_plural = _("Search Logs")


class AuditLog(snap_models.SnapModel):
    """
    Demonstrates GDPR data retention.
    Records older than data_retention_days are auto-deleted by the purge_expired_data
    Celery task. Run manually: python demo/manage.py snapadmin_purge_expired_data --dry-run
    """
    action = snap_fields.SnapCharField(max_length=100, verbose_name=_("Action"), searchable=True, show_in_list=True, null=True, blank=True)
    user_email = snap_fields.SnapEmailField(verbose_name=_("User Email"), show_in_list=True, null=True, blank=True)
    created_at = snap_fields.SnapDateTimeField(auto_now_add=True, verbose_name=_("Created At"), filterable=True, null=True, blank=True)
    # A per-row deletion date, the way an upstream supplier delivers one: some
    # records arrive with an agreed expiry, most do not. Nullable on purpose —
    # a row that declares no deadline falls back to the 90-day window below,
    # which is exactly how every row behaved before this column existed.
    delete_at = snap_fields.SnapDateTimeField(
        null=True, blank=True, verbose_name=_("Delete At"), filterable=True,
    )

    # Auto-delete records via the purge_expired_data Celery task. Two rules, and
    # the more specific one wins: a row past its own delete_at goes whatever the
    # window says, a row whose delete_at is still ahead of it stays even when it
    # is older than 90 days, and a row with no delete_at falls back to the window.
    data_retention_days = 90
    data_retention_field = "created_at"  # the DateTimeField used to calculate record age
    data_retention_date_field = "delete_at"  # this row's own expiry, when it has one

    # admin_read_only → the application writes these rows, nobody edits them: the
    # admin offers no add/change/delete, and the view page shows every field
    # read-only (none needs show_in_form for that) — snapadmin.W015 stays quiet.
    admin_read_only = True

    # api_exclude_fields → user_email (PII) never appears in the REST API,
    # GraphQL or /api/models/schema/ — the admin still shows it.
    api_exclude_fields = ["user_email"]

    # api_write_fields → only "action" accepts a client-supplied value on
    # create/update through the API; created_at is already read-only
    # (auto_now_add) and user_email is excluded above, so this is the
    # mass-assignment allowlist for whatever's left as the model grows.
    # delete_at is on the list because the per-row expiry is exactly the kind of
    # value an upstream system sets through the API when it delivers a record.
    api_write_fields = ["action", "delete_at"]

    # GDPR subject-access declaration (#FUT4a): a value-match, not a relation —
    # user_email is a copy of the subject's identifier stored directly on this
    # row, so the path is the field itself, zero '__' hops (the "one hop of
    # zero" case: filter(**{subject_path: value}) already reads this correctly
    # with no special-casing).
    subject_path = "user_email"

    class Meta:
        verbose_name = _("Audit Log")
        verbose_name_plural = _("Audit Logs")

class ExchangeRate(snap_models.SnapModel):
    """
    Demonstrates the generic ETL helper `snapadmin.etl.upsert_from_source`.

    A currency-rate feed pulled from an external provider and upserted in bulk
    on the unique `code` — the textbook ETL case: refresh a whole table from an
    external source without duplicating rows. See the `sync_exchange_rates`
    management command. DUAL storage means one bulk ES reindex runs after the
    sync instead of a write per row (when ELASTICSEARCH_ENABLED).
    """
    code = snap_fields.SnapCharField(max_length=3, unique=True, required=True, verbose_name=_("Currency"), searchable=True, show_in_form=True)
    base = snap_fields.SnapCharField(max_length=3, default="EUR", verbose_name=_("Base"), filterable=True, show_in_form=True, null=True, blank=True)
    rate = snap_fields.SnapDecimalField(max_digits=18, decimal_places=6, verbose_name=_("Rate"), filterable=True, show_in_form=True, null=True, blank=True)
    synced_at = snap_fields.SnapDateTimeField(auto_now=True, verbose_name=_("Last Synced"), null=True, blank=True)
    # Watermark for stale_sync(strategy="last_seen"): the sync stamps every row it
    # still reports with run_started, then stale_sync deletes rows left below it —
    # a DB-side prune that never materialises a natural-key set in memory. Distinct
    # from synced_at (auto_now, which bulk upserts don't trigger); this is set
    # explicitly in the upsert rows. Nullable so a never-synced row is never stale.
    last_seen = snap_fields.SnapDateTimeField(null=True, blank=True, verbose_name=_("Last Seen In Feed"))

    es_index_enabled = True
    es_storage_mode = snap_models.EsStorageMode.DUAL
    es_auto_mapping = True
    # Rates are imported from the external feed (see sync_exchange_rates), never
    # written by API clients — so the dynamic REST API serves this table read-only:
    # list/retrieve/count/export work, POST/PUT/PATCH/DELETE answer 405.
    api_read_only = True
    subject_path = None  # currency-rate feed data, nothing subject-scoped

    class Meta:
        verbose_name = _("Exchange Rate")
        verbose_name_plural = _("Exchange Rates")


class OrderItem(snap_models.SnapModel):
    order = snap_fields.SnapForeignKey(Order, on_delete=django_models.CASCADE, related_name="items", verbose_name=_("Order"), null=True, blank=True)
    product = snap_fields.SnapForeignKey(Product, on_delete=django_models.CASCADE, verbose_name=_("Product"), show_in_form=True, null=True, blank=True)
    quantity = snap_fields.SnapPositiveIntegerField(default=1, verbose_name=_("Quantity"), show_in_form=True, null=True, blank=True)
    price = snap_fields.SnapDecimalField(max_digits=10, decimal_places=2, verbose_name=_("Price at purchase"), show_in_form=True, null=True, blank=True)

    # @snap_property — a computed, display-only changelist column written as a
    # method instead of a SnapFunctionField assignment. No database column, no
    # migration: it never appears in _meta.get_fields(). Equivalent to
    #   line_total = snap_fields.SnapFunctionField(
    #       func=lambda obj: f"{obj.quantity * obj.price:.2f}", verbose_name="Line Total",
    #   )
    # show_in_form=True also shows it read-only on the change form (#EXT3o).
    @snap_models.snap_property(verbose_name=_("Line Total"), show_in_form=True)
    def line_total(self):
        return f"{self.quantity * self.price:.2f}"

    api_write_fields = ["order", "product", "quantity", "price"]
    # Two relation hops to the Customer subject's email — the worked example
    # the #FUT1a depth-cap discussion names directly.
    subject_path = "order__customer__email"

    class Meta:
        verbose_name = _("Order Item")
        verbose_name_plural = _("Order Items")

# SnapTabularInline renders OrderItems inside the Order change form as a compact table
class OrderItemInline(SnapTabularInline):
    model = OrderItem
    extra = 1

    # To save the rows through your own domain code instead of the ORM:
    #
    # def save_rows(self, request, parent, changed, deleted):
    #     order_service.replace_items(parent, changed, deleted)

Order.snap_inlines = [OrderItemInline]

# ===========================================================================
# Showcase Model — every SnapField type in one place, grouped by Unfold tabs
# ===========================================================================

class Showcase(snap_models.SnapModel):
    # Tab: Text Content
    char_field = snap_fields.SnapCharField(max_length=100, verbose_name=_("Char Field"), show_in_form=True, searchable=True, tab=_("Text Content"), null=True, blank=True)
    # row="prose" groups the two long-text fields; a rich-text editor in a row still
    # gets a full-width line of its own (its toolbar needs the room) in either theme.
    text_field = snap_fields.SnapTextField(verbose_name=_("Text Field"), show_in_form=True, tab=_("Text Content"), row="prose", null=True, blank=True)
    # wysiwyg=True enables the rich-text editor (same as SnapRichTextField shorthand)
    wysiwyg_field = snap_fields.SnapTextField(verbose_name=_("WYSIWYG Field"), wysiwyg=True, show_in_form=True, tab=_("Text Content"), row="prose", null=True, blank=True)

    # A database-generated column (#EXT3h): computed by the database on every write,
    # read-only on every surface — GraphQL (as its output type), REST, the admin form
    # and the importer. db_persist=True is what PostgreSQL requires.
    char_length = django_models.GeneratedField(
        expression=Length("char_field"),
        output_field=django_models.IntegerField(),
        db_persist=True,
        null=True,  # char_field is nullable, so its length can be NULL too
        verbose_name=_("Char Length"),
    )

    # Tab: Numeric Data — filterable fields show numeric range filters in the sidebar
    integer_field = snap_fields.SnapIntegerField(verbose_name=_("Integer Field"), show_in_form=True, filterable=True, tab=_("Numbers"), null=True, blank=True)
    positive_integer = snap_fields.SnapPositiveIntegerField(verbose_name=_("Positive Int"), show_in_form=True, tab=_("Numbers"), null=True, blank=True)
    float_field = snap_fields.SnapFloatField(verbose_name=_("Float Field"), show_in_form=True, tab=_("Numbers"), null=True, blank=True)
    decimal_field = snap_fields.SnapDecimalField(max_digits=10, decimal_places=2, verbose_name=_("Decimal Field"), show_in_form=True, tab=_("Numbers"), null=True, blank=True)
    big_int = snap_fields.SnapBigIntegerField(verbose_name=_("Big Int"), show_in_form=True, tab=_("Numbers"), null=True, blank=True)

    # Tab: Temporal — filterable DateFields get date range filters
    date_field = snap_fields.SnapDateField(verbose_name=_("Date Field"), show_in_form=True, filterable=True, tab=_("Dates & Times"), null=True, blank=True)
    datetime_field = snap_fields.SnapDateTimeField(verbose_name=_("DateTime Field"), show_in_form=True, filterable=True, tab=_("Dates & Times"), null=True, blank=True)
    time_field = snap_fields.SnapTimeField(verbose_name=_("Time Field"), show_in_form=True, tab=_("Dates & Times"), null=True, blank=True)
    duration_field = snap_fields.SnapDurationField(verbose_name=_("Duration Field"), show_in_form=True, tab=_("Dates & Times"), null=True, blank=True)

    # Tab: Specialized
    email_field = snap_fields.SnapEmailField(verbose_name=_("Email Field"), show_in_form=True, tab=_("Specialized"), null=True, blank=True)
    slug_field = snap_fields.SnapSlugField(verbose_name=_("Slug Field"), show_in_form=True, tab=_("Specialized"), null=True, blank=True)
    url_field = snap_fields.SnapURLField(verbose_name=_("URL Field"), show_in_form=True, tab=_("Specialized"), null=True, blank=True)
    uuid_field = snap_fields.SnapUUIDField(default=uuid.uuid4, verbose_name=_("UUID Field"), show_in_form=True, tab=_("Specialized"), null=True, blank=True)
    ip_field = snap_fields.SnapGenericIPAddressField(verbose_name=_("IP Address"), show_in_form=True, tab=_("Specialized"), null=True, blank=True)

    # Tab: Files & Misc
    image_field = snap_fields.SnapImageField(upload_to="showcase/images/", verbose_name=_("Image Field"), show_in_form=True, blank=True, null=True, tab=_("Assets"))
    # delete_replaced / delete_on_delete (#EXT3d): a replaced upload and a deleted
    # row's upload leave storage once the transaction commits (unless another row
    # still names the file). Snap-only flags — no migration.
    file_field = snap_fields.SnapFileField(upload_to="showcase/files/", verbose_name=_("File Field"), show_in_form=True, blank=True, null=True, tab=_("Assets"), delete_replaced=True, delete_on_delete=True)
    boolean_field = snap_fields.SnapBooleanField(default=False, verbose_name=_("Boolean Field"), show_in_form=True, filterable=True, tab=_("Assets"), blank=True)
    json_field = snap_fields.SnapJSONField(default=dict, verbose_name=_("JSON Field"), show_in_form=True, tab=_("Assets"), null=True, blank=True)

    # Tab: Extended Types — new field types added in v0.1.0a2
    # SnapRichTextField is SnapTextField with wysiwyg=True pre-applied
    rich_text_field = snap_fields.SnapRichTextField(verbose_name=_("Rich Text"), show_in_form=True, tab=_("Extended"), null=True, blank=True)
    # SnapPhoneField validates E.164 and common national formats
    phone_field = snap_fields.SnapPhoneField(verbose_name=_("Phone Number"), show_in_form=True, tab=_("Extended"), null=True, blank=True)
    # SnapColorField validates #RRGGBB and #RGB hex strings
    color_field = snap_fields.SnapColorField(default="#3B82F6", verbose_name=_("Color"), show_in_form=True, tab=_("Extended"), null=True, blank=True)
    small_int_field = snap_fields.SnapSmallIntegerField(verbose_name=_("Small Integer"), show_in_form=True, tab=_("Extended"), null=True, blank=True)
    pos_small_int_field = snap_fields.SnapPositiveSmallIntegerField(verbose_name=_("Pos. Small Integer"), show_in_form=True, tab=_("Extended"), null=True, blank=True)
    pos_big_int_field = snap_fields.SnapPositiveBigIntegerField(verbose_name=_("Pos. Big Integer"), show_in_form=True, tab=_("Extended"), null=True, blank=True)

    # SnapFunctionField — a computed, read-only column rendered from a callable.
    # It is NOT a database column (no migration), so it's perfect for derived or
    # aggregated display values. safe_html=False escapes the output.
    # show_in_form=True shows it read-only on the change form, here in the
    # "Text Content" tab next to the field it summarises (#EXT3o).
    summary = snap_fields.SnapFunctionField(
        func=lambda obj: f"{obj.char_field or '—'} · int={obj.integer_field or 0}",
        verbose_name=_("Computed Summary"),
        help_text=_("Built from the text and integer fields."),
        show_in_list=True,
        show_in_form=True,
        tab=_("Text Content"),
    )

    # Unfold: group fields into collapsible sections and warn on unsaved changes
    compressed_fields = True
    warn_unsaved_form = True

    # api_json_filters → exposes ?json_field__a__b=value (nested scalar match) and
    # ?json_field__tags=value (list-membership match, since "tags" is stored as a
    # JSON array) through the auto-generated REST API filter set. A comma is an OR,
    # like __in: ?json_field__tags=red,green matches either. On PostgreSQL/MySQL this
    # is a lazy native JSON query (streams with export/); on SQLite it is a capped
    # Python row scan (SNAPADMIN_API_JSON_FILTER_SCAN_CAP → 400 past the cap).
    api_json_filters = {"json_field": ["a.b", "tags"]}

    # api_default_text_lookups → model-wide default lookup set for EVERY text field
    # (char_field/text_field/wysiwyg_field/…), so you set the posture once instead of
    # enumerating each column in api_filter_lookups. Here we drop the non-indexable
    # `icontains` to keep the auto REST filters index-friendly: ?char_field=value is
    # an exact match, with ?char_field__startswith= and ?char_field__in= available.
    # A per-field api_filter_lookups entry (or the project-wide SNAPADMIN_API_TEXT_LOOKUPS
    # setting) still overrides this.
    api_default_text_lookups = ["exact", "startswith", "in"]

    # Every stored column is client-writable here — this model exists to exercise
    # the field types — but the allowlist is still spelled out, so adding a field
    # never silently widens the API's write surface.
    api_write_fields = [
        "char_field", "text_field", "wysiwyg_field",
        "integer_field", "positive_integer", "float_field", "decimal_field", "big_int",
        "date_field", "datetime_field", "time_field", "duration_field",
        "email_field", "slug_field", "url_field", "uuid_field", "ip_field",
        "image_field", "file_field", "boolean_field", "json_field",
        "rich_text_field", "phone_field", "color_field",
        "small_int_field", "pos_small_int_field", "pos_big_int_field",
    ]

    # Demonstrates data_retention_files (#RET2c): a purged row takes its
    # uploaded files with it instead of leaving them orphaned on disk. The
    # window is deliberately long (10 years) — this is dogfood for the
    # feature, not a real cleanup policy, and demo rows should not vanish
    # from under an evaluator a week after they create one.
    data_retention_days = 3650
    data_retention_field = "datetime_field"
    data_retention_files = ["image_field", "file_field"]
    subject_path = None  # field-type showcase, nothing subject-scoped

    class Meta:
        verbose_name = _("Showcase")
        verbose_name_plural = _("Showcase")


# ─────────────────────────────────────────────────────────────────────────────
# The other door — a plain Django model, opted in from outside
# ─────────────────────────────────────────────────────────────────────────────
# Every model above subclasses SnapModel. This one deliberately does not: it is a
# plain django.db.models.Model with plain Django fields, standing in for the table
# you already have in a brownfield project and are not going to rewrite. The
# @snap_model decorator registers it and records its configuration without touching
# its field layer, so opting in costs no migration of its own.
#
# The trade-offs are real and documented on the decorator: the retention purge and
# generated admin are opt-in keywords (data_retention_days, admin_enabled), and
# Elasticsearch mirroring comes from EsMirrorMixin, not from the decorator.
@snap_models.snap_model(
    # Only the counted quantity is client-settable; everything else is written by
    # the warehouse system that owns this table.
    api_write_fields=["on_hand"],
    search_fields=["sku", "warehouse"],
    # Stock rows describe goods, not people — no data subject to reach from here.
    # This still has to be stated: silence is snapadmin.E011, not a default.
    subject_path=None,
    # GDPR retention on a plain model: a count not renewed for ten years is
    # deleted, permanently, by the purge task / snapadmin_purge_expired_data.
    data_retention_days=3650,
    data_retention_field="counted_at",
    # A generated admin, opt-in for a plain model. reorder_cost stays guarded there
    # through api_field_permissions below, so no hand-written ModelAdmin is needed.
    admin_enabled=True,
)
class LegacyStockLevel(snap_models.EsMirrorMixin, django_models.Model):
    # EsMirrorMixin is the one thing inheritance adds that a decorator cannot:
    # the Elasticsearch mirror. It declares no column, so no migration.
    es_storage_mode = snap_models.EsStorageMode.DUAL
    # reorder_cost is left out of the index on purpose.
    es_mapping = {
        "sku": {"type": "text", "fields": {"raw": {"type": "keyword"}}},
        "warehouse": {"type": "text", "fields": {"raw": {"type": "keyword"}}},
        "on_hand": {"type": "integer"},
    }

    sku = django_models.CharField(max_length=64, db_index=True, verbose_name=_("SKU"))
    # snap_field() flags reach the generated admin; the column itself is unchanged.
    warehouse = snap_fields.snap_field(
        django_models.CharField(max_length=64, verbose_name=_("Warehouse")), filterable=True
    )
    on_hand = django_models.IntegerField(default=0, verbose_name=_("On Hand"))
    reorder_cost = django_models.DecimalField(
        max_digits=10, decimal_places=2, default=0, verbose_name=_("Reorder Cost"),
    )
    counted_at = django_models.DateTimeField(auto_now=True, verbose_name=_("Counted At"))

    # Field-level permission guards (#FUT3) — deliberately shown on this model rather
    # than on a SnapModel, because api_field_permissions is model-level metadata read
    # through get_model_meta(): it resolves from a class attribute on a decorated plain
    # model exactly as it does from a SnapModel subclass.
    #
    # Orthogonal to the PII masking configured in demo/core/settings.py, and the pair is
    # worth comparing: masking decides whether an already-visible value is starred,
    # this decides whether the field is in the response at all. What a buying price
    # costs the business if it leaks is not "a starred string" — it is absent, or it is
    # a competitor's margin, so it wants this guard and not that one.
    api_field_permissions = {
        "reorder_cost": {"read": "demo.view_stock_cost"},
    }

    def __str__(self):
        return f"{self.sku} @ {self.warehouse}"

    class Meta:
        verbose_name = _("Legacy Stock Level")
        verbose_name_plural = _("Legacy Stock Levels")
        # A narrow, purpose-made permission — the point of a field guard is lost if the
        # permission unlocking it is one every staff user already holds.
        permissions = [("view_stock_cost", "Can view stock reorder cost")]
