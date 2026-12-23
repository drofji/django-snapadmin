"""``SnapWizardView``: step forms kept in the session."""

from __future__ import annotations

import pytest
from django import forms
from django.contrib.auth.models import AnonymousUser, Permission, User
from django.contrib.sessions.backends.db import SessionStore
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.http import HttpResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse

from demo.apps.shop.models import Customer
from snapadmin.tenancy import use_all_tenants, use_tenant
from snapadmin.wizard import SnapWizardView, WizardStep

pytestmark = pytest.mark.django_db


class NameForm(forms.Form):
    name = forms.CharField()
    company = forms.BooleanField(required=False)


class CompanyForm(forms.Form):
    vat = forms.CharField()


class ColorsForm(forms.Form):
    colors = forms.MultipleChoiceField(choices=[("r", "Red"), ("g", "Green")])


class UploadForm(forms.Form):
    upload = forms.FileField()


class Wizard(SnapWizardView):
    steps = [
        WizardStep("name", NameForm, "Your name"),
        WizardStep("company", CompanyForm),
        WizardStep("colors", ColorsForm),
    ]
    results: list = []
    refuse = False

    def include_step(self, step, data):
        return step.name != "company" or data.get("name", {}).get("company", False)

    def done(self, request, forms):
        if self.refuse:
            raise ValidationError("Sold out.")
        self.results.append({name: form.cleaned_data for name, form in forms.items()})
        return HttpResponse("done")


@pytest.fixture(autouse=True)
def reset():
    Wizard.results = []


class Visitor:
    """One browser: a session and a user, sent through the view."""

    def __init__(self, view=Wizard, user=None, **kwargs):
        self.view = view.as_view()
        self.session = SessionStore()
        self.user = user or AnonymousUser()
        self.kwargs = kwargs

    def _send(self, request):
        request.session = self.session
        request.user = self.user
        request._dont_enforce_csrf_checks = True
        response = self.view(request, **self.kwargs)
        if hasattr(response, "render"):
            response.render()
        return response

    def get(self, step=None, **query):
        if step is not None:
            query["step"] = step
        return self._send(RequestFactory().get("/w/", query))

    def post(self, step, **data):
        return self._send(RequestFactory().post("/w/", {"wizard_step": step, **data}))

    def stored(self):
        return next((v for k, v in self.session.items() if k.startswith("snapadmin_wizard:")), None)


def test_full_flow_keeps_only_submitted_strings():
    visitor = Visitor()

    first = visitor.get()
    assert first.status_code == 200
    assert first["Cache-Control"] == "no-store"
    html = first.content.decode()
    assert 'aria-current="step"' in html and "Your name" in html
    assert "<script" not in html and "style=" not in html

    assert visitor.post("name", name="Ada", csrfmiddlewaretoken="x").url == "/w/?step=colors"
    assert visitor.stored()["steps"] == {"name": {"name": ["Ada"]}}
    response = visitor.post("colors", colors=["r", "g"])

    assert response.content == b"done"
    assert response["Cache-Control"] == "no-store"
    assert Wizard.results == [
        {"name": {"name": "Ada", "company": False}, "colors": {"colors": ["r", "g"]}}
    ]
    assert visitor.stored() is None


def test_a_conditional_step_and_going_back():
    visitor = Visitor()
    assert visitor.post("name", name="Ada", company="on").url == "/w/?step=company"
    assert visitor.post("company", vat="DE1").url == "/w/?step=colors"

    page = visitor.get("name").content.decode()
    assert 'value="Ada"' in page
    assert 'href="/w/?step=company"' in page
    # Changing an earlier answer leads on to the next page, not to the end.
    assert visitor.post("name", name="Bo", company="on").url == "/w/?step=company"
    assert Wizard.results == []
    back = visitor.get("company", ref="mail").content.decode()
    assert 'href="/w/?ref=mail&amp;step=name"' in back

    # Without the company the stored answer of that step is not handed over.
    assert visitor.post("name", name="Bo").url == "/w/?step=colors"
    visitor.post("colors", colors=["r"])
    assert set(Wizard.results[0]) == {"name", "colors"}


@pytest.mark.parametrize("step", ["colors", "nothing", "company"])
def test_a_step_cannot_be_skipped_to(step):
    visitor = Visitor()

    assert visitor.get(step).url == "/w/?step=name"
    assert visitor.post(step, colors=["r"]).url == "/w/?step=name"
    assert Wizard.results == []


def test_invalid_input_is_shown_and_not_stored():
    visitor = Visitor()

    response = visitor.post("name", name="")

    assert response.status_code == 200
    assert 'role="alert"' in response.content.decode()
    assert visitor.stored() is None


def test_a_later_step_that_stopped_being_valid_is_asked_again():
    visitor = Visitor()
    visitor.post("name", name="Ada", company="on")
    visitor.post("company", vat="DE1")
    state = visitor.stored()
    state["steps"]["company"] = {"vat": [""]}
    visitor.session.modified = True

    assert visitor.post("name", name="Ada", company="on").url == "/w/?step=company"
    assert visitor.post("colors", colors=["r"]).url == "/w/?step=company"
    assert visitor.get().status_code == 200


def test_a_step_that_fails_on_revalidation_is_asked_again():
    """A name can be taken between two validations of the same values."""
    passes = iter([True])

    class Once(forms.Form):
        name = forms.CharField()

        def clean_name(self):
            if not next(passes, False):
                raise ValidationError("Taken.")
            return self.cleaned_data["name"]

    visitor = Visitor(type("Taken", (Wizard,), {"steps": [WizardStep("only", Once)]}))

    assert visitor.post("only", name="Ada").url == "/w/?step=only"
    assert Wizard.results == []


@pytest.mark.parametrize(
    "change",
    [
        lambda v: v.stored().update(started=0),
        lambda v: setattr(v, "user", User.objects.create_user("other")),
    ],
    ids=["expired", "another user"],
)
def test_the_values_are_dropped(change):
    visitor = Visitor()
    visitor.post("name", name="Ada")

    change(visitor)

    assert visitor.get("colors").url == "/w/?step=name"
    assert visitor.stored() is None


def test_another_tenant_starts_over():
    visitor = Visitor()
    with use_tenant("a.example"):
        visitor.post("name", name="Ada")
        assert visitor.get("colors").status_code == 200
    with use_tenant("b.example"):
        assert visitor.get("colors").status_code == 302
    with use_all_tenants():
        visitor.post("name", name="Ada")
        assert visitor.get("colors").status_code == 200


def test_no_max_age_keeps_the_values():
    visitor = Visitor(type("Forever", (Wizard,), {"max_age": None}))
    visitor.post("name", name="Ada")
    visitor.stored().update(started=0)

    assert visitor.get("colors").status_code == 200


def test_url_kwargs_keep_two_wizards_apart():
    visitor = Visitor(shop="1")
    visitor.post("name", name="Ada")
    visitor.kwargs = {"shop": "2"}

    assert visitor.get("colors").status_code == 302


def test_a_second_submit_does_not_run_done_again():
    visitor = Visitor()
    visitor.post("name", name="Ada")
    visitor.post("colors", colors=["r"])

    assert visitor.post("colors", colors=["r"]).url == "/w/?step=name"
    assert len(Wizard.results) == 1


def test_an_error_from_done_keeps_the_values():
    visitor = Visitor(type("Refusing", (Wizard,), {"refuse": True}))
    visitor.post("name", name="Ada")

    response = visitor.post("colors", colors=["r"])

    assert response.status_code == 200
    assert "Sold out." in response.content.decode()
    assert set(visitor.stored()["steps"]) == {"name", "colors"}


def test_form_kwargs_reach_the_form():
    class Prefixed(Wizard):
        def get_form_kwargs(self, step, data):
            return {"prefix": step.name}

    visitor = Visitor(Prefixed)

    assert visitor.post("name", **{"name-name": "Ada"}).url == "/w/?step=colors"


@pytest.mark.parametrize(
    "steps",
    [
        [],
        [WizardStep("a", NameForm), WizardStep("a", NameForm)],
        [WizardStep("", NameForm)],
        [WizardStep("a", dict)],
        [WizardStep("a", UploadForm)],
    ],
)
def test_wrong_configuration(steps):
    view = type("Broken", (Wizard,), {"steps": steps, "include_step": lambda *a: True})

    with pytest.raises(ImproperlyConfigured):
        Visitor(view).get()


def test_done_must_be_overridden_and_a_step_must_be_left():
    class NoDone(SnapWizardView):
        steps = [WizardStep("a", NameForm)]

    class NoStep(Wizard):
        def include_step(self, step, data):
            return False

    for view in (NoDone, NoStep):
        with pytest.raises(ImproperlyConfigured):
            Visitor(view).get()
    with pytest.raises(NotImplementedError):
        NoDone().done(None, {})


def test_lazy_exports():
    import snapadmin

    assert snapadmin.SnapWizardView is SnapWizardView
    assert snapadmin.WizardStep is WizardStep


class TestDemoWizard:
    URL = "/demo/customer-wizard/"

    def test_creates_a_customer_in_two_steps(self, admin_client):
        assert reverse("customer-wizard") == self.URL
        admin_client.post(
            self.URL, {"wizard_step": "name", "first_name": "Ada", "last_name": "King"}
        )
        response = admin_client.post(
            self.URL, {"wizard_step": "contact", "email": "ada@example.com", "active": "on"}
        )

        assert response.url == "/"
        assert Customer.objects.get(email="ada@example.com").first_name == "Ada"

    def test_needs_login_and_permission(self, client):
        assert client.get(self.URL).status_code == 302
        client.force_login(User.objects.create_user("plain"))
        assert client.get(self.URL).status_code == 403

    def test_csrf_is_enforced(self, admin_user):
        client = Client(enforce_csrf_checks=True)
        client.force_login(admin_user)

        assert client.post(self.URL, {"wizard_step": "name"}).status_code == 403

    @override_settings(
        MIDDLEWARE=[
            "django.contrib.sessions.middleware.SessionMiddleware",
            "django.contrib.auth.middleware.AuthenticationMiddleware",
        ]
    )
    def test_csrf_is_enforced_without_the_middleware(self, admin_user):
        client = Client(enforce_csrf_checks=True)
        client.force_login(admin_user)

        assert client.post(self.URL, {"wizard_step": "name"}).status_code == 403

    def test_the_landing_page_links_it(self, client):
        user = User.objects.create_user("clerk")
        client.force_login(user)
        assert self.URL not in client.get("/").content.decode()

        user.user_permissions.add(Permission.objects.get(codename="add_customer"))

        assert self.URL in client.get("/").content.decode()
