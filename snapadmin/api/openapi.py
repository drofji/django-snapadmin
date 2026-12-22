"""
snapadmin/api/openapi.py

Tells drf-spectacular how :class:`~snapadmin.api.authentication.APITokenAuthentication`
(and its subclasses) authenticates, so the schema names the scheme and Swagger UI
shows *Authorize*. Imported by :mod:`snapadmin.api` when drf-spectacular is installed.
"""

from drf_spectacular.extensions import OpenApiAuthenticationExtension


class APITokenScheme(OpenApiAuthenticationExtension):
    target_class = "snapadmin.api.authentication.APITokenAuthentication"
    match_subclasses = True
    name = "snapadminToken"
    # Below the default (0): a project's own extension for the same class wins.
    priority = -1

    def get_security_definition(self, auto_schema):
        return {
            "type": "apiKey",
            "in": "header",
            "name": "Authorization",
            "description": "SnapAdmin API token. Send it with the `Token` prefix: "
            "`Authorization: Token <key>`",
        }
