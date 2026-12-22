"""Import hooks for the demo shop.

Used as ``snapadmin_import --find-existing demo.apps.shop.importers.find_product_by_name``.
"""


def find_product_by_name(model, row: dict):
    """The product whose name equals the row's ``name`` column, ignoring case."""
    name = next((value for column, value in row.items() if column.strip().lower() == "name"), "")
    name = str(name).strip()
    return model.objects.filter(name__iexact=name).first() if name else None
