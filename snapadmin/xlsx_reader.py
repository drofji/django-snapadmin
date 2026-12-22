"""
snapadmin/xlsx_reader.py

The XLSX side of :mod:`snapadmin.importing`, on ``openpyxl`` (the ``[xlsx]``
extra), imported only when a workbook is actually read.

The first row of the sheet is the header. Cells keep their type (number, date,
boolean); an empty cell reads as ``""`` like a blank CSV field, and a fully
empty row is skipped. Workbooks are opened read-only, so memory stays flat.
An ``.xlsx`` file is a zip archive: import files from trusted sources only.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import Any, Iterator


@dataclass(frozen=True)
class CellError:
    """An Excel error cell (``#N/A``, ``#REF!`` ...): never imported as text."""

    code: str


def _error(message: str) -> Exception:
    from snapadmin.importing import SnapImportError

    return SnapImportError(message)


def _load_workbook():
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise _error(
            "Reading XLSX files needs openpyxl: pip install django-snapadmin[xlsx]."
        ) from exc
    return load_workbook


@contextlib.contextmanager
def _workbook(file_path: str, *, data_only: bool = True) -> Iterator[Any]:
    if not file_path.lower().endswith(".xlsx"):
        raise _error(f"{file_path}: only .xlsx workbooks can be imported.")
    load_workbook = _load_workbook()
    try:
        workbook = load_workbook(file_path, read_only=True, data_only=data_only)
    except OSError:
        raise
    except Exception as exc:
        raise _error(f"{file_path} is not a readable XLSX workbook.") from exc
    try:
        yield workbook
    finally:
        workbook.close()


def _sheet(workbook, name: str):
    """The worksheet ``name``, or the only visible one when ``name`` is blank."""
    sheets = {sheet.title: sheet for sheet in workbook.worksheets}
    if not name:
        visible = [title for title, sheet in sheets.items() if sheet.sheet_state == "visible"]
        if len(visible) != 1:
            raise _error(
                f"The workbook has {len(visible)} visible worksheets "
                f"({', '.join(map(repr, sheets))}): pass --sheet."
            )
        name = visible[0]
    if name not in sheets:
        raise _error(
            f"No worksheet named {name!r}; the workbook has {', '.join(map(repr, sheets))}."
        )
    worksheet = sheets[name]
    # Some generators record a wrong size, which would cut rows or columns off.
    worksheet.reset_dimensions()
    return worksheet


def _header(cells) -> list[str]:
    names = ["" if cell.value is None else str(cell.value) for cell in cells]
    while names and not names[-1]:
        names.pop()
    if "" in names:
        raise _error(f"The header row has an empty cell in column {names.index('') + 1}.")
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise _error(f"The header row names a column twice: {', '.join(map(repr, duplicates))}.")
    return names


def _value(cell) -> Any:
    if cell.value is None:
        return ""
    return CellError(str(cell.value)) if cell.data_type == "e" else cell.value


def sheet_name(file_path: str, sheet: str = "") -> str:
    """The name of the worksheet ``sheet`` selects."""
    with _workbook(file_path) as workbook:
        return _sheet(workbook, sheet).title


def read_header(file_path: str, sheet: str = "") -> list[str]:
    """The column names in the first row."""
    with _workbook(file_path) as workbook:
        return _header(next(_sheet(workbook, sheet).iter_rows(), ()))


def iter_rows(file_path: str, sheet: str = "") -> Iterator[dict]:
    """Each non-empty data row as ``{column: value}``."""
    with _workbook(file_path) as workbook:
        rows = _sheet(workbook, sheet).iter_rows()
        header = _header(next(rows, ()))
        for cells in rows:
            values = [_value(cell) for cell in cells]
            if all(value == "" for value in values):
                continue
            values += [""] * (len(header) - len(values))
            yield dict(zip(header, values, strict=False))


def count_rows(file_path: str, sheet: str, *, columns: set[str]) -> int:
    """Count the data rows, refusing a formula in ``columns`` with no stored result.

    A program that writes formulas without calculating them leaves such cells
    looking blank. A second pass over the formulas, in step, tells them apart.
    """
    total = 0
    with _workbook(file_path) as values, _workbook(file_path, data_only=False) as formulas:
        rows = _sheet(values, sheet).iter_rows()
        formula_rows = _sheet(formulas, sheet).iter_rows()
        header = _header(next(rows, ()))
        next(formula_rows, None)
        wanted = [index for index, name in enumerate(header) if name in columns]
        for number, (cells, sources) in enumerate(zip(rows, formula_rows, strict=True), start=2):
            for index in wanted:
                if index >= len(sources) or sources[index].data_type != "f":
                    continue
                # A formula that returned "" is stored with a text type, not "n".
                if cells[index].value is None and cells[index].data_type == "n":
                    from openpyxl.utils import get_column_letter

                    raise _error(
                        f"Cell {get_column_letter(index + 1)}{number} holds a formula with no "
                        "stored result: open and save the file in Excel or LibreOffice."
                    )
            if any(cell.value is not None and cell.value != "" for cell in cells):
                total += 1
    return total
