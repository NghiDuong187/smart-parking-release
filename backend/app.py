"""Backend FastAPI: WebSocket, AI in-process và SQLite WAL."""

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import time
import zlib
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import cv2
from fastapi import (
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from ai.camera_service import camera_service
from ai.ocr_service import ocr_service
from ai.plate_detector import plate_detector
from backend import archive_store, image_store
from backend.config import (
    AI_ENABLED,
    ARCHIVE_DIR,
    ARCHIVE_INCLUDE_IMAGES,
    ARCHIVE_SIGNING_KEY,
    BASE_DIR,
    CONFIDENCE_THRESHOLD,
    CORS_ORIGINS,
    DASHBOARD_TOKEN,
    DEVICE_TOKEN,
    EXPORT_DIR,
    GATE_CMD_SECRET,
    GATE_OPEN_ACK_TIMEOUT_S,
    HEARTBEAT_INTERVAL_MS,
    HISTORY_PREVIEW_TTL_S,
    HOURLY_RATE,
    IMAGE_CLEANUP_INTERVAL_S,
    IMAGE_CLEANUP_START_DELAY_S,
    IMAGE_DISK_CHECK_INTERVAL_S,
    IMAGE_DISK_CRITICAL_MB,
    IMAGE_MAX_TOTAL_MB,
    IMAGE_MIN_AGE_HOURS,
    IMAGE_MIN_FREE_DISK_MB,
    IMAGE_RETENTION_DAYS,
    IMAGES_DIR,
    PLATE_OCR_FALLBACK_ENABLED,
    PLATE_OCR_FALLBACK_WIDTH,
    PRESCAN_MAX_AGE_S,
    PRESCAN_MAX_FRAME_DIFF,
    RFID_ENROLL_TIMEOUT_S,
    RFID_MAX_PENDING,
    RFID_MAX_QUEUE_WAIT_S,
    SCAN_IDLE_RESCAN_S,
    SCAN_STATIC_REFRESH_S,
    TARIFF_PRESETS,
    TIMEOUT_REVIEW_S,
    TIMEOUT_VERIFY_MS,
    TOTAL_SLOTS,
)
from backend.database import (
    PLATE_EXACT,
    PLATE_NEAR,
    TZ_VN,
    compare_plates,
    db_manager,
    get_now_iso,
    normalize_plate,
)
from backend.excel_io import (
    EVENT_COLUMNS,
    MAX_IMPORT_BYTES,
    SESSION_COLUMNS,
    TARIFF_COLUMNS,
    VEHICLE_COLUMNS,
    ExcelImportError,
    build_csv,
    build_session_backup,
    build_workbook,
    parse_vehicle_rows,
    table,
)
from backend.labels_vi import (
    ARCHIVE_REASON_VI,
    EVENT_TYPE_VI,
    format_time,
    label,
    yes_no,
)
from backend.schemas import (
    DASHBOARD_ADAPTER,
    DEVICE_ADAPTER,
    Ack,
    DeviceHello,
    ExportRequest,
    FireAlert,
    FireReset,
    ForceCloseRequest,
    GateCommand,
    GateState,
    Heartbeat,
    HistoryConfirmation,
    HistoryRange,
    LightCommand,
    LightState,
    ManualGateRequest,
    ManualOpen,
    OfflineBatch,
    PassEvent,
    ReconcileRequest,
    ReviewDecision,
    ReviewDecisionRequest,
    RfidEnrollCancel,
    RfidEnrollStart,
    RfidEvent,
    SlotUpdate,
    TariffUpdateRequest,
    VehicleCreateRequest,
    VehicleStatusRequest,
    VehicleUpdateRequest,
)
from backend.websocket_manager import ws_manager

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("smart_parking.app")
pending_reviews: dict[str, dict[str, Any]] = {}
review_tasks: dict[str, asyncio.Task] = {}
rfid_processing_limit = asyncio.Semaphore(2)
rfid_gate_locks = {"ENTRY": asyncio.Lock(), "EXIT": asyncio.Lock()}
rfid_uid_locks = [asyncio.Lock() for _ in range(64)]
rfid_event_tasks: dict[str, asyncio.Task] = {}
rfid_seen_transactions: OrderedDict[str, tuple[str, str]] = OrderedDict()
rfid_result_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
rfid_recent_uid: dict[str, tuple[float, str, str]] = {}
pending_rfid_enrollment: dict[str, Any] | None = None
rfid_enrollment_task: asyncio.Task | None = None

# Biển số và bounding box nhận diện thời gian thực liên tục trên 2 camera
latest_live_plate: dict[str, dict[str, Any]] = {
    "ENTRY": {
        "plate": None,
        "confidence": 0.0,
        "bbox": None,
        "crop_url": None,
        "time": 0,
    },
    "EXIT": {
        "plate": None,
        "confidence": 0.0,
        "bbox": None,
        "crop_url": None,
        "time": 0,
    },
}
prescan_cache: dict[str, dict[str, Any]] = {}
prescan_votes: dict[str, dict[str, Any]] = {}
prescan_generation: dict[str, int] = {"ENTRY": 0, "EXIT": 0}
RFID_CROSS_READER_GUARD_S = 5.0


def frame_region_difference(old_frame, new_frame, bbox: list[int]) -> float:
    """Đo thay đổi vùng biển số để tránh dùng ảnh của xe trước."""
    if old_frame.shape != new_frame.shape:
        return 1.0
    x1, y1, x2, y2 = bbox
    if x2 <= x1 or y2 <= y1:
        return 1.0
    old_region = cv2.cvtColor(old_frame[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    new_region = cv2.cvtColor(new_frame[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    if old_region.size == 0 or new_region.size == 0:
        return 1.0
    old_small = cv2.resize(old_region, (64, 32))
    new_small = cv2.resize(new_region, (64, 32))
    return float(cv2.absdiff(old_small, new_small).mean()) / 255.0


def live_status_for(confidence: float) -> str:
    """Dùng chung CONFIDENCE_THRESHOLD với đường chụp khi quẹt thẻ (AGENTS.md mục 5)."""
    return "OK" if confidence >= CONFIDENCE_THRESHOLD else "LOW_CONFIDENCE"


def same_vehicle_in_view(candidate: dict[str, Any], current_frame) -> bool:
    """Vùng biển của kết quả cache phải còn giống khung hình hiện tại, nếu không là xe khác."""
    old_frame, bbox = candidate.get("frame"), candidate.get("bbox")
    if old_frame is None or current_frame is None or not bbox or len(bbox) != 4:
        return False
    return (
        frame_region_difference(old_frame, current_frame, list(bbox))
        <= PRESCAN_MAX_FRAME_DIFF
    )


async def take_prescan_result(event: RfidEvent, gate: str) -> dict[str, Any] | None:
    """Lấy ngay kết quả biển số tươi từ Live ANPR trong RAM (0ms Latency)."""
    prescan_generation[gate] += 1
    now = time.time()

    # Lấy trạng thái camera hiện tại (nguồn có thẩm quyền)
    current_frame, _, gen_now, online_now, _ = camera_service.get_latest_frame_snapshot(
        gate
    )

    # 1. Ưu tiên lấy từ latest_live_plate nếu còn tươi, online, generation khớp và vùng biển chưa đổi
    live = latest_live_plate.get(gate)
    if (
        live
        and live.get("plate")
        and (now - live.get("time", 0) <= PRESCAN_MAX_AGE_S)
        and live.get("frame") is not None
        and online_now
        and live.get("generation", 0) == gen_now
        and same_vehicle_in_view(live, current_frame)
    ):
        frame_url, crop_url = await persist_transaction_images(
            event.transaction_id, live["frame"], live.get("crop")
        )
        confidence = float(live.get("confidence") or 0.0)
        return {
            "gate": gate,
            "plate": live["plate"],
            "confidence": confidence,
            "status": live_status_for(confidence),
            "frame_url": frame_url,
            "crop_url": crop_url,
            "source": "REALTIME_LIVE",
            "bbox": live.get("bbox"),
        }

    # 2. Hoặc từ prescan_cache nếu generation khớp
    candidate = prescan_cache.pop(gate, None)
    prescan_votes.pop(gate, None)
    # captured_at lấy từ đồng hồ monotonic của camera, không so với time.time().
    if (
        candidate
        and candidate.get("plate")
        and candidate.get("frame") is not None
        and candidate.get("gate") == gate
        and time.monotonic() - candidate.get("captured_at", 0) <= PRESCAN_MAX_AGE_S
        and online_now
        and candidate.get("generation", 0) == gen_now
        and same_vehicle_in_view(candidate, current_frame)
    ):
        frame_url, crop_url = await persist_transaction_images(
            event.transaction_id, candidate["frame"], candidate.get("crop")
        )
        confidence = float(candidate.get("confidence") or 0.0)
        return {
            "gate": gate,
            "plate": candidate["plate"],
            "confidence": confidence,
            "status": live_status_for(confidence),
            "frame_url": frame_url,
            "crop_url": crop_url,
            "source": "PRESCAN",
            "bbox": candidate.get("bbox"),
        }
    return None


async def persist_transaction_images(
    transaction_id: str, frame, crop
) -> tuple[str | None, str | None]:
    """
    Chỉ lưu ảnh của kết quả cuối cùng cần dùng cho giao dịch/review.
    Ảnh được nén và ghi vào thư mục ngày (xem backend/image_store.py).
    """
    if frame is None or frame.size == 0:
        return None, None
    # Cùng một mốc thời gian cho cặp ảnh để frame và crop luôn nằm chung thư mục ngày.
    when = datetime.now(TZ_VN)
    frame_url = await asyncio.to_thread(
        image_store.save_image, IMAGES_DIR, frame, "frame", f"{transaction_id}_frame", when
    )
    if frame_url is None:
        return None, None
    crop_url = None
    if crop is not None and crop.size > 0:
        crop_url = await asyncio.to_thread(
            image_store.save_image, IMAGES_DIR, crop, "crop", f"{transaction_id}_crop", when
        )
    return frame_url, crop_url


LIVE_CROP_KEEP_FILES = 4  # số ảnh preview gần nhất giữ lại cho mỗi cổng


async def persist_live_crop(gate: str, crop, keep_url: str | None = None) -> str | None:
    """
    Lưu ảnh preview vùng biển số cho Dashboard.

    Chỉ gọi khi biển số live đổi (không gọi ở mọi lượt OCR), nên file ít khi bị thay.
    `keep_url` là ảnh Dashboard đang hiển thị: không bao giờ bị xóa khi dọn file cũ,
    tránh trình duyệt tải một URL đã mất (404 → ảnh vỡ chỉ còn chữ alt).
    """
    if crop is None or crop.size == 0:
        return None
    # Tên theo nội dung: tác vụ OCR cũ không thể ghi đè ảnh của xe mới, và URL
    # bất biến nên trình duyệt được phép cache, không cần tham số chống cache.
    crop_hash = hashlib.sha256(crop.tobytes()).hexdigest()[:20]
    prefix = f"live_{gate.lower()}_"
    # Ảnh preview nằm ở gốc IMAGES_DIR (không chia thư mục ngày): có cơ chế dọn riêng bên dưới.
    crop_path = IMAGES_DIR / f"{prefix}{crop_hash}{image_store.image_extension()}"
    if crop_path.is_file():
        return f"/images/{crop_path.name}"
    saved_url = await asyncio.to_thread(
        image_store.save_image, IMAGES_DIR, crop, "crop", f"{prefix}{crop_hash}", None, False
    )
    if saved_url:
        protected = {Path(saved_url).name}
        keep_path = image_store.url_to_path(IMAGES_DIR, keep_url)
        if keep_path is not None:
            protected.add(keep_path.name)
        try:
            old_files = sorted(
                (
                    p
                    for p in IMAGES_DIR.glob(f"{prefix}*")
                    if p.suffix.lower() in image_store.IMAGE_SUFFIXES
                ),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old_file in old_files[LIVE_CROP_KEEP_FILES:]:
                if old_file.name not in protected:
                    old_file.unlink(missing_ok=True)
        except OSError:
            # Windows có thể khóa file khi trình duyệt đang đọc: để lần dọn sau xử lý.
            pass
    return saved_url


def live_crop_url_to_reuse(previous_live: dict[str, Any], voted_plate: str) -> str | None:
    """
    Trả URL ảnh preview đang hiển thị nếu biển số live không đổi (sau chuẩn hóa)
    và file còn trên đĩa; ngược lại trả None để ghi ảnh mới.
    """
    previous_plate = previous_live.get("plate")
    previous_url = previous_live.get("crop_url")
    if not previous_plate or not previous_url or not voted_plate:
        return None
    if normalize_plate(previous_plate) != normalize_plate(voted_plate):
        return None
    previous_path = image_store.url_to_path(IMAGES_DIR, previous_url)
    if previous_path is None or not previous_path.is_file():
        return None
    return previous_url


#: Nguyên nhân reset do sự cố (không phải bật nguồn, nạp code hay lệnh khởi động lại).
ABNORMAL_RESET_REASONS = {"BROWNOUT", "PANIC", "INT_WDT", "TASK_WDT", "WDT"}


class DeviceNotReadyError(RuntimeError):
    """Chưa có DEVICE_HELLO (chưa biết boot_id) nên chưa ký được lệnh cho ESP32."""


def sign_device_command(
    msg_type: str, cmd_id: str, arg1: str = "", arg2: str = "", boot_id: str | None = None
) -> str:
    """Chữ ký HMAC-SHA256 lệnh gửi ESP32 (PROTOCOL.md, ký lệnh v2).

    token = hex(HMAC(GATE_CMD_SECRET, "boot_id|type|cmd_id|arg1|arg2")).
    - boot_id ngẫu nhiên mỗi lần ESP32 khởi động: lệnh bị bắt lại mất hiệu lực sau reset.
    - type tách miền chữ ký: chữ ký FIRE_RESET không dùng lại được cho DATA_RESET.
    GATE_CMD: arg1=gate, arg2=command. FIRE_RESET/DATA_RESET: rỗng.
    WHITELIST_SYNC: arg1=version, arg2="uid1,uid2;in1,in2".
    """
    boot = boot_id if boot_id is not None else ws_manager.device_boot_id
    if not boot:
        raise DeviceNotReadyError("ESP32 chua gui DEVICE_HELLO")
    payload = f"{boot}|{msg_type}|{cmd_id}|{arg1}|{arg2}".encode()
    return hmac.new(
        GATE_CMD_SECRET.encode("utf-8"), payload, hashlib.sha256
    ).hexdigest()


def signed_gate_command(cmd_id: str, gate: str, command: str) -> dict[str, Any]:
    return {
        "v": 1,
        "type": "GATE_CMD",
        "cmd_id": cmd_id,
        "gate": gate,
        "command": command,
        "token": sign_device_command("GATE_CMD", cmd_id, gate, command),
    }


def signed_light_command(cmd_id: str, mode: str) -> dict[str, Any]:
    return {
        "v": 1,
        "type": "LIGHT_CMD",
        "cmd_id": cmd_id,
        "mode": mode,
        "token": sign_device_command("LIGHT_CMD", cmd_id, mode),
    }


def signed_fire_reset(cmd_id: str) -> dict[str, Any]:
    return {
        "v": 1,
        "type": "FIRE_RESET",
        "cmd_id": cmd_id,
        "token": sign_device_command("FIRE_RESET", cmd_id),
    }


def signed_data_reset(cmd_id: str) -> dict[str, Any]:
    return {
        "v": 1,
        "type": "DATA_RESET",
        "cmd_id": cmd_id,
        "token": sign_device_command("DATA_RESET", cmd_id),
    }


def signed_device_reboot(cmd_id: str) -> dict[str, Any]:
    return {
        "v": 1,
        "type": "DEVICE_REBOOT",
        "cmd_id": cmd_id,
        "token": sign_device_command("DEVICE_REBOOT", cmd_id),
    }


# Lệnh chờ ACK của ESP32 theo cmd_id (vd DEVICE_REBOOT cần biết bị từ chối hay đã chạy).
pending_device_acks: dict[str, asyncio.Future] = {}


async def send_signed_and_wait_ack(
    builder, cmd_id: str, timeout_s: float = 3.0
) -> tuple[str, str]:
    """Gửi lệnh ký và chờ ACK. Trả về (outcome, detail): outcome là ACK_OK, ACK_FAIL,
    NO_ACK, DEVICE_OFFLINE hoặc DEVICE_NOT_READY."""
    future = asyncio.get_running_loop().create_future()
    pending_device_acks[cmd_id] = future
    try:
        outcome = await send_signed_to_device(builder, cmd_id)
        if outcome != "SENT":
            return outcome, ""
        try:
            ok, detail = await asyncio.wait_for(future, timeout_s)
        except TimeoutError:
            return "NO_ACK", ""
        return ("ACK_OK" if ok else "ACK_FAIL"), detail
    finally:
        pending_device_acks.pop(cmd_id, None)


async def send_signed_to_device(builder, *args) -> str:
    """Ký và gửi lệnh. Trả về "SENT", "DEVICE_OFFLINE" hoặc "DEVICE_NOT_READY"."""
    if not ws_manager.device_connections:
        return "DEVICE_OFFLINE"
    try:
        message = builder(*args)
    except DeviceNotReadyError:
        return "DEVICE_NOT_READY"
    return "SENT" if await ws_manager.send_to_device(message) else "DEVICE_OFFLINE"


def token_matches(received: str | None, expected: str) -> bool:
    return received is not None and hmac.compare_digest(received, expected)


# Phiên nội bộ chỉ cấp cho trình duyệt truy cập trực tiếp qua loopback.
# Cookie HttpOnly giữ token ở Backend; JavaScript không cần đọc bí mật này.
LOCAL_SESSION_COOKIE = "smart_parking_local_session"
LOCAL_SESSION_SECRET = secrets.token_urlsafe(32)
LOCAL_HOSTNAMES = {"localhost", "127.0.0.1", "::1"}


def is_local_dashboard_connection(connection: Request | WebSocket) -> bool:
    client = connection.client
    if not client:
        return False
    # Cloudflare Tunnel/reverse proxy chạy trên cùng máy nên IP là loopback:
    # có header chuyển tiếp nghĩa là người dùng ở xa, không cấp phiên nội bộ.
    if connection.headers.get("cf-connecting-ip") or connection.headers.get(
        "x-forwarded-for"
    ):
        return False
    try:
        if not ipaddress.ip_address(client.host).is_loopback:
            return False
        host = urlsplit(f"http://{connection.headers.get('host', '')}").hostname
    except ValueError:
        return False
    return host in LOCAL_HOSTNAMES


def has_local_dashboard_session(connection: Request | WebSocket) -> bool:
    if not is_local_dashboard_connection(connection):
        return False
    origin = connection.headers.get("origin")
    # Chỉ chấp nhận yêu cầu cùng origin để ngăn lệnh từ trang web lạ (trình duyệt chỉ gửi Origin trên POST/PUT/WS/CORS, không gửi trên GET cùng origin).
    if (
        origin
        and origin
        != f"{connection.url.scheme.replace('ws', 'http', 1)}://{connection.headers.get('host', '')}"
    ):
        return False
    return token_matches(
        connection.cookies.get(LOCAL_SESSION_COOKIE), LOCAL_SESSION_SECRET
    )


def require_dashboard_token(request: Request, x_token: str | None) -> None:
    if token_matches(x_token, DASHBOARD_TOKEN) or has_local_dashboard_session(request):
        return
    raise HTTPException(status_code=401, detail="Invalid token")


def choose_plate_consensus(
    frame_results: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Chọn biển theo số frame đồng thuận, sau đó theo confidence cao nhất."""
    if not frame_results:
        return None
    grouped: dict[str, list[dict[str, Any]]] = {}
    for result in frame_results:
        if not result.get("plate") or result.get("frame_id") is None:
            continue
        key = normalize_plate(result["plate"])
        grouped.setdefault(key, []).append(result)
    if not grouped:
        return None
    distinct_groups = {}
    for plate, group in grouped.items():
        distinct_groups[plate] = list(
            {item["frame_id"]: item for item in group}.values()
        )
    selected_group = max(
        distinct_groups.values(),
        key=lambda group: (len(group), max(item["confidence"] for item in group)),
    )
    best = max(selected_group, key=lambda item: item["confidence"])
    confidence = max(item["confidence"] for item in selected_group)
    enough_votes = len(selected_group) >= 2
    status_value = (
        "OK"
        if enough_votes and confidence >= CONFIDENCE_THRESHOLD
        else "LOW_CONFIDENCE"
    )
    return {
        **best,
        "confidence": confidence,
        "status": status_value,
        "votes": len(selected_group),
        "frames_read": len({r.get("frame_id") for r in frame_results}),
    }


def choose_temporal_consensus(history: list[dict[str, Any]]) -> dict[str, Any] | None:
    """
    Bầu chọn biển số ổn định từ cửa sổ trượt các frame gần nhất (Multi-Frame Temporal Voting).
    - Gom nhóm các frame có cùng biển số đã chuẩn hóa (khớp chính xác, không gộp biển lệch ký tự).
    - Bầu chọn nhóm có số lượng vote cao nhất, sau đó chọn frame có confidence cao nhất trong nhóm đó.
    """
    if not history:
        return None
    if len(history) == 1:
        return history[0]

    groups: dict[str, list[dict[str, Any]]] = {}
    for item in history:
        plate = item.get("plate")
        if not plate:
            continue
        groups.setdefault(normalize_plate(plate), []).append(item)

    if not groups:
        return history[-1]

    best_group = max(
        groups.values(),
        key=lambda grp: (len(grp), max(it.get("confidence", 0.0) for it in grp)),
    )
    return max(best_group, key=lambda it: it.get("confidence", 0.0))


def current_whitelist_version(uids: list[str], inside: list[str] | None = None) -> int:
    """Hash ổn định (danh sách thẻ + thẻ đang trong bãi) để reconnect không ghi lại NVS khi không đổi."""
    canonical = "\n".join(sorted(uid.upper() for uid in uids))
    if inside:
        canonical += "|" + "\n".join(sorted(uid.upper() for uid in inside))
    return zlib.crc32(canonical.encode("ascii")) & 0xFFFFFFFF


async def load_device_whitelist() -> list[str]:
    """Whitelist gửi ESP32: tối đa WHITELIST_MAX thẻ đầu theo vehicle_id (NVS có giới hạn)."""
    uids, total = await db_manager.get_device_whitelist()
    if total > len(uids):
        logger.warning(
            "Whitelist co %d the nhung ESP32 chi luu %d the dau; cac the con lai chi dung duoc khi Backend online",
            total,
            len(uids),
        )
    return uids


async def build_whitelist_sync(cmd_prefix: str) -> dict[str, Any]:
    """WHITELIST_SYNC đã ký. inside = thẻ trong whitelist đang có xe trong bãi, để ESP32
    offline biết lượt kế tiếp của thẻ là vào hay ra (Phương án B)."""
    uids = await load_device_whitelist()
    inside_set = await db_manager.get_inside_uids(uids)
    inside = [uid for uid in uids if uid in inside_set]
    version = current_whitelist_version(uids, inside)
    # cmd_id duy nhất: firmware chặn phát lại theo cmd_id trong cùng lần khởi động.
    cmd_id = f"{cmd_prefix}-{secrets.token_hex(4)}"[:80]
    return {
        "v": 1,
        "type": "WHITELIST_SYNC",
        "cmd_id": cmd_id,
        "version": version,
        "uids": uids,
        "inside": inside,
        "token": sign_device_command(
            "WHITELIST_SYNC", cmd_id, str(version), ",".join(uids) + ";" + ",".join(inside)
        ),
    }


async def sync_whitelist_to_device(cmd_prefix: str, only_if_changed: bool = False) -> bool:
    """Gửi whitelist cho ESP32. only_if_changed: bỏ qua khi phiên bản trùng bản đã gửi."""
    if not ws_manager.device_connections or not ws_manager.device_boot_id:
        return False
    try:
        message = await build_whitelist_sync(cmd_prefix)
    except DeviceNotReadyError:
        return False
    if only_if_changed and message["version"] == ws_manager.last_whitelist_version:
        return False
    sent = await ws_manager.send_to_device(message)
    if sent:
        ws_manager.last_whitelist_version = message["version"]
    return sent


def delete_transaction_images(image_paths: list[str]) -> int:
    """
    Xóa mọi ảnh giao dịch (gốc data/images và các thư mục ngày) và ảnh preview live.
    Không đụng file nằm ngoài IMAGES_DIR hay ảnh không phải ảnh giao dịch.
    """
    return image_store.delete_all_transaction_images(IMAGES_DIR, image_paths)


# ==============================================================================
# LƯU TRỮ ẢNH: DỌN ẢNH, NGƯỠNG Ổ ĐĨA, LƯU TRỮ ĐỐI SOÁT TRƯỚC KHI XÓA
# ==============================================================================
MB = 1024 * 1024
# Cảnh báo lặp lại (ổ đĩa vẫn đầy, lưu trữ vẫn lỗi) tối đa một lần mỗi khoảng này.
STORAGE_ALERT_REPEAT_S = 3600.0

# Trạng thái lưu trữ: báo qua /api/health và STATE_SNAPSHOT của Dashboard.
image_storage_status: dict[str, Any] = {
    "retention_days": IMAGE_RETENTION_DAYS,
    "max_total_mb": IMAGE_MAX_TOTAL_MB,
    "min_free_disk_mb": IMAGE_MIN_FREE_DISK_MB,
    "disk_free_mb": None,
    "archive_dir": str(ARCHIVE_DIR),
    "export_dir": str(EXPORT_DIR),
    "archive_same_drive": None,
    "last_cleanup": None,
    "last_archive": None,
    "alerts": {},
}
ws_manager.state_snapshot["storage"] = image_storage_status
storage_alert_sent_at: dict[str, float] = {}
image_cleanup_lock: asyncio.Lock | None = None
archive_lock: asyncio.Lock | None = None


def same_drive(first: Path, second: Path) -> bool | None:
    """Hai thư mục có nằm cùng một ổ đĩa không (None nếu chưa đo được, vd USB chưa cắm)."""
    try:
        return os.stat(first).st_dev == os.stat(second).st_dev
    except OSError:
        return None


def pending_review_image_urls() -> set[str]:
    """Ảnh của các lượt đang chờ nhân viên duyệt: chưa có phiên nào trong CSDL trỏ tới."""
    urls: set[str] = set()
    for review in pending_reviews.values():
        urls.add(review.get("image_path"))
        public = review.get("public") or {}
        urls.add(public.get("frame_url"))
        urls.add(public.get("crop_url"))
    urls.discard(None)
    return urls


async def raise_storage_alert(code: str, severity: str, message: str) -> None:
    """Ghi SystemEvent và báo Dashboard; cùng một cảnh báo không lặp lại quá 1 lần/giờ."""
    image_storage_status["alerts"][code] = {
        "severity": severity,
        "message": message,
        "time": get_now_iso(),
    }
    now = time.monotonic()
    if now - storage_alert_sent_at.get(code, -STORAGE_ALERT_REPEAT_S) < STORAGE_ALERT_REPEAT_S:
        return
    storage_alert_sent_at[code] = now
    await db_manager.log_event(code, severity, message)
    await ws_manager.broadcast_to_dashboard(
        {
            "v": 1,
            "type": "SYSTEM_EVENT",
            "severity": severity,
            "code": code,
            "label": label(EVENT_TYPE_VI, code),
            "message": message,
            "timestamp": get_now_iso(),
        }
    )


def clear_storage_alert(code: str) -> None:
    image_storage_status["alerts"].pop(code, None)
    storage_alert_sent_at.pop(code, None)


def _image_rows(items: list[tuple[Path, str, str, float]], included: bool) -> tuple[list, list]:
    """Bảng ảnh trong file lưu trữ: (đường dẫn, URL, lý do, mtime) → tiêu đề, dòng (có SHA-256)."""
    headers = [
        "Đường dẫn ảnh",
        "Lý do xóa",
        "Thời điểm chụp",
        "Dung lượng (byte)",
        "Mã băm SHA-256",
        "Có trong file lưu trữ",
    ]
    rows = []
    for path, url, reason, mtime in items:
        try:
            data = path.read_bytes()
        except OSError:
            data = b""
        rows.append(
            [
                url,
                label(ARCHIVE_REASON_VI, reason),
                format_time(datetime.fromtimestamp(mtime, TZ_VN).isoformat()),
                len(data),
                hashlib.sha256(data).hexdigest() if data else "",
                yes_no(included and bool(data)),
            ]
        )
    return headers, rows


async def create_archive(
    reason: str,
    images: list[tuple[Path, str, str, float]],
    sessions: list[dict],
    include_images: bool,
    vehicles: list[dict] | None = None,
    tariffs: list[dict] | None = None,
    when: datetime | None = None,
) -> archive_store.ArchiveRecord:
    """
    Đóng gói dữ liệu sắp bị xóa vào một file lưu trữ có chữ ký, ghi sổ cái và CSDL.
    `images`: (đường dẫn, URL, lý do, mtime). Lỗi ⇒ archive_store.ArchiveError.
    """
    global archive_lock
    if archive_lock is None:
        archive_lock = asyncio.Lock()
    async with archive_lock:
        when = when or datetime.now(TZ_VN)
        db_last = await db_manager.get_last_archive_record()
        seq, prev_sha = await asyncio.to_thread(
            archive_store.next_sequence, ARCHIVE_DIR, ARCHIVE_SIGNING_KEY, db_last
        )
        events = await db_manager.get_events(db_last["last_event_id"] if db_last else None)
        last_event_id = events[-1]["event_id"] if events else (db_last or {}).get("last_event_id")
        image_headers, image_rows = await asyncio.to_thread(_image_rows, images, include_images)
        tables = {
            "phiên-gửi-xe.csv": table(SESSION_COLUMNS, sessions),
            "nhật-ký-hệ-thống.csv": table(EVENT_COLUMNS, events),
            "ảnh-đã-xóa.csv": (image_headers, image_rows),
        }
        raw: dict[str, Any] = {
            "phiên_gửi_xe": sessions,
            "nhật_ký_hệ_thống": events,
            "ảnh": [
                {"url": url, "lý_do": item_reason, "mtime": mtime}
                for _path, url, item_reason, mtime in images
            ],
        }
        if vehicles is not None:
            tables["thẻ-cư-dân.csv"] = table(VEHICLE_COLUMNS, vehicles)
            raw["thẻ_cư_dân"] = vehicles
        if tariffs is not None:
            tables["biểu-phí.csv"] = table(TARIFF_COLUMNS, tariffs)
            raw["biểu_phí"] = tariffs
        image_files = (
            [(path, url.removeprefix("/images/")) for path, url, _reason, _mtime in images if path.is_file()]
            if include_images
            else []
        )
        record = await asyncio.to_thread(
            partial(
                archive_store.build_archive,
                ARCHIVE_DIR,
                seq=seq,
                reason=reason,
                prev_sha256=prev_sha,
                key=ARCHIVE_SIGNING_KEY,
                when=when,
                tables=tables,
                raw_data=raw,
                images=image_files,
                session_count=len(sessions),
                event_count=len(events),
                last_event_id=last_event_id,
            )
        )
        await db_manager.add_archive_record(record.as_dict())
        await db_manager.log_event(
            "ARCHIVE_CREATED",
            "INFO",
            f"Tao file luu tru so {record.seq} ({record.file_name}): {record.session_count} phien, "
            f"{record.image_count} anh, {record.event_count} su kien, ly do {reason}",
        )
        image_storage_status["last_archive"] = {
            "seq": record.seq,
            "file_name": record.file_name,
            "created_at": record.created_at,
            "reason": reason,
        }
        clear_storage_alert("ARCHIVE_FAILED")
        return record


def archive_reason_for(plan: image_store.CleanupPlan) -> str:
    """Lý do ghi trên file lưu trữ: lý do "gấp" nhất trong các ảnh bị xóa."""
    order = ("RETENTION", "QUOTA", "DISK_LOW")
    return max((item.reason for item in plan.items), key=order.index)


async def run_image_cleanup(now: datetime | None = None) -> dict[str, Any]:
    """
    Một lượt dọn ảnh: lập danh sách (quá hạn, vượt quota, ổ đĩa sắp đầy) → tạo file lưu trữ
    đối soát → chỉ khi lưu trữ thành công mới xóa ảnh.

    Không bao giờ chọn: ảnh của phiên chưa kết thúc (PARKED, PENDING_IN, TIME_UNCERTAIN,
    chưa có exit_time), ảnh đang chờ duyệt, ảnh mới hơn IMAGE_MIN_AGE_HOURS giờ.
    Lưu trữ lỗi ⇒ giữ nguyên ảnh, cảnh báo ARCHIVE_FAILED; ngoại lệ duy nhất là ổ đĩa còn dưới
    IMAGE_DISK_CRITICAL_MB: vẫn xóa để hệ thống không ngừng chạy, cảnh báo ARCHIVE_SKIPPED.
    """
    global image_cleanup_lock
    if image_cleanup_lock is None:
        image_cleanup_lock = asyncio.Lock()
    async with image_cleanup_lock:
        now = now or datetime.now(TZ_VN)
        cutoff = now - timedelta(days=IMAGE_RETENTION_DAYS) if IMAGE_RETENTION_DAYS > 0 else None
        protected = await db_manager.get_protected_image_urls(cutoff)
        protected |= pending_review_image_urls()
        plan = await asyncio.to_thread(
            image_store.plan_cleanup,
            IMAGES_DIR,
            protected,
            now.timestamp(),
            IMAGE_RETENTION_DAYS,
            IMAGE_MAX_TOTAL_MB * MB,
            IMAGE_MIN_AGE_HOURS * 3600,
            IMAGE_MIN_FREE_DISK_MB * MB,
        )
        drive_shared = same_drive(IMAGES_DIR, ARCHIVE_DIR) if ARCHIVE_DIR.exists() else None
        image_storage_status["archive_same_drive"] = drive_shared
        disk_low = (
            plan.disk_free_bytes is not None
            and plan.min_free_bytes > 0
            and plan.disk_free_bytes < plan.min_free_bytes
        )
        disk_critical = (
            plan.disk_free_bytes is not None and plan.disk_free_bytes < IMAGE_DISK_CRITICAL_MB * MB
        )
        # Lưu ảnh vào file lưu trữ cùng ổ khi ổ đang đầy thì xóa xong không được thêm chỗ:
        # khi đó file lưu trữ chỉ giữ mã băm của ảnh.
        include_images = ARCHIVE_INCLUDE_IMAGES and not (disk_low and drive_shared)
        archive_info = None
        if plan.items:
            sessions = await db_manager.get_sessions_by_image_urls([i.url for i in plan.items])
            try:
                record = await create_archive(
                    archive_reason_for(plan),
                    [(i.path, i.url, i.reason, i.mtime) for i in plan.items],
                    sessions,
                    include_images,
                    when=now,
                )
                archive_info = {"seq": record.seq, "file_name": record.file_name}
                if ARCHIVE_INCLUDE_IMAGES and not include_images:
                    await raise_storage_alert(
                        "ARCHIVE_NO_IMAGES",
                        "WARN",
                        f"O dia sap day va thu muc luu tru {ARCHIVE_DIR} cung o voi anh: file luu "
                        f"tru so {record.seq} chi giu ma bam cua anh. Hay dat ARCHIVE_DIR o o khac/USB.",
                    )
            except archive_store.ArchiveError as exc:
                logger.error("Khong tao duoc file luu tru: %s", exc)
                if not disk_critical:
                    await raise_storage_alert(
                        "ARCHIVE_FAILED",
                        "WARN",
                        f"Khong tao duoc file luu tru ({exc}). Chua xoa {len(plan.items)} anh; "
                        f"kiem tra thu muc {ARCHIVE_DIR} (USB da cam chua, con cho trong khong).",
                    )
                    summary = {
                        "deleted": 0,
                        "planned": len(plan.items),
                        "archive_error": str(exc),
                        "disk_free_mb": (
                            None if plan.disk_free_bytes is None
                            else round(plan.disk_free_bytes / MB, 1)
                        ),
                        "time": now.isoformat(),
                    }
                    image_storage_status["last_cleanup"] = summary
                    image_storage_status["disk_free_mb"] = summary["disk_free_mb"]
                    return summary
                await raise_storage_alert(
                    "ARCHIVE_SKIPPED",
                    "CRITICAL",
                    f"O dia con duoi {IMAGE_DISK_CRITICAL_MB} MB va khong tao duoc file luu tru "
                    f"({exc}): van xoa {len(plan.items)} anh cu nhat de he thong tiep tuc chay.",
                )

        report = await asyncio.to_thread(image_store.apply_cleanup, IMAGES_DIR, plan)
        summary = report.as_dict()
        summary["planned"] = len(plan.items)
        summary["archive"] = archive_info
        summary["purged_sessions"] = 0
        if report.deleted_urls:
            summary["purged_sessions"] = await db_manager.mark_images_purged(report.deleted_urls)
            await db_manager.log_event(
                "IMAGE_CLEANUP",
                "INFO",
                f"Don anh: xoa {summary['deleted']} file (qua han {summary['expired']}, "
                f"vuot quota {summary['quota']}, o day {summary['disk_low']}), "
                f"giai phong {summary['freed_mb']} MB, con {summary['remaining_files']} file "
                f"/ {summary['remaining_mb']} MB"
                + (f", luu tru so {archive_info['seq']}" if archive_info else ""),
            )
        if report.disk_still_low:
            await raise_storage_alert(
                "DISK_LOW",
                "CRITICAL",
                f"O dia chi con {summary['disk_free_mb']} MB trong (nguong {IMAGE_MIN_FREE_DISK_MB} MB) "
                "du da xoa het anh duoc phep xoa. Can giai phong o dia.",
            )
        elif plan.min_free_bytes > 0 and plan.disk_free_bytes is not None:
            clear_storage_alert("DISK_LOW")
        summary["time"] = now.isoformat()
        image_storage_status["last_cleanup"] = summary
        image_storage_status["disk_free_mb"] = summary["disk_free_mb"]
        return summary


async def image_retention_loop() -> None:
    """
    Lượt đầu chờ IMAGE_CLEANUP_START_DELAY_S. Sau đó cứ IMAGE_DISK_CHECK_INTERVAL_S đo dung
    lượng trống; dọn đầy đủ mỗi IMAGE_CLEANUP_INTERVAL_S hoặc ngay khi ổ đĩa dưới ngưỡng.
    """
    await asyncio.sleep(IMAGE_CLEANUP_START_DELAY_S)
    last_full = None
    while True:
        try:
            free = await asyncio.to_thread(image_store.disk_free_bytes, IMAGES_DIR)
            if free is not None:
                image_storage_status["disk_free_mb"] = round(free / MB, 1)
            low = IMAGE_MIN_FREE_DISK_MB > 0 and free is not None and free < IMAGE_MIN_FREE_DISK_MB * MB
            due = last_full is None or time.monotonic() - last_full >= IMAGE_CLEANUP_INTERVAL_S
            if due or low:
                await run_image_cleanup()
                last_full = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Loi don anh giao dich")
        await asyncio.sleep(IMAGE_DISK_CHECK_INTERVAL_S)


LCD_DENY_TEXT = {
    "PLATE_MISMATCH": "SAI BIEN SO",
    "CARD_DISABLED": "THE BI KHOA",
    "LOT_FULL": "BAI XE DA DAY",
    "SERVER_BUSY": "HE THONG BAN",
    "AI_ERROR": "LOI NHAN DIEN",
    "ALREADY_INSIDE": "XE DA TRONG BAI",
    "NO_SESSION": "KHONG CO PHIEN",
    "TIME_UNCERTAIN": "CAN DOI SOAT",
    "REVIEW_REJECTED": "NV TU CHOI",
    "REVIEW_TIMEOUT": "HET GIO DUYET",
}


def lcd_ascii(text: str | None) -> str:
    """LCD1602 chỉ hiển thị ASCII không dấu, tối đa 16 ký tự (AGENTS.md 3.9)."""
    cleaned = "".join(ch if 32 <= ord(ch) <= 126 else " " for ch in (text or ""))
    return cleaned[:16]


def lcd_lines_for(
    action: str, allow: bool, code: str, plate: str | None, fee: int
) -> tuple[str, str]:
    if allow and action == "CHECK_OUT":
        return lcd_ascii(f"PHI {fee:,}D".replace(",", ".")), lcd_ascii(plate or "TAM BIET!")
    if allow:
        return "XIN MOI VAO", lcd_ascii(plate or "")
    line1 = "CANH BAO!" if code == "PLATE_MISMATCH" else "TU CHOI"
    return line1, lcd_ascii(LCD_DENY_TEXT.get(code, code))


async def send_verify_result(
    transaction_id: str,
    gate: str,
    allow: bool,
    code: str,
    reason: str,
    plate: str | None = None,
    fee: int = 0,
    uid: str | None = None,
    broadcast_dashboard: bool = True,
    action: str | None = None,
) -> dict[str, Any]:
    act = action or ("CHECK_IN" if gate == "ENTRY" else "CHECK_OUT")
    line1, line2 = lcd_lines_for(act, allow, code, plate, fee)
    result = {
        "v": 1,
        "type": "VERIFY_RESULT",
        "transaction_id": transaction_id,
        "action": act,
        "allow": allow,
        "code": code,
        "reason": reason,
        "plate": plate,
        "uid": uid,
        "lcd": [line1, line2],
    }
    if act == "CHECK_OUT":
        result["fee"] = fee
    rfid_result_cache[transaction_id] = result
    rfid_result_cache.move_to_end(transaction_id)
    while len(rfid_result_cache) > 512:
        rfid_result_cache.popitem(last=False)
    sent = await ws_manager.send_to_device(result)
    if allow and sent:
        track_gate_open_ack(transaction_id, gate, act)
    if broadcast_dashboard:
        await ws_manager.broadcast_to_dashboard(
            {**result, "type": "DECISION", "gate": gate, "timestamp": get_now_iso()}
        )
    return result


GATE_OPEN_OK_STATES = {"OPEN", "WAIT_PASS", "CLOSE"}
gate_ack_tasks: dict[str, asyncio.Task] = {}


async def watch_gate_open_ack(transaction_id: str, gate: str, action: str) -> None:
    """Backend đã cho phép nhưng board không báo mở cổng: ghi nhật ký và cảnh báo dashboard."""
    started = time.monotonic()
    try:
        await asyncio.sleep(GATE_OPEN_ACK_TIMEOUT_S)
        seen = ws_manager.gate_states_since(gate, started)
        if GATE_OPEN_OK_STATES & set(seen):
            return
        detail = ",".join(seen) if seen else "khong co GATE_STATE"
        message = (
            f"Board khong mo cong {gate} sau lenh cho phep {action} "
            f"(tx={transaction_id}, trang thai board: {detail})"
        )
        logger.error("GATE_NO_RESPONSE %s", message)
        await db_manager.log_event("GATE_NO_RESPONSE", "CRITICAL", message)
        await ws_manager.broadcast_to_dashboard(
            {
                "v": 1,
                "type": "GATE_NO_RESPONSE",
                "transaction_id": transaction_id,
                "gate": gate,
                "action": action,
                "board_states": seen,
                "reason": "Board khong thuc thi lenh mo cong",
                "timestamp": get_now_iso(),
            }
        )
    finally:
        gate_ack_tasks.pop(transaction_id, None)


def track_gate_open_ack(transaction_id: str, gate: str, action: str) -> None:
    if transaction_id in gate_ack_tasks:
        return
    gate_ack_tasks[transaction_id] = asyncio.create_task(
        watch_gate_open_ack(transaction_id, gate, action)
    )


async def expire_rfid_enrollment(request_id: str, websocket: WebSocket) -> None:
    """Hủy chế độ lấy UID nếu người dùng không quét thẻ trong thời gian cho phép."""
    global pending_rfid_enrollment, rfid_enrollment_task
    try:
        await asyncio.sleep(RFID_ENROLL_TIMEOUT_S)
        current = pending_rfid_enrollment
        if (
            current
            and current["request_id"] == request_id
            and current["websocket"] is websocket
        ):
            pending_rfid_enrollment = None
            try:
                await websocket.send_json(
                    {
                        "v": 1,
                        "type": "RFID_ENROLL_STATUS",
                        "request_id": request_id,
                        "status": "TIMEOUT",
                        "timeout_s": RFID_ENROLL_TIMEOUT_S,
                    }
                )
            except Exception:  # noqa: BLE001 - Dashboard có thể đã đóng socket
                logger.debug(
                    "Dashboard da ngat khi RFID enroll timeout request=%s", request_id
                )
    except asyncio.CancelledError:
        return
    finally:
        if rfid_enrollment_task is asyncio.current_task():
            rfid_enrollment_task = None


async def start_rfid_enrollment(websocket: WebSocket, request_id: str) -> None:
    """Bật cửa sổ ngắn để lần quét RC522 kế tiếp chỉ dùng lấy UID đăng ký."""
    global pending_rfid_enrollment, rfid_enrollment_task
    previous = pending_rfid_enrollment
    if rfid_enrollment_task:
        rfid_enrollment_task.cancel()
        rfid_enrollment_task = None
    if previous:
        try:
            await previous["websocket"].send_json(
                {
                    "v": 1,
                    "type": "RFID_ENROLL_STATUS",
                    "request_id": previous["request_id"],
                    "status": "REPLACED",
                    "timeout_s": RFID_ENROLL_TIMEOUT_S,
                }
            )
        except Exception:  # noqa: BLE001 - Dashboard cũ có thể đã đóng socket
            logger.debug("Khong bao duoc REPLACED cho Dashboard cu")
    pending_rfid_enrollment = {
        "request_id": request_id,
        "websocket": websocket,
        "expires_at": time.monotonic() + RFID_ENROLL_TIMEOUT_S,
    }
    rfid_enrollment_task = asyncio.create_task(
        expire_rfid_enrollment(request_id, websocket)
    )
    await websocket.send_json(
        {
            "v": 1,
            "type": "RFID_ENROLL_STATUS",
            "request_id": request_id,
            "status": "ACTIVE",
            "timeout_s": RFID_ENROLL_TIMEOUT_S,
        }
    )


async def cancel_rfid_enrollment(
    websocket: WebSocket, request_id: str | None = None, notify: bool = True
) -> None:
    """Hủy phiên lấy UID thuộc đúng Dashboard; không ảnh hưởng phiên của tab khác."""
    global pending_rfid_enrollment, rfid_enrollment_task
    current = pending_rfid_enrollment
    if not current or current["websocket"] is not websocket:
        return
    if request_id is not None and current["request_id"] != request_id:
        return
    pending_rfid_enrollment = None
    if rfid_enrollment_task:
        rfid_enrollment_task.cancel()
        rfid_enrollment_task = None
    if notify:
        await websocket.send_json(
            {
                "v": 1,
                "type": "RFID_ENROLL_STATUS",
                "request_id": current["request_id"],
                "status": "CANCELED",
                "timeout_s": RFID_ENROLL_TIMEOUT_S,
            }
        )


async def capture_rfid_enrollment(event: RfidEvent) -> bool:
    """Lấy UID cho form đăng ký và chặn tuyệt đối lần quét này khỏi luồng mở cổng."""
    global pending_rfid_enrollment, rfid_enrollment_task
    current = pending_rfid_enrollment
    if not current:
        return False
    if time.monotonic() > current["expires_at"]:
        await cancel_rfid_enrollment(
            current["websocket"], current["request_id"], notify=False
        )
        return False

    pending_rfid_enrollment = None
    if rfid_enrollment_task:
        rfid_enrollment_task.cancel()
        rfid_enrollment_task = None

    vehicle = await db_manager.get_vehicle_by_uid(event.uid)
    already_registered = vehicle is not None
    await send_verify_result(
        event.transaction_id,
        event.gate,
        False,
        "ENROLL_CAPTURED",
        "DA DOC UID DANG KY",
        uid=event.uid,
        broadcast_dashboard=False,
    )
    try:
        await current["websocket"].send_json(
            {
                "v": 1,
                "type": "RFID_ENROLL_CAPTURED",
                "request_id": current["request_id"],
                "uid": event.uid,
                "gate": event.gate,
                "already_registered": already_registered,
            }
        )
    except Exception:  # noqa: BLE001 - lỗi gửi Dashboard không chặn ghi nhật ký
        logger.warning(
            "Khong gui duoc UID enroll toi Dashboard request=%s", current["request_id"]
        )
    await db_manager.log_event(
        "RFID_ENROLL_CAPTURED",
        "INFO",
        f"Lay UID dang ky: gate={event.gate}, uid={event.uid}, existed={already_registered}",
    )
    return True


async def expire_review(transaction_id: str) -> None:
    try:
        await asyncio.sleep(TIMEOUT_REVIEW_S)
        review = pending_reviews.pop(transaction_id, None)
        if review:
            await send_verify_result(
                transaction_id,
                review["gate"],
                False,
                "REVIEW_TIMEOUT",
                "Qua thoi gian duyet",
                action=review["action"],
            )
            await db_manager.log_event(
                "REVIEW_TIMEOUT", "WARN", f"Het han review: {transaction_id}"
            )
    finally:
        review_tasks.pop(transaction_id, None)


async def broadcast_plate_in_use_alert(
    transaction_id: str, uid: str, plate: str | None, image_url: str | None
) -> None:
    """
    Cảnh báo MISMATCH khi thẻ quét CHECK_IN mang biển đang thuộc phiên của thẻ KHÁC
    (vd thẻ A đưa xe B vào, thẻ C quét để lấy xe B ra). Bên "vào" là phiên đang đỗ.
    """
    _, conflict = await db_manager.find_plate_conflict(plate, uid)
    conflict = conflict or {}
    logger.critical(
        "===> [CANH BAO AN NINH BIEN DANG TRONG BAI] The quet=%s | Bien=%s | The cua phien=%s",
        uid,
        plate,
        conflict.get("uid"),
    )
    await ws_manager.broadcast_to_dashboard(
        {
            "v": 1,
            "type": "MISMATCH",
            "kind": "PLATE_IN_USE",
            "transaction_id": transaction_id,
            "uid": uid,
            "owner_uid": conflict.get("uid"),
            "entry_plate": conflict.get("entry_plate") or "KHONG XAC DINH",
            "exit_plate": plate,
            "entry_image": conflict.get("entry_image"),
            "exit_image": image_url,
            "timestamp": get_now_iso(),
        }
    )


async def create_review(
    event: RfidEvent,
    ai_result: dict[str, Any],
    context: dict[str, Any],
    action: str,
    review_reason: str | None = None,
) -> None:
    review_public = {
        "v": 1,
        "type": "REVIEW_REQUIRED",
        "transaction_id": event.transaction_id,
        "gate": event.gate,
        "plate": ai_result.get("plate"),
        "action": action,
        "confidence": ai_result.get("confidence", 0.0),
        "reason": review_reason or ai_result.get("status", "AI_ERROR"),
        "entry_plate": context.get("entry_plate"),
        "entry_time": context.get("entry_time"),
        "conflict_uid": context.get("conflict_uid"),
        # Biển đăng ký của thẻ (CHECK_IN): context là bản ghi Vehicle từ precheck_entry.
        "registered_plate": context.get("registered_plate")
        or (context.get("license_plate") if action == "CHECK_IN" else None),
        "needs_entry_time": action == "CHECK_OUT" and not context.get("entry_time"),
        "frame_url": ai_result.get("frame_url"),
        "crop_url": ai_result.get("crop_url"),
        "timestamp": get_now_iso(),
        "timeout_s": TIMEOUT_REVIEW_S,
        "remaining_s": TIMEOUT_REVIEW_S,
    }
    pending_reviews[event.transaction_id] = {
        "gate": event.gate,
        "action": action,
        "uid": event.uid,
        "detected_plate": ai_result.get("plate"),
        "image_path": ai_result.get("crop_url") or ai_result.get("frame_url"),
        "context": context,
        "public": review_public,
        "created_monotonic": time.monotonic(),
    }
    old_task = review_tasks.pop(event.transaction_id, None)
    if old_task:
        old_task.cancel()
    review_tasks[event.transaction_id] = asyncio.create_task(
        expire_review(event.transaction_id)
    )
    review_device_msg = {
        "v": 1,
        "type": "REVIEW_PENDING",
        "transaction_id": event.transaction_id,
        "timeout_s": TIMEOUT_REVIEW_S,
    }
    rfid_result_cache[event.transaction_id] = review_device_msg
    if len(rfid_result_cache) > 512:
        rfid_result_cache.popitem(last=False)
    await ws_manager.send_to_device(review_device_msg)
    await ws_manager.broadcast_to_dashboard(review_public)
    await db_manager.log_event(
        "REVIEW_PENDING",
        "WARN",
        f"Cho duyet: {event.transaction_id} ({review_public['reason']})",
    )


def public_pending_reviews() -> list[dict[str, Any]]:
    """Danh sách review gửi Dashboard, kèm số giây còn lại tính theo đồng hồ Backend."""
    now = time.monotonic()
    result = []
    for review in pending_reviews.values():
        elapsed = now - review.get("created_monotonic", now)
        remaining = max(0, round(TIMEOUT_REVIEW_S - elapsed))
        result.append({**review["public"], "remaining_s": remaining})
    return result


async def resolve_review(
    transaction_id: str,
    approve: bool,
    plate_override: str | None,
    entry_time_override: str | None = None,
) -> dict[str, Any]:
    review = pending_reviews.get(transaction_id)
    if not review:
        raise HTTPException(
            status_code=404, detail="Review transaction not found or expired"
        )
    gate, context = review["gate"], review["context"]
    action = review["action"]
    if approve and not normalize_plate(plate_override):
        raise HTTPException(status_code=422, detail="Can xac nhan bien so thuc te")
    if (
        approve
        and action == "CHECK_OUT"
        and not context.get("entry_time")
        and not entry_time_override
    ):
        raise HTTPException(
            status_code=422, detail="Phien vao offline: can nhap gio vao"
        )
    review = pending_reviews.pop(transaction_id, None)
    if not review:
        raise HTTPException(
            status_code=404, detail="Review transaction not found or expired"
        )
    task = review_tasks.pop(transaction_id, None)
    if task:
        task.cancel()
    uid_lock = rfid_uid_locks[int(review["uid"], 16) % len(rfid_uid_locks)]
    async with uid_lock:
        if not approve:
            result = await send_verify_result(
                transaction_id,
                gate,
                False,
                "REVIEW_REJECTED",
                "Nhan vien tu choi",
                action=action,
            )
            await db_manager.log_event(
                "REVIEW_REJECTED", "WARN", f"Tu choi: {transaction_id}"
            )
            return result
        if action == "CHECK_IN":
            # Nhân viên đã đối chiếu ảnh nên bỏ qua "gần trùng" và biển đăng ký;
            # trùng CHÍNH XÁC xe đang trong bãi của thẻ khác vẫn chặn.
            allow, code, reason, plate, _ = await db_manager.check_in_vehicle(
                review["uid"],
                plate_override,
                review["image_path"],
                transaction_id,
                verified=False,
                allow_near_plate_conflict=True,
                skip_registered_plate_check=True,
            )
            if code == "PLATE_MISMATCH":
                await broadcast_plate_in_use_alert(
                    transaction_id, review["uid"], plate_override, review["image_path"]
                )
            result = await send_verify_result(
                transaction_id, gate, allow, code, reason, plate, action=action
            )
            registered_plate = context.get("license_plate")
            if (
                allow
                and registered_plate
                and compare_plates(registered_plate, plate_override) != PLATE_EXACT
            ):
                await db_manager.log_event(
                    "REVIEW_OVERRIDE",
                    "WARN",
                    f"Nhan vien duyet vao xe khac bien dang ky: UID={review['uid']}, Dang ky={registered_plate}, Vao duyet={plate_override}",
                )
        else:
            entry_plate = context.get("entry_plate")
            # Nhân viên đã tự đối chiếu: bỏ qua kiểm tra mismatch nhưng ghi lại cả hai biển.
            allow, code, reason, fee, session = await db_manager.check_out_vehicle(
                review["uid"],
                plate_override,
                review["image_path"],
                verified=False,
                transaction_id=transaction_id,
                skip_plate_check=True,
                entry_time_override=entry_time_override,
            )
            plate = session.get("exit_plate") if session else plate_override
            result = await send_verify_result(
                transaction_id, gate, allow, code, reason, plate, fee, action=action
            )
            if (
                allow
                and entry_plate
                and compare_plates(entry_plate, plate_override) != PLATE_EXACT
            ):
                await db_manager.log_event(
                    "REVIEW_OVERRIDE",
                    "WARN",
                    f"Nhan vien duyet ra du bien khac: UID={review['uid']}, Vao={entry_plate}, Ra duyet={plate_override}",
                )
        await db_manager.log_event(
            "REVIEW_APPROVED", "INFO", f"Da duyet: {transaction_id}"
        )
        return result


def current_ai_status() -> dict[str, Any]:
    cameras = camera_service.get_status()
    ai_ready = AI_ENABLED and plate_detector.is_loaded
    ws_manager.update_ai_status(ai_ready, cameras["entry"], cameras["exit"])
    return {
        "ai": ai_ready,
        "cameras": cameras,
        "plate_detector_last_confidence": round(
            plate_detector.last_candidate_confidence, 4
        ),
        "plate_ocr_fallback_enabled": PLATE_OCR_FALLBACK_ENABLED,
    }


def resize_full_frame_for_ocr(frame):
    """Thu nhỏ toàn khung hình về kích thước chuẩn để chạy OCR fallback không gọi lại YOLO."""
    if frame is None or frame.size == 0:
        return None, None
    height, width = frame.shape[:2]
    target_width = min(width, max(160, PLATE_OCR_FALLBACK_WIDTH))
    if target_width < width:
        target_height = max(1, round(height * target_width / width))
        fallback_crop = cv2.resize(
            frame, (target_width, target_height), interpolation=cv2.INTER_AREA
        )
    else:
        fallback_crop = frame.copy()
    return fallback_crop, [0, 0, width, height]


def prepare_plate_crop(frame, allow_fallback: bool = True):
    """Ưu tiên YOLO; nếu model bỏ sót và allow_fallback thì OCR toàn khung ở kích thước giảm."""
    crop, bbox, detection_confidence = plate_detector.detect_and_crop(frame)
    if crop is not None and crop.size > 0 and bbox is not None:
        return crop, bbox, detection_confidence, "YOLO"

    if (
        not allow_fallback
        or not PLATE_OCR_FALLBACK_ENABLED
        or frame is None
        or frame.size == 0
    ):
        return None, None, 0.0, "NONE"

    fallback_crop, fallback_bbox = resize_full_frame_for_ocr(frame)
    # Không cộng điểm confidence từ detector khi YOLO đã không đạt ngưỡng.
    return fallback_crop, fallback_bbox, 0.0, "FULL_FRAME_OCR"


def plate_crop_from_ocr(
    frame, ocr_input, input_bbox, source: str, result: dict[str, Any]
):
    """Đổi bbox OCR về tọa độ frame gốc, trả crop cùng frame (chỉ trong RAM)."""
    if frame is None or ocr_input is None or input_bbox is None:
        return None, None, "NONE"
    h, w = frame.shape[:2]
    x0, y0, x_end, y_end = input_bbox
    refined = result.pop("_refined_bbox", None)
    result.pop("_refined_crop", None)
    if refined is not None and len(refined) == 4:
        input_h, input_w = ocr_input.shape[:2]
        sx = (x_end - x0) / input_w
        sy = (y_end - y0) / input_h
        bbox = [
            int(x0 + refined[0] * sx),
            int(y0 + refined[1] * sy),
            int(x0 + refined[2] * sx + 0.999),
            int(y0 + refined[3] * sy + 0.999),
        ]
        kind = "YOLO_OCR_REFINED" if source == "YOLO" else "OCR_TEXT_FALLBACK"
    elif source == "YOLO":
        bbox = list(input_bbox)
        kind = "YOLO_DETECTOR"
    else:
        return None, None, "NONE"
    x1, y1, x2, y2 = bbox
    x1, y1, x2, y2 = max(0, x1), max(0, y1), min(w, x2), min(h, y2)
    if x2 <= x1 or y2 <= y1:
        return None, None, "NONE"
    return frame[y1:y2, x1:x2].copy(), [x1, y1, x2, y2], kind


async def recognize_event(event: RfidEvent, gate: str | None = None) -> dict[str, Any]:
    """OCR theo yêu cầu khi RFID quét. Kiểm tra online/generation trước và sau OCR."""
    effective_gate = gate or event.gate
    cameras = camera_service.get_status()
    camera_ready = cameras["entry" if effective_gate == "ENTRY" else "exit"]
    if not AI_ENABLED or not plate_detector.is_loaded or not camera_ready:
        return {
            "plate": None,
            "confidence": 0.0,
            "status": "AI_ERROR",
            "frame_url": None,
            "crop_url": None,
        }

    # Lấy frame và kiểm tra generation/online TRƯỚC OCR
    frame, _captured_at, generation, is_online, _identity = (
        camera_service.get_latest_frame_snapshot(effective_gate)
    )
    if frame is None or frame.size == 0 or not is_online:
        return {
            "plate": None,
            "confidence": 0.0,
            "status": "AI_ERROR",
            "frame_url": None,
            "crop_url": None,
        }

    # 1. Quét nhanh bằng YOLO (chạy trong worker thread để không block event loop)
    crop, bbox, conf = await asyncio.to_thread(plate_detector.detect_and_crop, frame)
    if crop is not None and crop.size > 0 and bbox is not None:
        result = await asyncio.to_thread(
            ocr_service.recognize_plate,
            frame,
            crop,
            f"{event.transaction_id}_on_demand",
            effective_gate,
            conf,
            False,
            True,
        )

        # Kiểm tra lại online/generation SAU OCR (await có thể làm hết hiệu lực)
        _, _, gen_now, online_now, _ = camera_service.get_latest_frame_snapshot(
            effective_gate
        )
        if not online_now or gen_now != generation:
            logger.warning(
                f"[{effective_gate}] OCR on-demand hoàn thành nhưng camera đã thay đổi (gen {generation} -> {gen_now}, online {is_online} -> {online_now})"
            )
            return {
                "plate": None,
                "confidence": 0.0,
                "status": "AI_ERROR",
                "frame_url": None,
                "crop_url": None,
            }

        if result.get("plate"):
            refined_crop = result.get("_refined_crop")
            final_crop = (
                refined_crop
                if (refined_crop is not None and refined_crop.size > 0)
                else crop
            )

            # Kiểm tra lại trước await lưu ảnh
            _, _, gen_before_save, online_before_save, _ = (
                camera_service.get_latest_frame_snapshot(effective_gate)
            )
            if not online_before_save or gen_before_save != generation:
                logger.warning(f"[{effective_gate}] Camera thay đổi trước khi lưu ảnh")
                return {
                    "plate": None,
                    "confidence": 0.0,
                    "status": "AI_ERROR",
                    "frame_url": None,
                    "crop_url": None,
                }

            frame_url, crop_url = await persist_transaction_images(
                event.transaction_id, frame, final_crop
            )

            # Kiểm tra lại SAU await lưu ảnh
            _, _, gen_after_save, online_after_save, _ = (
                camera_service.get_latest_frame_snapshot(effective_gate)
            )
            if not online_after_save or gen_after_save != generation:
                logger.warning(f"[{effective_gate}] Camera thay đổi sau khi lưu ảnh")
                return {
                    "plate": None,
                    "confidence": 0.0,
                    "status": "AI_ERROR",
                    "frame_url": None,
                    "crop_url": None,
                }

            return {
                "gate": effective_gate,
                "plate": result["plate"],
                "confidence": float(result.get("confidence", conf) or 0.0),
                "status": live_status_for(float(result.get("confidence", conf) or 0.0)),
                "frame_url": frame_url,
                "crop_url": crop_url,
                "source": "ON_DEMAND_YOLO",
                "bbox": bbox,
            }

    # 2. Thử fallback nếu bật (chỉ resize toàn khung, không chạy lại YOLO trên cùng frame)
    if PLATE_OCR_FALLBACK_ENABLED:
        fallback_crop, fallback_bbox = await asyncio.to_thread(
            resize_full_frame_for_ocr, frame
        )
        if fallback_crop is not None:
            result = await asyncio.to_thread(
                ocr_service.recognize_plate,
                frame,
                fallback_crop,
                f"{event.transaction_id}_fb",
                effective_gate,
                0.0,
                False,
                False,
            )

            # Kiểm tra lại sau OCR fallback
            _, _, gen_now, online_now, _ = camera_service.get_latest_frame_snapshot(
                effective_gate
            )
            if not online_now or gen_now != generation:
                logger.warning(
                    f"[{effective_gate}] OCR fallback hoàn thành nhưng camera đã thay đổi"
                )
                return {
                    "plate": None,
                    "confidence": 0.0,
                    "status": "AI_ERROR",
                    "frame_url": None,
                    "crop_url": None,
                }

            if result.get("plate"):
                refined_crop = result.get("_refined_crop")
                final_crop = (
                    refined_crop
                    if (refined_crop is not None and refined_crop.size > 0)
                    else fallback_crop
                )

                # Kiểm tra trước và sau lưu ảnh
                _, _, gen_before_save, online_before_save, _ = (
                    camera_service.get_latest_frame_snapshot(effective_gate)
                )
                if not online_before_save or gen_before_save != generation:
                    return {
                        "plate": None,
                        "confidence": 0.0,
                        "status": "AI_ERROR",
                        "frame_url": None,
                        "crop_url": None,
                    }

                frame_url, crop_url = await persist_transaction_images(
                    event.transaction_id, frame, final_crop
                )

                _, _, gen_after_save, online_after_save, _ = (
                    camera_service.get_latest_frame_snapshot(effective_gate)
                )
                if not online_after_save or gen_after_save != generation:
                    return {
                        "plate": None,
                        "confidence": 0.0,
                        "status": "AI_ERROR",
                        "frame_url": None,
                        "crop_url": None,
                    }

                return {
                    "gate": effective_gate,
                    "plate": result["plate"],
                    "confidence": float(result.get("confidence") or 0.0),
                    "status": live_status_for(float(result.get("confidence") or 0.0)),
                    "frame_url": frame_url,
                    "crop_url": crop_url,
                    "source": "ON_DEMAND_FALLBACK",
                    "bbox": fallback_bbox,
                }

    # Không nhận diện được biển: lưu ảnh toàn cảnh làm bằng chứng (kiểm tra trước lưu)
    _, _, gen_before_save, online_before_save, _ = (
        camera_service.get_latest_frame_snapshot(effective_gate)
    )
    if not online_before_save or gen_before_save != generation:
        return {
            "plate": None,
            "confidence": 0.0,
            "status": "AI_ERROR",
            "frame_url": None,
            "crop_url": None,
        }

    frame_url, _ = await persist_transaction_images(event.transaction_id, frame, None)
    return {
        "gate": effective_gate,
        "plate": None,
        "confidence": 0.0,
        "status": "AI_ERROR",
        "frame_url": frame_url,
        "crop_url": None,
        "source": "NONE",
    }


async def process_rfid_event(event: RfidEvent) -> None:
    started_at = time.monotonic()
    logger.info(f"===> [RFID QUET THE] Cong: {event.gate} | Ma the UID: {event.uid}")
    await db_manager.log_event(
        "RFID_EVENT",
        "INFO",
        f"Nhan RFID: gate={event.gate}, uid={event.uid}, tx={event.transaction_id}",
    )
    gate = event.gate
    primary_gate = gate

    # 1. Nhận diện biển số cực nhanh qua Live ANPR (0ms) hoặc On-Demand (<100ms)
    ai_started_at = time.monotonic()
    ai_result = await take_prescan_result(event, primary_gate)
    if ai_result is None or not ai_result.get("plate"):
        logger.info(f"===> [ON-DEMAND AI] Chup nhanh camera {primary_gate}...")
        ai_result = await recognize_event(event, gate=primary_gate)

    if ai_result is None:
        ai_result = {
            "plate": None,
            "confidence": 0.0,
            "status": "AI_ERROR",
            "crop_url": None,
            "frame_url": None,
        }

    ai_elapsed_ms = round((time.monotonic() - ai_started_at) * 1000)
    ai_plate = ai_result.get("plate")
    ai_status = ai_result.get("status")

    await ws_manager.broadcast_to_dashboard(
        {
            "v": 1,
            "type": "AI_RESULT",
            "transaction_id": event.transaction_id,
            "gate": gate,
            **ai_result,
            "timestamp": get_now_iso(),
        }
    )

    # 2. Xác định nghiệp vụ Vào/Ra chặt chẽ theo UID thẻ
    # Phiên vào hủy vì PASS_TIMEOUT mà thẻ quẹt ở đầu đọc đối diện: khôi phục để ra trên cùng một giao dịch.
    if await db_manager.recover_timed_out_entry(event.uid, gate):
        await broadcast_sessions_changed("ENTRY_RECOVERED")
    (
        has_active_session,
        precheck_code,
        precheck_reason,
        session_context,
    ) = await db_manager.precheck_exit(event.uid)
    if precheck_code in ("CARD_DISABLED", "SERVER_BUSY"):
        # SERVER_BUSY: UID còn một giao dịch đang chờ xe qua cổng (PASS_EVENT chưa về).
        await send_verify_result(
            event.transaction_id,
            gate,
            False,
            precheck_code,
            precheck_reason,
            uid=event.uid,
            action="CHECK_OUT",
        )
        return

    is_parked = has_active_session and (session_context is not None)
    if is_parked:
        action = "CHECK_OUT"
        valid, code, reason, context = (
            True,
            "OK",
            "Hop le cho xe ra theo UID",
            session_context,
        )
    else:
        action = "CHECK_IN"
        valid, code, reason, context = await db_manager.precheck_entry(event.uid)

    logger.info(
        f"===> [LUONG PHUC VU] The UID={event.uid} quet tai {gate} -> Nghiep vu: {action} (Hop le={valid}, Code={code})"
    )

    if not valid:
        logger.warning(
            f"===> [TU CHOI THE] UID: {event.uid} | Ly do: {code} ({reason})"
        )
        await db_manager.log_event(
            "RFID_DENIED",
            "WARN",
            f"Tu choi RFID: gate={gate}, uid={event.uid}, code={code}",
        )
        await send_verify_result(
            event.transaction_id,
            gate,
            False,
            code,
            reason,
            uid=event.uid,
            action=action,
        )
        return

    # 3. QUYẾT ĐỊNH BẢO MẬT ĐỐI CHIẾU BIỂN SỐ VÀO/RA
    best_image_url = ai_result.get("crop_url") or ai_result.get("frame_url")

    if action == "CHECK_IN":
        # Luồng VÀO: bắt buộc status == OK, nếu không thì REVIEW (AGENTS.md mục 5).
        if ai_plate and ai_status == "OK":
            allow, code, reason, plate, _ = await db_manager.check_in_vehicle(
                event.uid, ai_plate, best_image_url, event.transaction_id
            )
            if code == "REVIEW_PENDING":
                _, conflict = await db_manager.find_plate_conflict(ai_plate, event.uid)
                if conflict:
                    # Biển gần trùng xe đang trong bãi của thẻ khác: nhân viên đối chiếu.
                    await create_review(
                        event,
                        ai_result,
                        {
                            **(context or {}),
                            "entry_plate": conflict.get("entry_plate"),
                            "entry_time": conflict.get("entry_time"),
                            "conflict_uid": conflict.get("uid"),
                        },
                        action,
                        "PLATE_IN_USE_NEAR",
                    )
                else:
                    # Thẻ đã đăng ký nhưng xe khác biển đăng ký (vd xe mượn): nhân viên quyết định.
                    logger.warning(
                        "===> [CHO DUYET VAO] The UID=%s dang ky bien %s nhung AI doc %s -> REVIEW_PENDING",
                        event.uid,
                        plate,
                        ai_plate,
                    )
                    await create_review(
                        event,
                        ai_result,
                        {**(context or {}), "registered_plate": plate},
                        action,
                        "REGISTERED_PLATE_MISMATCH",
                    )
            else:
                if code == "PLATE_MISMATCH":
                    await broadcast_plate_in_use_alert(
                        event.transaction_id, event.uid, ai_plate, best_image_url
                    )
                await send_verify_result(
                    event.transaction_id,
                    gate,
                    allow,
                    code,
                    reason,
                    plate,
                    uid=event.uid,
                    action=action,
                )
        else:
            logger.warning(
                "===> [CHO DUYET VAO] AI chua doc duoc bien so cho UID: %s -> Gui REVIEW_PENDING",
                event.uid,
            )
            await create_review(
                event, ai_result, context or {}, action, ai_status or "AI_ERROR"
            )
    else:  # action == "CHECK_OUT"
        session = context or {}
        entry_plate = session.get("entry_plate")
        session_uid = session.get("uid", event.uid)

        if not entry_plate:
            # Phiên vào offline không có biển để đối chiếu -> nhân viên duyệt.
            logger.warning(
                "===> [CHO DUYET RA] Phien cua UID=%s khong co bien vao -> REVIEW_PENDING",
                event.uid,
            )
            await create_review(event, ai_result, session, action, "NO_ENTRY_PLATE")
        elif not ai_plate or ai_status != "OK":
            # AI lỗi / confidence thấp / chưa đủ bằng chứng: TUYỆT ĐỐI KHÔNG TỰ CHO RA.
            logger.warning(
                "===> [CANH BAO XE RA THIEU BIEN SO] UID=%s co phien vao %s nhung AI status=%s -> REVIEW_PENDING",
                event.uid,
                entry_plate,
                ai_status,
            )
            await create_review(
                event, ai_result, session, action, ai_status or "AI_ERROR"
            )
        else:
            verdict = compare_plates(entry_plate, ai_plate)
            if verdict == PLATE_EXACT:
                (
                    allow,
                    code,
                    reason,
                    fee,
                    updated_session,
                ) = await db_manager.check_out_vehicle(
                    session_uid,
                    ai_plate,
                    best_image_url,
                    transaction_id=event.transaction_id,
                )
                if not allow and code == "REVIEW_PENDING":
                    await create_review(
                        event, ai_result, session, action, "PLATE_NEAR_MATCH"
                    )
                else:
                    plate = (
                        updated_session.get("exit_plate")
                        if updated_session
                        else ai_plate
                    )
                    await send_verify_result(
                        event.transaction_id,
                        gate,
                        allow,
                        code,
                        reason,
                        plate,
                        fee,
                        uid=event.uid,
                        action=action,
                    )
            elif verdict == PLATE_NEAR:
                # Lệch đúng 1 ký tự nhầm quang học (vd 8<->B): không tự quyết, nhân viên đối chiếu.
                logger.warning(
                    "===> [BIEN SO GAN KHOP] UID=%s Vao=%s Ra=%s -> REVIEW_PENDING",
                    event.uid,
                    entry_plate,
                    ai_plate,
                )
                await create_review(
                    event, ai_result, session, action, "PLATE_NEAR_MATCH"
                )
            else:
                # BIỂN SỐ RA KHÁC BIỂN SỐ VÀO -> CẢNH BÁO MISMATCH, GIỮ NGUYÊN SESSION
                logger.critical(
                    "===> [CANH BAO AN NINH MISMATCH] The UID=%s | Vao=%s | Ra=%s",
                    event.uid,
                    entry_plate,
                    ai_plate,
                )
                await ws_manager.broadcast_to_dashboard(
                    {
                        "v": 1,
                        "type": "MISMATCH",
                        "transaction_id": event.transaction_id,
                        "uid": event.uid,
                        "entry_plate": entry_plate or "KHONG XAC DINH",
                        "exit_plate": ai_plate,
                        "entry_image": session.get("entry_image"),
                        "exit_image": best_image_url,
                        "timestamp": get_now_iso(),
                    }
                )
                await db_manager.log_event(
                    "PLATE_MISMATCH",
                    "CRITICAL",
                    f"Bien so ra khong khop! UID={event.uid}, Vao={entry_plate}, Ra={ai_plate}",
                )
                await send_verify_result(
                    event.transaction_id,
                    gate,
                    False,
                    "PLATE_MISMATCH",
                    f"Bien so ra ({ai_plate}) khong khop bien vao ({entry_plate})",
                    ai_plate,
                    uid=event.uid,
                    action=action,
                )
                return

    logger.info(
        "RFID_TIMING tx=%s gate=%s action=%s source=%s ai_ms=%d total_ms=%d",
        event.transaction_id,
        gate,
        action,
        ai_result.get("source", "ON_DEMAND"),
        ai_elapsed_ms,
        round((time.monotonic() - started_at) * 1000),
    )


async def process_rfid_event_safely(event: RfidEvent) -> None:
    """Giới hạn AI đồng thời, tuần tự hóa cùng cổng và giữ WebSocket nhận tin."""
    limit_acquired = False
    gate_acquired = False
    uid_acquired = False
    uid_lock = rfid_uid_locks[int(event.uid, 16) % len(rfid_uid_locks)]
    try:
        queued_at = time.monotonic()
        try:
            await asyncio.wait_for(
                rfid_gate_locks[event.gate].acquire(), timeout=RFID_MAX_QUEUE_WAIT_S
            )
            gate_acquired = True
            remaining = max(
                0.001, RFID_MAX_QUEUE_WAIT_S - (time.monotonic() - queued_at)
            )
            await asyncio.wait_for(rfid_processing_limit.acquire(), timeout=remaining)
            limit_acquired = True
            remaining = max(
                0.001, RFID_MAX_QUEUE_WAIT_S - (time.monotonic() - queued_at)
            )
            await asyncio.wait_for(uid_lock.acquire(), timeout=remaining)
            uid_acquired = True
        except TimeoutError:
            logger.warning(
                "RFID_QUEUE_TIMEOUT tx=%s gate=%s", event.transaction_id, event.gate
            )
            await send_verify_result(
                event.transaction_id,
                event.gate,
                False,
                "SERVER_BUSY",
                "He thong dang ban",
                uid=event.uid,
            )
            return
        logger.info(
            "RFID_QUEUE tx=%s gate=%s wait_ms=%d pending=%d",
            event.transaction_id,
            event.gate,
            round((time.monotonic() - queued_at) * 1000),
            len(rfid_event_tasks),
        )
        if any(review["uid"] == event.uid for review in pending_reviews.values()):
            await send_verify_result(
                event.transaction_id,
                event.gate,
                False,
                "SERVER_BUSY",
                "The dang cho duyet",
                uid=event.uid,
            )
            return
        previous = rfid_recent_uid.get(event.uid)
        if (
            previous is not None
            and time.monotonic() - previous[0] < RFID_CROSS_READER_GUARD_S
            and previous[1] != event.gate
        ):
            await send_verify_result(
                event.transaction_id,
                event.gate,
                False,
                "SERVER_BUSY",
                "The vua duoc xu ly o cong khac",
                uid=event.uid,
            )
            return
        await process_rfid_event(event)
        result = rfid_result_cache.get(event.transaction_id)
        if (
            result
            and result.get("allow")
            and result.get("action") in {"CHECK_IN", "CHECK_OUT"}
        ):
            rfid_recent_uid[event.uid] = (
                time.monotonic(),
                event.gate,
                result["action"],
            )
    except Exception:
        logger.exception(
            "Loi xu ly RFID tx=%s gate=%s", event.transaction_id, event.gate
        )
        try:
            await send_verify_result(
                event.transaction_id,
                event.gate,
                False,
                "AI_ERROR",
                "Loi xu ly giao dich",
                uid=event.uid,
            )
        except Exception:
            logger.exception(
                "Khong gui duoc ket qua loi RFID tx=%s", event.transaction_id
            )
    finally:
        if uid_acquired:
            uid_lock.release()
        if limit_acquired:
            rfid_processing_limit.release()
        if gate_acquired:
            rfid_gate_locks[event.gate].release()
        rfid_event_tasks.pop(event.transaction_id, None)


async def broadcast_sessions_changed(reason: str) -> None:
    """Báo Dashboard nạp lại danh sách phiên khi trạng thái phiên đổi sau quyết định ban đầu."""
    await ws_manager.broadcast_to_dashboard(
        {
            "v": 1,
            "type": "SESSIONS_CHANGED",
            "reason": reason,
            "timestamp": get_now_iso(),
        }
    )


async def apply_pass_event(message: PassEvent) -> str:
    """PASS_EVENT là thời điểm duy nhất chốt phiên (AGENTS.md mục 5, commit theo PASSED)."""
    tx = message.transaction_id
    if message.result == "PASSED":
        outcome = (await db_manager.confirm_pass(tx))["outcome"]
    elif message.result == "NO_VEHICLE":
        canceled = await db_manager.cancel_pending(tx, "NO_VEHICLE")
        outcome = "CANCELED" if canceled else "NO_PENDING"
    else:  # BLOCKED: xe còn chắn barrier, chưa hủy
        outcome = "EXTENDED" if await db_manager.extend_pending(tx) else "NO_PENDING"
    return outcome


async def pending_session_sweeper() -> None:
    """Hoàn tác giao dịch quá PENDING_PASS_TIMEOUT_S không có PASSED; hết hạn chờ IR ô đỗ."""
    while True:
        try:
            expired = await db_manager.expire_pending()
            if expired:
                await broadcast_sessions_changed("PENDING_EXPIRED")
            await db_manager.expire_slot_confirmations()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Loi quet phien cho qua cong")
        await asyncio.sleep(2.0)


async def camera_monitor_loop():
    last_status = None
    while True:
        try:
            status = current_ai_status()
            current_tup = (status["cameras"]["entry"], status["cameras"]["exit"])
            if current_tup != last_status:
                last_status = current_tup
                await ws_manager.broadcast_to_dashboard(
                    {
                        "v": 1,
                        "type": "CONNECTION_STATUS",
                        **ws_manager.state_snapshot["connection_status"],
                    }
                )
        except Exception:  # vòng giám sát camera không được dừng
            logger.debug("Loi cap nhat trang thai camera", exc_info=True)
        await asyncio.sleep(2.0)


async def camera_scanner_worker(gate: str):
    """Worker quét và nhận diện biển số thời gian thực độc lập cho từng camera (Commercial ANPR)."""
    last_scanned_at = 0.0
    last_motion_sample = None
    last_full_scan_at = 0.0  # time.monotonic() của lần chạy YOLO/OCR gần nhất
    prescan_history: list[dict[str, Any]] = []
    # Lưu (generation, identity) đã bỏ phiếu để tránh trùng lặp
    voted_frames: set[tuple[int, int]] = set()
    await asyncio.sleep(0.5 if gate == "ENTRY" else 0.7)

    while True:
        try:
            # Inference nền nhường khóa nếu có quẹt thẻ RFID đang xử lý
            if rfid_event_tasks:
                await asyncio.sleep(0.03)
                continue

            if AI_ENABLED and plate_detector.is_loaded:
                frame, captured_at, generation, is_online, identity = (
                    camera_service.get_latest_frame_snapshot(gate)
                )

                # Kiểm tra camera offline hoặc generation không hợp lệ → xóa cache ngay
                if not is_online or generation == 0:
                    prescan_cache.pop(gate, None)
                    prescan_votes.pop(gate, None)
                    voted_frames.clear()
                    prescan_history.clear()
                    if latest_live_plate[gate]["plate"] is not None:
                        latest_live_plate[gate] = {
                            "plate": None,
                            "confidence": 0.0,
                            "bbox": None,
                            "crop_url": None,
                            "time": 0,
                            "source": None,
                            "frame": None,
                            "crop": None,
                            "generation": 0,
                            "identity": 0,
                        }
                        await ws_manager.broadcast_to_dashboard(
                            {
                                "v": 1,
                                "type": "LIVE_PLATE_UPDATE",
                                "gate": gate,
                                "plate": None,
                                "confidence": 0.0,
                                "crop_url": None,
                            }
                        )
                    await asyncio.sleep(0.1)
                    continue

                if frame is None or frame.size == 0:
                    await asyncio.sleep(0.03)
                    continue

                if captured_at <= last_scanned_at:
                    await asyncio.sleep(0.03)
                    continue
                last_scanned_at = captured_at

                # Bộ lọc chuyển động vi sai siêu tốc (< 0.5ms)
                gray_thumb = cv2.resize(
                    cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (64, 48)
                )
                now_mono = time.monotonic()
                if last_motion_sample is not None:
                    motion_diff = float(
                        cv2.absdiff(last_motion_sample, gray_thumb).mean()
                    )
                    if motion_diff < 1.8:
                        live_now = latest_live_plate[gate]
                        if live_now["plate"] is None:
                            # Chưa đọc được biển (vd xe dừng trước khi đọc xong): thử lại thưa,
                            # không bỏ hẳn, để lúc quẹt thẻ đã có sẵn kết quả.
                            if now_mono - last_full_scan_at < SCAN_IDLE_RESCAN_S:
                                await asyncio.sleep(0.04)
                                continue
                        elif now_mono - last_full_scan_at < SCAN_STATIC_REFRESH_S:
                            # Cảnh đứng yên, biển đã đọc: giữ kết quả tươi mà không chạy lại
                            # YOLO/OCR mỗi khung (giải phóng CPU cho camera còn lại và lượt quẹt thẻ).
                            live_now["time"] = time.time()
                            cached = prescan_cache.get(gate)
                            if cached is not None and cached.get("generation") == generation:
                                cached["captured_at"] = captured_at
                            await asyncio.sleep(0.04)
                            continue
                last_motion_sample = gray_thumb
                last_full_scan_at = now_mono

                # 1. Phát hiện biển số: Ưu tiên YOLO siêu tốc (~20ms); nếu miss thì fallback vùng trung tâm
                crop, bbox, conf, source = await asyncio.to_thread(
                    prepare_plate_crop, frame, False
                )

                if crop is None or crop.size == 0 or bbox is None:
                    prescan_cache.pop(gate, None)
                    prescan_votes.pop(gate, None)
                    voted_frames.clear()
                    if prescan_history and (
                        time.time() - prescan_history[-1]["time"] > 2.5
                    ):
                        prescan_history.clear()
                    if latest_live_plate[gate]["plate"] is not None and (
                        time.time() - latest_live_plate[gate]["time"] > 3.0
                    ):
                        latest_live_plate[gate] = {
                            "plate": None,
                            "confidence": 0.0,
                            "bbox": None,
                            "crop_url": None,
                            "time": 0,
                            "source": None,
                            "frame": None,
                            "crop": None,
                            "generation": generation,
                            "identity": 0,
                        }
                        await ws_manager.broadcast_to_dashboard(
                            {
                                "v": 1,
                                "type": "LIVE_PLATE_UPDATE",
                                "gate": gate,
                                "plate": None,
                                "confidence": 0.0,
                                "crop_url": None,
                            }
                        )
                    await asyncio.sleep(0.03)
                    continue

                # RFID có ưu tiên: nếu thẻ vừa được quẹt trong lúc YOLO chạy thì bỏ lượt OCR nền này
                if rfid_event_tasks:
                    await asyncio.sleep(0.03)
                    continue

                # 2. Chạy OCR tối ưu hóa tốc độ
                ocr_res = await asyncio.to_thread(
                    ocr_service.recognize_plate,
                    frame,
                    crop,
                    f"live_{gate.lower()}",
                    gate,
                    conf,
                    False,
                    source == "YOLO",
                )
                ocr_res["source"] = source

                # Kiểm tra lại online/generation SAU khi OCR hoàn thành
                _, _, gen_after_ocr, online_after_ocr, _ = (
                    camera_service.get_latest_frame_snapshot(gate)
                )
                if not online_after_ocr or gen_after_ocr != generation:
                    logger.debug(
                        f"[{gate}] OCR hoàn thành nhưng camera đã thay đổi (gen {generation} -> {gen_after_ocr}), loại bỏ kết quả"
                    )
                    await asyncio.sleep(0.03)
                    continue

                detected_plate = ocr_res.get("plate")
                ocr_conf = ocr_res.get("confidence", 0.0)

                if detected_plate and ocr_conf >= CONFIDENCE_THRESHOLD:
                    refined_crop, crop_bbox, _crop_source = plate_crop_from_ocr(
                        frame, crop, bbox, source, ocr_res
                    )
                    final_crop = (
                        refined_crop
                        if (refined_crop is not None and refined_crop.size > 0)
                        else crop
                    )

                    # Không ghi ảnh cho từng ứng viên: ảnh preview chỉ ghi sau bước
                    # bỏ phiếu và chỉ khi biển số đổi (xem bên dưới).
                    current_candidate = {
                        "plate": detected_plate,
                        "confidence": ocr_conf,
                        "bbox": crop_bbox or bbox,
                        "crop": final_crop,
                        "frame": frame,
                        "time": time.time(),
                        "source": source,
                        "generation": generation,
                        "identity": identity,
                    }

                    # Loại phiếu trùng theo (generation, identity)
                    frame_key = (generation, identity)
                    if frame_key not in voted_frames:
                        voted_frames.add(frame_key)
                        prescan_history.append(current_candidate)

                    now_ts = time.time()
                    prescan_history = [
                        item for item in prescan_history if now_ts - item["time"] <= 2.0
                    ][-6:]
                    # Làm sạch voted_frames cũ
                    active_keys = {
                        (item["generation"], item["identity"])
                        for item in prescan_history
                    }
                    voted_frames &= active_keys

                    # Đồng thuận đa khung hình (Multi-Frame Temporal Consensus)
                    consensus = (
                        choose_temporal_consensus(prescan_history) or current_candidate
                    )
                    voted_plate = consensus["plate"]
                    voted_conf = consensus["confidence"]
                    voted_crop = (
                        consensus.get("crop")
                        if consensus.get("crop") is not None
                        else final_crop
                    )
                    voted_frame = (
                        consensus.get("frame")
                        if consensus.get("frame") is not None
                        else frame
                    )
                    voted_bbox = consensus.get("bbox") or crop_bbox or bbox

                    # Ảnh preview ổn định: biển số không đổi thì giữ nguyên URL đang
                    # hiển thị (Dashboard không tải lại, không nháy); biển đổi mới ghi file.
                    previous_live = latest_live_plate[gate]
                    previous_crop_url = previous_live.get("crop_url")
                    voted_crop_url = live_crop_url_to_reuse(previous_live, voted_plate)
                    if voted_crop_url is None:
                        # Kiểm tra trước await persist_live_crop
                        _, _, gen_before_save, online_before_save, _ = (
                            camera_service.get_latest_frame_snapshot(gate)
                        )
                        if not online_before_save or gen_before_save != generation:
                            await asyncio.sleep(0.03)
                            continue

                        voted_crop_url = await persist_live_crop(
                            gate, voted_crop, keep_url=previous_crop_url
                        )

                        # Kiểm tra lại sau await
                        _, _, gen_after_save, online_after_save, _ = (
                            camera_service.get_latest_frame_snapshot(gate)
                        )
                        if not online_after_save or gen_after_save != generation:
                            await asyncio.sleep(0.03)
                            continue

                    latest_live_plate[gate] = {
                        "plate": voted_plate,
                        "confidence": voted_conf,
                        "bbox": voted_bbox,
                        "crop_url": voted_crop_url,
                        "time": time.time(),
                        "source": consensus.get("source", source),
                        "frame": voted_frame,
                        "crop": voted_crop,
                        "generation": generation,
                        "identity": identity,
                    }

                    # Lưu vào prescan_cache cho RFID (0ms Hit)
                    prescan_cache[gate] = {
                        "gate": gate,
                        "plate": voted_plate,
                        "confidence": voted_conf,
                        "frame": voted_frame,
                        "crop": voted_crop,
                        "bbox": voted_bbox,
                        "captured_at": captured_at,
                        "time": time.time(),
                        "source": consensus.get("source", source),
                        "generation": generation,
                        "identity": identity,
                    }

                    # Tên file theo hash nội dung nên URL bất biến: không gắn ?t= chống cache.
                    await ws_manager.broadcast_to_dashboard(
                        {
                            "v": 1,
                            "type": "LIVE_PLATE_UPDATE",
                            "gate": gate,
                            "plate": voted_plate,
                            "confidence": voted_conf,
                            "crop_url": voted_crop_url,
                            "source": consensus.get("source", source),
                        }
                    )
                else:
                    # OCR không đạt ngưỡng
                    prescan_cache.pop(gate, None)
                    prescan_votes.pop(gate, None)
                    if prescan_history and (
                        time.time() - prescan_history[-1]["time"] > 2.5
                    ):
                        prescan_history.clear()
                    if latest_live_plate[gate]["plate"] is not None and (
                        time.time() - latest_live_plate[gate]["time"] > 3.0
                    ):
                        latest_live_plate[gate] = {
                            "plate": None,
                            "confidence": 0.0,
                            "bbox": None,
                            "crop_url": None,
                            "time": 0,
                            "source": None,
                            "frame": None,
                            "crop": None,
                            "generation": 0,
                            "identity": 0,
                        }
                        await ws_manager.broadcast_to_dashboard(
                            {
                                "v": 1,
                                "type": "LIVE_PLATE_UPDATE",
                                "gate": gate,
                                "plate": None,
                                "confidence": 0.0,
                                "crop_url": None,
                            }
                        )
        except Exception as e:  # noqa: BLE001 - vòng quét liên tục không được dừng
            logger.debug(f"Continuous scan error on {gate}: {e}")

        await asyncio.sleep(0.03)


async def continuous_plate_scanner_loop():
    """Chạy song song 2 worker độc lập cho cả 2 camera Cổng Vào và Cổng Ra."""
    await asyncio.gather(camera_scanner_worker("ENTRY"), camera_scanner_worker("EXIT"))


@asynccontextmanager
async def lifespan(_: FastAPI):
    global rfid_processing_limit, rfid_gate_locks, rfid_uid_locks
    global pending_rfid_enrollment, rfid_enrollment_task
    # TestClient tạo event loop riêng cho mỗi lifespan; các asyncio locks không
    # được dùng lại giữa những loop đã đóng.
    rfid_processing_limit = asyncio.Semaphore(2)
    rfid_gate_locks = {"ENTRY": asyncio.Lock(), "EXIT": asyncio.Lock()}
    rfid_uid_locks = [asyncio.Lock() for _ in range(64)]
    global image_cleanup_lock, archive_lock
    image_cleanup_lock = None
    archive_lock = None
    rfid_seen_transactions.clear()
    rfid_recent_uid.clear()
    rfid_result_cache.clear()
    pending_rfid_enrollment = None
    if rfid_enrollment_task:
        rfid_enrollment_task.cancel()
        rfid_enrollment_task = None
    prescan_cache.clear()
    prescan_votes.clear()
    # Không tái dùng kết quả OCR của lifespan trước cho giao dịch mới.
    for gate in ("ENTRY", "EXIT"):
        latest_live_plate[gate] = {
            "plate": None,
            "confidence": 0.0,
            "bbox": None,
            "crop_url": None,
            "time": 0,
        }
    await db_manager.init_db()
    camera_service.start()
    current_ai_status()
    monitor_task = asyncio.create_task(camera_monitor_loop())
    scanner_task = asyncio.create_task(continuous_plate_scanner_loop())
    sweeper_task = asyncio.create_task(pending_session_sweeper())
    image_cleanup_task = asyncio.create_task(image_retention_loop())
    try:
        yield
    finally:
        rfid_tasks = list(rfid_event_tasks.values())
        for task in rfid_tasks:
            task.cancel()
        if rfid_tasks:
            await asyncio.gather(*rfid_tasks, return_exceptions=True)
        rfid_event_tasks.clear()
        # Doi cac tac vu nen dung truoc khi dong event loop; cac lenh SQLite
        # da bat dau can co co hoi ket thuc trong worker thread.
        background_tasks = [
            scanner_task,
            monitor_task,
            sweeper_task,
            image_cleanup_task,
            *review_tasks.values(),
        ]
        if rfid_enrollment_task:
            background_tasks.append(rfid_enrollment_task)
        for task in background_tasks:
            task.cancel()
        await asyncio.gather(*background_tasks, return_exceptions=True)
        review_tasks.clear()
        rfid_enrollment_task = None
        pending_rfid_enrollment = None
        camera_service.stop()


app = FastAPI(title="Smart Parking Backend API", version="1.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "X-Token"],
)
app.mount("/images", StaticFiles(directory=str(IMAGES_DIR)), name="images")


@app.middleware("http")
async def issue_local_dashboard_session(request: Request, call_next):
    response = await call_next(request)
    # Ngăn chặn trình duyệt lưu cache file tĩnh của Dashboard (ép nạp mới 100%)
    if any(
        request.url.path.endswith(ext) for ext in (".html", ".js", ".css")
    ) or request.url.path in {"/", "/index.html"}:
        response.headers["Cache-Control"] = (
            "no-cache, no-store, must-revalidate, max-age=0"
        )
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    if (
        request.method == "GET"
        and request.url.path in {"/", "/index.html"}
        and is_local_dashboard_connection(request)
        and response.status_code == 200
    ):
        response.set_cookie(
            LOCAL_SESSION_COOKIE,
            LOCAL_SESSION_SECRET,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            path="/",
        )
    return response


# Truy cập từ Internet (qua Cloudflare Tunnel, Tailscale Funnel...): dữ liệu đọc nhạy cảm
# (biển số, UID, camera, ảnh) cũng phải có token. LAN và loopback giữ hành vi cũ.
REMOTE_SESSION_COOKIE = "smart_parking_remote_session"
PROTECTED_READ_PREFIXES = (
    "/api/logs",
    "/api/sessions",
    "/api/stats",
    "/api/reconcile",
    "/api/vehicles",
    "/stream/",
    "/images/",
)


def remote_session_value() -> str:
    return hmac.new(DASHBOARD_TOKEN.encode(), b"remote-session", "sha256").hexdigest()


def is_proxied_or_public_client(request: Request) -> bool:
    """True nếu request đến từ ngoài LAN (có header proxy hoặc IP công khai)."""
    if request.headers.get("cf-connecting-ip") or request.headers.get(
        "x-forwarded-for"
    ):
        return True
    client = request.client
    if not client:
        return True
    try:
        address = ipaddress.ip_address(client.host)
    except ValueError:
        return True
    return not (address.is_loopback or address.is_private)


@app.middleware("http")
async def protect_remote_reads(request: Request, call_next):
    path = request.url.path
    if path.startswith(PROTECTED_READ_PREFIXES) and is_proxied_or_public_client(
        request
    ):
        authorized = token_matches(
            request.headers.get("x-token"), DASHBOARD_TOKEN
        ) or token_matches(
            request.cookies.get(REMOTE_SESSION_COOKIE), remote_session_value()
        )
        if not authorized:
            return JSONResponse({"detail": "Invalid token"}, status_code=401)
    return await call_next(request)


@app.post("/api/remote-session")
async def create_remote_session(request: Request, x_token: str | None = Header(None)):
    """Đổi token Dashboard lấy cookie HttpOnly để thẻ <img> (camera, ảnh) cũng được xác thực."""
    if not token_matches(x_token, DASHBOARD_TOKEN):
        raise HTTPException(status_code=401, detail="Invalid token")
    response = JSONResponse({"ok": True})
    response.set_cookie(
        REMOTE_SESSION_COOKIE,
        remote_session_value(),
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto") == "https",
        path="/",
        max_age=12 * 3600,
    )
    return response


async def handle_device_message(
    websocket: WebSocket, message: Any, conn: dict[str, Any]
) -> None:
    """Xử lý một bản tin ESP32 đã qua kiểm tra schema."""
    if isinstance(message, DeviceHello):
        conn["device_id"] = message.device_id
        ws_manager.device_boot_id = message.boot_id
        ws_manager.state_snapshot["fw_version"] = message.fw_version
        ws_manager.state_snapshot["reset_reason"] = message.reset_reason
        # Mất Wi-Fi rồi nối lại vẫn cùng boot_id: chỉ ghi nhật ký một lần cho mỗi lần khởi động.
        new_boot = message.boot_id != ws_manager.last_logged_boot_id
        abnormal = message.reset_reason in ABNORMAL_RESET_REASONS
        if new_boot:
            ws_manager.last_logged_boot_id = message.boot_id
            reason = message.reset_reason or "KHONG_RO"
            await db_manager.log_event(
                "DEVICE_BOOT",
                "CRITICAL" if abnormal else "INFO",
                f"ESP32 {'tu khoi dong lai bat thuong' if abnormal else 'khoi dong'}: "
                f"{reason}, fw={message.fw_version}, boot_id={message.boot_id}",
            )
        await ws_manager.broadcast_to_dashboard(
            {
                "v": 1,
                "type": "DEVICE_INFO",
                "fw_version": message.fw_version,
                "reset_reason": message.reset_reason,
                "new_boot": new_boot,
                "abnormal_reset": abnormal,
            }
        )
        sync = await build_whitelist_sync("sync-init")
        await websocket.send_json(
            {
                "v": 1,
                "type": "HELLO_ACK",
                "server_time": get_now_iso(),
                "config": {
                    "heartbeat_ms": HEARTBEAT_INTERVAL_MS,
                    "verify_timeout_ms": TIMEOUT_VERIFY_MS,
                    "review_timeout_ms": TIMEOUT_REVIEW_S * 1000,
                },
                "whitelist_version": sync["version"],
            }
        )
        await websocket.send_json(sync)
        ws_manager.last_whitelist_version = sync["version"]
    elif isinstance(message, Heartbeat):
        ws_manager.update_cached_fire(message.fire)
        ws_manager.update_cached_rfid_readers(
            entry_online=message.rfid_entry_online,
            exit_online=message.rfid_exit_online,
            fields=message.model_fields_set,
        )
        ws_manager.update_cached_device(
            message.rssi, message.uptime_ms, message.queued_events
        )
        await db_manager.update_device_status(conn["device_id"], "ESP32-S3", True)
        await ws_manager.broadcast_to_dashboard(
            {**message.model_dump(), "timestamp": get_now_iso()}
        )
    elif isinstance(message, RfidEvent):
        tx_id = message.transaction_id
        if tx_id in rfid_seen_transactions:
            if rfid_seen_transactions[tx_id] != (message.uid, message.gate):
                logger.warning(
                    "RFID_EVENT reuse transaction_id with different payload tx=%s",
                    tx_id,
                )
                return
            logger.warning("Bo qua RFID_EVENT trung transaction_id=%s", tx_id)
            cached_result = rfid_result_cache.get(tx_id)
            if cached_result:
                await ws_manager.send_to_device(cached_result)
            return
        if await capture_rfid_enrollment(message):
            rfid_seen_transactions[tx_id] = (message.uid, message.gate)
            if len(rfid_seen_transactions) > 512:
                rfid_seen_transactions.popitem(last=False)
            return
        if len(rfid_event_tasks) >= RFID_MAX_PENDING:
            logger.error("Hang doi xu ly RFID day; tu choi tx=%s", tx_id)
            rfid_seen_transactions[tx_id] = (message.uid, message.gate)
            await send_verify_result(
                tx_id,
                message.gate,
                False,
                "SERVER_BUSY",
                "He thong dang xu ly day",
                uid=message.uid,
            )
            return
        rfid_seen_transactions[tx_id] = (message.uid, message.gate)
        if len(rfid_seen_transactions) > 512:
            rfid_seen_transactions.popitem(last=False)
        rfid_event_tasks[tx_id] = asyncio.create_task(
            process_rfid_event_safely(message)
        )
    elif isinstance(message, PassEvent):
        prescan_cache.pop(message.gate, None)
        prescan_votes.pop(message.gate, None)
        outcome = await apply_pass_event(message)
        await db_manager.log_event(
            "PASS_EVENT",
            "INFO",
            f"Xe qua cong {message.gate}: {message.result} ({message.transaction_id}) -> {outcome}",
        )
        # Luôn ACK (kể cả bản gửi lại) để firmware ngừng gửi lại PASS_EVENT.
        await websocket.send_json(
            {
                "v": 1,
                "type": "ACK",
                "ref": message.transaction_id,
                "ok": True,
                "detail": f"PASS_{message.result}:{outcome}",
            }
        )
        await ws_manager.broadcast_to_dashboard(
            {**message.model_dump(), "timestamp": get_now_iso()}
        )
        await broadcast_sessions_changed(f"PASS_{message.result}")
    elif isinstance(message, ManualOpen):
        await db_manager.log_event(
            "MANUAL_OPEN",
            "WARN",
            f"Nut cung mo cong {message.gate} bang tay ({message.source})",
        )
        await ws_manager.broadcast_to_dashboard(
            {**message.model_dump(), "timestamp": get_now_iso()}
        )
    elif isinstance(message, GateState):
        ws_manager.update_cached_gate(
            message.gate,
            message.fsm_state,
            message.barrier,
            message.angle,
            message.pass_blocked,
        )
        await ws_manager.broadcast_to_dashboard(
            {**message.model_dump(), "timestamp": get_now_iso()}
        )
    elif isinstance(message, SlotUpdate):
        slots = message.slots.model_dump()
        available = await db_manager.update_slots(slots)
        ws_manager.update_cached_slots(slots, available)
        await ws_manager.broadcast_to_dashboard(
            {
                **message.model_dump(),
                "available": available,
                "timestamp": get_now_iso(),
            }
        )
    elif isinstance(message, LightState):
        ws_manager.update_cached_light(message.on, message.ldr, message.mode)
        await ws_manager.broadcast_to_dashboard(
            {**message.model_dump(), "timestamp": get_now_iso()}
        )
    elif isinstance(message, FireAlert):
        ws_manager.update_cached_fire(message.active)
        await db_manager.log_event(
            "FIRE_ALERT" if message.active else "FIRE_CLEAR",
            "CRITICAL" if message.active else "INFO",
            "Phat hien lua" if message.active else "Tin hieu lua da het",
        )
        await ws_manager.broadcast_to_dashboard(
            {**message.model_dump(), "timestamp": get_now_iso()}
        )
    elif isinstance(message, OfflineBatch):
        processed = 0
        batch_ok = True
        for event in message.events:
            event_key = (
                event.event_id
                or hashlib.sha256(
                    f"{event.gate}:{event.uid}:{event.offline_uptime_ms}".encode()
                ).hexdigest()
            )
            try:
                if await db_manager.process_offline_event(
                    event_key,
                    event.gate,
                    event.uid,
                    event.offline_uptime_ms,
                    event.transaction_id,
                ):
                    processed += 1
            except Exception:
                batch_ok = False
                logger.exception("Khong xu ly duoc offline event=%s", event_key)
        await websocket.send_json(
            {
                "v": 1,
                "type": "ACK",
                "ref": message.batch_id or "offline-batch",
                "ok": batch_ok,
                "detail": f"PROCESSED:{processed}",
            }
        )
        if processed:
            await broadcast_sessions_changed("OFFLINE_BATCH")
    elif isinstance(message, Ack):
        waiter = pending_device_acks.get(message.ref)
        if waiter is not None and not waiter.done():
            waiter.set_result((message.ok, message.detail))
        await ws_manager.broadcast_to_dashboard(
            {**message.model_dump(), "timestamp": get_now_iso()}
        )


def device_token_from(websocket: WebSocket, query_token: str | None) -> str | None:
    """Firmware mới gửi token qua header X-Device-Token (không lọt vào access log);
    vẫn nhận query ?token= cho firmware cũ và công cụ kiểm thử."""
    return websocket.headers.get("x-device-token") or query_token


@app.websocket("/ws/device")
async def websocket_device_endpoint(
    websocket: WebSocket, token: str | None = Query(None)
):
    if not token_matches(device_token_from(websocket, token), DEVICE_TOKEN):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    await ws_manager.connect_device(websocket)
    conn: dict[str, Any] = {"device_id": "esp32s3-01"}
    await db_manager.update_device_status(conn["device_id"], "ESP32-S3", True)
    try:
        while True:
            raw_text = await websocket.receive_text()
            try:
                message = DEVICE_ADAPTER.validate_json(raw_text)
            except ValidationError as exc:
                logger.warning(
                    "Bo qua message device sai schema: %s",
                    exc.errors(include_url=False),
                )
                continue
            try:
                await handle_device_message(websocket, message, conn)
            except WebSocketDisconnect:
                raise
            except Exception:
                # AGENTS.md mục 6: lỗi một bản tin (vd CSDL bận) không được làm rớt kết nối ESP32.
                logger.exception(
                    "Loi xu ly message device type=%s", getattr(message, "type", "?")
                )
                continue
            if isinstance(message, (PassEvent, OfflineBatch)):
                # Thẻ cư dân vừa vào/ra: cập nhật danh sách "đang trong bãi" cho chế độ offline.
                try:
                    await sync_whitelist_to_device("sync-pass", only_if_changed=True)
                except Exception:
                    logger.exception("Khong dong bo duoc whitelist sau PASS_EVENT")
    except WebSocketDisconnect:
        pass
    finally:
        ws_manager.disconnect_device(websocket)
        if not ws_manager.device_connections:
            await db_manager.update_device_status(conn["device_id"], "ESP32-S3", False)
        await ws_manager.broadcast_to_dashboard(
            {
                "v": 1,
                "type": "CONNECTION_STATUS",
                **ws_manager.state_snapshot["connection_status"],
            }
        )


@app.websocket("/ws/dashboard")
async def websocket_dashboard_endpoint(
    websocket: WebSocket, token: str | None = Query(None)
):
    if not (
        token_matches(token, DASHBOARD_TOKEN) or has_local_dashboard_session(websocket)
    ):
        # Accept trước khi đóng để trình duyệt nhận đúng close code 1008 thay vì lỗi 1006 mơ hồ.
        await websocket.accept()
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    await ws_manager.connect_dashboard(
        websocket,
        await db_manager.get_all_logs(limit=50),
        await db_manager.get_recent_events(limit=20),
        public_pending_reviews(),
    )
    try:
        while True:
            try:
                message = DASHBOARD_ADAPTER.validate_json(
                    await websocket.receive_text()
                )
            except ValidationError as exc:
                logger.warning(
                    "Bo qua message dashboard sai schema: %s",
                    exc.errors(include_url=False),
                )
                continue
            if isinstance(message, GateCommand):
                outcome = await send_signed_to_device(
                    signed_gate_command, message.cmd_id, message.gate, message.command
                )
                if outcome == "SENT":
                    await db_manager.log_event(
                        "MANUAL_GATE_CMD",
                        "WARN",
                        f"Lenh thu cong: {message.command} cong {message.gate}",
                    )
                else:
                    await websocket.send_json(
                        {
                            "v": 1,
                            "type": "ACK",
                            "ref": message.cmd_id,
                            "ok": False,
                            "detail": outcome,
                        }
                    )
            elif isinstance(message, LightCommand):
                outcome = await send_signed_to_device(
                    signed_light_command, message.cmd_id, message.mode
                )
                if outcome == "SENT":
                    await db_manager.log_event(
                        "MANUAL_LIGHT_CMD",
                        "INFO",
                        f"Dieu khien den bai xe tu Dashboard: {message.mode}",
                    )
                else:
                    await websocket.send_json(
                        {
                            "v": 1,
                            "type": "ACK",
                            "ref": message.cmd_id,
                            "ok": False,
                            "detail": outcome,
                        }
                    )
            elif isinstance(message, FireReset):
                outcome = await send_signed_to_device(signed_fire_reset, message.cmd_id)
                if outcome == "SENT":
                    await db_manager.log_event(
                        "FIRE_RESET", "INFO", "Yeu cau huy bao chay tu Dashboard"
                    )
                else:
                    await websocket.send_json(
                        {
                            "v": 1,
                            "type": "ACK",
                            "ref": message.cmd_id,
                            "ok": False,
                            "detail": outcome,
                        }
                    )
            elif isinstance(message, ReviewDecision):
                try:
                    await resolve_review(
                        message.transaction_id,
                        message.approve,
                        message.plate_override,
                        message.entry_time_override,
                    )
                    await websocket.send_json(
                        {
                            "v": 1,
                            "type": "ACK",
                            "ref": message.transaction_id,
                            "ok": True,
                            "detail": "REVIEW_RESOLVED",
                        }
                    )
                except HTTPException as exc:
                    await websocket.send_json(
                        {
                            "v": 1,
                            "type": "ACK",
                            "ref": message.transaction_id,
                            "ok": False,
                            "detail": str(exc.detail),
                        }
                    )
            elif isinstance(message, RfidEnrollStart):
                await start_rfid_enrollment(websocket, message.request_id)
            elif isinstance(message, RfidEnrollCancel):
                await cancel_rfid_enrollment(websocket, message.request_id)
    except WebSocketDisconnect:
        pass
    finally:
        await cancel_rfid_enrollment(websocket, notify=False)
        ws_manager.disconnect_dashboard(websocket)


@app.get("/api/health")
async def get_health():
    ai_status = current_ai_status()
    healthy = ai_status["ai"] and all(ai_status["cameras"].values())
    return {
        "status": "ok" if healthy else "degraded",
        "esp32": ws_manager.state_snapshot["connection_status"]["esp32"],
        **ai_status,
        "rfid_readers": ws_manager.state_snapshot["rfid_readers"],
        "available_slots": await db_manager.get_available_slots_count(),
        "total_slots": TOTAL_SLOTS,
        "images": image_storage_status,
    }


@app.get("/api/config")
async def get_config():
    return {
        "hourly_rate": HOURLY_RATE,
        "total_slots": TOTAL_SLOTS,
        "verify_timeout_ms": TIMEOUT_VERIFY_MS,
        "review_timeout_s": TIMEOUT_REVIEW_S,
        "confidence_threshold": CONFIDENCE_THRESHOLD,
    }


@app.get("/api/tariff")
async def get_tariff(request: Request, x_token: str | None = Header(None)):
    require_dashboard_token(request, x_token)
    return {
        "current": await db_manager.get_current_tariff(),
        "history": await db_manager.get_tariff_history(),
        "presets": TARIFF_PRESETS,
        "rounding": "CEIL",
        "minimum_units": 1,
    }


@app.put("/api/tariff")
async def put_tariff(
    req: TariffUpdateRequest, request: Request, x_token: str | None = Header(None)
):
    require_dashboard_token(request, x_token)
    tariff = await db_manager.save_tariff(req.unit, req.price_vnd)
    await db_manager.log_event(
        "TARIFF_CHANGED",
        "INFO",
        f"Bieu phi v{tariff['version_id']}: {req.price_vnd} VND/{req.unit}",
    )
    await ws_manager.broadcast_to_dashboard(
        {"v": 1, "type": "TARIFF_UPDATED", "tariff": tariff}
    )
    return {"ok": True, "tariff": tariff}


@app.get("/api/logs")
async def get_logs(limit: int = Query(50, ge=1, le=1000), offset: int = Query(0, ge=0)):
    return {
        "sessions": await db_manager.get_all_logs(limit, offset),
        "events": await db_manager.get_recent_events(limit),
    }


@app.get("/api/sessions")
async def get_sessions(
    limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0)
):
    return {"sessions": await db_manager.get_all_logs(limit, offset)}


@app.get("/api/vehicles")
async def get_vehicles(q: str | None = Query(None)):
    vehicles = await db_manager.list_vehicles()
    if q:
        query_lower = q.strip().lower()
        vehicles = [
            v
            for v in vehicles
            if query_lower in v.get("owner_name", "").lower()
            or query_lower in v.get("license_plate", "").lower()
            or query_lower in v.get("rfid_uid", "").lower()
        ]
    return {"vehicles": vehicles}


@app.post("/api/vehicles", status_code=201)
async def post_vehicle(
    req: VehicleCreateRequest, request: Request, x_token: str | None = Header(None)
):
    require_dashboard_token(request, x_token)
    try:
        vehicle = await db_manager.create_vehicle(**req.model_dump())
        await sync_whitelist_to_device(f"sync-vehicle-{vehicle['vehicle_id']}")
        await db_manager.log_event(
            "VEHICLE_CREATED",
            "INFO",
            f"Them cu dan moi: {vehicle['owner_name']} ({vehicle['license_plate']}) UID: {vehicle['rfid_uid']}",
        )
        return vehicle
    except Exception as exc:
        if "UNIQUE" in str(exc).upper():
            raise HTTPException(
                status_code=409, detail="RFID UID already exists"
            ) from exc
        raise


@app.put("/api/vehicles/{vehicle_id}")
async def put_vehicle(
    vehicle_id: int,
    req: VehicleUpdateRequest,
    request: Request,
    x_token: str | None = Header(None),
):
    require_dashboard_token(request, x_token)
    try:
        updated = await db_manager.update_vehicle(
            vehicle_id,
            req.license_plate,
            req.owner_name,
            req.is_resident,
            req.rfid_uid,
            req.enabled,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Vehicle not found")
        await sync_whitelist_to_device(f"sync-vehicle-update-{vehicle_id}")
        await db_manager.log_event(
            "VEHICLE_UPDATED",
            "INFO",
            f"Cap nhat cu dan #{vehicle_id}: {req.owner_name} ({req.license_plate})",
        )
        return updated
    except Exception as exc:
        if "UNIQUE" in str(exc).upper():
            raise HTTPException(
                status_code=409, detail="RFID UID already exists"
            ) from exc
        raise


@app.patch("/api/vehicles/{vehicle_id}/toggle")
async def patch_vehicle_toggle(
    vehicle_id: int,
    request: Request,
    req: VehicleStatusRequest | None = None,
    x_token: str | None = Header(None),
):
    require_dashboard_token(request, x_token)
    enabled_val = req.enabled if req else None
    updated = await db_manager.toggle_vehicle_status(vehicle_id, enabled_val)
    if not updated:
        raise HTTPException(status_code=404, detail="Vehicle not found")
    await sync_whitelist_to_device(f"sync-vehicle-toggle-{vehicle_id}")
    action_txt = "Kich hoat" if updated["enabled"] else "Khoa"
    await db_manager.log_event(
        "VEHICLE_TOGGLED",
        "WARN",
        f"{action_txt} the cu dan #{vehicle_id}: {updated['owner_name']} (UID: {updated['rfid_uid']})",
    )
    return updated


@app.delete("/api/vehicles/{vehicle_id}")
async def delete_vehicle(
    vehicle_id: int, request: Request, x_token: str | None = Header(None)
):
    require_dashboard_token(request, x_token)
    vehicle = await db_manager.get_vehicle_by_id(vehicle_id)
    if not vehicle:
        raise HTTPException(status_code=404, detail="Vehicle not found")
    deleted = await db_manager.delete_vehicle(vehicle_id)
    if not deleted:
        raise HTTPException(status_code=500, detail="Cannot delete vehicle")
    await sync_whitelist_to_device(f"sync-vehicle-del-{vehicle_id}")
    await db_manager.log_event(
        "VEHICLE_DELETED",
        "WARN",
        f"Xoa the cu dan #{vehicle_id}: {vehicle['owner_name']} (UID: {vehicle['rfid_uid']})",
    )
    return {
        "ok": True,
        "deleted_id": vehicle_id,
        "message": f"Da xoa the cu dan {vehicle['owner_name']} thanh cong",
    }


@app.post("/api/manual-gate")
async def post_manual_gate(
    req: ManualGateRequest, request: Request, x_token: str | None = Header(None)
):
    # Chỉ token Dashboard: token thiết bị nằm trong firmware và đi qua Wi-Fi,
    # không được dùng để mở cổng qua REST (AGENTS.md 4.5).
    require_dashboard_token(request, x_token)
    cmd_id = f"rest-{secrets.token_hex(8)}"
    outcome = await send_signed_to_device(
        signed_gate_command, cmd_id, req.gate, req.command
    )
    await db_manager.log_event(
        "REST_MANUAL_GATE", "WARN", f"REST: {req.command} {req.gate} -> {outcome}"
    )
    return {"ok": outcome == "SENT", "cmd_id": cmd_id, "detail": outcome}


@app.post("/api/review-decision")
async def post_review_decision(
    req: ReviewDecisionRequest, request: Request, x_token: str | None = Header(None)
):
    require_dashboard_token(request, x_token)
    return {
        "ok": True,
        "result": await resolve_review(
            req.transaction_id, req.approve, req.plate_override, req.entry_time_override
        ),
    }


@app.post("/api/reset-lot")
async def post_reset_lot(request: Request, x_token: str | None = Header(None)):
    require_dashboard_token(request, x_token)
    count = await db_manager.reset_active_sessions()
    # Gửi lệnh đóng barrier cho cả 2 cổng
    # cmd_id duy nhất mỗi lần: firmware chống phát lại (REPLAY) theo cmd_id.
    reset_suffix = secrets.token_hex(6)
    await send_signed_to_device(
        signed_gate_command, f"rst-en-{reset_suffix}", "ENTRY", "CLOSE"
    )
    await send_signed_to_device(
        signed_gate_command, f"rst-ex-{reset_suffix}", "EXIT", "CLOSE"
    )
    await sync_whitelist_to_device("sync-reset", only_if_changed=True)
    ws_manager.state_snapshot["available"] = await db_manager.get_available_slots_count()
    await db_manager.log_event(
        "RESET_LOT", "WARN", f"Nhan vien dat lai bai xe: da giai phong {count} luot xe"
    )
    # Cập nhật snapshot cho Dashboard
    ws_manager.state_snapshot["recent_sessions"] = await db_manager.get_all_logs(
        limit=10
    )
    await ws_manager.broadcast_to_dashboard(
        {"v": 1, "type": "STATE_SNAPSHOT", **ws_manager.state_snapshot}
    )
    return {
        "ok": True,
        "cleared_sessions": count,
        "message": f"Da reset thanh cong {count} luot xe!",
    }


async def archive_before_reset() -> archive_store.ArchiveRecord:
    """Đóng toàn bộ thẻ, phiên, biểu phí, nhật ký chưa lưu và mọi ảnh giao dịch vào file lưu trữ."""
    images: list[tuple[Path, str, str, float]] = []
    for path in await asyncio.to_thread(lambda: list(image_store.iter_transaction_images(IMAGES_DIR))):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        images.append((path, image_store.path_to_url(IMAGES_DIR, path), "RESET", mtime))
    return await create_archive(
        "RESET",
        images,
        await db_manager.get_all_sessions(),
        ARCHIVE_INCLUDE_IMAGES,
        vehicles=await db_manager.list_vehicles(),
        tariffs=await db_manager.get_tariff_history(),
    )


@app.post("/api/reset-registration-data")
async def post_reset_registration_data(
    request: Request, x_token: str | None = Header(None)
):
    require_dashboard_token(request, x_token)

    # Lưu trữ đối soát TRƯỚC mọi thao tác xóa: lỗi thì dừng, chưa xóa gì và chưa gửi lệnh ESP32.
    try:
        archive_record = await archive_before_reset()
    except archive_store.ArchiveError as exc:
        await raise_storage_alert(
            "ARCHIVE_FAILED", "WARN", f"Khong tao duoc file luu tru truoc khi xoa du lieu the: {exc}"
        )
        raise HTTPException(
            status_code=503,
            detail=f"Không tạo được file lưu trữ đối soát nên chưa xóa dữ liệu nào: {exc}",
        ) from exc

    for task in list(review_tasks.values()):
        task.cancel()
    review_tasks.clear()
    pending_reviews.clear()

    cmd_id = f"data-reset-{secrets.token_hex(6)}"
    device_reset_sent = (
        await send_signed_to_device(signed_data_reset, cmd_id) == "SENT"
    )
    result = await db_manager.purge_registered_data()
    deleted_images = delete_transaction_images(result.pop("image_paths"))
    await db_manager.log_event(
        "REGISTRATION_DATA_RESET",
        "WARN",
        "Da xoa toan bo the, phien gui xe, anh giao dich va du lieu offline",
    )

    ws_manager.state_snapshot["recent_sessions"] = []
    await ws_manager.broadcast_to_dashboard(
        {
            "v": 1,
            "type": "STATE_SNAPSHOT",
            **ws_manager.state_snapshot,
            "recent_sessions": [],
            "pending_reviews": [],
        }
    )
    return {
        "ok": True,
        **result,
        "deleted_images": deleted_images,
        "device_reset_sent": device_reset_sent,
        "archive": {"seq": archive_record.seq, "file_name": archive_record.file_name},
        "message": (
            f"Đã lưu trữ dữ liệu vào {archive_record.file_name} rồi xóa dữ liệu thẻ và phiên gửi xe. "
            "Có thể nạp lại thẻ từ đầu."
        ),
    }


@app.post("/api/reset-cameras")
async def post_reset_cameras(request: Request, x_token: str | None = Header(None)):
    require_dashboard_token(request, x_token)
    camera_service.stop()
    await asyncio.sleep(0.5)
    camera_service.start()
    return {"ok": True, "message": "Da khoi dong lai camera"}


REBOOT_REFUSALS = {
    "FIRE_ACTIVE": "Dang bao chay: khong khoi dong lai de giu trang thai chot bao chay",
    "GATE_BUSY": "Cong dang xu ly xe hoac barrier chua dong, thu lai sau",
}


@app.post("/api/system-restart")
async def post_system_restart(request: Request, x_token: str | None = Header(None)):
    """Khởi động lại ESP32 (lệnh ký DEVICE_REBOOT) và luồng camera/AI. Không xóa dữ liệu."""
    require_dashboard_token(request, x_token)
    cmd_id = f"reboot-{secrets.token_hex(6)}"
    outcome, detail = await send_signed_and_wait_ack(signed_device_reboot, cmd_id)
    refused = outcome == "ACK_FAIL"
    if not refused:
        # ESP32 đang khởi động lại / offline: vẫn làm mới camera để hệ thống về trạng thái sạch.
        camera_service.stop()
        await asyncio.sleep(0.5)
        camera_service.start()
    if outcome == "ACK_OK":
        message = "Da gui lenh khoi dong lai ESP32 va lam moi camera"
    elif refused:
        message = REBOOT_REFUSALS.get(detail, f"ESP32 tu choi khoi dong lai ({detail})")
    elif outcome == "NO_ACK":
        message = "ESP32 khong phan hoi lenh khoi dong lai; da lam moi camera"
    else:
        message = "ESP32 dang offline; chi lam moi camera"
    await db_manager.log_event(
        "SYSTEM_RESTART",
        "WARN",
        f"Khoi dong lai he thong: esp32={outcome} {detail}".strip(),
    )
    return {
        "ok": outcome == "ACK_OK",
        "device": outcome,
        "detail": detail,
        "cameras_restarted": not refused,
        "message": message,
    }


def parse_date_range(date_from: str | None, date_to: str | None) -> tuple[datetime | None, datetime | None]:
    """'YYYY-MM-DD' (giờ Việt Nam) → [đầu ngày from, đầu ngày sau to). Sai định dạng ⇒ 422."""
    def parse(value: str | None, name: str) -> datetime | None:
        if not value:
            return None
        try:
            return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=TZ_VN)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"Ngày '{name}' phải có dạng YYYY-MM-DD") from exc

    start = parse(date_from, "from")
    end = parse(date_to, "to")
    if end is not None:
        end += timedelta(days=1)
    if start and end and start >= end:
        raise HTTPException(status_code=422, detail="Ngày bắt đầu phải trước hoặc bằng ngày kết thúc")
    return start, end


def in_range(value: str | None, start: datetime | None, end: datetime | None) -> bool:
    if start is None and end is None:
        return True
    if not value:
        return False
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=TZ_VN)
    return (start is None or moment >= start) and (end is None or moment < end)


def filter_sessions(sessions: list[dict], start, end) -> list[dict]:
    return [
        s for s in sessions
        if in_range(s.get("entry_time") or s.get("created_at") or s.get("exit_time"), start, end)
    ]


def export_file_name(prefix: str, extension: str, date_from: str | None, date_to: str | None) -> str:
    """Tên file tải về: tiếng Việt không dấu, nối bằng gạch ngang (an toàn cho mọi trình duyệt/USB)."""
    if date_from or date_to:
        part = f"{date_from or 'dau'}_den_{date_to or datetime.now(TZ_VN).strftime('%Y-%m-%d')}"
    else:
        part = f"{datetime.now(TZ_VN):%Y-%m-%d_%H%M}"
    return f"{prefix}_{part}.{extension}"


async def build_export(
    kind: str, date_from: str | None, date_to: str | None, severity: str | None
) -> tuple[bytes, str, str]:
    """Tạo nội dung file xuất: (nội dung, kiểu MIME, tên file). GET tải về và POST /api/exports dùng chung."""
    start, end = parse_date_range(date_from, date_to)
    if kind == "xlsx":
        sessions = filter_sessions(await db_manager.get_all_sessions(), start, end)
        events = [e for e in await db_manager.get_events() if in_range(e.get("timestamp"), start, end)]
        events.reverse()  # mới nhất lên đầu như lịch sử gửi xe
        content = await asyncio.to_thread(
            build_workbook,
            await db_manager.list_vehicles(),
            sessions,
            await db_manager.get_tariff_history(),
            events,
            await db_manager.list_archive_records(),
        )
        return (
            content,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            export_file_name("du-lieu-bai-xe", "xlsx", date_from, date_to),
        )
    if kind == "sessions_csv":
        sessions = filter_sessions(await db_manager.get_all_sessions(), start, end)
        content = build_csv(*table(SESSION_COLUMNS, sessions))
        return content, "text/csv; charset=utf-8", export_file_name("phien-gui-xe", "csv", date_from, date_to)
    events = [
        e for e in await db_manager.get_events()
        if in_range(e.get("timestamp"), start, end) and (severity is None or e.get("severity") == severity)
    ]
    events.reverse()
    content = build_csv(*table(EVENT_COLUMNS, events))
    return content, "text/csv; charset=utf-8", export_file_name("nhat-ky-he-thong", "csv", date_from, date_to)


def attachment(content: bytes, media_type: str, file_name: str) -> Response:
    return Response(
        content,
        media_type=media_type,
        headers={"Content-Disposition": f"attachment; filename={file_name}"},
    )


@app.get("/api/export.xlsx")
async def export_xlsx(
    request: Request,
    x_token: str | None = Header(None),
    date_from: str | None = Query(None, alias="from"),
    date_to: str | None = Query(None, alias="to"),
):
    """Xuất thẻ cư dân, lịch sử gửi xe, biểu phí, nhật ký hệ thống và sổ lưu trữ ra Excel."""
    require_dashboard_token(request, x_token)
    return attachment(*await build_export("xlsx", date_from, date_to, None))


@app.post("/api/import-vehicles")
async def import_vehicles(
    file: UploadFile, request: Request, x_token: str | None = Header(None)
):
    """Nhập thẻ/cư dân từ sheet The_cu_dan. Có bất kỳ lỗi nào thì không ghi gì."""
    require_dashboard_token(request, x_token)
    content = await file.read(MAX_IMPORT_BYTES + 1)
    try:
        rows, errors = await asyncio.to_thread(parse_vehicle_rows, content)
    except ExcelImportError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if errors:
        return JSONResponse(
            status_code=422,
            content={"ok": False, "errors": errors[:200], "error_count": len(errors)},
        )
    result = await db_manager.upsert_vehicles(rows)
    await sync_whitelist_to_device("sync-import", only_if_changed=True)
    return {
        "ok": True,
        **result,
        "message": f"Da them {result['created']} the, cap nhat {result['updated']} the",
    }


@app.get("/api/sessions/export.csv")
async def export_sessions_csv(
    request: Request,
    x_token: str | None = Header(None),
    date_from: str | None = Query(None, alias="from"),
    date_to: str | None = Query(None, alias="to"),
):
    """Toàn bộ lịch sử gửi xe (không giới hạn số dòng), tiêu đề tiếng Việt, UTF-8 có BOM."""
    require_dashboard_token(request, x_token)
    return attachment(*await build_export("sessions_csv", date_from, date_to, None))


@app.get("/api/events/export.csv")
async def export_events_csv(
    request: Request,
    x_token: str | None = Header(None),
    date_from: str | None = Query(None, alias="from"),
    date_to: str | None = Query(None, alias="to"),
    severity: str | None = Query(None, pattern="^(INFO|WARN|CRITICAL)$"),
):
    """Nhật ký hệ thống (cảnh báo, lỗi, đổi biểu phí, dọn ảnh, lưu trữ...), mới nhất lên đầu."""
    require_dashboard_token(request, x_token)
    return attachment(*await build_export("events_csv", date_from, date_to, severity))


EXPORT_LABELS = {
    "xlsx": "Excel tong hop",
    "sessions_csv": "CSV lich su vao/ra",
    "events_csv": "CSV nhat ky he thong",
}
EXPORT_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}\.(xlsx|csv)$")
EXPORT_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


def save_export_file(content: bytes, file_name: str, now: datetime) -> Path:
    """Ghi file vào EXPORT_DIR/YYYY-MM/. Ghi file tạm rồi đổi tên; trùng tên thì thêm -2, -3..."""
    folder = EXPORT_DIR / f"{now:%Y-%m}"
    folder.mkdir(parents=True, exist_ok=True)
    stem, dot, ext = file_name.rpartition(".")
    target = folder / file_name
    counter = 2
    while target.exists():
        target = folder / f"{stem}-{counter}{dot}{ext}"
        counter += 1
    tmp = target.with_name(target.name + ".tmp")
    with tmp.open("wb") as file:
        file.write(content)
        file.flush()
        os.fsync(file.fileno())
    os.replace(tmp, target)
    return target


@app.post("/api/sessions/purge/preview")
async def preview_history_purge(req: HistoryRange, request: Request, x_token: str | None = Header(None)):
    require_dashboard_token(request, x_token)
    start, end = parse_date_range(req.date_from, req.date_to)
    candidates = await db_manager.history_preview_candidates(req.include_inactive)
    counts = {"EXITED": 0, "CANCELED": 0, "FORCE_CLOSED": 0}
    selection = {}
    for row in candidates:
        if in_range(row["history_time"], start, end):
            selection[row["session_id"]] = [row["status"], row["history_time"]]
            counts[row["status"]] += 1
    token = None
    if selection:
        token = secrets.token_hex(16)
        now = int(time.time())
        await db_manager.save_history_preview(
            token, json.dumps(selection), len(selection), now, now - HISTORY_PREVIEW_TTL_S
        )
    return {"count": len(selection), "counts": counts, "token": token, "folder": str(EXPORT_DIR)}


def history_receipt(count: int, path: Path) -> dict:
    return {"count": count, "path": str(path), "download_url": f"/api/exports/{path.parent.name}/{path.name}"}


@app.post("/api/sessions/purge/confirm")
async def confirm_history_purge(req: HistoryConfirmation, request: Request, x_token: str | None = Header(None)):
    require_dashboard_token(request, x_token)
    expires_before = int(time.time()) - HISTORY_PREVIEW_TTL_S
    conflict = "Lịch sử đã thay đổi hoặc xác nhận hết hạn. Vui lòng xem trước lại."
    async with db_manager.get_connection() as db:
        await db.execute("BEGIN")
        ticket = await db_manager.history_ticket(db, req.token, expires_before)
        if not ticket:
            raise HTTPException(409, conflict)
        count = ticket["session_count"]
        if ticket["saved_path"]:
            return history_receipt(count, Path(ticket["saved_path"]))
        rows = await db_manager.history_ticket_rows(db, ticket["session_ids"])
        if len(rows) != count:
            raise HTTPException(409, conflict)
        await db.commit()

        # Tạo Excel ngoài giao dịch ghi để RFID vẫn xử lý được trong lúc dựng file.
        content = await asyncio.to_thread(build_session_backup, rows)
        await db.execute("BEGIN IMMEDIATE")
        ticket = await db_manager.history_ticket(db, req.token, expires_before)
        if not ticket:
            raise HTTPException(409, conflict)
        if ticket["saved_path"]:
            return history_receipt(count, Path(ticket["saved_path"]))
        if rows != await db_manager.history_ticket_rows(db, ticket["session_ids"]):
            raise HTTPException(409, conflict)

        now = datetime.now(TZ_VN)
        name = f"lich-su-da-xoa_{now:%Y-%m-%d_%H%M}_{req.token}.xlsx"
        try:
            path = await asyncio.to_thread(save_export_file, content, name, now)
        except OSError as exc:
            logger.exception("Không lưu được bản Excel trước khi xóa lịch sử")
            raise HTTPException(500, "Không lưu được file Excel. Các phiên vẫn được giữ lại.") from exc
        await db_manager.finish_history_purge(db, ticket, path)

    ws_manager.state_snapshot["recent_sessions"] = await db_manager.get_all_logs(limit=10)
    await ws_manager.broadcast_to_dashboard({"v": 1, "type": "STATE_SNAPSHOT", **ws_manager.state_snapshot})
    return history_receipt(count, path)


@app.post("/api/exports")
async def save_export(req: ExportRequest, request: Request, x_token: str | None = Header(None)):
    """Xuất dữ liệu và LƯU vào EXPORT_DIR trên máy chạy Backend (mặc định data/exports/YYYY-MM)."""
    require_dashboard_token(request, x_token)
    content, _media_type, file_name = await build_export(req.kind, req.date_from, req.date_to, req.severity)
    try:
        target = await asyncio.to_thread(save_export_file, content, file_name, datetime.now(TZ_VN))
    except OSError as exc:
        logger.error("Khong luu duoc file xuat vao %s: %s", EXPORT_DIR, exc)
        raise HTTPException(status_code=500, detail=f"Không lưu được file vào {EXPORT_DIR}: {exc}") from exc
    relative = f"{target.parent.name}/{target.name}"
    if req.date_from or req.date_to:
        range_text = f"{req.date_from or 'dau'} den {req.date_to or 'nay'}"
    else:
        range_text = "toan bo"
    await db_manager.log_event(
        "DATA_EXPORTED",
        "INFO",
        f"Xuat {EXPORT_LABELS[req.kind]} ({range_text}) ra {target} ({len(content)} byte)",
    )
    return {
        "ok": True,
        "path": str(target),
        "folder": str(EXPORT_DIR),
        "file": relative,
        "size": len(content),
        "download_url": f"/api/exports/{relative}",
    }


@app.get("/api/exports/{month}/{name}")
async def download_saved_export(month: str, name: str, request: Request, x_token: str | None = Header(None)):
    """Tải lại đúng file đã lưu trong EXPORT_DIR (khi xem Dashboard từ máy khác trong mạng LAN)."""
    require_dashboard_token(request, x_token)
    if not EXPORT_MONTH_RE.fullmatch(month) or not EXPORT_NAME_RE.fullmatch(name):
        raise HTTPException(status_code=404, detail="Không tìm thấy file xuất")
    path = EXPORT_DIR / month / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Không tìm thấy file xuất")
    if name.endswith(".csv"):
        media = "text/csv; charset=utf-8"
    else:
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return attachment(await asyncio.to_thread(path.read_bytes), media, name)


# ------------------------------------------------------------------ kho lưu trữ đối soát
archive_last_verify: dict[str, Any] = {"result": None}


def public_archive_record(record: dict) -> dict:
    return {
        **record,
        "reason_label": label(ARCHIVE_REASON_VI, record.get("reason")),
        "created_label": format_time(record.get("created_at")),
    }


@app.get("/api/archives")
async def list_archives(request: Request, x_token: str | None = Header(None)):
    require_dashboard_token(request, x_token)
    records = await db_manager.list_archive_records()
    records.reverse()
    return {
        "archive_dir": str(ARCHIVE_DIR),
        "archive_dir_available": ARCHIVE_DIR.is_dir(),
        "same_drive_as_images": same_drive(IMAGES_DIR, ARCHIVE_DIR) if ARCHIVE_DIR.exists() else None,
        "include_images": ARCHIVE_INCLUDE_IMAGES,
        "records": [public_archive_record(r) for r in records],
        "last_verify": archive_last_verify["result"],
        "storage": image_storage_status,
    }


@app.post("/api/archives/verify")
async def verify_archives(request: Request, x_token: str | None = Header(None)):
    """Kiểm tra toàn vẹn mọi file lưu trữ: chữ ký, mã băm, chuỗi băm, đối chiếu sổ cái và CSDL."""
    require_dashboard_token(request, x_token)
    records = await db_manager.list_archive_records()
    result = await asyncio.to_thread(
        archive_store.verify_chain, [ARCHIVE_DIR], ARCHIVE_SIGNING_KEY, records
    )
    result["checked_at"] = get_now_iso()
    result["checked_label"] = format_time(result["checked_at"])
    result["count"] = len(result["items"])
    result["bad_count"] = sum(1 for item in result["items"] if not item["ok"])
    for item in result["items"]:
        item["reason_label"] = label(ARCHIVE_REASON_VI, item.get("reason"))
        item["created_label"] = format_time(item.get("created_at"))
    archive_last_verify["result"] = {
        "ok": result["ok"],
        "checked_at": result["checked_at"],
        "checked_label": result["checked_label"],
        "count": result["count"],
        "bad_count": result["bad_count"],
    }
    if result["ok"]:
        await db_manager.log_event(
            "ARCHIVE_VERIFIED", "INFO", f"Kiem tra {result['count']} file luu tru: nguyen ven"
        )
    else:
        details = "; ".join(
            [f"so {i['seq']}: {', '.join(i['problems'])}" for i in result["items"] if not i["ok"]]
            + result["problems"]
        )
        await db_manager.log_event(
            "ARCHIVE_TAMPERED", "CRITICAL", f"Kho luu tru co van de: {details}"[:2000]
        )
    return result


@app.get("/api/archives/{seq}/download")
async def download_archive(seq: int, request: Request, x_token: str | None = Header(None)):
    require_dashboard_token(request, x_token)
    record = next((r for r in await db_manager.list_archive_records() if r["seq"] == seq), None)
    if record is None:
        raise HTTPException(status_code=404, detail="Không có file lưu trữ này")
    path = Path(record["archive_dir"]) / record["file_name"]
    if not path.is_file():
        raise HTTPException(
            status_code=404, detail=f"Không tìm thấy file {record['file_name']} trong {record['archive_dir']}"
        )
    return FileResponse(path, media_type="application/zip", filename=record["file_name"])


async def broadcast_available() -> None:
    """Số chỗ trống do Backend tính (ô IR trống trừ phiên chưa được IR ô đỗ xác nhận)."""
    available = await db_manager.get_available_slots_count()
    ws_manager.state_snapshot["available"] = available
    await ws_manager.broadcast_to_dashboard(
        {
            "v": 1,
            "type": "SLOT_UPDATE",
            "slots": ws_manager.state_snapshot["slots"],
            "available": available,
            "timestamp": get_now_iso(),
        }
    )


@app.get("/api/stats")
async def get_stats():
    stats = await db_manager.get_today_stats()
    return {
        **stats,
        "available": await db_manager.get_available_slots_count(),
        "total_slots": TOTAL_SLOTS,
    }


@app.get("/api/reconcile")
async def get_reconcile():
    """Phiên TIME_UNCERTAIN chờ nhân viên nhập giờ vào/ra để tính phí."""
    return {"sessions": await db_manager.list_sessions_to_reconcile()}


@app.post("/api/sessions/{session_id}/reconcile")
async def post_reconcile_session(
    session_id: str,
    req: ReconcileRequest,
    request: Request,
    x_token: str | None = Header(None),
):
    require_dashboard_token(request, x_token)
    session = await db_manager.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Khong tim thay phien")
    if session["status"] != "TIME_UNCERTAIN":
        raise HTTPException(status_code=409, detail="Phien khong o trang thai can doi soat")
    entry_dt = datetime.fromisoformat(req.entry_time)
    exit_dt = datetime.fromisoformat(req.exit_time)
    if exit_dt < entry_dt:
        raise HTTPException(status_code=422, detail="Gio ra phai sau gio vao")
    if exit_dt > datetime.now(UTC) + timedelta(minutes=1):
        raise HTTPException(status_code=422, detail="Gio ra khong duoc o tuong lai")
    unit, price = session.get("tariff_unit"), session.get("tariff_price_vnd")
    if unit is None or price is None:
        # Phiên vào offline không có snapshot biểu phí: dùng biểu phí hiện hành, ghi rõ trong log.
        tariff = await db_manager.get_current_tariff()
        unit, price = tariff["unit"], tariff["price_vnd"]
    try:
        reconciled = await db_manager.reconcile_offline_session(
            session_id, req.entry_time, req.exit_time, req.plate, unit, price
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if reconciled is None:
        raise HTTPException(status_code=409, detail="Phien da duoc xu ly")
    await db_manager.clear_offline_pending_for(session["uid"], session["created_at"])
    await broadcast_sessions_changed("RECONCILED")
    return {"ok": True, "session": reconciled}


@app.post("/api/sessions/{session_id}/close")
async def post_force_close_session(
    session_id: str,
    req: ForceCloseRequest,
    request: Request,
    x_token: str | None = Header(None),
):
    """Nhân viên đóng một phiên (vd xe đã ra bằng mở cổng tay khi biển không khớp)."""
    require_dashboard_token(request, x_token)
    try:
        closed = await db_manager.force_close_session(
            session_id, req.charge_fee, req.reason
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if closed is None:
        raise HTTPException(
            status_code=409, detail="Phien khong ton tai hoac khong con giu cho"
        )
    await broadcast_sessions_changed("FORCE_CLOSED")
    await broadcast_available()
    await sync_whitelist_to_device("sync-close", only_if_changed=True)
    return {"ok": True, "session": closed}


def _encode_mjpeg_frame(frame, live: dict[str, Any] | None) -> bytes | None:
    display_frame = frame
    if live and live.get("plate") and (time.time() - live.get("time", 0) < 3.0):
        display_frame = frame.copy()
        bbox = live.get("bbox")
        if bbox and len(bbox) == 4 and (bbox[2] > bbox[0]) and (bbox[3] > bbox[1]):
            x1, y1, x2, y2 = bbox
            cv2.rectangle(display_frame, (x1, y1), (x2, y2), (0, 255, 0), 2)
            label = f"{live['plate']} ({int(live['confidence'] * 100)}%)"
            cv2.rectangle(
                display_frame,
                (x1, max(0, y1 - 25)),
                (x1 + len(label) * 11, y1),
                (0, 255, 0),
                -1,
            )
            cv2.putText(
                display_frame,
                label,
                (x1 + 4, max(18, y1 - 6)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (0, 0, 0),
                2,
            )

    ok, encoded = cv2.imencode(
        ".jpg", display_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 75]
    )
    if ok:
        return (
            b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + encoded.tobytes() + b"\r\n"
        )
    return None


async def mjpeg_stream(gate: str):
    while True:
        frame = camera_service.get_latest_frame(gate)
        if frame is not None:
            live = latest_live_plate.get(gate)
            chunk = await asyncio.to_thread(_encode_mjpeg_frame, frame, live)
            if chunk is not None:
                yield chunk
        await asyncio.sleep(0.08)


@app.get("/stream/entry")
async def stream_entry():
    return StreamingResponse(
        mjpeg_stream("ENTRY"), media_type="multipart/x-mixed-replace; boundary=frame"
    )


@app.get("/stream/exit")
async def stream_exit():
    return StreamingResponse(
        mjpeg_stream("EXIT"), media_type="multipart/x-mixed-replace; boundary=frame"
    )


app.mount(
    "/", StaticFiles(directory=str(BASE_DIR / "dashboard"), html=True), name="dashboard"
)


if __name__ == "__main__":
    import uvicorn

    from backend.config import HOST, PORT

    uvicorn.run("backend.app:app", host=HOST, port=PORT, reload=False)
