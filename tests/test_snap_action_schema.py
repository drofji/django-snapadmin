"""#30: every @snap_action in the OpenAPI schema, filtered for the caller."""

import json

import pytest
from django.contrib.auth.models import Permission
from django.core.management import call_command
from rest_framework import serializers
from rest_framework.test import APIClient
from rest_framework.views import APIView

from demo.apps.shop.models import Customer, ExchangeRate, Order, Product
from snapadmin.api import schema_views
from snapadmin.api.schema import SnapSchemaGenerator
from snapadmin.api.views import snap_action
from snapadmin.models import APIToken

SCHEMA = "/api/schema/?format=json"


class Query(serializers.Serializer):
    times = serializers.IntegerField(min_value=1)


class Answer(serializers.Serializer):
    echo = serializers.IntegerField()


@snap_action(detail=False, methods=("get",), input=Query, output=Answer, summary="Echo")
def echo(cls, request):
    return {"echo": request.snap_input["times"]}


@snap_action(methods=("post", "delete"), input=f"{__name__}.Query", description="Both")
def both(self, request):
    return {"times": request.snap_input["times"]}


@snap_action(permission="demo.view_product")
def refresh(self, request):
    return {}


@pytest.fixture
def actions(monkeypatch):
    monkeypatch.setattr(Product, "echo", classmethod(echo).__func__, raising=False)
    monkeypatch.setattr(Product, "both", both, raising=False)
    monkeypatch.setattr(ExchangeRate, "refresh", refresh, raising=False)


def token_client(user, **kwargs):
    token = APIToken.create_for_user(user, "schema", **kwargs)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {token.token_key}")
    return client


def schema(client):
    response = client.get(SCHEMA)
    assert response.status_code == 200, response.content
    return json.loads(response.content)


def action_operations(document):
    return {
        (path, method): operation
        for path, item in document["paths"].items()
        for method, operation in item.items()
        if path.startswith("/api/models/demo/")
    }


def listed(document):
    return {(path.split("/")[-4 if "{id}" in path else -3], path.split("/")[-2], method)
            for path, method in action_operations(document)}


def body_of(document, operation):
    content = operation["requestBody"]["content"]["application/json"]["schema"]
    return document["components"]["schemas"][content["$ref"].rsplit("/", 1)[1]]


@pytest.fixture
def superuser_client(admin_user):
    return token_client(admin_user, allowed_scopes=["orders:discount"])


@pytest.mark.django_db
class TestDecorator:
    @pytest.mark.parametrize("argument", ["input", "output"])
    @pytest.mark.parametrize("value", [5, int, Query()])
    def test_anything_but_a_serializer_class_or_path_raises(self, argument, value):
        with pytest.raises(TypeError):
            snap_action(**{argument: value})

    def test_a_dotted_path_naming_no_serializer_raises_when_used(self):
        from snapadmin.api.views import resolve_action_serializer

        with pytest.raises(TypeError):
            resolve_action_serializer("builtins.int")


@pytest.mark.django_db
class TestDispatch:
    def test_query_parameters_validate_a_get(self, superuser_client, actions):
        ok = superuser_client.get("/api/models/demo/Product/echo/?times=3")
        assert (ok.status_code, ok.json()) == (200, {"echo": 3})
        bad = superuser_client.get("/api/models/demo/Product/echo/?times=0")
        assert bad.status_code == 400 and "times" in bad.json()

    def test_body_validates_a_post(self, superuser_client, order):
        url = f"/api/models/demo/Order/{order.pk}/apply_discount/"
        assert superuser_client.post(url, {"percent": "90"}, format="json").status_code == 400
        response = superuser_client.post(url, {"percent": "10"}, format="json")
        assert response.status_code == 200, response.content
        assert response.json() == {"total": "89.99"}

    def test_permission_is_checked_before_input(self, admin_user, order):
        url = f"/api/models/demo/Order/{order.pk}/apply_discount/"
        assert token_client(admin_user).post(url, {}, format="json").status_code == 403

    def test_the_object_is_looked_up_before_input(self, superuser_client):
        url = "/api/models/demo/Order/999999/apply_discount/"
        assert superuser_client.post(url, {}, format="json").status_code == 404

    def test_a_session_caller_needs_no_scope(self, admin_user, order):
        client = APIClient()
        client.force_authenticate(user=admin_user)
        url = f"/api/models/demo/Order/{order.pk}/apply_discount/"
        assert client.post(url, {"percent": "10"}, format="json").status_code == 200

    def test_an_inactive_user_is_refused(self, admin_user):
        from snapadmin.api.views import get_snap_action, snap_action_allowed

        admin_user.is_active = False
        spec = get_snap_action(Order, "recalculate_total")
        assert snap_action_allowed(admin_user, None, Order, spec) is False
        assert snap_action_allowed(None, None, Order, spec) is False

    def test_introspection_lists_summary_and_scope(self, superuser_client):
        models = superuser_client.get("/api/models/schema/").json()["models"]
        order = next(m for m in models if m["model_name"] == "Order")
        entry = {a["name"]: a for a in order["actions"]}["apply_discount"]
        assert entry["scope"] == "orders:discount"
        assert entry["summary"] == "Apply a percentage discount to the order total"


@pytest.mark.django_db
class TestSchema:
    def test_input_and_output(self, superuser_client, actions):
        document = schema(superuser_client)
        paths = document["paths"]
        discount = paths["/api/models/demo/Order/{id}/apply_discount/"]["post"]
        assert discount["operationId"] == "demo_order_apply_discount"
        assert discount["tags"] == ["demo.Order"]
        assert "percent" in body_of(document, discount)["properties"]
        answer = discount["responses"]["200"]["content"]["application/json"]["schema"]
        assert answer["$ref"].endswith("/OrderTotal")

        get = paths["/api/models/demo/Product/echo/"]["get"]
        assert get["summary"] == "Echo" and "requestBody" not in get
        assert [(p["name"], p["in"]) for p in get["parameters"]] == [("times", "query")]

        item = paths["/api/models/demo/Product/{id}/both/"]
        assert item["post"]["operationId"] == "demo_product_both_post"
        assert item["delete"]["operationId"] == "demo_product_both_delete"
        assert item["post"]["parameters"][0]["schema"]["type"] == "integer"
        assert "/api/models/{app_label}/{model_name}/{id}/{action_name}/" in paths

    def test_read_only_model_lists_no_write_action(self, superuser_client, actions):
        assert not any("ExchangeRate" in path for path, _ in action_operations(schema(superuser_client)))

    def test_anonymous_sees_no_action(self, anon_client):
        assert action_operations(schema(anon_client)) == {}

    def test_token_limited_by_allowed_models(self, admin_user, actions):
        client = token_client(admin_user, allowed_models=["demo.Product"])
        assert {model for model, _, _ in listed(schema(client))} == {"Product"}

    def test_invalid_token_is_refused(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Token nope")
        assert client.get(SCHEMA).status_code in (401, 403)

    def test_private_and_varying(self, anon_client):
        response = anon_client.get(SCHEMA)
        assert "private" in response["Cache-Control"]
        assert "Authorization" in response["Vary"] and "Cookie" in response["Vary"]

    def test_listed_equals_not_forbidden(self, admin_user, regular_user, order, product, actions):
        regular_user.user_permissions.add(
            Permission.objects.get(content_type__app_label="demo", codename="view_product")
        )
        session = APIClient()
        session.force_login(admin_user)
        callers = [
            token_client(admin_user),
            token_client(admin_user, allowed_scopes=["orders:discount"]),
            token_client(admin_user, allowed_models=["demo.Product"]),
            token_client(regular_user),
            session,
        ]
        everything = [
            (Order, order.pk, "recalculate_total", "post"),
            (Order, order.pk, "apply_discount", "post"),
            (Product, None, "echo", "get"),
            (Product, product.pk, "both", "post"),
            (Product, product.pk, "both", "delete"),
        ]
        for client in callers:
            shown = listed(schema(client))
            for model, pk, name, method in everything:
                url = f"/api/models/demo/{model.__name__}/" + (f"{pk}/" if pk else "")
                status = getattr(client, method)(f"{url}{name}/").status_code
                assert ((model.__name__, name, method) in shown) == (status != 403), (
                    model.__name__, name, method, status,
                )

    def test_url_prefix_is_kept(self, actions):
        from django.urls import include, path

        patterns = [path("x/y/", include("snapadmin.urls"))]
        document = SnapSchemaGenerator(patterns=patterns).get_schema(public=True)
        assert "/x/y/models/demo/Product/echo/" in document["paths"]

    def test_the_command_lists_every_action(self, tmp_path, actions):
        target = tmp_path / "schema.json"
        call_command(
            "spectacular",
            "--generator-class",
            "snapadmin.api.schema.SnapSchemaGenerator",
            "--format",
            "openapi-json",
            "--file",
            str(target),
        )
        paths = json.loads(target.read_text())["paths"]
        assert "/api/models/demo/Order/{id}/apply_discount/" in paths
        assert "/api/models/demo/Product/echo/" in paths

    def test_a_project_generator_is_respected(self, monkeypatch):
        from drf_spectacular.settings import spectacular_settings

        assert schema_views.SnapSchemaView.generator_class is SnapSchemaGenerator
        monkeypatch.setattr(spectacular_settings, "DEFAULT_GENERATOR_CLASS", APIView)
        assert schema_views._generator_class() is APIView


@pytest.mark.django_db
class TestPerCaller:
    @pytest.fixture(autouse=True)
    def _on(self, settings):
        settings.SNAPADMIN_SCHEMA_PER_CALLER = True

    def test_anonymous_gets_no_model_operation(self, anon_client):
        assert not any(p.startswith("/api/models/{app_label}") for p in schema(anon_client)["paths"])

    def test_generic_operations_are_narrowed(self, admin_user):
        client = token_client(admin_user, allowed_models=["demo.ExchangeRate"])
        paths = schema(client)["paths"]
        listing = paths["/api/models/{app_label}/{model_name}/"]
        assert set(listing) == {"get"}  # the model is read-only
        enums = {p["name"]: p["schema"].get("enum") for p in listing["get"]["parameters"]}
        assert enums["app_label"] == ["demo"]
        assert enums["model_name"] == ["ExchangeRate"]
        assert "/api/models/{app_label}/{model_name}/{id}/{action_name}/" not in paths

    def test_dispatcher_stays_where_an_action_is_reachable(self, superuser_client):
        paths = schema(superuser_client)["paths"]
        generic = paths["/api/models/{app_label}/{model_name}/{id}/{action_name}/"]
        enums = {p["name"]: p["schema"].get("enum") for p in generic["post"]["parameters"]}
        assert enums["model_name"] == ["Order"]
        assert "get" not in generic
        assert "/api/tokens/" in paths


HISTORY = "/api/history/{app_label}/{model_name}/{object_id}/"
RESTORE = HISTORY + "{version_id}/restore/"
REPORTS = "/api/reports/{app_label}/{model_name}/"
REPORT = REPORTS + "{name}/"


def models_of(paths, path):
    """The models an operation names, ``None`` when it names none."""
    [operation] = paths[path].values()
    enums = {p["name"]: p["schema"].get("enum") for p in operation["parameters"]}
    return enums["model_name"]


@pytest.mark.django_db
class TestHistoryAndReports:
    """They answer for a few models only, so the schema names those."""

    @pytest.mark.parametrize("per_caller", [False, True])
    def test_only_models_that_answer_are_listed(
        self, settings, monkeypatch, superuser_client, per_caller
    ):
        settings.SNAPADMIN_SCHEMA_PER_CALLER = per_caller
        paths = schema(superuser_client)["paths"]
        assert models_of(paths, HISTORY) == models_of(paths, RESTORE) == ["Customer", "Order"]
        assert models_of(paths, REPORTS) == models_of(paths, REPORT) == ["Order", "Product"]

        # A model answering 405 leaves the list; without any model the path goes.
        monkeypatch.setattr(Order, "api_http_method_names", ["get"], raising=False)
        monkeypatch.setattr(Customer, "api_http_method_names", ["post"], raising=False)
        monkeypatch.setattr(Product, "api_http_method_names", ["post"], raising=False)
        paths = schema(superuser_client)["paths"]
        assert models_of(paths, HISTORY) == ["Order"]
        assert models_of(paths, RESTORE) == ["Customer"]
        assert models_of(paths, REPORTS) == ["Order"]

        monkeypatch.setattr(Order, "api_http_method_names", ["post"], raising=False)
        assert not {HISTORY, REPORTS, REPORT} & set(schema(superuser_client)["paths"])

    def test_the_caller_sees_only_what_they_may_use(self, django_user_model):
        user = django_user_model.objects.create_user("viewer")
        user.user_permissions.add(Permission.objects.get(codename="view_order"))
        paths = schema(token_client(user))["paths"]
        assert models_of(paths, HISTORY) == ["Order"]
        assert RESTORE not in paths

    def test_an_anonymous_reader_learns_no_model_names(self, settings, anon_client):
        paths = schema(anon_client)["paths"]
        assert models_of(paths, HISTORY) is None and models_of(paths, REPORT) is None
        settings.SNAPADMIN_SCHEMA_PER_CALLER = True
        assert not {HISTORY, RESTORE, REPORTS, REPORT} & set(schema(anon_client)["paths"])

    def test_without_a_request_every_answering_model_is_listed(self):
        paths = SnapSchemaGenerator().get_schema(public=True)["paths"]
        assert models_of(paths, HISTORY) == ["Customer", "Order"]
        assert models_of(paths, REPORTS) == ["Order", "Product"]


@pytest.mark.django_db
def test_swagger_names_the_auth_schemes_so_authorize_reloads(anon_client):
    names = schema_views.SnapSwaggerView()._get_schema_auth_names()
    assert "snapadminToken" in names
    assert b"snapadminToken" in anon_client.get("/api/docs/").content
