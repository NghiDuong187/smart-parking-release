"""
Nhãn tiếng Việt cho phần người dùng nhìn thấy (file xuất Excel/CSV, file lưu trữ, Dashboard).

Mã gốc trong CSDL và giao thức (PARKED, IMAGE_CLEANUP, WARN...) giữ nguyên tiếng Anh vì
firmware và docs/PROTOCOL.md dùng chúng; chỉ phần hiển thị được dịch. Mã chưa có nhãn thì
hiển thị nguyên mã, không bao giờ làm mất thông tin.
"""

from __future__ import annotations

from datetime import datetime

from backend.database import TZ_VN

SESSION_STATUS_VI = {
    "PENDING_IN": "Đang vào (chờ qua cổng)",
    "PARKED": "Đang gửi",
    "EXITED": "Đã ra",
    "CANCELED": "Đã hủy",
    "FORCE_CLOSED": "Đóng thủ công",
    "TIME_UNCERTAIN": "Chờ đối soát",
}

SEVERITY_VI = {
    "INFO": "Thông tin",
    "WARN": "Cảnh báo",
    "WARNING": "Cảnh báo",
    "ERROR": "Lỗi",
    "CRITICAL": "Nghiêm trọng",
}

TARIFF_UNIT_VI = {
    "HOUR": "Giờ",
    "DAY": "Ngày",
    "WEEK": "Tuần",
    "MONTH": "Tháng",
}

ARCHIVE_REASON_VI = {
    "RETENTION": "Ảnh quá hạn lưu",
    "QUOTA": "Vượt giới hạn dung lượng ảnh",
    "DISK_LOW": "Ổ đĩa sắp đầy",
    "RESET": "Trước khi xóa dữ liệu thẻ",
}

EVENT_TYPE_VI = {
    "CHECK_IN_ALLOWED": "Cho phép vào",
    "CHECK_IN_CONFIRMED": "Xe đã vào bãi",
    "CHECK_IN_DENIED": "Từ chối vào",
    "CHECK_OUT_ALLOWED": "Cho phép ra",
    "CHECK_OUT_CONFIRMED": "Xe đã ra khỏi bãi",
    "CHECK_OUT_DENIED": "Từ chối ra",
    "DB_MIGRATION": "Nâng cấp cấu trúc CSDL",
    "DEVICE_BOOT": "Thiết bị khởi động",
    "ENTRY_RECOVERED": "Khôi phục lượt vào",
    "FIRE_ALERT": "Báo cháy",
    "FIRE_CLEAR": "Hết tín hiệu cháy",
    "FIRE_RESET": "Hủy báo cháy",
    "GATE_NO_RESPONSE": "Cổng không phản hồi",
    "IMAGE_CLEANUP": "Dọn ảnh định kỳ",
    "LATE_PASS_CONFLICT": "Xác nhận qua cổng muộn bị xung đột",
    "LATE_PASS_RECOVERED": "Khôi phục xác nhận qua cổng muộn",
    "MANUAL_GATE_CMD": "Mở cổng từ Dashboard",
    "MANUAL_LIGHT_CMD": "Điều khiển đèn từ Dashboard",
    "MANUAL_OPEN": "Mở cổng bằng nút tay",
    "OFFLINE_BATCH_EVENT": "Sự kiện gửi bù khi mất mạng",
    "OFFLINE_RECONCILED": "Đối soát lượt offline",
    "PASS_EVENT": "Xe qua cổng",
    "PASS_UNKNOWN_TX": "Xác nhận qua cổng không rõ giao dịch",
    "PENDING_CANCELED": "Hủy giao dịch chờ qua cổng",
    "PLATE_IN_USE": "Biển số đang thuộc thẻ khác",
    "PLATE_MISMATCH": "Biển số không khớp",
    "REGISTERED_PLATE_MISMATCH": "Xe khác biển đăng ký của thẻ",
    "REGISTRATION_DATA_RESET": "Xóa dữ liệu thẻ và phiên gửi xe",
    "RESET_LOT": "Reset bãi xe",
    "REST_MANUAL_GATE": "Mở cổng qua API",
    "REVIEW_APPROVED": "Nhân viên duyệt cho qua",
    "REVIEW_OVERRIDE": "Nhân viên duyệt khác kết quả AI",
    "REVIEW_PENDING": "Chờ nhân viên duyệt",
    "REVIEW_REJECTED": "Nhân viên từ chối",
    "REVIEW_TIMEOUT": "Hết hạn chờ duyệt",
    "RFID_DENIED": "Thẻ bị từ chối",
    "RFID_ENROLL_CAPTURED": "Quét thẻ để đăng ký",
    "RFID_EVENT": "Quét thẻ RFID",
    "SESSION_FORCE_CLOSED": "Đóng phiên thủ công",
    "SYSTEM_RESTART": "Khởi động lại hệ thống",
    "TARIFF_CHANGED": "Đổi biểu phí",
    "VEHICLES_IMPORTED": "Nhập danh sách thẻ từ Excel",
    "VEHICLE_CREATED": "Thêm thẻ",
    "VEHICLE_DELETED": "Xóa thẻ",
    "VEHICLE_TOGGLED": "Khóa/mở thẻ",
    "VEHICLE_UPDATED": "Sửa thẻ",
    "DISK_LOW": "Ổ đĩa sắp đầy",
    "ARCHIVE_CREATED": "Tạo file lưu trữ đối soát",
    "ARCHIVE_FAILED": "Không tạo được file lưu trữ",
    "ARCHIVE_SKIPPED": "Xóa ảnh khi chưa lưu trữ (ổ đĩa gần hết)",
    "ARCHIVE_NO_IMAGES": "Lưu trữ không kèm ảnh (chỉ giữ mã băm)",
    "ARCHIVE_VERIFIED": "Kiểm tra toàn vẹn kho lưu trữ",
    "ARCHIVE_TAMPERED": "Phát hiện file lưu trữ bị sửa",
    "SESSION_HISTORY_PURGED": "Xuất Excel và xóa lịch sử gửi xe",
    "DATA_EXPORTED": "Xuất dữ liệu ra file",
}


def label(mapping: dict[str, str], code: str | None) -> str:
    if code is None or code == "":
        return ""
    return mapping.get(code, code)


def format_time(value: str | None) -> str:
    """ISO8601 → 'dd/mm/yyyy HH:MM:SS' giờ Việt Nam. Không đọc được thì trả nguyên văn."""
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return str(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ_VN)
    return parsed.astimezone(TZ_VN).strftime("%d/%m/%Y %H:%M:%S")


def yes_no(value) -> str:
    return "Có" if value else "Không"
