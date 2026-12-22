"""
snapadmin.api

The REST and GraphQL layer (the ``[api]`` / ``[graphql]`` extras).
"""

try:
    # Makes drf-spectacular know the token scheme, with no code in the project.
    import snapadmin.api.openapi  # noqa: F401 - registers on import
except ImportError:  # drf-spectacular is not installed
    pass
