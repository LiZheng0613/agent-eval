"""P2-05：Excel 用例导入行数上限与 ZIP Bomb 防护。"""

from __future__ import annotations

import zipfile
from io import BytesIO

import pytest
from openpyxl import Workbook

from billing_qa.core.exceptions import AppError, ValidationError
from billing_qa.services.io import excel as excel_module
from billing_qa.services.io.excel import (
    MAX_IMPORT_ROWS,
    ImportLimitError,
    assert_import_row_count,
    assert_xlsx_safe,
    parse_excel,
)


def _workbook_bytes(rows: int) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["code", "name", "case_type", "query"])
    for index in range(rows):
        sheet.append([f"C-{index:05d}", f"用例 {index}", "SINGLE", f"问题 {index}"])
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def test_import_within_limit_parses() -> None:
    records = parse_excel(_workbook_bytes(10))
    assert len(records) == 10
    assert records[0]["code"] == "C-00000"
    assert records[0]["case_type"] == "SINGLE"


def test_import_exceeding_row_limit_is_rejected_immediately() -> None:
    with pytest.raises(ImportLimitError) as captured:
        parse_excel(_workbook_bytes(MAX_IMPORT_ROWS + 1))
    assert captured.value.status_code == 413
    assert captured.value.code == "IMPORT_LIMIT_EXCEEDED"
    assert str(MAX_IMPORT_ROWS) in captured.value.message
    assert isinstance(captured.value, AppError)


def test_assert_import_row_count() -> None:
    assert_import_row_count([{}] * MAX_IMPORT_ROWS)
    with pytest.raises(ImportLimitError):
        assert_import_row_count([{}] * (MAX_IMPORT_ROWS + 1))


def _zip_with_entry(payload: bytes, compress_level: int = 9) -> bytes:
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=compress_level) as archive:
        archive.writestr(zipfile.ZipInfo("xl/worksheets/sheet1.xml"), payload, compress_type=zipfile.ZIP_DEFLATED)
    return buffer.getvalue()


def test_high_compression_ratio_is_rejected_as_zip_bomb() -> None:
    # 4MB 全零内容压缩后仅几 KB，压缩比远超 100:1
    bomb = _zip_with_entry(b"0" * (4 * 1024 * 1024))
    with pytest.raises(ImportLimitError) as captured:
        assert_xlsx_safe(bomb)
    assert "压缩比" in captured.value.message
    # parse_excel 在交给 openpyxl 之前即拦截
    with pytest.raises(ImportLimitError):
        parse_excel(bomb)


def test_uncompressed_total_size_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(excel_module, "MAX_XLSX_UNCOMPRESSED_BYTES", 1024)
    payload = b"x" * 4096
    with pytest.raises(ImportLimitError) as captured:
        assert_xlsx_safe(_zip_with_entry(payload, compress_level=0))
    assert "解压后体积" in captured.value.message


def test_invalid_zip_is_validation_error() -> None:
    with pytest.raises(ValidationError):
        parse_excel(b"not-a-zip-file")
    with pytest.raises(ValidationError):
        parse_xlsx_header_only()


def parse_xlsx_header_only() -> list[dict]:
    # 正常小文件但缺少必需列 → 422
    workbook = Workbook()
    workbook.active.append(["随便", "列"])
    buffer = BytesIO()
    workbook.save(buffer)
    return parse_excel(buffer.getvalue())
