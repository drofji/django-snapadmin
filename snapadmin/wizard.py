"""
snapadmin/wizard.py

Step forms for end users, outside the admin and the API: several ``django.forms``
forms behind one URL, collected in the session and handed to :meth:`SnapWizardView.done`
together. No extra dependency; ``django-formtools`` is the bigger alternative
(file uploads, pluggable storage).

::

    class SignupWizard(SnapWizardView):
        steps = [WizardStep("name", NameForm), WizardStep("contact", ContactForm)]

        def done(self, request, forms):
            create_account(**forms["name"].cleaned_data, **forms["contact"].cleaned_data)
            return redirect("welcome")

Only the submitted strings are stored in the session, never cleaned data; every
step is validated again before ``done()``. The stored values are dropped when the
wizard ends, expires (:attr:`SnapWizardView.max_age`) or another user or tenant
continues it. Login and rate limits are the project's choice.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from django import forms
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect, QueryDict
from django.template.response import TemplateResponse
from django.utils.decorators import method_decorator
from django.utils.text import capfirst
from django.views import View
from django.views.decorators.csrf import csrf_protect

from snapadmin.tenancy import ALL_TENANTS, get_current_tenant

__all__ = ["SnapWizardView", "WizardStep"]

#: The hidden field naming the step a POST belongs to.
STEP_FIELD = "wizard_step"
_NOT_STORED = frozenset({STEP_FIELD, "csrfmiddlewaretoken"})


class WizardStep(NamedTuple):
    """One page of a :class:`SnapWizardView`."""

    name: str
    form_class: type[forms.BaseForm]
    title: str = ""


class _Progress(NamedTuple):
    active: list[WizardStep]  # the steps that apply, in order
    forms: dict[str, forms.BaseForm]  # the completed ones, bound and valid
    incomplete: WizardStep | None  # the first step still to fill in


@method_decorator(csrf_protect, name="dispatch")
class SnapWizardView(View):
    """A multi-step form behind one URL.

    ``GET ?step=<name>`` shows a step; a step is reachable once every step before
    it is complete. Set :attr:`steps` and override :meth:`done`.
    """

    steps: Sequence[WizardStep] = ()
    template_name = "snapadmin/wizard/step.html"
    #: Seconds the collected values live; ``None`` leaves it to the session.
    max_age: int | None = 3600

    # ── Hooks ────────────────────────────────────────────────────────────────

    def include_step(self, step: WizardStep, data: Mapping[str, dict]) -> bool:
        """Whether ``step`` applies; ``data`` is the cleaned data of the steps before it."""
        return True

    def get_form_kwargs(self, step: WizardStep, data: Mapping[str, dict]) -> dict:
        """Extra keyword arguments for the step's form."""
        return {}

    def get_context_data(self, **kwargs: Any) -> dict:
        """The template context; extend it through ``super()``."""
        return {"view": self, "step_field": STEP_FIELD, **kwargs}

    def done(self, request: HttpRequest, forms: dict) -> HttpResponse:
        """Act on the finished wizard; ``forms`` maps step name to valid form.

        A ``ValidationError`` raised here keeps the values and shows the message on
        the last step.
        """
        raise NotImplementedError

    # ── Requests ─────────────────────────────────────────────────────────────

    def dispatch(self, request, *args, **kwargs):
        self._check_configuration()
        response = super().dispatch(request, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    def get(self, request, *args, **kwargs):
        stored = self._load()["steps"]
        progress = self._progress(stored)
        requested = request.GET.get("step")
        if requested is None:
            step = progress.incomplete or progress.active[-1]
        else:
            found = self._reachable(progress, requested)
            if found is None:
                return self._go_to(progress.incomplete or progress.active[-1])
            step = found
        return self._render(progress, step, self._form(step, progress, stored.get(step.name)))

    def post(self, request, *args, **kwargs):
        state = self._load()
        progress = self._progress(state["steps"])
        step = self._reachable(progress, request.POST.get(STEP_FIELD))
        if step is None:
            return self._go_to(progress.incomplete or progress.active[-1])
        values = {key: request.POST.getlist(key) for key in request.POST if key not in _NOT_STORED}
        form = self._form(step, progress, values)
        if not form.is_valid():
            return self._render(progress, step, form)
        state["steps"][step.name] = values
        request.session[self._session_key()] = state

        progress = self._progress(state["steps"])
        names = [each.name for each in progress.active]
        # The next page, not the end, also after going back to change an answer.
        following = progress.active[names.index(step.name) + 1 :] if step.name in names else []
        if following and self._reachable(progress, following[0].name):
            return self._go_to(following[0])
        # Revalidation can refuse a step that just passed (a name taken meanwhile).
        if progress.incomplete is not None:
            return self._go_to(progress.incomplete)
        return self._finish(state, progress)

    def _finish(self, state: dict, progress: _Progress) -> HttpResponse:
        key = self._session_key()
        # Gone, and saved, before done() runs: a second submit finds nothing to repeat.
        del self.request.session[key]
        self.request.session.save()
        try:
            return self.done(self.request, dict(progress.forms))
        except ValidationError as exc:
            self.request.session[key] = state
            step = progress.active[-1]
            form = progress.forms[step.name]
            form.add_error(None, exc.messages)
            return self._render(progress, step, form)

    # ── Internals ────────────────────────────────────────────────────────────

    def _check_configuration(self) -> None:
        label = type(self).__name__
        if not self.steps:
            raise ImproperlyConfigured(f"{label}.steps is empty.")
        names = [step.name for step in self.steps]
        if len(set(names)) != len(names) or not all(names):
            raise ImproperlyConfigured(f"{label}.steps need unique, non-empty names: {names}.")
        for step in self.steps:
            if not (
                isinstance(step.form_class, type) and issubclass(step.form_class, forms.BaseForm)
            ):
                raise ImproperlyConfigured(f"{label}: step {step.name!r} has no form class.")
        if type(self).done is SnapWizardView.done:
            raise ImproperlyConfigured(f"{label} must override done().")

    def _session_key(self) -> str:
        cls = type(self)
        where = "&".join(f"{key}={value}" for key, value in sorted(self.kwargs.items()))
        return f"snapadmin_wizard:{cls.__module__}.{cls.__qualname__}:{where}"

    def _owner(self) -> list[str | None]:
        """Who the values belong to: the signed-in user and the bound tenant."""
        user = getattr(self.request, "user", None)
        tenant = get_current_tenant()
        return [
            str(user.pk) if user is not None and user.is_authenticated else None,
            "*" if tenant is ALL_TENANTS else None if tenant is None else f"={tenant}",
        ]

    def _load(self) -> dict:
        state = self.request.session.get(self._session_key())
        if state is not None:
            expired = self.max_age is not None and time.time() - state["started"] > self.max_age
            if not expired and state["owner"] == self._owner():
                return state
            del self.request.session[self._session_key()]
        return {"started": time.time(), "owner": self._owner(), "steps": {}}

    def _form(self, step: WizardStep, progress: _Progress, values: dict | None) -> forms.BaseForm:
        data = {name: form.cleaned_data for name, form in progress.forms.items()}
        return self._build(step, data, values)

    def _build(self, step: WizardStep, data: dict, values: dict | None) -> forms.BaseForm:
        kwargs = self.get_form_kwargs(step, data)
        if values is not None:
            submitted = QueryDict(mutable=True)
            for key, entries in values.items():
                submitted.setlist(key, entries)
            kwargs = {**kwargs, "data": submitted}
        form = step.form_class(**kwargs)
        if any(isinstance(field, forms.FileField) for field in form.fields.values()):
            raise ImproperlyConfigured(
                f"{type(self).__name__}: step {step.name!r} has a file field; an upload cannot "
                "be kept in the session."
            )
        return form

    def _progress(self, stored: dict) -> _Progress:
        active: list[WizardStep] = []
        done: dict[str, forms.BaseForm] = {}
        data: dict[str, dict] = {}
        incomplete = None
        for step in self.steps:
            if not self.include_step(step, data):
                continue
            active.append(step)
            if incomplete is not None:
                continue
            if step.name in stored:
                form = self._build(step, data, stored[step.name])
                if form.is_valid():
                    done[step.name] = form
                    data[step.name] = form.cleaned_data
                    continue
            incomplete = step
        if not active:
            raise ImproperlyConfigured(f"{type(self).__name__}.include_step() left no step.")
        return _Progress(active, done, incomplete)

    def _reachable(self, progress: _Progress, name: str | None) -> WizardStep | None:
        for step in progress.active:
            if step.name == name and (step.name in progress.forms or step == progress.incomplete):
                return step
        return None

    def _url(self, step: WizardStep) -> str:
        query = self.request.GET.copy()
        query["step"] = step.name
        return f"{self.request.path}?{query.urlencode()}"

    def _go_to(self, step: WizardStep) -> HttpResponse:
        return HttpResponseRedirect(self._url(step))

    def _render(self, progress: _Progress, step: WizardStep, form: forms.BaseForm) -> HttpResponse:
        index = progress.active.index(step)
        pages = [
            {
                "title": each.title or capfirst(each.name.replace("_", " ")),
                "current": each == step,
                "url": self._url(each) if self._reachable(progress, each.name) else "",
            }
            for each in progress.active
        ]
        context = self.get_context_data(
            form=form,
            step=step,
            steps=pages,
            title=pages[index]["title"],
            previous_url=self._url(progress.active[index - 1]) if index else "",
            is_last=index == len(progress.active) - 1,
        )
        return TemplateResponse(self.request, self.template_name, context)
