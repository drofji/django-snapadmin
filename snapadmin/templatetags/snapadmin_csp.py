"""
``{% snap_csp_nonce %}``: the request's Content-Security-Policy nonce, for the ``<script>`` and
``<link>`` tags SnapAdmin writes itself::

    {% load snapadmin_csp %}
    <script src="..." {% snap_csp_nonce %}></script>

The nonce is taken from the ``csp_nonce`` context variable (the context processor of Django 6 or
django-csp), ``request.csp_nonce`` (django-csp) or ``request._csp_nonce`` (Django 6's middleware
without its context processor). With none of them the tag renders nothing.
"""

from django import template
from django.utils.html import format_html

register = template.Library()


def _nonce(context) -> str:
    request = getattr(context, "request", None) or context.get("request")
    # ``is not None``, never truthiness: Django's lazy nonce is falsy until it is first read.
    for source in (
        context.get("csp_nonce"),
        getattr(request, "csp_nonce", None),
        getattr(request, "_csp_nonce", None),
    ):
        if source is not None:
            value = str(source)
            if value:
                return value
    return ""


@register.simple_tag(takes_context=True)
def snap_csp_nonce(context) -> str:
    """``nonce="..."`` for the current request, or an empty string."""
    value = _nonce(context)
    return format_html('nonce="{}"', value) if value else ""
