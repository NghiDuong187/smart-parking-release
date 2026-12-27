"""
Xuất/nhập dữ liệu (Excel .xlsx và CSV) với tên hiển thị tiếng Việt.

- Các bảng (thẻ cư dân, lịch sử gửi xe, biểu phí, nhật ký hệ thống, lưu trữ đối soát) được định
  nghĩa MỘT lần ở đây và dùng chung cho file Excel, file CSV và file lưu trữ đối soát.
- Xuất: workbook gồm các sheet trên; CSV mã hóa UTF-8 có BOM để Excel mở đúng tiếng Việt.
- Nhập: CHỈ đọc sheet thẻ cư dân. Nhận cả file mới (tên có dấu) lẫn file xuất từ bản cũ
  (`The_cu_dan`, `UID the`...). Kiểm tra toàn bộ trước; có lỗi thì không trả dữ liệu nào.
File xuất cũng chính là mẫu để nhập lại.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Callable, Iterable
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from backend.labels_vi import (
    ARCHIVE_REASON_VI,
    EVENT_TYPE_VI,
    SESSION_STATUS_VI,
    SEVERITY_VI,
    TARIFF_UNIT_VI,
    format_time,
    label,
    yes_no,
)

VEHICLE_SHEET = "Thẻ cư dân"
SESSION_SHEET = "Lịch sử gửi xe"
TARIFF_SHEET = "Biểu phí"
EVENT_SHEET = "Nhật ký hệ thống"
ARCHIVE_SHEET = "Lưu trữ đối soát"

VEHICLE_HEADERS = ("UID thẻ", "Biển số", "Chủ xe", "Cư dân", "Kích hoạt")
# File xuất từ bản trước (không dấu) vẫn nhập lại được.
LEGACY_VEHICLE_SHEET = "The_cu_dan"
LEGACY_VEHICLE_HEADERS = ("UID the", "Bien so", "Chu xe", "Cu dan", "Kich hoat")

Column = tuple[str, Callable[[dict], Any]]


def _get(key: str) -> Callable[[dict], Any]:
    return lambda row: row.get(key)


def _time(key: str) -> Callable[[dict], Any]:
    return lambda row: format_time(row.get(key))


SESSION_COLUMNS: tuple[Column, ...] = (
    ("Mã GD", _get("session_id")),
    ("UID thẻ", _get("uid")),
    ("Biển số vào", _get("entry_plate")),
    ("Biển số ra", _get("exit_plate")),
    ("Giờ vào", _time("entry_time")),
    ("Giờ ra", _time("exit_time")),
    ("Trạng thái", lambda row: label(SESSION_STATUS_VI, row.get("status"))),
    ("Mã trạng thái", _get("status")),
    ("Cước phí (VNĐ)", _get("fee")),
    ("Đơn vị tính phí", lambda row: label(TARIFF_UNIT_VI, row.get("tariff_unit"))),
    ("Giá theo biểu phí (VNĐ)", _get("tariff_price_vnd")),
    ("Giờ không chắc chắn", lambda row: yes_no(row.get("time_uncertain"))),
    ("Lý do hủy", _get("cancel_reason")),
    ("Ảnh vào", _get("entry_image")),
    ("Ảnh ra", _get("exit_image")),
)
VEHICLE_COLUMNS: tuple[Column, ...] = (
    ("UID thẻ", _get("rfid_uid")),
    ("Biển số", _get("license_plate")),
    ("Chủ xe", _get("owner_name")),
    ("Cư dân", lambda row: yes_no(row.get("is_resident"))),
    ("Kích hoạt", lambda row: yes_no(row.get("enabled"))),
)
TARIFF_COLUMNS: tuple[Column, ...] = (
    ("Phiên bản", _get("version_id")),
    ("Đơn vị", lambda row: label(TARIFF_UNIT_VI, row.get("unit"))),
    ("Giá (VNĐ)", _get("price_vnd")),
    ("Áp dụng từ", _time("created_at")),
)
EVENT_COLUMNS: tuple[Column, ...] = (
    ("Số thứ tự", _get("event_id")),
    ("Thời gian", _time("timestamp")),
    ("Mức độ", lambda row: label(SEVERITY_VI, row.get("severity"))),
    ("Loại sự kiện", lambda row: label(EVENT_TYPE_VI, row.get("type"))),
    ("Mã loại", _get("type")),
    ("Nội dung", _get("message")),
)
ARCHIVE_COLUMNS: tuple[Column, ...] = (
    ("Số thứ tự", _get("seq")),
    ("Tên file", _get("file_name")),
    ("Thời gian tạo", _time("created_at")),
    ("Lý do", lambda row: label(ARCHIVE_REASON_VI, row.get("reason"))),
    ("Số phiên", _get("session_count")),
    ("Số ảnh", _get("image_count")),
    ("Số sự kiện", _get("event_count")),
    ("Dung lượng (byte)", _get("size_bytes")),
    ("Mã băm SHA-256", _get("sha256")),
    ("Mã băm file trước", _get("prev_sha256")),
)

MAX_IMPORT_ROWS = 1000
MAX_IMPORT_BYTES = 2 * 1024 * 1024

UID_RE = re.compile(r"^[0-9A-F]{4,20}$")
YES_VALUES = {"co", "có", "yes", "y", "true", "1", "x"}
NO_VALUES = {"khong", "không", "no", "n", "false", "0", ""}

_HEADER_FONT = Font(bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill("solid", fgColor="1E40AF")


class ExcelImportError(ValueError):
    """File không đọc được hoặc sai cấu trúc (không phải lỗi từng dòng)."""


def table(columns: Iterable[Column], records: Iterable[dict]) -> tuple[list[str], list[list[Any]]]:
    columns = tuple(columns)
    headers = [title for title, _ in columns]
    rows = [[getter(record) for _, getter in columns] for record in records]
    return headers, rows


def build_csv(headers: list[str], rows: list[list[Any]]) -> bytes:
    """CSV UTF-8 có BOM: Excel trên Windows mở đúng tiếng Việt có dấu."""
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(["" if value is None else value for value in row])
    return output.getvalue().encode("utf-8-sig")


def _write_sheet(ws, headers: list[str], rows: list[list[Any]]) -> None:
    ws.append(headers)
    for cell in ws[1]:
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
    for row in rows:
        ws.append(row)
    ws.freeze_panes = "A2"
    for idx, header in enumerate(headers, start=1):
        width = max(
            [len(str(header))] + [len(str(r[idx - 1])) for r in rows if r[idx - 1] is not None]
        )
        ws.column_dimensions[get_column_letter(idx)].width = min(max(width + 2, 10), 40)


def build_workbook(
    vehicles: list[dict],
    sessions: list[dict],
    tariffs: list[dict],
    events: list[dict] | None = None,
    archives: list[dict] | None = None,
) -> bytes:
    """Sheet nhật ký hệ thống và lưu trữ chỉ có khi truyền danh sách tương ứng."""
    wb = Workbook()
    ws_vehicle = wb.active
    ws_vehicle.title = VEHICLE_SHEET
    _write_sheet(ws_vehicle, *table(VEHICLE_COLUMNS, vehicles))
    _write_sheet(wb.create_sheet(SESSION_SHEET), *table(SESSION_COLUMNS, sessions))
    _write_sheet(wb.create_sheet(TARIFF_SHEET), *table(TARIFF_COLUMNS, tariffs))
    if events is not None:
        _write_sheet(wb.create_sheet(EVENT_SHEET), *table(EVENT_COLUMNS, events))
    if archives is not None:
        _write_sheet(wb.create_sheet(ARCHIVE_SHEET), *table(ARCHIVE_COLUMNS, archives))
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def build_session_backup(sessions: list[dict]) -> bytes:
    """Bản Excel gồm bảng dễ đọc và bản đầy đủ mọi cột SQLite của phiên."""
    wb = Workbook()
    sheet = wb.active
    sheet.title = SESSION_SHEET
    _write_sheet(sheet, *table(SESSION_COLUMNS, sessions))
    fields = list(sessions[0])
    raw = wb.create_sheet("Dữ liệu gốc")
    _write_sheet(raw, fields, [[row[key] for key in fields] for row in sessions])
    # UID, biển số hoặc ghi chú bắt đầu bằng dấu bằng vẫn là văn bản.
    for sheet in wb:
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _parse_bool(value: Any, column: str, errors: list[str], row_no: int) -> bool:
    if isinstance(value, bool):
        return value
    text = _text(value).lower()
    if text in YES_VALUES:
        return True
    if text in NO_VALUES:
        return False
    errors.append(f"Dòng {row_no}: cột '{column}' phải là Có/Không (đang là '{_text(value)}')")
    return False


def parse_vehicle_rows(content: bytes) -> tuple[list[dict], list[str]]:
    """Đọc sheet thẻ cư dân. Trả về (rows, errors); errors khác rỗng thì rows không được dùng."""
    if len(content) > MAX_IMPORT_BYTES:
        raise ExcelImportError("File quá lớn (tối đa 2 MB)")
    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:  # mọi lỗi đọc file đều là file không hợp lệ
        raise ExcelImportError("Không đọc được file Excel (.xlsx)") from exc
    try:
        if VEHICLE_SHEET in wb.sheetnames:
            sheet_name = VEHICLE_SHEET
        elif LEGACY_VEHICLE_SHEET in wb.sheetnames:
            sheet_name = LEGACY_VEHICLE_SHEET
        else:
            raise ExcelImportError(f"Thiếu sheet '{VEHICLE_SHEET}'")
        rows_iter = wb[sheet_name].iter_rows(values_only=True)
        header = next(rows_iter, None)
        header_text = tuple(_text(h) for h in (header or ())[: len(VEHICLE_HEADERS)])
        if header_text not in (VEHICLE_HEADERS, LEGACY_VEHICLE_HEADERS):
            raise ExcelImportError(
                f"Dòng tiêu đề sheet '{sheet_name}' phải là: {', '.join(VEHICLE_HEADERS)}"
            )

        rows: list[dict] = []
        errors: list[str] = []
        seen: dict[str, int] = {}
        for row_no, raw in enumerate(rows_iter, start=2):
            cells = list(raw[: len(VEHICLE_HEADERS)]) + [None] * len(VEHICLE_HEADERS)
            uid, plate, owner, resident, enabled = cells[: len(VEHICLE_HEADERS)]
            if all(_text(c) == "" for c in (uid, plate, owner, resident, enabled)):
                continue  # Dòng trống
            if len(rows) + len(errors) >= MAX_IMPORT_ROWS:
                raise ExcelImportError(f"Quá {MAX_IMPORT_ROWS} dòng dữ liệu")

            uid_text = _text(uid).upper().replace(" ", "")
            plate_text = _text(plate).upper()
            owner_text = _text(owner)
            row_errors: list[str] = []
            if not UID_RE.match(uid_text):
                row_errors.append(f"Dòng {row_no}: UID '{_text(uid)}' không hợp lệ (4-20 ký tự hex)")
            elif uid_text in seen:
                row_errors.append(f"Dòng {row_no}: UID {uid_text} trùng với dòng {seen[uid_text]}")
            if not 6 <= len(plate_text) <= 16:
                row_errors.append(f"Dòng {row_no}: biển số phải dài 6-16 ký tự")
            if not 1 <= len(owner_text) <= 120:
                row_errors.append(f"Dòng {row_no}: chủ xe không được để trống (tối đa 120 ký tự)")
            is_resident = _parse_bool(resident, "Cư dân", row_errors, row_no)
            is_enabled = _parse_bool(enabled, "Kích hoạt", row_errors, row_no)

            if row_errors:
                errors.extend(row_errors)
                continue
            seen[uid_text] = row_no
            rows.append(
                {
                    "rfid_uid": uid_text,
                    "license_plate": plate_text,
                    "owner_name": owner_text,
                    "is_resident": is_resident,
                    "enabled": is_enabled,
                }
            )
        if not rows and not errors:
            raise ExcelImportError("Sheet không có dòng dữ liệu nào")
        return rows, errors
    finally:
        wb.close()
