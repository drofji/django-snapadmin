"""XLSX input, decimal commas and the additive import signatures (#62)."""

import datetime
import inspect
import re
import sys
import zipfile
from decimal import Decimal
from io import StringIO

import openpyxl
import pytest
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.db import models
from hypothesis import given
from hypothesis import strategies as st
from openpyxl.styles import Font

from demo.apps.shop.models import Category, Product
from snapadmin import importing, xlsx_reader
from snapadmin.importing import (
    SnapImportError,
    iter_input_rows,
    read_header,
    run_import_job,
    start_import,
)
from snapadmin.models import SnapImportJob


def _book(tmp_path, *rows, name="in.xlsx", sheets=(), hidden=()):
    workbook = openpyxl.Workbook()
    first = workbook.active
    first.title = "Data"
    for row in rows:
        first.append(list(row))
    for title in (*sheets, *hidden):
        extra = workbook.create_sheet(title)
        extra.append(["name", "slug"])
        extra.append([title, title.lower()])
        if title in hidden:
            extra.sheet_state = "hidden"
    path = tmp_path / name
    workbook.save(path)
    return str(path)


def _run(path, model=Category, **options):
    job = start_import(model, file_path=path, **options)
    return job, run_import_job(job, file_path=path)


class TestReading:
    def test_header_and_rows_keep_types_and_skip_blank_rows(self, tmp_path):
        path = _book(tmp_path, ["a", "b", None], ["x", 5], [None, None], [None, 1.5])
        assert read_header(path, "xlsx") == ["a", "b"]
        assert list(iter_input_rows(path, "xlsx")) == [{"a": "x", "b": 5}, {"a": "", "b": 1.5}]

    def test_error_cell_is_marked(self, tmp_path):
        path = _book(tmp_path, ["a"], ["#N/A"])
        assert list(iter_input_rows(path, "xlsx")) == [{"a": xlsx_reader.CellError("#N/A")}]

    def test_empty_workbook_has_no_header(self, tmp_path):
        assert read_header(_book(tmp_path), "xlsx") == []

    @pytest.mark.parametrize(
        ("header", "message"),
        [(["a", None, "b"], "empty cell in column 2"), (["a", "a"], "twice: 'a'")],
    )
    def test_bad_header(self, tmp_path, header, message):
        with pytest.raises(SnapImportError, match=message):
            read_header(_book(tmp_path, header), "xlsx")

    def test_several_sheets_need_a_name(self, tmp_path):
        path = _book(tmp_path, ["name"], sheets=("Other",))
        with pytest.raises(SnapImportError, match="'Data', 'Other'"):
            read_header(path, "xlsx")
        assert read_header(path, "xlsx", sheet="Other") == ["name", "slug"]
        with pytest.raises(SnapImportError, match="No worksheet named 'Nope'"):
            read_header(path, "xlsx", sheet="Nope")

    def test_hidden_sheets_do_not_count(self, tmp_path):
        path = _book(tmp_path, ["a"], hidden=("Secret",))
        assert read_header(path, "xlsx") == ["a"]

    def test_only_xlsx_extension(self, tmp_path):
        with pytest.raises(SnapImportError, match="only .xlsx"):
            read_header(str(tmp_path / "in.xlsm"), "xlsx")

    def test_broken_file(self, tmp_path):
        path = tmp_path / "bad.xlsx"
        path.write_text("not a zip")
        with pytest.raises(SnapImportError, match="not a readable"):
            read_header(str(path), "xlsx")

    def test_missing_file_stays_an_os_error(self, tmp_path):
        with pytest.raises(OSError):
            read_header(str(tmp_path / "none.xlsx"), "xlsx")

    def test_without_openpyxl(self, tmp_path, monkeypatch):
        path = _book(tmp_path, ["a"])
        monkeypatch.setitem(sys.modules, "openpyxl", None)
        with pytest.raises(SnapImportError, match=r"django-snapadmin\[xlsx\]"):
            read_header(path, "xlsx")

    def test_unknown_format(self):
        with pytest.raises(SnapImportError, match="'xlsx'"):
            read_header("x", "ods")
        with pytest.raises(SnapImportError, match="'xlsx'"):
            list(iter_input_rows("x", "ods"))


@pytest.mark.django_db
class TestImport:
    def test_import_records_the_sheet(self, tmp_path):
        path = _book(tmp_path, ["name", "slug"], ["Desks", "desks"], [123, "num"])
        job, summary = _run(path)
        assert summary["created"] == 2
        assert (job.import_format, job.xlsx_sheet, job.total_rows) == ("xlsx", "Data", 2)
        assert Category.objects.get(slug="num").name == "123"

    def test_error_cell_fails_its_row(self, tmp_path):
        path = _book(tmp_path, ["name", "slug"], ["#REF!", "a"], ["ok", "b"])
        _, summary = _run(path)
        assert (summary["created"], summary["failed"]) == (1, 1)
        assert not Category.objects.filter(name="#REF!").exists()

    def test_uncached_formula_fails_the_run_and_names_the_cell(self, tmp_path):
        path = _book(tmp_path, ["name", "slug"], ["ok", "a"], ["=A2", "b"])
        _, summary = _run(path)
        assert "Cell A3" in summary["errors"][0]
        assert not Category.objects.exists()

    def test_uncached_formula_in_an_unmapped_column_is_ignored(self, tmp_path):
        path = _book(tmp_path, ["name", "slug", "note"], ["ok", "a", "=A2"], ["p", "q"])
        _, summary = _run(path)
        assert summary["created"] == 2

    def test_masked_column_is_still_refused(self, tmp_path, settings):
        settings.SNAPADMIN_MASKED_FIELDS = {"demo.category": ["name"]}
        _, summary = _run(_book(tmp_path, ["name", "slug"], ["n", "s"]))
        assert "masked/PII" in summary["errors"][0]

    def test_natural_key_is_compared_with_typed_values(self, tmp_path):
        Category.objects.create(name="7", slug="seven")
        _, summary = _run(
            _book(tmp_path, ["name", "slug"], [7, "x"]), natural_key="name", on_conflict="skip"
        )
        assert summary["skipped"] == 1

    def test_blank_natural_key_stays_blank(self, tmp_path):
        _, summary = _run(
            _book(tmp_path, ["name", "slug"], [None, "x"]), natural_key="name", on_conflict="skip"
        )
        assert summary["skipped"] == 0

    def test_update_from_xlsx(self, tmp_path):
        Category.objects.create(name="old", slug="s")
        _, summary = _run(
            _book(tmp_path, ["name", "slug"], ["new", "s"]),
            natural_key="slug",
            on_conflict="update",
        )
        assert summary["updated"] == 1

    @pytest.mark.parametrize(
        ("first", "second"), [({"sheet": "Data"}, {"sheet": "Other"}), ({}, {"sheet": "Other"})]
    )
    def test_resume_with_another_sheet_is_refused(self, tmp_path, first, second):
        path = _book(tmp_path, ["name", "slug"], ["a", "a"])
        job = start_import(Category, file_path=path, **first)
        run_import_job(job, file_path=path)
        SnapImportJob.objects.filter(pk=job.pk).update(status="failed")
        with pytest.raises(SnapImportError, match="Cannot resume with sheet"):
            start_import(Category, file_path=path, resume=True, **second)
        assert start_import(Category, file_path=path, resume=True).xlsx_sheet == "Data"

    @pytest.mark.parametrize(
        ("name", "options", "message"),
        [
            ("a.csv", {"sheet": "x"}, "XLSX files only"),
            ("a.xlsx", {"encoding": "utf-8"}, "CSV files only"),
            ("a.json", {"decimal_comma": True}, "CSV and XLSX"),
        ],
    )
    def test_options_for_the_wrong_format(self, name, options, message):
        with pytest.raises(SnapImportError, match=message):
            start_import(Category, file_path=name, **options)

    def test_false_decimal_comma_is_fine_for_json(self):
        assert not start_import(Category, file_path="a.json", decimal_comma=False).decimal_comma

    def test_command(self, tmp_path):
        path = _book(tmp_path, ["name", "slug"], ["Desks", "desks"], sheets=("Other",))
        out = StringIO()
        call_command(
            "snapadmin_import",
            "--model=demo.Category",
            f"--file={path}",
            "--sheet=Other",
            stdout=out,
        )
        assert "1 created" in out.getvalue()
        with pytest.raises(CommandError, match="pass --sheet"):
            call_command("snapadmin_import", "--model=demo.Category", f"--file={path}", stdout=out)


class TestDecimalComma:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("1.234,50", "1234.50"),
            (" 1 234,5 ", "1234.5"),
            ("1\u00a0234\u202f567", "1234567"),
            ("-1'234", "-1234"),
            ("+12", "+12"),
            ("12,0", "12.0"),
            ("1234", "1234"),
        ],
    )
    def test_accepted(self, text, expected):
        assert importing._from_decimal_comma(text) == expected

    @pytest.mark.parametrize(
        "text", ["1.5", "1,234.50", "1.234 567", "12.34,5", "", "1,", ",5", "١,5", "1e3"]
    )
    def test_refused(self, text):
        with pytest.raises(ValidationError):
            importing._from_decimal_comma(text)

    @given(st.decimals(min_value=-(10**12), max_value=10**12, places=2))
    def test_german_format_round_trips(self, number):
        german = f"{number:,.2f}".translate(str.maketrans(",.", ".,"))
        assert Decimal(importing._from_decimal_comma(german)) == number

    @given(st.text(alphabet="0123456789., '+-", max_size=12))
    def test_an_accepted_value_is_always_a_plain_number(self, text):
        try:
            result = importing._from_decimal_comma(text)
        except ValidationError:
            return
        Decimal(result)
        assert set(result) <= set("0123456789.+-")

    def test_only_number_fields_are_converted(self):
        assert importing._coerce(models.CharField(), "1,5", decimal_comma=True) == "1,5"
        assert importing._coerce(models.FloatField(), "1,5", decimal_comma=True) == 1.5
        assert importing._coerce(models.DecimalField(), 2, decimal_comma=True) == 2

    def test_xlsx_numbers(self, settings):
        money = models.DecimalField(max_digits=10, decimal_places=2)
        assert importing._coerce(money, 19.99, xlsx=True) == Decimal("19.99")
        assert importing._coerce(money, 0.1 + 0.2, xlsx=True) == Decimal("0.3")
        assert importing._coerce(models.IntegerField(), 3.0, xlsx=True) == 3
        with pytest.raises(ValidationError, match="whole number"):
            importing._coerce(models.IntegerField(), 3.5, xlsx=True)

    def test_naive_datetime_becomes_aware(self, settings):
        naive = datetime.datetime(2026, 1, 2, 3, 4)
        settings.USE_TZ = True
        assert importing._coerce(models.DateTimeField(), naive).tzinfo is not None
        settings.USE_TZ = False
        assert importing._coerce(models.DateTimeField(), naive) == naive

    @pytest.mark.django_db
    def test_csv_import_and_resume(self, tmp_path):
        path = tmp_path / "p.csv"
        path.write_text("name;price\nChair;1.234,50\nBad;1.5\n", encoding="utf-8")
        job = start_import(Product, file_path=str(path), decimal_comma=True)
        summary = run_import_job(job, file_path=str(path))
        assert (summary["created"], summary["failed"]) == (1, 1), summary
        assert Product.objects.get().price == Decimal("1234.50")
        SnapImportJob.objects.filter(pk=job.pk).update(status="failed")
        with pytest.raises(SnapImportError, match="decimal_comma=False"):
            start_import(Product, file_path=str(path), resume=True, decimal_comma=False)
        assert start_import(Product, file_path=str(path), resume=True).decimal_comma

    @pytest.mark.django_db
    def test_old_job_cannot_switch_it_on(self, tmp_path):
        path = str(tmp_path / "old.csv")
        SnapImportJob.objects.create(
            app_label="demo", model="Category", source_name="old.csv", processed_rows=1
        )
        with pytest.raises(SnapImportError, match="decimal_comma=True"):
            start_import(Category, file_path=path, resume=True, decimal_comma=True)
        job = start_import(Category, file_path=path, resume=True)
        assert (job.decimal_comma, job.xlsx_sheet, job.find_existing) == (False, "", "")


def test_new_parameters_are_optional_and_keyword_only():
    expected = {
        start_import: ("sheet", "decimal_comma", "find_existing"),
        run_import_job: ("find_existing",),
        read_header: ("sheet",),
        iter_input_rows: ("sheet",),
    }
    for function, names in expected.items():
        parameters = inspect.signature(function).parameters
        for name in names:
            assert parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
            assert parameters[name].default in (None, "")


def _cache(path, value, kind=""):
    """Give the formula cell of ``path`` a stored result, as a spreadsheet program would."""
    with zipfile.ZipFile(path) as source:
        parts = {name: source.read(name) for name in source.namelist()}
    sheet = "xl/worksheets/sheet1.xml"
    xml = parts[sheet].decode()
    assert "<f>A2</f><v></v>" in xml or "<f>A2</f><v />" in xml
    xml = re.sub(r"<f>A2</f><v\s*/?>(</v>)?", f"<f>A2</f><v>{value}</v>", xml)
    if kind:
        xml = xml.replace('r="A3"', f'r="A3" t="{kind}"')
    parts[sheet] = xml.encode()
    with zipfile.ZipFile(path, "w") as target:
        for name, data in parts.items():
            target.writestr(name, data)


@pytest.mark.parametrize(("value", "kind", "expected"), [("ok", "str", "ok"), ("", "str", "")])
def test_formula_with_a_stored_result_is_accepted(tmp_path, value, kind, expected):
    path = _book(tmp_path, ["name"], ["ok"], ["=A2"])
    _cache(path, value, kind)
    assert xlsx_reader.count_rows(path, "", columns={"name"}) == (2 if expected else 1)


def test_styled_empty_header_cells_and_blank_rows(tmp_path):
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.append(["name"])
    sheet["B1"].font = Font(bold=True)
    sheet["A3"] = "x"
    path = str(tmp_path / "styled.xlsx")
    workbook.save(path)
    assert read_header(path, "xlsx") == ["name"]
    assert xlsx_reader.count_rows(path, "", columns={"name"}) == 1


@pytest.mark.django_db
def test_decimal_comma_may_be_added_before_any_row(tmp_path):
    path = str(tmp_path / "a.csv")
    start_import(Category, file_path=path)
    assert start_import(Category, file_path=path, resume=True, decimal_comma=True).decimal_comma
