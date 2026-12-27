"""Quy tắc tính phí dùng chung cho giao dịch online và đối soát offline."""

from datetime import datetime

from backend.config import HOURLY_RATE

UNIT_SECONDS = {"HOUR": 3600, "DAY": 86400, "WEEK": 604800, "MONTH": 2592000}
LEGACY_UNIT = "HOUR"
LEGACY_PRICE = HOURLY_RATE


def calculate_fee(
    entry_time: datetime, exit_time: datetime, unit: str, price_vnd: int
) -> int:
    if unit not in UNIT_SECONDS or type(price_vnd) is not int or price_vnd <= 0:
        raise ValueError("Biểu phí không hợp lệ")
    if entry_time.tzinfo is None or exit_time.tzinfo is None or exit_time < entry_time:
        raise ValueError("Thời điểm gửi xe không đủ tin cậy")
    duration = exit_time - entry_time
    duration_us = (
        duration.days * 86400 + duration.seconds
    ) * 1_000_000 + duration.microseconds
    unit_us = UNIT_SECONDS[unit] * 1_000_000
    units = max(1, int((duration_us + unit_us - 1) // unit_us))
    return units * price_vnd
