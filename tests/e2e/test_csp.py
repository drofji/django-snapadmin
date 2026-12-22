"""
tests/e2e/test_csp.py

SnapAdmin's pages under a strict Content-Security-Policy, in a real browser (#35). Stock admin
only: django-unfold needs ``'unsafe-eval'`` and inline styles of its own.

The header is added to each document on its way to the browser: the live server's middleware
chain is built once, before a test could change ``MIDDLEWARE``.
"""

from __future__ import annotations

import pytest
from django.urls import reverse

from snapadmin.models import SnapadminAuditLog
from tests.e2e.support import expect

POLICY = "default-src 'self'; img-src 'self' data:; script-src 'self'; style-src 'self'"
RECORD = """
    window.__violations = [];
    document.addEventListener('securitypolicyviolation', (event) => {
        window.__violations.push(event.violatedDirective + ' ' + event.blockedURI
            + ' ' + event.sourceFile + ':' + event.lineNumber + ' ' + event.sample);
    });
"""


def _with_policy(route):
    if route.request.resource_type != "document":
        route.continue_()
        return
    response = route.fetch(max_redirects=0)
    route.fulfill(
        response=response, headers={**response.headers, "content-security-policy": POLICY}
    )


def test_pages_work_without_unsafe_sources(
    page, log_in, admin_user, product, product_unavailable, settings, unfold_admin
):
    if unfold_admin:
        pytest.skip("django-unfold itself needs 'unsafe-eval' and inline styles")
    settings.SNAPADMIN_CSP_STRICT = True
    SnapadminAuditLog.objects.create(
        app_label="demo",
        model="product",
        object_id=str(product.pk),
        action="update",
        changes={"name": {"old": "a", "new": "b"}},
    )
    log_in(admin_user)
    page.add_init_script(RECORD)
    page.route("**/*", _with_policy)

    def visit(url):
        response = page.goto(url)
        assert response.headers["content-security-policy"] == POLICY
        page.wait_for_load_state("networkidle")
        assert page.evaluate("() => window.__violations") == [], url

    visit("/dashboard/")
    assert page.evaluate("() => !!Chart.getChart(document.getElementById('statsChart'))")

    visit(reverse("admin:demo_product_changelist"))
    badge = page.locator("a.snap-badge").first
    expect(badge).to_have_css("border-top-left-radius", "25px")

    visit(reverse("admin:demo_customer_add"))
    visit(
        reverse(
            "admin:snapadmin_snapadminauditlog_timeline",
            args=["demo", "product", product.pk],
        )
    )
    expect(page.locator(".snap-audit-entry")).to_have_css("margin-bottom", "24px")
    visit(reverse("admin:snapadmin_apitoken_add"))
