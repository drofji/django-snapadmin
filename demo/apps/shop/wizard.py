"""A two-step "new customer" form for end users, built on ``SnapWizardView``."""

from django import forms
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.shortcuts import redirect
from django.utils.translation import gettext_lazy as _

from snapadmin.wizard import SnapWizardView, WizardStep

from demo.apps.shop.models import Customer


class CustomerNameForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = ["first_name", "last_name"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.required = True


class CustomerContactForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = ["email", "origin", "active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["email"].required = True
        self.fields["active"].initial = True


class CustomerWizard(LoginRequiredMixin, PermissionRequiredMixin, SnapWizardView):
    """``/demo/customer-wizard/``: creates one ``Customer`` after the second step."""

    steps = [
        WizardStep("name", CustomerNameForm, _("Customer")),
        WizardStep("contact", CustomerContactForm, _("Email")),
    ]
    permission_required = "demo.add_customer"
    login_url = "admin:login"

    def done(self, request, forms):
        Customer.objects.create(**forms["name"].cleaned_data, **forms["contact"].cleaned_data)
        return redirect("landing")
