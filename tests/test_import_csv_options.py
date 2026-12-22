"""CSV encoding and delimiter handling of ``snapadmin_import``."""

from unittest.mock import patch

import pytest
from django.core.management import CommandError, call_command

from demo.apps.shop.models import Category
from snapadmin import importing
from snapadmin.importing import (
    SnapImportError,
    iter_input_rows,
    read_header,
    run_import_job,
    start_import,
)
from snapadmin.models import SnapImportJob

GERMAN = "name;slug\r\nMöbel;moebel\r\nBüro, groß;buero\r\n"


def _file(tmp_path, text, encoding="utf-8", name="in.csv"):
    path = tmp_path / name
    path.write_bytes(text.encode(encoding))
    return str(path)


def _names():
    return sorted(Category.objects.values_list("name", flat=True))


class TestReading:
    @pytest.mark.parametrize(
        ("header", "expected"),
        [
            ("name,slug", ["name", "slug"]),
            ("name;slug", ["name", "slug"]),
            ("name\tslug", ["name", "slug"]),
            ("name|slug", ["name", "slug"]),
            ('"a;b;c",slug', ["a;b;c", "slug"]),
            ('"a,b";slug', ["a,b", "slug"]),
            ("a;b;c,d", ["a;b;c", "d"]),
            ('5" size;name', ['5" size', "name"]),
            ('"two\nlines ""q""";name', ['two\nlines "q"', "name"]),
            ("a;b|c", ["a;b|c"]),
            ("a;b;c|d", ["a", "b", "c|d"]),
            ("name", ["name"]),
        ],
    )
    def test_delimiter_detection(self, tmp_path, header, expected):
        assert read_header(_file(tmp_path, header + "\n"), "csv") == expected

    @pytest.mark.parametrize("first", ["sep=;", "SEP=;", "\ufeffsep=;"])
    def test_sep_line_is_honoured_and_skipped(self, tmp_path, first):
        path = _file(tmp_path, f"{first}\r\nname;a,b\r\nx;y\r\n")
        assert list(iter_input_rows(path, "csv")) == [{"name": "x", "a,b": "y"}]

    def test_explicit_delimiter_wins_over_sep_line(self, tmp_path):
        path = _file(tmp_path, "sep=;\nname,slug\n")
        assert read_header(path, "csv", delimiter=",") == ["name", "slug"]

    def test_sep_line_alone_is_an_empty_file(self, tmp_path):
        assert read_header(_file(tmp_path, "sep=;\n"), "csv") == []

    @pytest.mark.parametrize("encoding", ["utf-16", "utf-8-sig"])
    def test_bom_is_recognised(self, tmp_path, encoding):
        path = _file(tmp_path, GERMAN, encoding)
        assert [r["name"] for r in iter_input_rows(path, "csv")] == ["Möbel", "Büro, groß"]

    def test_big_endian_utf16(self, tmp_path):
        path = tmp_path / "be.csv"
        path.write_bytes(b"\xfe\xff" + "name\nÄ\n".encode("utf-16-be"))
        assert list(iter_input_rows(str(path), "csv")) == [{"name": "Ä"}]

    def test_undecodable_input_is_not_guessed(self, tmp_path):
        path = _file(tmp_path, GERMAN, "cp1252")
        with pytest.raises(SnapImportError, match="--encoding cp1252"):
            list(iter_input_rows(path, "csv"))


@pytest.mark.django_db
class TestImport:
    def test_german_excel_file(self, tmp_path, capsys):
        path = _file(tmp_path, GERMAN, "cp1252")
        call_command("snapadmin_import", "--model", "demo.Category", "--file", path,
                     "--encoding", "CP1252")
        assert _names() == ["Büro, groß", "Möbel"]
        job = SnapImportJob.objects.get()
        assert (job.csv_encoding, job.csv_delimiter) == ("cp1252", ";")
        assert "CSV read as cp1252, delimiter ';'" in capsys.readouterr().out

    def test_undecodable_file_writes_no_row_and_can_resume_with_encoding(self, tmp_path):
        # The bad byte sits far behind the header, past any read-ahead.
        text = "name\n" + "ok\n" * 5000 + "Möbel\n"
        path = _file(tmp_path, text, "cp1252")
        job = start_import(Category, file_path=path)
        summary = run_import_job(job, file_path=path, chunk_size=10)
        assert summary["outcome"] == "failed"
        assert "--encoding cp1252" in summary["errors"][0]
        assert not Category.objects.exists()
        job.refresh_from_db()
        assert job.csv_encoding == ""
        again = start_import(Category, file_path=path, resume=True, encoding="cp1252")
        assert again.pk == job.pk
        assert run_import_job(again, file_path=path)["created"] == 5001

    @pytest.mark.parametrize("value", ["\\t", "tab", "TAB", "\t"])
    def test_tab_spellings(self, tmp_path, value):
        path = _file(tmp_path, "name\tslug\nA\ta\n")
        call_command("snapadmin_import", "--model", "demo.Category", "--file", path,
                     "--delimiter", value)
        assert SnapImportJob.objects.get().csv_delimiter == "\t"
        assert _names() == ["A"]

    def test_output_names_the_tab(self, tmp_path, capsys):
        path = _file(tmp_path, "name\tslug\nA\ta\n")
        call_command("snapadmin_import", "--model", "demo.Category", "--file", path)
        assert "delimiter tab" in capsys.readouterr().out

    @pytest.mark.parametrize("value", ["", ";;", '"', "\n"])
    def test_unusable_delimiter_is_refused(self, tmp_path, value):
        path = _file(tmp_path, "name\n")
        with pytest.raises(SnapImportError, match="delimiter"):
            start_import(Category, file_path=path, delimiter=value)

    @pytest.mark.parametrize("value", ["nope", "base64", "rot13", ""])
    def test_unknown_codec_is_refused(self, tmp_path, value):
        path = _file(tmp_path, "name\n")
        with pytest.raises(CommandError, match="encoding"):
            call_command("snapadmin_import", "--model", "demo.Category", "--file", path,
                         "--encoding", value)
        assert not SnapImportJob.objects.exists()

    @pytest.mark.parametrize("option", [{"encoding": "utf-8"}, {"delimiter": ";"}])
    def test_options_are_refused_for_ndjson(self, tmp_path, option):
        path = _file(tmp_path, '{"name": "A"}\n', name="in.ndjson")
        with pytest.raises(SnapImportError, match="CSV"):
            start_import(Category, file_path=path, **option)

    def _crashed(self, tmp_path, **options):
        text = "name;slug\n" + "".join(f"Ö{i};o{i}\n" for i in range(5))
        path = _file(tmp_path, text, options.get("encoding") or "utf-8")
        job = start_import(Category, file_path=path, natural_key="name", **options)
        real, calls = importing._write_lines, []

        def flaky(handle, lines):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("crash")
            real(handle, lines)

        with patch("snapadmin.importing._write_lines", side_effect=flaky):
            run_import_job(job, file_path=path, chunk_size=2)
        job.refresh_from_db()
        assert (job.status, job.processed_rows) == ("failed", 2)
        return path, job

    @pytest.mark.parametrize("repeat", [{}, {"encoding": "windows-1252", "delimiter": ";"}])
    def test_resume_in_the_middle_reads_the_same_way(self, tmp_path, repeat):
        path, job = self._crashed(tmp_path, encoding="cp1252")
        again = start_import(Category, file_path=path, natural_key="name", resume=True, **repeat)
        assert again.pk == job.pk
        assert run_import_job(again, file_path=path, chunk_size=2)["created"] == 5
        assert _names() == [f"Ö{i}" for i in range(5)]

    @pytest.mark.parametrize("changed", [{"encoding": "cp1252"}, {"delimiter": ","}])
    def test_resume_with_a_different_value_is_an_error(self, tmp_path, changed):
        path, job = self._crashed(tmp_path)
        with pytest.raises(SnapImportError, match="resume"):
            start_import(Category, file_path=path, resume=True, **changed)
        job.refresh_from_db()
        assert job.status == "failed"

    def test_a_job_from_before_these_fields_resumes_as_it_was_read(self, tmp_path):
        path = _file(tmp_path, "name\na;b\nc;d\n")
        job = start_import(Category, file_path=path)
        SnapImportJob.objects.filter(pk=job.pk).update(processed_rows=1, status="failed")
        with pytest.raises(SnapImportError, match="resume"):
            start_import(Category, file_path=path, resume=True, delimiter=";")
        again = start_import(Category, file_path=path, resume=True, delimiter=",")
        assert (again.csv_encoding, again.csv_delimiter) == ("", ",")


@pytest.mark.django_db
class TestExplicitOptionsOnAFreshJob:
    def test_explicit_utf8_strips_the_bom(self, tmp_path):
        path = _file(tmp_path, "name\nA\n", "utf-8-sig")
        job = start_import(Category, file_path=path, encoding="UTF-8-SIG", delimiter=";")
        assert (job.csv_encoding, job.csv_delimiter) == ("utf-8", ";")
        assert run_import_job(job, file_path=path)["created"] == 1
        assert _names() == ["A"]
