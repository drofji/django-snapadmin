"""
tests/test_csp.py

Strict Content-Security-Policy (#35): the nonce tag, a sweep that keeps the package's templates
and scripts free of inline code, the status badges under ``SNAPADMIN_CSP_STRICT``, and the
escaping of the token form's model picker.
"""

import json
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest
from django.template import Context, RequestContext, Template
from django.template.loader import render_to_string
from django.test import RequestFactory
from django.utils.functional import SimpleLazyObject

from snapadmin.fields import SnapStatusBadgeFieldChoice
from snapadmin.widgets import SmartModelSelectorWidget

PACKAGE = Path(__file__).resolve().parent.parent / "snapadmin"
TEMPLATES = sorted(
    p for p in (PACKAGE / "templates").rglob("*.html") if "email" not in p.parts
)
SCRIPTS = sorted(
    p for p in (PACKAGE / "static" / "snapadmin" / "js").glob("*.js") if ".min." not in p.name
)


def _render(request=None, **context):
    template = Template("{% load snapadmin_csp %}<script {% snap_csp_nonce %}></script>")
    if request is None:
        return template.render(Context(context))
    return template.render(RequestContext(request, context))


def _request(**attributes):
    request = RequestFactory().get("/")
    for name, value in attributes.items():
        setattr(request, name, value)
    return request


class TestNonceTag:
    def test_context_variable(self):
        assert _render(csp_nonce="abc") == '<script nonce="abc"></script>'

    def test_django_csp_request_attribute(self):
        assert _render(_request(csp_nonce="abc")) == '<script nonce="abc"></script>'

    def test_django_middleware_without_the_context_processor(self):
        assert _render(_request(_csp_nonce="abc")) == '<script nonce="abc"></script>'

    def test_request_taken_from_a_plain_context(self):
        assert _render(request=None, **{}) == "<script ></script>"
        template = Template("{% load snapadmin_csp %}{% snap_csp_nonce %}")
        assert template.render(Context({"request": _request(csp_nonce="abc")})) == 'nonce="abc"'

    def test_no_source_renders_nothing(self):
        assert _render(_request()) == "<script ></script>"

    def test_empty_string_counts_as_no_nonce(self):
        assert _render(_request(_csp_nonce="abc"), csp_nonce="") == '<script nonce="abc"></script>'

    def test_a_lazy_nonce_not_yet_read_is_still_used(self):
        class Lazy(SimpleLazyObject):
            def __bool__(self):  # Django's LazyNonce: falsy until first read
                return False

        assert _render(_request(_csp_nonce=Lazy(lambda: "abc"))) == '<script nonce="abc"></script>'

    def test_the_value_is_escaped(self):
        assert _render(csp_nonce='"><x') == '<script nonce="&quot;&gt;&lt;x"></script>'


def _markup(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    return re.sub(r"\{% comment %\}.*?\{% endcomment %\}", "", text, flags=re.S)


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_templates_carry_no_inline_code(path):
    text = _markup(path)
    assert not re.search(r"<style\b", text)
    assert not re.search(r"\sstyle\s*=", text)
    for tag in re.findall(r"<[a-zA-Z][^<>]*(?:\{%[^%]*%\}[^<>]*)*>", text):
        assert not re.search(r"\son[a-z]+\s*=", tag), tag
        if tag.startswith("<script"):
            assert " src=" in tag or 'type="application/json"' in tag, tag
            assert "snap_csp_nonce" in tag or "application/json" in tag, tag
        if tag.startswith("<link") and "stylesheet" in tag:
            assert "snap_csp_nonce" in tag, tag


@pytest.mark.parametrize("path", SCRIPTS, ids=lambda p: p.name)
def test_own_scripts_need_no_unsafe_source(path):
    source = path.read_text(encoding="utf-8")
    assert not re.search(r"createElement\(\s*[\"']style[\"']\s*\)", source)
    assert not re.search(r"\sstyle=[\"']", source)
    assert not re.search(r"\beval\s*\(|new Function\b", source)


@pytest.mark.parametrize("path", SCRIPTS, ids=lambda p: p.name)
def test_own_scripts_never_build_markup_from_values(path):
    """A template literal assigned to innerHTML is how the model picker injected its values."""
    assert not re.search(r"innerHTML\s*\+?=\s*`[^`]*\$\{", path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_no_template_prints_unescaped_json_into_an_attribute(path):
    """``|safe`` in a single-quoted attribute is allowed only for values the widget escapes."""
    found = set(re.findall(r"='\{\{\s*(\w+)\|safe\s*\}\}'", _markup(path)))
    assert found <= {"all_models_json", "current_values_json"}


class TestStatusBadge:
    choice = SnapStatusBadgeFieldChoice("paid", "#065f46", "#d1fae5")

    def test_default_markup_keeps_the_style_attribute(self):
        html = self.choice.get_html_choice("Paid", {})
        assert html.startswith('<a style="color: #065f46;')
        assert "data-snap-style" not in html

    def test_strict_mode_moves_the_style_into_a_data_attribute(self, settings):
        settings.SNAPADMIN_CSP_STRICT = True
        html = self.choice.get_html_choice("<b>", {"font-family": '"x"'})
        assert html.startswith('<a class="snap-badge" data-snap-style="color: #065f46;')
        assert " style=" not in html
        assert "&lt;b&gt;" in html
        assert "font-family: &quot;x&quot;" in html


class _Attributes(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []
        self.found = {}

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        attrs = dict(attrs)
        if "data-all-models" in attrs:
            self.found["models"] = attrs["data-all-models"]
        if tag == "input" and attrs.get("type") == "hidden":
            self.found["value"] = attrs["value"]


class TestModelPickerEscaping:
    @pytest.mark.parametrize("name", ["Journal d'audit", "</div><script>alert(1)</script> & '"])
    def test_a_hostile_name_stays_inside_the_attribute(self, monkeypatch, name):
        from demo.apps.shop.models import Product

        monkeypatch.setattr(Product._meta, "verbose_name", name)
        widget = SmartModelSelectorWidget()
        context = widget.get_context("allowed_models", [name], {})
        parser = _Attributes()
        parser.feed(render_to_string(widget.template_name, context))

        labels = [m["label"] for m in json.loads(parser.found["models"])["demo"]["models"]]
        assert name.capitalize() in labels
        assert json.loads(parser.found["value"]) == [name]
        assert "script" not in parser.tags
