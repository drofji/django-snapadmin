"""Serializers describing the input and output of the demo's ``@snap_action`` methods."""

from decimal import Decimal

from rest_framework import serializers


class OrderTotalSerializer(serializers.Serializer):
    total = serializers.DecimalField(max_digits=12, decimal_places=2)


class OrderDiscountSerializer(serializers.Serializer):
    percent = serializers.DecimalField(
        max_digits=5, decimal_places=2, min_value=Decimal("0.01"), max_value=Decimal("50")
    )
