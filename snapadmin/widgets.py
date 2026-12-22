"""
Custom Django form widgets used by SnapAdmin's admin forms.

``SmartModelSelectorWidget`` renders the app/model picker (backed by the registered
``SnapModel`` set) used where a field references a model by ``app_label.Model``. These
are admin-form building blocks; the field types that opt into them live in
:mod:`snapadmin.fields`.
"""

from django import forms
from django.apps import apps
from django.template.loader import render_to_string
from django.utils.safestring import mark_safe
from django.utils.encoding import force_str
import json


def _attribute_json(value) -> str:
    """``value`` as JSON that cannot end the HTML attribute or open a tag it is printed into.

    The template prints these strings with ``|safe`` inside single-quoted attributes, and a
    verbose name is free text ("Journal d'audit"). ``\\u00XX`` escapes are still the same JSON.
    """
    text = json.dumps(value)
    for char in "&<>'":
        text = text.replace(char, f"\\u{ord(char):04x}")
    return text


class SmartModelSelectorWidget(forms.Widget):
    template_name = "snapadmin/widgets/smart_model_selector.html"

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)

        # Prepare data for JS
        all_models = {}
        for app_config in apps.get_app_configs():
            models = []
            for model in app_config.get_models():
                models.append(
                    {
                        "label": force_str(model._meta.verbose_name).capitalize(),
                        "value": f"{app_config.label}.{model.__name__}",
                    }
                )
            if models:
                all_models[app_config.label] = {
                    "label": force_str(app_config.verbose_name),
                    "models": models,
                }

        current_values = []
        if value:
            if isinstance(value, str):
                try:
                    current_values = json.loads(value)
                except json.JSONDecodeError:
                    current_values = []
            elif isinstance(value, list):
                current_values = value

        context["all_models_json"] = _attribute_json(all_models)
        context["current_values"] = current_values
        context["current_values_json"] = _attribute_json(current_values)
        context["name"] = name
        return context

    def render(self, name, value, attrs=None, renderer=None):
        context = self.get_context(name, value, attrs)
        return mark_safe(render_to_string(self.template_name, context))  # noqa: S308 - autoescaped template

    def value_omitted_from_data(self, data, files, name):
        # An empty/missing/unparseable submission is treated as "no change" rather
        # than "clear to []", because [] means "unrestricted, fall back to the
        # user's Django permissions" (see APIToken.can_access_model). If the page's
        # JS fails to repopulate the hidden input (CSP block, JS error, a stray
        # character in some model's verbose_name breaking JSON.parse), the browser
        # would otherwise submit a literal '[]' and silently widen a restricted
        # token's scope to everything the owning user can touch. Returning True
        # here makes Django's construct_instance() skip the field entirely, so the
        # token keeps its existing allowed_models. The tradeoff: this widget can
        # never be used to deliberately clear allowed_models back to [] — only to
        # widen it by adding entries or narrow it to a non-empty subset. A scope
        # that silently self-widens on save is a worse failure mode than a scope
        # that can't be fully cleared from one screen.
        raw = data.get(name)
        if raw in (None, ""):
            return True
        if isinstance(raw, (list, dict)):
            parsed = raw
        else:
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                return True
        return parsed == []

    class Media:
        js = ["snapadmin/js/model_selector.js"]
        css = {"all": ["snapadmin/css/admin.css"]}
