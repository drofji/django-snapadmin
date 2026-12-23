"""
demo/admin.py

Auto-registers the demo models with the Django admin.

SnapModel.register_all_admins() builds a full-featured ModelAdmin without any
boilerplate: from the field-level Snap attributes for a SnapModel, and for a
plain model that opts in with @snap_model(admin_enabled=True) (LegacyStockLevel).
A ModelAdmin you register by hand before this call wins over the generated one.
"""

from snapadmin.admin import SnapTabularInline, register_inline
from snapadmin.models import SnapModel

from demo.apps.shop.models import OrderItem, Product


class ProductOrderItemInline(SnapTabularInline):
    """Where a product was sold, view only, added to Product's generated admin."""

    model = OrderItem
    extra = 0
    # The order itself is left out: it is tenant-scoped, the product is not.
    fields = ("quantity", "price")

    def has_view_permission(self, request, obj=None):
        # Only for a product with sales: no empty box, none on the add form.
        sold = obj is not None and obj.orderitem_set.exists()
        return sold and super().has_view_permission(request, obj)

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# register_inline() works from any app's admin.py, before or after the target's
# admin exists: the list is read on every request.
register_inline(Product, ProductOrderItemInline)

SnapModel.register_all_admins()
