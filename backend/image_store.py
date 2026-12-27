"""
Lưu trữ ảnh giao dịch (ảnh toàn cảnh và ảnh cắt biển số).

- Nén ảnh trước khi ghi (WebP hoặc JPEG, chất lượng đặt trong config.py).
- Ảnh giao dịch nằm trong thư mục theo ngày: IMAGES_DIR/YYYY/MM/DD/<tên>.<đuôi>.
- Ghi qua file tạm rồi đổi tên, nên không bao giờ có file ghi dở.
- Dọn ảnh: chỉ đụng tới ảnh giao dịch `EN-*`/`EX-*` (không xóa ảnh preview `live_*`
  hay ảnh mẫu kiểm thử), không xóa ảnh được bảo vệ, không xóa ảnh mới hơn ngưỡng tối thiểu.

Mọi hàm nhận thư mục gốc `root` làm tham số để kiểm thử được với thư mục tạm.
Các hàm ghi/xóa là hàm đồng bộ (I/O đĩa): Backend gọi qua `asyncio.to_thread`.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

import cv2
import numpy as np

from backend.config import (
    IMAGE_CROP_QUALITY,
    IMAGE_FORMAT,
    IMAGE_FRAME_MAX_SIDE,
    IMAGE_FRAME_QUALITY,
)
from backend.database import TZ_VN

logger = logging.getLogger(__name__)

URL_PREFIX = "/images/"
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".webp"}
# transaction_id do ESP32 sinh: "{EN|EX}-{boot_id}-{counter}" (docs/PROTOCOL.md).
TRANSACTION_IMAGE_RE = re.compile(r"^E[NX]-[A-Za-z0-9-]+_(frame|crop)\.(jpg|jpeg|webp)$")

ImageKind = Literal["frame", "crop"]


def image_extension(fmt: str = IMAGE_FORMAT) -> str:
    return ".webp" if fmt == "webp" else ".jpg"


def encode_params(kind: ImageKind, fmt: str = IMAGE_FORMAT) -> list[int]:
    quality = IMAGE_FRAME_QUALITY if kind == "frame" else IMAGE_CROP_QUALITY
    quality = max(1, min(100, int(quality)))
    if fmt == "webp":
        return [int(cv2.IMWRITE_WEBP_QUALITY), quality]
    return [int(cv2.IMWRITE_JPEG_QUALITY), quality]


def shrink_to_max_side(img: np.ndarray, max_side: int) -> np.ndarray:
    """Thu nhỏ giữ tỉ lệ để cạnh dài <= max_side. Không bao giờ phóng to."""
    if max_side <= 0:
        return img
    height, width = img.shape[:2]
    longest = max(height, width)
    if longest <= max_side:
        return img
    scale = max_side / longest
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    return cv2.resize(img, size, interpolation=cv2.INTER_AREA)


def encode_image(img: np.ndarray, kind: ImageKind, fmt: str = IMAGE_FORMAT) -> tuple[bytes, str] | None:
    """Nén ảnh thành bytes. WebP lỗi (bản OpenCV không hỗ trợ) thì tự quay về JPEG."""
    if kind == "frame":
        img = shrink_to_max_side(img, IMAGE_FRAME_MAX_SIDE)
    ext = image_extension(fmt)
    ok, buffer = cv2.imencode(ext, img, encode_params(kind, fmt))
    if not ok and fmt == "webp":
        logger.warning("Khong nen duoc anh WebP, chuyen sang JPEG")
        ext = image_extension("jpg")
        ok, buffer = cv2.imencode(ext, img, encode_params(kind, "jpg"))
    if not ok:
        return None
    return buffer.tobytes(), ext


def date_subdir(when: datetime) -> str:
    return f"{when:%Y}/{when:%m}/{when:%d}"


def path_to_url(root: Path, path: Path) -> str:
    return URL_PREFIX + path.resolve().relative_to(root.resolve()).as_posix()


def url_to_path(root: Path, url: str | None) -> Path | None:
    """
    Đổi URL `/images/...` thành đường dẫn file trong `root`.
    Trả None nếu URL không hợp lệ hoặc trỏ ra ngoài `root` (chặn path traversal).
    """
    if not url or not isinstance(url, str):
        return None
    clean = url.split("?", 1)[0].split("#", 1)[0]
    if not clean.startswith(URL_PREFIX):
        return None
    relative = clean[len(URL_PREFIX):]
    if not relative or "\\" in relative or "\x00" in relative:
        return None
    root_resolved = root.resolve()
    path = (root_resolved / relative).resolve()
    if path == root_resolved or not path.is_relative_to(root_resolved):
        return None
    return path


def save_image(
    root: Path,
    img: np.ndarray | None,
    kind: ImageKind,
    name: str,
    when: datetime | None = None,
    dated: bool = True,
    fmt: str = IMAGE_FORMAT,
) -> str | None:
    """
    Nén và ghi ảnh, trả URL `/images/...` hoặc None nếu ảnh rỗng/ghi lỗi.
    `name` là tên file không có đuôi. `dated=False` ghi thẳng vào `root` (ảnh preview live).
    """
    if img is None or img.size == 0:
        return None
    encoded = encode_image(img, kind, fmt)
    if encoded is None:
        logger.error("Khong nen duoc anh %s", name)
        return None
    data, ext = encoded
    target_dir = root
    if dated:
        target_dir = root / date_subdir(when or datetime.now(TZ_VN))
    target = target_dir / f"{name}{ext}"
    tmp = target_dir / f".{name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(data)
        os.replace(tmp, target)
    except OSError:
        logger.exception("Loi ghi anh %s", target)
        tmp.unlink(missing_ok=True)
        return None
    return path_to_url(root, target)


def companion_paths(path: Path) -> list[Path]:
    """Ảnh crop và ảnh frame cùng giao dịch luôn đi cùng nhau (cùng thư mục, cùng đuôi)."""
    name = path.name
    if "_crop." in name:
        return [path.with_name(name.replace("_crop.", "_frame.", 1))]
    if "_frame." in name:
        return [path.with_name(name.replace("_frame.", "_crop.", 1))]
    return []


def iter_transaction_images(root: Path) -> Iterator[Path]:
    """Duyệt đệ quy mọi ảnh giao dịch EN-*/EX-* (gốc và thư mục ngày)."""
    if not root.is_dir():
        return
    for dirpath, _dirnames, filenames in os.walk(root):
        for filename in filenames:
            if TRANSACTION_IMAGE_RE.match(filename):
                yield Path(dirpath) / filename


def remove_empty_date_dirs(root: Path) -> None:
    """Xóa thư mục ngày/tháng/năm đã rỗng, không bao giờ xóa `root`."""
    root_resolved = root.resolve()
    for dirpath, _dirnames, _filenames in os.walk(root_resolved, topdown=False):
        path = Path(dirpath)
        if path == root_resolved:
            continue
        # Chỉ xóa thư mục ngày (YYYY, YYYY/MM, YYYY/MM/DD), không đụng thư mục khác.
        if not all(part.isdigit() for part in path.relative_to(root_resolved).parts):
            continue
        try:
            path.rmdir()
        except OSError:
            # Thư mục còn file (hoặc bị khóa trên Windows): để nguyên.
            pass


def delete_paths(paths: Iterable[Path]) -> tuple[list[Path], int]:
    """Xóa các file, trả (danh sách đã xóa, tổng byte giải phóng)."""
    deleted: list[Path] = []
    freed = 0
    for path in paths:
        try:
            size = path.stat().st_size
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError:
            logger.warning("Khong xoa duoc anh %s (dang bi khoa?)", path)
            continue
        deleted.append(path)
        freed += size
    return deleted, freed


@dataclass
class PlannedDeletion:
    path: Path
    url: str
    size: int
    mtime: float
    reason: str  # RETENTION | QUOTA | DISK_LOW


@dataclass
class CleanupPlan:
    """Danh sách ảnh sẽ bị xóa, lập trước để kịp tạo file lưu trữ rồi mới xóa."""

    items: list[PlannedDeletion] = field(default_factory=list)
    total_files: int = 0
    total_bytes: int = 0
    disk_free_bytes: int | None = None
    min_free_bytes: int = 0
    # Sau khi xóa hết các ảnh trong kế hoạch, ổ đĩa vẫn thiếu chỗ (ảnh còn lại đều được bảo vệ).
    disk_still_low: bool = False

    def count(self, reason: str) -> int:
        return sum(1 for item in self.items if item.reason == reason)

    @property
    def planned_bytes(self) -> int:
        return sum(item.size for item in self.items)


@dataclass
class CleanupReport:
    deleted_urls: list[str] = field(default_factory=list)
    freed_bytes: int = 0
    expired_count: int = 0
    quota_count: int = 0
    disk_count: int = 0
    remaining_files: int = 0
    remaining_bytes: int = 0
    disk_free_bytes: int | None = None
    disk_still_low: bool = False

    def as_dict(self) -> dict:
        return {
            "deleted": len(self.deleted_urls),
            "expired": self.expired_count,
            "quota": self.quota_count,
            "disk_low": self.disk_count,
            "freed_mb": round(self.freed_bytes / (1024 * 1024), 2),
            "remaining_files": self.remaining_files,
            "remaining_mb": round(self.remaining_bytes / (1024 * 1024), 2),
            "disk_free_mb": (
                None if self.disk_free_bytes is None
                else round(self.disk_free_bytes / (1024 * 1024), 1)
            ),
            "disk_still_low": self.disk_still_low,
        }


def protected_path_set(root: Path, protected_urls: Iterable[str | None]) -> set[Path]:
    protected: set[Path] = set()
    for url in protected_urls:
        path = url_to_path(root, url)
        if path is None:
            continue
        protected.add(path)
        protected.update(p.resolve() for p in companion_paths(path))
    return protected


def disk_free_bytes(path: Path) -> int | None:
    """Dung lượng trống của ổ chứa `path`; None nếu không đo được."""
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def plan_cleanup(
    root: Path,
    protected_urls: Iterable[str | None],
    now: float,
    retention_days: int,
    max_total_bytes: int,
    min_age_s: float,
    min_free_bytes: int = 0,
    free_bytes: int | None = None,
) -> CleanupPlan:
    """
    Chọn ảnh giao dịch cần xóa (CHƯA xóa gì).

    1. RETENTION: không được bảo vệ, cũ hơn `retention_days` ngày (theo mtime).
       `retention_days <= 0` tắt bước này.
    2. QUOTA: tổng dung lượng còn lại > `max_total_bytes` ⇒ thêm ảnh cũ nhất tới khi đủ.
       `max_total_bytes <= 0` tắt bước này.
    3. DISK_LOW: dung lượng trống của ổ (cộng phần sắp giải phóng) < `min_free_bytes` ⇒
       thêm ảnh cũ nhất tới khi đủ. `min_free_bytes <= 0` tắt bước này.
       `free_bytes` để kiểm thử; None thì đo ổ chứa `root`.
    Ảnh được bảo vệ (và ảnh cùng cặp) hoặc mới hơn `min_age_s` giây không bao giờ bị chọn.
    """
    protected = protected_path_set(root, protected_urls)
    entries: list[tuple[float, int, Path]] = []
    for path in iter_transaction_images(root):
        try:
            stat = path.stat()
        except OSError:
            continue
        entries.append((stat.st_mtime, stat.st_size, path.resolve()))
    entries.sort(key=lambda item: item[0])

    plan = CleanupPlan(
        total_files=len(entries),
        total_bytes=sum(size for _mtime, size, _path in entries),
        min_free_bytes=max(0, min_free_bytes),
    )
    chosen: set[Path] = set()

    def deletable(mtime: float, path: Path) -> bool:
        return path not in protected and path not in chosen and now - mtime >= min_age_s

    def choose(mtime: float, size: int, path: Path, reason: str) -> None:
        chosen.add(path)
        plan.items.append(PlannedDeletion(path, path_to_url(root, path), size, mtime, reason))

    if retention_days > 0:
        retention_s = retention_days * 86400
        for mtime, size, path in entries:
            if now - mtime >= retention_s and deletable(mtime, path):
                choose(mtime, size, path, "RETENTION")

    remaining = plan.total_bytes - plan.planned_bytes
    if max_total_bytes > 0 and remaining > max_total_bytes:
        for mtime, size, path in entries:
            if remaining <= max_total_bytes:
                break
            if deletable(mtime, path):
                choose(mtime, size, path, "QUOTA")
                remaining -= size

    if plan.min_free_bytes > 0:
        measured = disk_free_bytes(root) if free_bytes is None else free_bytes
        plan.disk_free_bytes = measured
        if measured is not None:
            expected_free = measured + plan.planned_bytes
            for mtime, size, path in entries:
                if expected_free >= plan.min_free_bytes:
                    break
                if deletable(mtime, path):
                    choose(mtime, size, path, "DISK_LOW")
                    expected_free += size
            plan.disk_still_low = expected_free < plan.min_free_bytes
    return plan


def apply_cleanup(root: Path, plan: CleanupPlan) -> CleanupReport:
    """Xóa các ảnh trong kế hoạch. File không xóa được (bị khóa) được bỏ qua, lần sau xử lý."""
    deleted, freed = delete_paths(item.path for item in plan.items)
    deleted_set = set(deleted)
    report = CleanupReport(
        deleted_urls=[item.url for item in plan.items if item.path in deleted_set],
        freed_bytes=freed,
        expired_count=sum(1 for i in plan.items if i.reason == "RETENTION" and i.path in deleted_set),
        quota_count=sum(1 for i in plan.items if i.reason == "QUOTA" and i.path in deleted_set),
        disk_count=sum(1 for i in plan.items if i.reason == "DISK_LOW" and i.path in deleted_set),
        remaining_files=plan.total_files - len(deleted),
        remaining_bytes=plan.total_bytes - freed,
        disk_free_bytes=(
            None if plan.disk_free_bytes is None else plan.disk_free_bytes + freed
        ),
        disk_still_low=plan.disk_still_low,
    )
    if deleted:
        remove_empty_date_dirs(root)
    return report


def cleanup(
    root: Path,
    protected_urls: Iterable[str | None],
    now: float,
    retention_days: int,
    max_total_bytes: int,
    min_age_s: float,
    min_free_bytes: int = 0,
    free_bytes: int | None = None,
) -> CleanupReport:
    """Lập kế hoạch rồi xóa ngay (không lưu trữ). Backend dùng plan_cleanup + apply_cleanup."""
    plan = plan_cleanup(
        root, protected_urls, now, retention_days, max_total_bytes, min_age_s,
        min_free_bytes, free_bytes,
    )
    return apply_cleanup(root, plan)


def delete_all_transaction_images(root: Path, extra_urls: Iterable[str | None] = ()) -> int:
    """
    Dùng cho chức năng reset dữ liệu: xóa mọi ảnh giao dịch (gốc và thư mục ngày),
    ảnh preview `live_*` ở gốc và các file được liệt kê trong `extra_urls` (kèm ảnh cùng cặp).
    """
    root_resolved = root.resolve()
    candidates: set[Path] = set()
    for url in extra_urls:
        path = url_to_path(root, url)
        if path is None:
            continue
        candidates.add(path)
        candidates.update(p.resolve() for p in companion_paths(path))
    candidates.update(path.resolve() for path in iter_transaction_images(root))
    if root.is_dir():
        candidates.update(
            path.resolve()
            for path in root.glob("live_*")
            if path.suffix.lower() in IMAGE_SUFFIXES
        )
    existing = [
        path
        for path in candidates
        if path.is_file() and path.is_relative_to(root_resolved)
    ]
    deleted, _freed = delete_paths(existing)
    if deleted:
        remove_empty_date_dirs(root)
    return len(deleted)
