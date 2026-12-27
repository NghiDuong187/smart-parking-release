"""
Cấu hình tập trung cho Backend Smart Parking.
Đọc từ biến môi trường hoặc dùng giá trị mặc định theo AGENTS.md và PROTOCOL.md.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / "backend" / ".env")


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


# Cấu hình Mạng & Server
HOST: str = os.getenv("BACKEND_HOST", "0.0.0.0")
PORT: int = int(os.getenv("BACKEND_PORT", "8000"))

# CSDL & Lưu trữ
DATA_DIR = BASE_DIR / "data"
DB_PATH = Path(os.getenv("DB_PATH", str(DATA_DIR / "smart_parking.db")))
IMAGES_DIR = Path(os.getenv("IMAGES_DIR", str(DATA_DIR / "images")))

# Đảm bảo các thư mục tồn tại
DATA_DIR.mkdir(parents=True, exist_ok=True)
IMAGES_DIR.mkdir(parents=True, exist_ok=True)

# Lưu trữ ảnh giao dịch: nén, chia thư mục theo ngày, tự xóa ảnh quá hạn.
# "webp" nhỏ hơn JPEG cùng chất lượng; "jpg" dùng khi cần mở bằng phần mềm cũ.
IMAGE_FORMAT: str = os.getenv("IMAGE_FORMAT", "webp").strip().lower()
if IMAGE_FORMAT not in {"webp", "jpg"}:
    raise RuntimeError("IMAGE_FORMAT chỉ nhận 'webp' hoặc 'jpg'")
# Ảnh toàn cảnh chỉ để nhân viên xem lại; ảnh cắt biển giữ nét để đọc chữ.
IMAGE_FRAME_QUALITY: int = int(os.getenv("IMAGE_FRAME_QUALITY", "70"))
IMAGE_CROP_QUALITY: int = int(os.getenv("IMAGE_CROP_QUALITY", "90"))
# Thu nhỏ ảnh toàn cảnh để cạnh dài không vượt giá trị này (0 = giữ nguyên kích thước).
# 1280 giữ nguyên độ phân giải camera 1280x720 (WebP ~31 KB/ảnh), chỉ thu nhỏ camera 1080p trở lên.
IMAGE_FRAME_MAX_SIDE: int = int(os.getenv("IMAGE_FRAME_MAX_SIDE", "1280"))
# Ảnh của phiên đã kết thúc quá số ngày này thì bị xóa (0 = tắt tự xóa theo ngày).
IMAGE_RETENTION_DAYS: int = int(os.getenv("IMAGE_RETENTION_DAYS", "30"))
# Tổng dung lượng ảnh giao dịch tối đa; vượt thì xóa ảnh cũ nhất không được bảo vệ (0 = tắt).
IMAGE_MAX_TOTAL_MB: int = int(os.getenv("IMAGE_MAX_TOTAL_MB", "2048"))
# Ảnh mới hơn khoảng này không bao giờ bị xóa, kể cả khi vượt quota (ảnh đang chờ duyệt).
IMAGE_MIN_AGE_HOURS: int = int(os.getenv("IMAGE_MIN_AGE_HOURS", "24"))
IMAGE_CLEANUP_INTERVAL_S: int = int(os.getenv("IMAGE_CLEANUP_INTERVAL_S", "3600"))
# Lượt dọn đầu tiên chạy sau khoảng này kể từ khi Backend khởi động (chờ CSDL và Dashboard ổn định).
IMAGE_CLEANUP_START_DELAY_S: int = int(os.getenv("IMAGE_CLEANUP_START_DELAY_S", "60"))
# Dung lượng trống tối thiểu của ổ chứa ảnh: thấp hơn thì xóa thêm ảnh cũ nhất (0 = tắt).
IMAGE_MIN_FREE_DISK_MB: int = int(os.getenv("IMAGE_MIN_FREE_DISK_MB", "1024"))
# Ổ đĩa còn dưới mức này thì được xóa ảnh dù không tạo được file lưu trữ (tránh hệ thống ngừng chạy).
IMAGE_DISK_CRITICAL_MB: int = int(os.getenv("IMAGE_DISK_CRITICAL_MB", "200"))
# Chu kỳ đo dung lượng trống (nhẹ, giữa hai lượt dọn đầy đủ).
IMAGE_DISK_CHECK_INTERVAL_S: int = int(os.getenv("IMAGE_DISK_CHECK_INTERVAL_S", "300"))

# Lưu trữ đối soát: trước khi xóa ảnh/dữ liệu, ghi một file .zip có chữ ký và chuỗi băm.
# Nên đặt ở ổ khác hoặc USB; cùng ổ với ảnh thì xóa ảnh không giải phóng được chỗ.
ARCHIVE_DIR = Path(os.getenv("ARCHIVE_DIR", "").strip() or str(DATA_DIR / "archive"))
ARCHIVE_INCLUDE_IMAGES: bool = env_bool("ARCHIVE_INCLUDE_IMAGES", True)

# Thư mục lưu file xuất (Excel/CSV) khi bấm "Xuất" trên Dashboard, chia thư mục con theo tháng.
# Đây là bản sao để xem/nộp, có thể sửa được; bản chống sửa là kho lưu trữ đối soát ở trên.
HISTORY_PREVIEW_TTL_S = int(os.getenv("HISTORY_PREVIEW_TTL_S", "86400"))
EXPORT_DIR = Path(os.getenv("EXPORT_DIR", "").strip() or str(DATA_DIR / "exports"))


# Token xác thực: KHÔNG có giá trị mặc định. Thiếu biến nào thì dừng ngay khi khởi động.
class ConfigError(RuntimeError):
    """Cấu hình bắt buộc bị thiếu hoặc không hợp lệ."""


def require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigError(
            f"Thiếu biến môi trường bắt buộc {name}. "
            f"Hãy khai báo trong backend/.env (xem backend/.env.example)."
        )
    return value


DEVICE_TOKEN: str = require_env("DEVICE_TOKEN")
DASHBOARD_TOKEN: str = require_env("DASHBOARD_TOKEN")
# Khóa ký HMAC cho lệnh mở cổng vật lý (GATE_CMD) và FIRE_RESET gửi xuống ESP32.
GATE_CMD_SECRET: str = require_env("GATE_CMD_SECRET")
# Khóa ký HMAC cho file lưu trữ đối soát (data/archive). Đổi khóa thì file cũ không xác minh được.
ARCHIVE_SIGNING_KEY: str = require_env("ARCHIVE_SIGNING_KEY")

# Nghiệp vụ bãi đỗ xe
HOURLY_RATE: int = int(os.getenv("HOURLY_RATE", "5000"))  # 5.000 VNĐ / giờ
TARIFF_PRESETS = {
    "HOUR": HOURLY_RATE,
    "DAY": int(os.getenv("DAILY_RATE", "20000")),
    "WEEK": int(os.getenv("WEEKLY_RATE", "100000")),
    "MONTH": int(os.getenv("MONTHLY_RATE", "300000")),
}
TOTAL_SLOTS: int = int(os.getenv("TOTAL_SLOTS", "4"))
# Phiên chờ PASSED: quá hạn thì hoàn tác (BLOCKED gia hạn thêm đúng khoảng này).
PENDING_PASS_TIMEOUT_S: int = int(os.getenv("PENDING_PASS_TIMEOUT_S", "30"))
# Phiên vào bị hủy vì PASS_TIMEOUT (không có PASSED/NO_VEHICLE) vẫn được khôi phục nếu
# cùng thẻ quẹt ở đầu đọc đối diện trong khoảng này (coi lần quẹt đó là bằng chứng xe đã vào).
ENTRY_RECOVERY_WINDOW_S: int = int(os.getenv("ENTRY_RECOVERY_WINDOW_S", "600"))
# Sau VERIFY_RESULT allow=true, board phải báo GATE_STATE OPEN/WAIT_PASS/CLOSE trong khoảng này,
# nếu không backend cảnh báo GATE_NO_RESPONSE (board không thực thi lệnh mở cổng).
GATE_OPEN_ACK_TIMEOUT_S: float = float(os.getenv("GATE_OPEN_ACK_TIMEOUT_S", "6"))
# Ô đỗ: xác nhận chiếm chỗ chỉ có hiệu lực trong khoảng này.
SLOT_CONFIRM_TIMEOUT_S: int = int(os.getenv("SLOT_CONFIRM_TIMEOUT_S", "600"))
# Số thẻ tối đa lưu whitelist trong NVS của ESP32.
WHITELIST_MAX: int = int(os.getenv("WHITELIST_MAX", "20"))
SEED_SAMPLE_DATA: bool = env_bool("SEED_SAMPLE_DATA", False)

# Timeouts (mili-giây và giây)
TIMEOUT_VERIFY_MS: int = int(os.getenv("TIMEOUT_VERIFY_MS", "20000"))
TIMEOUT_REVIEW_S: int = int(os.getenv("TIMEOUT_REVIEW_S", "60"))
RFID_ENROLL_TIMEOUT_S: int = int(os.getenv("RFID_ENROLL_TIMEOUT_S", "15"))
HEARTBEAT_INTERVAL_MS: int = int(os.getenv("HEARTBEAT_INTERVAL_MS", "5000"))

# Trạng thái AI
AI_ENABLED: bool = env_bool("AI_ENABLED", True)
# Ngưỡng DUY NHẤT để AI trả status=OK cho cả đường live/prescan và chụp khi quẹt thẻ
# (AGENTS.md mục 5: conf >= 0.50). Dưới ngưỡng -> REVIEW_PENDING.
CONFIDENCE_THRESHOLD: float = float(os.getenv("CONFIDENCE_THRESHOLD", "0.50"))
# OCR dừng sớm (bỏ biến thể CLAHE) khi biến thể màu đã đạt mức này; chỉ để tiết kiệm thời gian.
OCR_EARLY_STOP_CONFIDENCE: float = float(os.getenv("OCR_EARLY_STOP_CONFIDENCE", "0.70"))
PLATE_DETECTION_THRESHOLD: float = float(os.getenv("PLATE_DETECTION_THRESHOLD", "0.15"))
PLATE_INFERENCE_THRESHOLD: float = float(os.getenv("PLATE_INFERENCE_THRESHOLD", "0.10"))
PLATE_OCR_FALLBACK_ENABLED: bool = env_bool("PLATE_OCR_FALLBACK_ENABLED", True)
PLATE_OCR_FALLBACK_WIDTH: int = int(os.getenv("PLATE_OCR_FALLBACK_WIDTH", "480"))
PLATE_MODEL_PATH = Path(
    os.getenv("PLATE_MODEL_PATH", str(BASE_DIR / "models" / "plate_best.pt"))
)
if not PLATE_MODEL_PATH.is_absolute():
    PLATE_MODEL_PATH = BASE_DIR / PLATE_MODEL_PATH

# Camera và nguồn video kiểm thử. Chuỗi số được hiểu là camera index, còn lại là đường dẫn video.
CAMERA_ENTRY_SOURCE: str = os.getenv("CAMERA_ENTRY_SOURCE", "0")
CAMERA_EXIT_SOURCE: str = os.getenv("CAMERA_EXIT_SOURCE", "1")
CAMERA_WIDTH: int = int(os.getenv("CAMERA_WIDTH", "640"))
CAMERA_HEIGHT: int = int(os.getenv("CAMERA_HEIGHT", "480"))
CAMERA_ALLOW_SIMULATION: bool = env_bool("CAMERA_ALLOW_SIMULATION", False)
PRESCAN_MAX_AGE_S: float = float(os.getenv("PRESCAN_MAX_AGE_S", "6.0"))
# Cảnh đứng yên: biển đã đọc thì chỉ làm mới mốc thời gian, chạy lại YOLO/OCR thưa để kiểm tra lại;
# chưa đọc được biển thì vẫn thử lại thưa thay vì bỏ hẳn (xe dừng trước barrier trước khi đọc xong).
SCAN_STATIC_REFRESH_S: float = float(os.getenv("SCAN_STATIC_REFRESH_S", "1.0"))
SCAN_IDLE_RESCAN_S: float = float(os.getenv("SCAN_IDLE_RESCAN_S", "0.8"))
PRESCAN_MAX_FRAME_DIFF: float = float(os.getenv("PRESCAN_MAX_FRAME_DIFF", "0.25"))
PRESCAN_VOTE_WINDOW_S: float = float(os.getenv("PRESCAN_VOTE_WINDOW_S", "15.0"))
PRESCAN_SCAN_INTERVAL_S: float = float(os.getenv("PRESCAN_SCAN_INTERVAL_S", "0.15"))
RFID_MAX_PENDING: int = int(os.getenv("RFID_MAX_PENDING", "4"))
RFID_MAX_QUEUE_WAIT_S: float = float(os.getenv("RFID_MAX_QUEUE_WAIT_S", "2.0"))

# Chỉ cho phép CORS từ các origin khai báo, phân tách bằng dấu phẩy.
CORS_ORIGINS = [
    item.strip()
    for item in os.getenv(
        "CORS_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000"
    ).split(",")
    if item.strip()
]
