"""
demo/admin.py

Auto-registers the demo models with the Django admin.

SnapModel.register_all_admins() builds a full-featured ModelAdmin without any
boilerplate: from the field-level Snap attributes for a SnapModel, and for a
plain model that opts in with @snap_model(admin_enabled=True) (LegacyStockLevel).
A ModelAdmin you register by hand before this call wins over the generated one.
"""

from snapadmin.models import SnapModel

SnapModel.register_all_admins()
