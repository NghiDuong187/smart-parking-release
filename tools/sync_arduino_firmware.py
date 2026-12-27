"""Đồng bộ sketch Arduino IDE từ firmware PlatformIO chính.

Chỉ ghi các file nguồn được quản lý; không đọc hoặc sửa secrets.h.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CANONICAL = ROOT / "firmware-esp32s3"
SKETCH = ROOT / "firmware-arduino-ide" / "smart_parking_esp32s3"
HEADERS = ("config.h", "system_state.h", "build_info.h")
SKETCH_INO = SKETCH / "smart_parking_esp32s3.ino"
INO_CONTENT = (
    "// Sketch Arduino IDE duoc dong bo tu firmware-esp32s3.\n"
    "// setup() va loop() chi dinh nghia trong src/main.cpp.\n"
    "// Chay: python tools/sync_arduino_firmware.py --check\n"
)
LOCAL_INCLUDE = re.compile(r'(^\s*#\s*include\s*)"([^"]+)"', re.MULTILINE)


def source_pairs() -> list[tuple[Path, Path]]:
    result = [(CANONICAL / "include" / name, SKETCH / name) for name in HEADERS]
    for source in sorted((CANONICAL / "src").rglob("*")):
        if source.is_file() and source.suffix in {".cpp", ".h"}:
            result.append(
                (source, SKETCH / "src" / source.relative_to(CANONICAL / "src"))
            )
    return result


def exported_bytes(source: Path, dest: Path) -> bytes:
    """Giữ nguyên mã; chỉnh đường dẫn include theo cây sketch của Arduino IDE."""
    raw = source.read_bytes()
    if not source.is_relative_to(CANONICAL / "src"):
        return raw

    def rewrite(match: re.Match[str]) -> str:
        header = match.group(2)
        if header in (*HEADERS, "secrets.h"):
            target = SKETCH / header
        elif (source.parent / header).is_file():
            return match.group(0)
        elif (CANONICAL / "src" / header).is_file():
            target = SKETCH / "src" / header
        else:
            return match.group(0)
        relative = os.path.relpath(target, dest.parent).replace("\\", "/")
        return f'{match.group(1)}"{relative}"'

    return LOCAL_INCLUDE.sub(rewrite, raw.decode("utf-8")).encode("utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="Báo lỗi khi bản Arduino khác source chính"
    )
    args = parser.parse_args()

    pairs = source_pairs()
    missing = [str(source) for source, _ in pairs if not source.is_file()]
    if missing:
        print("Thieu file firmware chinh: " + ", ".join(missing), file=sys.stderr)
        return 2

    expected = {dst for _, dst in pairs}
    existing = {
        p
        for p in (SKETCH / "src").rglob("*")
        if p.is_file() and p.suffix in {".cpp", ".h"}
    }
    extra = existing - expected
    if extra:
        print(
            "Co file ma ngoai nguon chinh; kiem tra thu cong truoc khi dong bo:",
            file=sys.stderr,
        )
        for path in sorted(extra):
            print(f"  {path.relative_to(ROOT)}", file=sys.stderr)
        return 2

    stale = [
        (source, dest)
        for source, dest in pairs
        if not dest.exists() or exported_bytes(source, dest) != dest.read_bytes()
    ]
    ino_stale = (
        not SKETCH_INO.exists()
        or SKETCH_INO.read_bytes() != INO_CONTENT.encode("utf-8")
    )

    if args.check:
        for _, dest in stale:
            print(f"KHAC: {dest.relative_to(ROOT)}")
        if ino_stale:
            print(f"KHAC: {SKETCH_INO.relative_to(ROOT)}")
        print(f"Kiem tra {len(pairs)} file va .ino; sai khac: {len(stale) + ino_stale}")
        return 1 if stale or ino_stale else 0

    for source, dest in stale:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(exported_bytes(source, dest))
    if ino_stale:
        SKETCH_INO.write_bytes(INO_CONTENT.encode("utf-8"))
    print(f"Dong bo {len(stale)} file nguon; cap nhat .ino: {ino_stale}")
    print("Giu nguyen secrets.h, secrets.example.h va cau hinh nguoi dung.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
