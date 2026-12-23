"""
tests/e2e/test_reports.py

The admin's reports page: ``charts.js`` draws the report from the page's data.
"""

from __future__ import annotations

from decimal import Decimal

from django.urls import reverse


def test_the_report_chart_is_drawn(page, log_in, admin_user):
    from demo.apps.shop.models import Category, Product

    tools = Category.objects.create(name="Tools")
    Product.objects.create(name="a", price=Decimal("3.00"), category=tools)
    log_in(admin_user)

    page.goto(reverse("admin:demo_product_reports"))
    page.wait_for_function(
        "() => window.Chart && Chart.getChart(document.querySelector('canvas[data-snap-chart]'))"
    ).dispose()
    drawn = page.evaluate(
        """() => {
            const chart = Chart.getChart(document.querySelector('canvas[data-snap-chart]'));
            return {labels: chart.data.labels, values: chart.data.datasets.map((d) => d.data),
                    height: chart.height};
        }"""
    )
    assert drawn["labels"] == ["Tools"]
    assert drawn["values"] == [[1], [3]]
    assert drawn["height"] > 0
