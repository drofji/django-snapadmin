"""
snapadmin/api/schema_views.py

The OpenAPI schema and Swagger UI views SnapAdmin's URLconf serves.

Separate from :mod:`snapadmin.api.schema` so that a project naming
``SnapSchemaGenerator`` in ``SPECTACULAR_SETTINGS`` causes no import cycle with
:mod:`drf_spectacular.views`.
"""

from django.utils.cache import patch_cache_control, patch_vary_headers
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.settings import spectacular_settings
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from snapadmin.api.authentication import get_api_authentication_classes
from snapadmin.api.schema import SnapSchemaGenerator
from snapadmin.conf import get_setting


def _with_api_authentication(classes) -> list[type]:
    """``classes`` plus the SnapAdmin API's authentication classes, once each."""
    return list(dict.fromkeys([*classes, *get_api_authentication_classes()]))


def _generator_class() -> type:
    """``SnapSchemaGenerator``, unless the project configured a generator of its own."""
    configured = spectacular_settings.DEFAULT_GENERATOR_CLASS
    return SnapSchemaGenerator if configured is SchemaGenerator else configured


class SnapSchemaView(SpectacularAPIView):
    """The schema, listing what the caller may do.

    It authenticates like the API too, so a token sees its own actions; the
    answer is private and varies by credentials. ``SNAPADMIN_SCHEMA_PER_CALLER``
    narrows the whole schema to the caller, not only the actions.
    """

    generator_class = _generator_class()

    def get_authenticators(self):
        return [auth() for auth in _with_api_authentication(self.authentication_classes)]

    def _get_schema_response(self, request):
        if get_setting("SNAPADMIN_SCHEMA_PER_CALLER", False):
            self.serve_public = False
        return super()._get_schema_response(request)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        patch_cache_control(response, private=True)
        patch_vary_headers(response, ["Authorization", "Cookie"])
        return response


class SnapSwaggerView(SpectacularSwaggerView):
    """Swagger UI that reloads the schema after *Authorize*."""

    def _get_schema_auth_names(self):
        matches = (
            OpenApiAuthenticationExtension.get_match(auth)
            for auth in _with_api_authentication(self.authentication_classes)
        )
        return [match.name for match in matches if match]
