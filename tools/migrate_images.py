"""
Chuyển ảnh giao dịch cũ (JPEG ở gốc data/images) sang định dạng mới:
nén theo IMAGE_FORMAT/chất lượng trong config.py và đặt vào thư mục ngày YYYY/MM/DD
(theo thời điểm sửa file gốc), đồng thời cập nhật URL trong ParkingSession.

An toàn:
- Mặc định chỉ chạy thử (in số liệu, không ghi gì). Thêm --apply để thực hiện.
- Từ chối chạy khi Backend đang mở cổng (tránh tranh chấp ghi SQLite và ảnh đang hiển thị).
- Sao lưu CSDL (SQLite backup API) trước khi sửa.
- Chỉ xóa file JPEG cũ sau khi file mới đã ghi xong và CSDL đã cập nhật thành công.
- Giữ nguyên thời điểm sửa file để chính sách hạn lưu tính đúng tuổi ảnh.
- Chỉ đụng ảnh giao dịch EN-*/EX-*; không đụng ảnh preview live_* hay ảnh mẫu kiểm thử.

Cách dùng:
    .venv\\Scripts\\python tools\\migrate_images.py            (chạy thử)
    .venv\\Scripts\\python tools\\migrate_images.py --apply    (thực hiện)
"""

from __future__ import annotations

import argparse
import os
import socket
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cv2

from backend import image_store
from backend.config import DB_PATH, IMAGE_FORMAT, IMAGES_DIR, PORT
from backend.database import TZ_VN

LEGACY_SUFFIXES = {".jpg", ".jpeg"}


def backend_is_running(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def legacy_files(images_dir: Path) -> list[Path]:
    """Ảnh giao dịch JPEG nằm trực tiếp ở gốc (bố cục cũ)."""
    return sorted(
        path
        for path in images_dir.iterdir()
        if path.is_file()
        and path.suffix.lower() in LEGACY_SUFFIXES
        and image_store.TRANSACTION_IMAGE_RE.match(path.name)
    )


def kind_of(path: Path) -> str:
    return "crop" if path.stem.endswith("_crop") else "frame"


def backup_database(db_path: Path) -> Path:
    stamp = datetime.now(TZ_VN).strftime("%Y%m%d%H%M%S")
    target = db_path.with_name(f"{db_path.stem}.before_image_migration_{stamp}{db_path.suffix}")
    with sqlite3.connect(db_path) as source, sqlite3.connect(target) as dest:
        source.backup(dest)
    return target


def update_database(db_path: Path, mapping: dict[str, str]) -> int:
    changed = 0
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA busy_timeout=5000")
        for old_url, new_url in mapping.items():
            for column in ("entry_image", "exit_image"):
                cursor = conn.execute(
                    f"UPDATE ParkingSession SET {column} = ? WHERE {column} = ?",
                    (new_url, old_url),
                )
                changed += cursor.rowcount
        conn.commit()
    return changed


def mb(size: int) -> str:
    return f"{size / (1024 * 1024):.2f} MB"


def main() -> int:
    # Console Windows mặc định cp1252 không in được tiếng Việt.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="thực hiện chuyển đổi (mặc định chỉ chạy thử)")
    parser.add_argument("--images-dir", type=Path, default=IMAGES_DIR)
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--port", type=int, default=PORT, help="cổng Backend để kiểm tra đang chạy")
    args = parser.parse_args()

    images_dir: Path = args.images_dir
    if not images_dir.is_dir():
        print(f"Không thấy thư mục ảnh: {images_dir}")
        return 1
    if args.apply and backend_is_running(args.port):
        print(f"Backend đang chạy ở cổng {args.port}. Hãy tắt Backend rồi chạy lại.")
        return 2

    files = legacy_files(images_dir)
    print(f"Thư mục ảnh : {images_dir}")
    print(f"CSDL        : {args.db}")
    print(f"Định dạng   : {IMAGE_FORMAT}")
    print(f"Số ảnh cũ   : {len(files)}")
    if not files:
        print("Không có ảnh nào cần chuyển.")
        return 0

    before_total = 0
    after_total = 0
    unreadable: list[Path] = []
    plan: list[tuple[Path, object, str, float]] = []
    for path in files:
        img = cv2.imread(str(path))
        if img is None:
            unreadable.append(path)
            continue
        mtime = path.stat().st_mtime
        encoded = image_store.encode_image(img, kind_of(path))
        if encoded is None:
            unreadable.append(path)
            continue
        before_total += path.stat().st_size
        after_total += len(encoded[0])
        plan.append((path, img, kind_of(path), mtime))

    print(f"Dung lượng  : {mb(before_total)} -> {mb(after_total)}", end="")
    if after_total:
        print(f" (nhỏ hơn {before_total / after_total:.1f} lần)")
    else:
        print()
    if unreadable:
        print(f"Bỏ qua {len(unreadable)} file không đọc được: {', '.join(p.name for p in unreadable)}")

    if not args.apply:
        print("Chạy thử: chưa ghi gì. Thêm --apply để thực hiện.")
        return 0

    db_exists = args.db.is_file()
    if db_exists:
        print(f"Đã sao lưu CSDL: {backup_database(args.db)}")

    mapping: dict[str, str] = {}
    written: list[Path] = []
    try:
        for path, img, kind, mtime in plan:
            when = datetime.fromtimestamp(mtime, TZ_VN)
            new_url = image_store.save_image(images_dir, img, kind, path.stem, when)
            if new_url is None:
                raise RuntimeError(f"Không ghi được ảnh mới cho {path.name}")
            new_path = image_store.url_to_path(images_dir, new_url)
            os.utime(new_path, (mtime, mtime))
            written.append(new_path)
            mapping[f"/images/{path.name}"] = new_url
        changed = update_database(args.db, mapping) if db_exists else 0
    except Exception:
        # Chưa xóa gì: gỡ các file mới đã ghi để giữ nguyên trạng thái ban đầu.
        for new_path in written:
            new_path.unlink(missing_ok=True)
        image_store.remove_empty_date_dirs(images_dir)
        raise

    removed = 0
    for path, _img, _kind, _mtime in plan:
        try:
            path.unlink()
            removed += 1
        except OSError as exc:
            print(f"Không xóa được {path.name}: {exc}")
    print(f"Đã chuyển {len(written)} ảnh, cập nhật {changed} ô trong CSDL, xóa {removed} file cũ.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
