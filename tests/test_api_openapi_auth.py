"""
tests/test_api_openapi_auth.py  –  the OpenAPI schema knows SnapAdmin's token scheme
"""

import subprocess
import sys
from pathlib import Path

import pytest
from drf_spectacular.drainage import GENERATOR_STATS
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from drf_spectacular.generators import SchemaGenerator

from snapadmin.api.authentication import APITokenAuthentication

pytestmark = pytest.mark.django_db

ROOT = Path(__file__).resolve().parent.parent


def _generate(capsys):
    GENERATOR_STATS.reset()
    schema = SchemaGenerator().get_schema(request=None, public=True)
    return schema, capsys.readouterr().err


def test_the_demo_schema_resolves_the_authenticator(capsys):
    schema, warnings = _generate(capsys)

    assert "could not resolve authenticator" not in warnings
    scheme = schema["components"]["securitySchemes"]["snapadminToken"]
    assert (scheme["type"], scheme["in"], scheme["name"]) == ("apiKey", "header", "Authorization")
    assert "Token <key>" in scheme["description"]
    assert any(
        {"snapadminToken": []} in operation.get("security", [])
        for path in schema["paths"].values()
        for operation in path.values()
    )


def test_a_subclass_is_resolved_too():
    class Custom(APITokenAuthentication):
        pass

    extension = OpenApiAuthenticationExtension.get_match(Custom)

    assert extension.name == "snapadminToken"


def test_a_projects_own_extension_wins():
    registry = OpenApiAuthenticationExtension._registry
    before = list(registry)
    try:

        class ProjectScheme(OpenApiAuthenticationExtension):
            target_class = "snapadmin.api.authentication.APITokenAuthentication"
            name = "projectToken"

            def get_security_definition(self, auto_schema):
                return {"type": "apiKey", "in": "header", "name": "Authorization"}

        match = OpenApiAuthenticationExtension.get_match(APITokenAuthentication)

        assert match.name == "projectToken"
    finally:
        registry[:] = before


def test_the_api_package_imports_without_drf_spectacular():
    code = (
        "import sys; sys.modules['drf_spectacular'] = None\n"
        "import snapadmin.api\n"
        "assert 'snapadmin.api.openapi' not in sys.modules\n"
    )
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True
    )

    assert (done.returncode, done.stderr) == (0, "")
