"""上传主进程解析前的规模与压缩炸弹回归。"""

from __future__ import annotations

import sys
import types
import zipfile

import pandas as pd
import pytest

from data_agent.workspace import DataWorkspace


def _workspace(tmp_path) -> DataWorkspace:
    return DataWorkspace(tmp_path / "runs", session_id="upload_limits")


def test_xlsx_limit_uses_read_only_stream_before_dataframe_parse(tmp_path, monkeypatch) -> None:
    from openpyxl import Workbook

    source = tmp_path / "two_rows.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["value"])
    sheet.append([1])
    sheet.append([2])
    workbook.save(source)
    workspace = _workspace(tmp_path)
    workspace.check_source_limits(source, max_rows=2, max_cells=2)

    def _forbidden_full_parse(*_args, **_kwargs):
        raise AssertionError("完整 DataFrame 解析不应发生在预检阶段")

    monkeypatch.setattr(pd, "read_excel", _forbidden_full_parse)
    with pytest.raises(ValueError, match="数据规模超过限制"):
        workspace.check_source_limits(source, max_rows=1, max_cells=100)


def test_parquet_limit_reads_footer_before_dataframe_parse(tmp_path, monkeypatch) -> None:
    source = tmp_path / "two_rows.parquet"
    pd.DataFrame({"value": [1, 2]}).to_parquet(source, index=False)
    workspace = _workspace(tmp_path)
    workspace.check_source_limits(source, max_rows=2, max_cells=2)

    def _forbidden_full_parse(*_args, **_kwargs):
        raise AssertionError("完整 DataFrame 解析不应发生在预检阶段")

    monkeypatch.setattr(pd, "read_parquet", _forbidden_full_parse)
    with pytest.raises(ValueError, match="数据规模超过限制"):
        workspace.check_source_limits(source, max_rows=1, max_cells=100)


def test_pdf_limit_stops_before_reading_later_pages(tmp_path, monkeypatch) -> None:
    source = tmp_path / "paged.pdf"
    source.write_bytes(b"%PDF-1.4 test")
    visited: list[int] = []

    class _Page:
        def __init__(self, index: int) -> None:
            self.index = index

        def extract_tables(self):
            visited.append(self.index)
            return [[["value"], [self.index]]]

    pages = [_Page(0), _Page(1), _Page(2)]
    module = types.ModuleType("pdfplumber")

    class _Context:
        def __enter__(self):
            return types.SimpleNamespace(pages=pages)

        def __exit__(self, *_args):
            return None

    module.open = lambda _path: _Context()
    monkeypatch.setitem(sys.modules, "pdfplumber", module)

    with pytest.raises(ValueError, match="数据规模超过限制"):
        _workspace(tmp_path).check_source_limits(source, max_rows=1, max_cells=100)
    assert visited == [0, 1]


def test_docx_limit_streams_xml_without_constructing_document(tmp_path, monkeypatch) -> None:
    import docx

    source = tmp_path / "two_rows.docx"
    document = docx.Document()
    table = document.add_table(rows=3, cols=1)
    table.rows[0].cells[0].text = "value"
    table.rows[1].cells[0].text = "1"
    table.rows[2].cells[0].text = "2"
    document.save(source)
    workspace = _workspace(tmp_path)
    workspace.check_source_limits(source, max_rows=2, max_cells=2)

    def _forbidden_dom_parse(*_args, **_kwargs):
        raise AssertionError("DOCX 预检不得构造完整 Document DOM")

    monkeypatch.setattr(docx, "Document", _forbidden_dom_parse)
    with pytest.raises(ValueError, match="数据规模超过限制"):
        workspace.check_source_limits(source, max_rows=1, max_cells=100)


def test_office_zip_uncompressed_budget_rejects_before_parser(tmp_path, monkeypatch) -> None:
    source = tmp_path / "bomb.xlsx"
    with zipfile.ZipFile(source, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/worksheets/sheet1.xml", b"0" * (17 * 1024 * 1024))

    def _forbidden_parser(*_args, **_kwargs):
        raise AssertionError("压缩预算拒绝后不得调用 openpyxl")

    monkeypatch.setattr("openpyxl.load_workbook", _forbidden_parser)
    with pytest.raises(ValueError, match="压缩炸弹"):
        _workspace(tmp_path).check_source_limits(source, max_rows=1, max_cells=1)