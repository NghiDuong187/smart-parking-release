"""
Lưu trữ đối soát chống sửa (tamper-evident).

Trước khi Backend xóa ảnh/dữ liệu, mọi thứ sắp bị xóa được đóng vào MỘT file .zip:
- các bảng CSV tiếng Việt (UTF-8 có BOM) để người đọc, `dữ-liệu-gốc.json` để máy đối soát,
  thư mục `ảnh/` chứa ảnh sắp xóa (nếu bật), `đọc-tôi.txt` hướng dẫn kiểm tra;
- `danh-mục.json`: số thứ tự, lý do, thời điểm, mã băm của file lưu trữ TRƯỚC (chuỗi băm) và
  SHA-256 + kích thước của từng file bên trong;
- `chữ-ký.txt`: HMAC-SHA256 của `danh-mục.json` bằng khóa bí mật ARCHIVE_SIGNING_KEY.

Ba nơi ghi nhận mỗi file lưu trữ: chính file zip (đặt chỉ đọc), sổ cái `so-cai-luu-tru.jsonl`
(mỗi dòng có HMAC riêng) và bảng ArchiveLog trong CSDL. Sửa bất kỳ byte nào, xóa hay thay một
file ở giữa chuỗi đều bị `verify_chain` phát hiện.

Giới hạn (ghi trong báo cáo): người có cả quyền quản trị máy lẫn khóa bí mật vẫn có thể làm
giả toàn bộ. Muốn chặn cả trường hợp này phải chép file lưu trữ ra ngoài máy (USB, đám mây).

Các hàm ở đây là hàm đồng bộ (I/O đĩa): Backend gọi qua `asyncio.to_thread`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
import time
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.excel_io import build_csv
from backend.labels_vi import ARCHIVE_REASON_VI, format_time, label

FORMAT_VERSION = 1
MANIFEST_NAME = "danh-mục.json"
SIGNATURE_NAME = "chữ-ký.txt"
README_NAME = "đọc-tôi.txt"
RAW_DATA_NAME = "dữ-liệu-gốc.json"
IMAGE_FOLDER = "ảnh"
LEDGER_NAME = "so-cai-luu-tru.jsonl"
ARCHIVE_PREFIX = "luu-tru_"

README_TEXT = """FILE LƯU TRỮ ĐỐI SOÁT - BÃI ĐỖ XE THÔNG MINH

File này được hệ thống tạo tự động trước khi xóa ảnh hoặc dữ liệu, để đối soát về sau.

Nội dung:
- danh-mục.json : số thứ tự, lý do, thời điểm tạo, mã băm file lưu trữ trước đó và
                  mã băm SHA-256 của từng file bên trong.
- chữ-ký.txt    : chữ ký HMAC-SHA256 của danh-mục.json (cần khóa bí mật của hệ thống).
- *.csv         : bảng dữ liệu tiếng Việt, mở bằng Excel.
- dữ-liệu-gốc.json : dữ liệu nguyên gốc trong CSDL (dùng cho máy đối soát).
- ảnh/          : ảnh biển số/toàn cảnh đã bị xóa khỏi hệ thống (nếu bật lưu ảnh).

Cách kiểm tra file có bị sửa hay không:
    .venv\\Scripts\\python tools\\verify_archive.py <thư mục lưu trữ>
hoặc mở Dashboard > Kho lưu trữ > Kiểm tra toàn vẹn.
Chỉ cần sửa một byte bất kỳ (kể cả trong ảnh) là kết quả kiểm tra báo "Bị sửa".
"""


class ArchiveError(RuntimeError):
    """Không tạo được hoặc không xác minh được file lưu trữ."""


@dataclass
class ArchiveRecord:
    seq: int
    file_name: str
    sha256: str
    prev_sha256: str | None
    created_at: str
    reason: str
    session_count: int
    image_count: int
    event_count: int
    size_bytes: int
    last_event_id: int | None = None
    archive_dir: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class VerifyResult:
    file_name: str
    ok: bool
    seq: int | None = None
    problems: list[str] = field(default_factory=list)
    manifest: dict | None = None


def sign(key: str, data: bytes) -> str:
    return hmac.new(key.encode("utf-8"), data, hashlib.sha256).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def archive_file_name(seq: int, when: datetime) -> str:
    return f"{ARCHIVE_PREFIX}{seq:06d}_{when:%Y-%m-%d_%H%M%S}.zip"


def _canonical(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _ledger_line(record: ArchiveRecord, key: str) -> str:
    entry = {
        "seq": record.seq,
        "file_name": record.file_name,
        "sha256": record.sha256,
        "prev_sha256": record.prev_sha256,
        "created_at": record.created_at,
        "reason": record.reason,
    }
    entry["hmac"] = sign(key, _canonical(entry))
    return json.dumps(entry, ensure_ascii=False, sort_keys=True)


def build_archive(
    archive_dir: Path,
    *,
    seq: int,
    reason: str,
    prev_sha256: str | None,
    key: str,
    when: datetime,
    tables: dict[str, tuple[list[str], list[list[Any]]]],
    raw_data: dict[str, Any],
    images: list[tuple[Path, str]],
    session_count: int,
    event_count: int,
    last_event_id: int | None,
) -> ArchiveRecord:
    """
    Tạo file lưu trữ, đặt chỉ đọc, ghi sổ cái rồi xác minh lại ngay.

    `tables`: tên file CSV (có đuôi) → (tiêu đề, các dòng). `images`: (đường dẫn ảnh, tên
    tương đối bên trong thư mục `ảnh/`). Ảnh không đọc được thì báo lỗi, không bỏ qua im lặng.
    Lỗi bất kỳ ⇒ ArchiveError và không để lại file dở dang.
    """
    if not key:
        raise ArchiveError("Thiếu khóa ký ARCHIVE_SIGNING_KEY")
    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ArchiveError(f"Không tạo được thư mục lưu trữ {archive_dir}: {exc}") from exc

    file_name = archive_file_name(seq, when)
    target = archive_dir / file_name
    if target.exists():
        raise ArchiveError(f"File lưu trữ {file_name} đã tồn tại")
    tmp = archive_dir / f".{file_name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    files_meta: list[dict] = []

    def add(zf: zipfile.ZipFile, name: str, data: bytes, compress: bool = True) -> None:
        method = zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED
        zf.writestr(zipfile.ZipInfo(name, date_time=when.timetuple()[:6]), data, compress_type=method)
        files_meta.append({"tên": name, "kích_thước": len(data), "sha256": sha256_bytes(data)})

    try:
        with zipfile.ZipFile(tmp, "w") as zf:
            add(zf, README_NAME, README_TEXT.encode("utf-8"))
            for csv_name, (headers, rows) in tables.items():
                add(zf, csv_name, build_csv(headers, rows))
            add(
                zf,
                RAW_DATA_NAME,
                json.dumps(raw_data, ensure_ascii=False, indent=2, default=str).encode("utf-8"),
            )
            for image_path, relative in images:
                try:
                    data = image_path.read_bytes()
                except OSError as exc:
                    raise ArchiveError(f"Không đọc được ảnh {image_path}: {exc}") from exc
                add(zf, f"{IMAGE_FOLDER}/{relative}", data, compress=False)

            manifest = {
                "phiên_bản_định_dạng": FORMAT_VERSION,
                "số_thứ_tự": seq,
                "tên_file": file_name,
                "tạo_lúc": when.isoformat(),
                "tạo_lúc_hiển_thị": format_time(when.isoformat()),
                "lý_do": reason,
                "lý_do_mô_tả": label(ARCHIVE_REASON_VI, reason),
                "mã_băm_file_trước": prev_sha256,
                "số_phiên": session_count,
                "số_ảnh": len(images),
                "số_sự_kiện": event_count,
                "tệp": files_meta,
            }
            manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode(
                "utf-8"
            )
            zf.writestr(zipfile.ZipInfo(MANIFEST_NAME, date_time=when.timetuple()[:6]), manifest_bytes)
            signature = f"HMAC-SHA256\n{sign(key, manifest_bytes)}\n".encode()
            zf.writestr(zipfile.ZipInfo(SIGNATURE_NAME, date_time=when.timetuple()[:6]), signature)
        os.replace(tmp, target)
    except ArchiveError:
        tmp.unlink(missing_ok=True)
        raise
    except Exception as exc:
        tmp.unlink(missing_ok=True)
        raise ArchiveError(f"Không ghi được file lưu trữ: {exc}") from exc

    try:
        os.chmod(target, stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)
        record = ArchiveRecord(
            seq=seq,
            file_name=file_name,
            sha256=sha256_file(target),
            prev_sha256=prev_sha256,
            created_at=when.isoformat(),
            reason=reason,
            session_count=session_count,
            image_count=len(images),
            event_count=event_count,
            size_bytes=target.stat().st_size,
            last_event_id=last_event_id,
            archive_dir=str(archive_dir),
        )
        check = verify_archive(target, key, record.sha256)
        if not check.ok:
            raise ArchiveError("File vừa tạo không xác minh được: " + "; ".join(check.problems))
        with (archive_dir / LEDGER_NAME).open("a", encoding="utf-8", newline="\n") as ledger:
            ledger.write(_ledger_line(record, key) + "\n")
            ledger.flush()
            os.fsync(ledger.fileno())
    except ArchiveError:
        _remove_readonly(target)
        raise
    except OSError as exc:
        _remove_readonly(target)
        raise ArchiveError(f"Không hoàn tất file lưu trữ: {exc}") from exc
    return record


def _remove_readonly(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        path.unlink(missing_ok=True)
    except OSError:
        pass


def verify_archive(path: Path, key: str, expected_sha256: str | None = None) -> VerifyResult:
    """Kiểm tra một file lưu trữ: mã băm cả file, chữ ký danh mục, mã băm từng file bên trong."""
    result = VerifyResult(file_name=path.name, ok=False)
    if not path.is_file():
        result.problems.append("Không tìm thấy file")
        return result
    if expected_sha256 is not None:
        actual = sha256_file(path)
        if actual != expected_sha256:
            result.problems.append("Mã băm cả file không khớp với sổ cái/CSDL (file đã bị thay đổi)")
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            if MANIFEST_NAME not in names or SIGNATURE_NAME not in names:
                result.problems.append("Thiếu danh mục hoặc chữ ký")
                return result
            manifest_bytes = zf.read(MANIFEST_NAME)
            signature_lines = zf.read(SIGNATURE_NAME).decode("utf-8", "replace").split()
            expected_sig = sign(key, manifest_bytes)
            if len(signature_lines) < 2 or not hmac.compare_digest(signature_lines[-1], expected_sig):
                result.problems.append("Chữ ký không hợp lệ (danh mục bị sửa hoặc sai khóa)")
            manifest = json.loads(manifest_bytes.decode("utf-8"))
            result.manifest = manifest
            result.seq = manifest.get("số_thứ_tự")
            listed = {item["tên"]: item for item in manifest.get("tệp", [])}
            for name, item in listed.items():
                if name not in names:
                    result.problems.append(f"Thiếu file bên trong: {name}")
                    continue
                data = zf.read(name)
                if len(data) != item.get("kích_thước") or sha256_bytes(data) != item.get("sha256"):
                    result.problems.append(f"File bên trong bị sửa: {name}")
            extra = names - set(listed) - {MANIFEST_NAME, SIGNATURE_NAME}
            for name in sorted(extra):
                result.problems.append(f"File lạ được thêm vào: {name}")
    except (zipfile.BadZipFile, json.JSONDecodeError, KeyError, UnicodeDecodeError) as exc:
        result.problems.append(f"File hỏng, không đọc được: {exc}")
        return result
    except OSError as exc:
        result.problems.append(f"Lỗi đọc file: {exc}")
        return result
    result.ok = not result.problems
    return result


def read_ledger(archive_dir: Path, key: str) -> tuple[list[dict], list[str]]:
    """Đọc sổ cái; trả (các dòng hợp lệ về cú pháp, các vấn đề phát hiện được)."""
    path = archive_dir / LEDGER_NAME
    entries: list[dict] = []
    problems: list[str] = []
    if not path.is_file():
        return entries, problems
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            problems.append(f"Sổ cái dòng {line_no} hỏng")
            continue
        claimed = entry.pop("hmac", "")
        if not hmac.compare_digest(str(claimed), sign(key, _canonical(entry))):
            problems.append(f"Sổ cái dòng {line_no} bị sửa (sai chữ ký)")
        entries.append(entry)
    return entries, problems


def next_sequence(archive_dir: Path, key: str, db_last: dict | None) -> tuple[int, str | None]:
    """
    Số thứ tự và mã băm "file trước" cho file lưu trữ kế tiếp.
    Lấy bản ghi mới nhất giữa CSDL và sổ cái (phòng trường hợp lần trước ghi được file và
    sổ cái nhưng chưa kịp ghi CSDL): chuỗi băm không bao giờ bị nối sai chỗ.
    """
    candidates = [db_last] if db_last else []
    ledger, _problems = read_ledger(archive_dir, key)
    if ledger:
        candidates.append(max(ledger, key=lambda entry: entry.get("seq", 0)))
    if not candidates:
        return 1, None
    last = max(candidates, key=lambda entry: int(entry.get("seq", 0)))
    return int(last["seq"]) + 1, last["sha256"]


def verify_chain(
    archive_dirs: list[Path], key: str, db_records: list[dict], check_db: bool = True
) -> dict:
    """
    Kiểm tra toàn bộ kho lưu trữ: từng file, sổ cái, chuỗi băm và đối chiếu với CSDL.
    `archive_dirs`: thư mục lưu trữ hiện tại và các thư mục cũ (nếu đã đổi ARCHIVE_DIR);
    mỗi file được tìm ở thư mục CSDL ghi nhận, không có thì ở thư mục chứa sổ cái của nó.
    `check_db=False`: chỉ dựa vào sổ cái (kiểm tra bản sao trên USB khi không có CSDL).
    Trả {"ok", "items": [...], "problems": [...], "archive_dirs": [...]}.
    """
    dirs: list[Path] = []
    for directory in [*archive_dirs, *(Path(r["archive_dir"]) for r in db_records if r.get("archive_dir"))]:
        if directory not in dirs:
            dirs.append(directory)

    problems: list[str] = []
    ledger_by_seq: dict[int, tuple[dict, Path]] = {}
    for directory in dirs:
        entries, ledger_problems = read_ledger(directory, key)
        problems.extend(f"{directory}: {problem}" for problem in ledger_problems)
        for entry in entries:
            seq = entry.get("seq")
            if seq in ledger_by_seq:
                problems.append(f"Sổ cái có hai dòng cùng số thứ tự {seq}")
            ledger_by_seq[seq] = (entry, directory)
    db_by_seq = {int(record["seq"]): record for record in db_records}

    all_seqs = sorted(set(ledger_by_seq) | set(db_by_seq))
    items: list[dict] = []
    previous_sha: str | None = None
    for index, seq in enumerate(all_seqs):
        entry, entry_dir = ledger_by_seq.get(seq, (None, None))
        record = db_by_seq.get(seq)
        source = record or entry
        directory = Path(record["archive_dir"]) if record and record.get("archive_dir") else entry_dir
        if directory is None:
            directory = dirs[0]
        file_name = source["file_name"]
        item_problems: list[str] = []
        if entry is None:
            item_problems.append("Không có trong sổ cái")
        if record is None and check_db:
            item_problems.append("Không có trong CSDL")
        if entry and record and (
            entry["sha256"] != record["sha256"] or entry["file_name"] != record["file_name"]
        ):
            item_problems.append("Sổ cái và CSDL ghi khác nhau")
        expected_sha = source["sha256"]
        check = verify_archive(directory / file_name, key, expected_sha)
        item_problems.extend(check.problems)
        if check.manifest is not None:
            if check.manifest.get("số_thứ_tự") != seq:
                item_problems.append("Số thứ tự trong danh mục không khớp")
            if check.manifest.get("mã_băm_file_trước") != source.get("prev_sha256"):
                item_problems.append("Mã băm file trước trong danh mục không khớp")
        if index == 0 and seq != 1:
            item_problems.append(f"Thiếu file lưu trữ số 1 đến {seq - 1}")
        if index > 0:
            if seq != all_seqs[index - 1] + 1:
                item_problems.append(f"Thiếu file lưu trữ số {all_seqs[index - 1] + 1} đến {seq - 1}")
            if source.get("prev_sha256") != previous_sha:
                item_problems.append("Chuỗi băm bị đứt (file trước bị xóa hoặc thay)")
        previous_sha = expected_sha
        items.append(
            {
                "seq": seq,
                "file_name": file_name,
                "archive_dir": str(directory),
                "created_at": source.get("created_at"),
                "reason": source.get("reason"),
                "sha256": expected_sha,
                "ok": not item_problems,
                "problems": item_problems,
            }
        )

    known = {(Path(item["archive_dir"]), item["file_name"]) for item in items}
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob(f"{ARCHIVE_PREFIX}*.zip")):
            if (directory, path.name) not in known:
                problems.append(f"File lạ không có trong sổ cái/CSDL: {path}")

    return {
        "ok": not problems and all(item["ok"] for item in items),
        "items": items,
        "problems": problems,
        "archive_dirs": [str(directory) for directory in dirs],
    }
