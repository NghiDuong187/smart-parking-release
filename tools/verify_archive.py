"""
Kiểm tra toàn vẹn kho lưu trữ đối soát mà không cần bật Backend.

Kiểm tra từng file .zip (chữ ký danh mục, mã băm từng file bên trong, mã băm cả file), sổ cái
`so-cai-luu-tru.jsonl` (chữ ký từng dòng), chuỗi mã băm giữa các file và đối chiếu với bảng
ArchiveLog trong CSDL. Dùng khóa ARCHIVE_SIGNING_KEY trong backend/.env.

Cách dùng:
    .venv\\Scripts\\python tools\\verify_archive.py                 (thư mục ARCHIVE_DIR trong .env)
    .venv\\Scripts\\python tools\\verify_archive.py E:\\LuuTru        (thư mục khác, vd USB)
    .venv\\Scripts\\python tools\\verify_archive.py --no-db          (chỉ dựa vào sổ cái, khi không có CSDL)
Mã thoát: 0 = nguyên vẹn, 1 = có vấn đề.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import archive_store
from backend.config import ARCHIVE_DIR, ARCHIVE_SIGNING_KEY, DB_PATH


def load_db_records(db_path: Path) -> list[dict]:
    if not db_path.is_file():
        return []
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("SELECT * FROM ArchiveLog ORDER BY seq").fetchall()
        except sqlite3.OperationalError:
            return []
    return [dict(row) for row in rows]


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("archive_dir", nargs="?", type=Path, default=ARCHIVE_DIR)
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--no-db", action="store_true", help="không đối chiếu với CSDL")
    args = parser.parse_args()

    records = [] if args.no_db else load_db_records(args.db)
    if args.no_db:
        print("Bỏ qua đối chiếu CSDL (--no-db).")
    elif not records:
        print(f"CSDL {args.db} chưa có bản ghi lưu trữ nào.")
    if args.archive_dir != ARCHIVE_DIR and records:
        # Kiểm tra bản sao ở nơi khác (vd USB): tìm file trong thư mục được chỉ định.
        records = [{**record, "archive_dir": str(args.archive_dir)} for record in records]

    result = archive_store.verify_chain(
        [args.archive_dir], ARCHIVE_SIGNING_KEY, records, check_db=not args.no_db
    )
    print(f"Thư mục: {', '.join(result['archive_dirs'])}")
    if not result["items"]:
        print("Không có file lưu trữ nào.")
    for item in result["items"]:
        status = "NGUYÊN VẸN" if item["ok"] else "CÓ VẤN ĐỀ"
        print(f"  #{item['seq']:<4} {item['file_name']:<45} {status}")
        for problem in item["problems"]:
            print(f"        - {problem}")
    for problem in result["problems"]:
        print(f"  ! {problem}")
    if result["ok"]:
        print(f"Kết quả: {len(result['items'])} file nguyên vẹn, chuỗi mã băm liền mạch.")
        return 0
    bad = sum(1 for item in result["items"] if not item["ok"])
    print(f"Kết quả: PHÁT HIỆN VẤN ĐỀ ({bad} file, {len(result['problems'])} lỗi chung).")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
