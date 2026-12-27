"""
Cơ sở dữ liệu SQLite bất đồng bộ (aiosqlite) ở chế độ WAL.
Là nơi duy nhất đưa ra quyết định xác thực xe vào/ra (Single Source of Truth).
"""

import asyncio
import json
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiosqlite

from backend.config import (
    DB_PATH,
    ENTRY_RECOVERY_WINDOW_S,
    PENDING_PASS_TIMEOUT_S,
    SEED_SAMPLE_DATA,
    SLOT_CONFIRM_TIMEOUT_S,
    TOTAL_SLOTS,
    WHITELIST_MAX,
)
from backend.pricing import LEGACY_PRICE, LEGACY_UNIT, calculate_fee

TZ_VN = timezone(timedelta(hours=7))


def get_now_iso() -> str:
    return datetime.now(TZ_VN).isoformat()


def normalize_plate(plate: str | None) -> str:
    if not plate:
        return ""
    # Loại bỏ dấu gạch ngang, dấu chấm, khoảng trắng và chuyển chữ hoa
    return re.sub(r"[^A-Za-z0-9]", "", plate).upper()


CONFUSED_PAIRS = {
    ("B", "8"),
    ("8", "B"),
    ("D", "0"),
    ("0", "D"),
    ("O", "0"),
    ("0", "O"),
    ("I", "1"),
    ("1", "I"),
    ("L", "1"),
    ("1", "L"),
    ("S", "5"),
    ("5", "S"),
    ("Z", "2"),
    ("2", "Z"),
    ("1", "7"),
    ("7", "1"),
}

PLATE_EXACT = "EXACT"
PLATE_NEAR = "NEAR"
PLATE_DIFFERENT = "DIFFERENT"


def compare_plates(entry_plate: str | None, exit_plate: str | None) -> str:
    """
    So biển số vào/ra sau chuẩn hóa (AGENTS.md mục 5):
    - EXACT: giống hệt -> cho qua.
    - NEAR: cùng độ dài, lệch đúng 1 ký tự thuộc CONFUSED_PAIRS (vd 8<->B) -> chuyển REVIEW.
    - DIFFERENT: mọi trường hợp còn lại (kể cả thiếu biển) -> PLATE_MISMATCH.
    """
    norm1 = normalize_plate(entry_plate)
    norm2 = normalize_plate(exit_plate)
    if not norm1 or not norm2:
        return PLATE_DIFFERENT
    if norm1 == norm2:
        return PLATE_EXACT
    if len(norm1) != len(norm2):
        return PLATE_DIFFERENT
    diffs = [(c1, c2) for c1, c2 in zip(norm1, norm2) if c1 != c2]
    if len(diffs) == 1 and diffs[0] in CONFUSED_PAIRS:
        return PLATE_NEAR
    return PLATE_DIFFERENT


def plates_match(entry_plate: str | None, exit_plate: str | None) -> bool:
    """Chỉ True khi hai biển khớp CHÍNH XÁC sau chuẩn hóa."""
    return compare_plates(entry_plate, exit_plate) == PLATE_EXACT


SESSION_COLUMNS = (
    "session_id",
    "uid",
    "entry_plate",
    "exit_plate",
    "entry_time",
    "exit_time",
    "entry_image",
    "exit_image",
    "verified",
    "status",
    "fee",
    "slot_confirmed",
    "tariff_version_id",
    "tariff_unit",
    "tariff_price_vnd",
    "pending_action",
    "pending_tx",
    "pending_since",
    "pending_verified",
    "time_uncertain",
    "created_at",
)

# entry_time cho phép NULL: lượt vào offline không có giờ đáng tin (time_uncertain=1).
SESSION_TABLE_SQL = """
    CREATE TABLE {name} (
        session_id TEXT PRIMARY KEY,
        uid TEXT NOT NULL,
        entry_plate TEXT,
        exit_plate TEXT,
        entry_time TEXT,
        exit_time TEXT,
        entry_image TEXT,
        exit_image TEXT,
        verified BOOLEAN DEFAULT 1,
        status TEXT DEFAULT 'PARKED',
        fee INTEGER DEFAULT 0,
        slot_confirmed BOOLEAN DEFAULT 1,
        tariff_version_id INTEGER,
        tariff_unit TEXT,
        tariff_price_vnd INTEGER,
        pending_action TEXT,
        pending_tx TEXT,
        pending_since TEXT,
        pending_verified BOOLEAN,
        time_uncertain BOOLEAN DEFAULT 0,
        created_at TEXT,
        cancel_reason TEXT
    )
"""
SESSION_ADDED_COLUMNS = (
    ("slot_confirmed", "BOOLEAN DEFAULT 1"),
    ("tariff_version_id", "INTEGER"),
    ("tariff_unit", "TEXT"),
    ("tariff_price_vnd", "INTEGER"),
    ("pending_action", "TEXT"),
    ("pending_tx", "TEXT"),
    ("pending_since", "TEXT"),
    ("pending_verified", "BOOLEAN"),
    ("time_uncertain", "BOOLEAN DEFAULT 0"),
    ("created_at", "TEXT"),
    ("cancel_reason", "TEXT"),
)
# Dùng chung ở bước xem trước và xác nhận. pending_tx còn lưu sau khi đã đóng phiên,
# nên xét pending_action và thời điểm có thể nhận PASSED muộn của phiên vào bị hủy.
PURGE_ELIGIBLE_SQL = """
    s.pending_action IS NULL AND s.status IN ('EXITED', 'CANCELED', 'FORCE_CLOSED')
    AND NOT (s.status='CANCELED' AND s.pending_tx IS NOT NULL
             AND COALESCE(julianday(s.pending_since), 0) >= julianday('now') - ? / 86400.0)
"""
PURGE_DATE_SQL = "CASE WHEN s.status='CANCELED' THEN COALESCE(s.entry_time,s.created_at) ELSE s.exit_time END"

# Trạng thái còn giữ chỗ/thẻ: một UID chỉ có tối đa một phiên thuộc nhóm này.
ACTIVE_STATUSES = ("PARKED", "PENDING_IN")


class DatabaseManager:
    def __init__(
        self, db_path: str = str(DB_PATH), seed_sample_data: bool = SEED_SAMPLE_DATA
    ):
        self.db_path = db_path
        self.seed_sample_data = seed_sample_data

    @asynccontextmanager
    async def get_connection(self):
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("PRAGMA busy_timeout=5000;")
            await db.execute("PRAGMA synchronous=NORMAL;")
            yield db

    async def log_event_with_connection(
        self, db, event_type: str, severity: str, message: str
    ):
        await db.execute(
            "INSERT INTO SystemEvent (type, severity, message, timestamp) VALUES (?, ?, ?, ?)",
            (event_type, severity, message, get_now_iso()),
        )

    def _backup_database_file(self) -> str | None:
        """Sao lưu nguyên vẹn file .db trước khi di trú schema (chỉ khi cần)."""
        if str(self.db_path) == ":memory:" or not Path(self.db_path).is_file():
            return None
        stamp = datetime.now(TZ_VN).strftime("%Y%m%d%H%M%S")
        backup_path = f"{self.db_path}.bak-{stamp}"
        src = sqlite3.connect(self.db_path)
        try:
            dst = sqlite3.connect(backup_path)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        return backup_path

    async def _migrate_parking_session(self, db) -> None:
        """Tạo mới hoặc nâng cấp ParkingSession; sao lưu .db trước khi dựng lại bảng."""
        async with db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ParkingSession'"
        ) as cursor:
            exists = await cursor.fetchone() is not None
        if not exists:
            await db.execute(SESSION_TABLE_SQL.format(name="ParkingSession"))
            return

        async with db.execute("PRAGMA table_info(ParkingSession)") as cursor:
            info = {row["name"]: row for row in await cursor.fetchall()}
        entry_time_not_null = (
            bool(info["entry_time"]["notnull"]) if "entry_time" in info else False
        )

        backup_path = None
        if entry_time_not_null:
            await db.commit()
            backup_path = await asyncio.to_thread(self._backup_database_file)

        for column, declaration in SESSION_ADDED_COLUMNS:
            if column not in info:
                await db.execute(
                    f"ALTER TABLE ParkingSession ADD COLUMN {column} {declaration}"
                )

        if entry_time_not_null:
            columns = ", ".join(SESSION_COLUMNS)
            await db.execute("DROP INDEX IF EXISTS idx_one_parked_session_per_uid")
            await db.execute("ALTER TABLE ParkingSession RENAME TO ParkingSession_old")
            await db.execute(SESSION_TABLE_SQL.format(name="ParkingSession"))
            await db.execute(
                f"INSERT INTO ParkingSession ({columns}) SELECT {columns} FROM ParkingSession_old"
            )
            await db.execute("DROP TABLE ParkingSession_old")

        # Chuỗi 'TIME_UNCERTAIN' trong cột thời gian chuyển thành NULL + cờ time_uncertain.
        await db.execute(
            "UPDATE ParkingSession SET entry_time = NULL, time_uncertain = 1 "
            "WHERE entry_time = 'TIME_UNCERTAIN'"
        )
        await db.execute(
            "UPDATE ParkingSession SET exit_time = NULL, time_uncertain = 1 "
            "WHERE exit_time = 'TIME_UNCERTAIN'"
        )
        await db.execute(
            "UPDATE ParkingSession SET created_at = COALESCE(entry_time, ?) WHERE created_at IS NULL",
            (get_now_iso(),),
        )
        await db.commit()
        if backup_path:
            try:
                await self.log_event_with_connection(
                    db,
                    "DB_MIGRATION",
                    "INFO",
                    f"Nang cap ParkingSession (entry_time nullable). Sao luu: {Path(backup_path).name}",
                )
                await db.commit()
            except aiosqlite.OperationalError:
                pass  # SystemEvent chưa tồn tại ở DB rất cũ; bản sao lưu vẫn nằm cạnh file .db.

    async def init_db(self):
        async with self.get_connection() as db:
            await db.execute("PRAGMA journal_mode=WAL;")
            # 1. Bảng Thông tin Xe & Thẻ cư dân
            await db.execute("""
                CREATE TABLE IF NOT EXISTS Vehicle (
                    vehicle_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rfid_uid TEXT UNIQUE NOT NULL,
                    license_plate TEXT NOT NULL,
                    owner_name TEXT,
                    is_resident BOOLEAN DEFAULT 1,
                    enabled BOOLEAN DEFAULT 1
                )
            """)

            # 2. Bảng Phiên đỗ xe (ParkingSession) kèm di trú schema cũ
            await self._migrate_parking_session(db)

            await db.execute("""CREATE TABLE IF NOT EXISTS TariffVersion (
                version_id INTEGER PRIMARY KEY AUTOINCREMENT,
                unit TEXT NOT NULL CHECK(unit IN ('HOUR','DAY','WEEK','MONTH')),
                price_vnd INTEGER NOT NULL CHECK(price_vnd BETWEEN 1 AND 100000000),
                effective_at TEXT NOT NULL,
                created_at TEXT NOT NULL
            )""")
            async with db.execute("SELECT COUNT(*) FROM TariffVersion") as cursor:
                tariff_count = (await cursor.fetchone())[0]
            if tariff_count == 0:
                await db.execute(
                    "INSERT INTO TariffVersion (unit, price_vnd, effective_at, created_at) VALUES (?, ?, ?, ?)",
                    (LEGACY_UNIT, LEGACY_PRICE, get_now_iso(), get_now_iso()),
                )
            # Phiên cũ thiếu snapshot không chứng minh được đơn giá lúc vào.
            # Giữ NULL để yêu cầu đối soát, tránh gán nhầm giá đang cấu hình.

            # 3. Bảng Vị trí ô đỗ (ParkingSlot 1 - 4)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS ParkingSlot (
                    slot_id INTEGER PRIMARY KEY,
                    status TEXT DEFAULT 'FREE',
                    updated_at TEXT
                )
            """)

            # 4. Bảng Nhật ký sự kiện hệ thống (SystemEvent)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS SystemEvent (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    message TEXT,
                    timestamp TEXT NOT NULL
                )
            """)

            # 5. Bảng Trạng thái Thiết bị (DeviceStatus)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS DeviceStatus (
                    device_id TEXT PRIMARY KEY,
                    type TEXT,
                    online BOOLEAN DEFAULT 0,
                    last_seen TEXT
                )
            """)

            # Một UID chỉ được có tối đa một phiên PARKED/PENDING_IN tại mọi thời điểm.
            await db.execute("DROP INDEX IF EXISTS idx_one_parked_session_per_uid")
            await db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_session_per_uid
                ON ParkingSession(uid) WHERE status IN ('PARKED', 'PENDING_IN')
            """)
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_session_pending_tx ON ParkingSession(pending_tx)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_session_status_slot ON ParkingSession(status, slot_confirmed)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_session_pending_action ON ParkingSession(pending_action) WHERE pending_action IS NOT NULL"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_session_created_at ON ParkingSession(created_at DESC)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_system_event_timestamp ON SystemEvent(timestamp DESC)"
            )

            await db.execute("""
                CREATE TABLE IF NOT EXISTS OfflineEventReceipt (
                    event_id TEXT PRIMARY KEY,
                    processed_at TEXT NOT NULL
                )
            """)
            await db.execute("""CREATE TABLE IF NOT EXISTS OfflineEventPending (
                event_id TEXT PRIMARY KEY,
                gate TEXT NOT NULL,
                uid TEXT NOT NULL,
                offline_uptime_ms INTEGER,
                received_at TEXT NOT NULL,
                reason TEXT NOT NULL
            )""")

            # Phiếu xem trước lưu đúng danh sách phiên để lần xác nhận không xóa xe vừa ra.
            await db.execute("""CREATE TABLE IF NOT EXISTS HistoryPurge (
                token TEXT PRIMARY KEY, created_at INTEGER NOT NULL,
                session_ids TEXT NOT NULL, session_count INTEGER NOT NULL,
                saved_path TEXT
            )""")

            # Sổ ghi các file lưu trữ đối soát (đối chiếu với sổ cái trong thư mục lưu trữ).
            await db.execute("""CREATE TABLE IF NOT EXISTS ArchiveLog (
                seq INTEGER PRIMARY KEY,
                file_name TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                prev_sha256 TEXT,
                created_at TEXT NOT NULL,
                reason TEXT NOT NULL,
                session_count INTEGER NOT NULL,
                image_count INTEGER NOT NULL,
                event_count INTEGER NOT NULL,
                size_bytes INTEGER NOT NULL,
                last_event_id INTEGER,
                archive_dir TEXT NOT NULL
            )""")

            # Khởi tạo mặc định 4 vị trí đỗ nếu chưa có
            now_str = get_now_iso()
            for s_id in range(1, TOTAL_SLOTS + 1):
                await db.execute(
                    "INSERT OR IGNORE INTO ParkingSlot (slot_id, status, updated_at) VALUES (?, 'FREE', ?)",
                    (s_id, now_str),
                )

            # Chỉ nạp dữ liệu mẫu khi được bật rõ ràng cho môi trường kiểm thử.
            async with db.execute("SELECT COUNT(*) as cnt FROM Vehicle") as cursor:
                row = await cursor.fetchone()
                if self.seed_sample_data and row and row["cnt"] == 0:
                    sample_vehicles = [
                        ("DEADBEEF", "43A-123.45", "Dương Quang Nghị", 1, 1),
                        ("CAFEBABE", "43B-678.90", "Hồ Sỹ Mạnh", 1, 1),
                        ("A3914C22", "92A-555.55", "Phan Ngọc Đan Phương", 1, 1),
                        ("11223344", "43C-999.99", "Xe Khách Vãng Lai", 0, 1),
                        ("99887766", "43D-000.00", "Thẻ Bị Khóa", 1, 0),
                    ]
                    await db.executemany(
                        "INSERT INTO Vehicle (rfid_uid, license_plate, owner_name, is_resident, enabled) VALUES (?, ?, ?, ?, ?)",
                        sample_vehicles,
                    )

            await db.commit()

    async def get_current_tariff(self) -> dict:
        async with (
            self.get_connection() as db,
            db.execute(
                "SELECT * FROM TariffVersion ORDER BY version_id DESC LIMIT 1"
            ) as cursor,
        ):
            return dict(await cursor.fetchone())

    async def get_tariff_history(self) -> list[dict]:
        async with (
            self.get_connection() as db,
            db.execute(
                "SELECT * FROM TariffVersion ORDER BY version_id DESC LIMIT 100"
            ) as cursor,
        ):
            return [dict(row) for row in await cursor.fetchall()]

    async def save_tariff(self, unit: str, price_vnd: int) -> dict:
        if (
            unit not in {"HOUR", "DAY", "WEEK", "MONTH"}
            or type(price_vnd) is not int
            or not 1 <= price_vnd <= 100_000_000
        ):
            raise ValueError("Biểu phí không hợp lệ")
        effective_at = get_now_iso()
        async with self.get_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "INSERT INTO TariffVersion (unit, price_vnd, effective_at, created_at) VALUES (?, ?, ?, ?)",
                (unit, price_vnd, effective_at, effective_at),
            )
            await db.commit()
            version_id = cursor.lastrowid
        return {
            "version_id": version_id,
            "unit": unit,
            "price_vnd": price_vnd,
            "effective_at": effective_at,
            "created_at": effective_at,
        }

    async def get_all_whitelist_uids(self) -> list[str]:
        """Danh sách UID được phép, ổn định theo vehicle_id."""
        async with (
            self.get_connection() as db,
            db.execute(
                "SELECT rfid_uid FROM Vehicle WHERE enabled = 1 ORDER BY vehicle_id"
            ) as cursor,
        ):
            rows = await cursor.fetchall()
            return [r["rfid_uid"] for r in rows]

    async def get_device_whitelist(self) -> tuple[list[str], int]:
        """Whitelist gửi cho ESP32: tối đa WHITELIST_MAX thẻ đầu theo vehicle_id.
        Trả về (danh sách đã cắt, tổng số thẻ đang bật)."""
        uids = await self.get_all_whitelist_uids()
        return uids[:WHITELIST_MAX], len(uids)

    async def get_available_slots_count(self) -> int:
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT COUNT(*) as free_cnt FROM ParkingSlot WHERE status = 'FREE'"
            ) as cursor:
                row = await cursor.fetchone()
                available = row["free_cnt"] if row else 0
            async with db.execute(
                "SELECT COUNT(*) as pending FROM ParkingSession "
                "WHERE status IN ('PARKED', 'PENDING_IN') AND slot_confirmed = 0"
            ) as cursor:
                pending_row = await cursor.fetchone()
                pending = pending_row["pending"] if pending_row else 0
            return max(0, available - pending)

    async def precheck_entry(self, uid: str) -> tuple[bool, str, str, dict | None]:
        """Kiểm tra thẻ/phiên trước OCR nhưng không dùng trạng thái slot để chặn OCR."""
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT * FROM Vehicle WHERE rfid_uid = ?", (uid,)
            ) as cursor:
                vehicle = await cursor.fetchone()

            if not vehicle:
                # Thẻ chưa đăng ký được dùng cho khách vãng lai. Không tạo Vehicle tự động;
                # biển số và thời gian chỉ được lưu trong ParkingSession sau khi OCR/duyệt.
                return (
                    True,
                    "OK",
                    "The khach, tiep tuc kiem tra bien so",
                    {
                        "rfid_uid": uid,
                        "license_plate": None,
                        "is_resident": False,
                        "enabled": True,
                        "guest": True,
                    },
                )

            vehicle_dict = dict(vehicle)
            if not vehicle["enabled"]:
                return False, "CARD_DISABLED", "The da bi vo hieu hoa", vehicle_dict
            async with db.execute(
                "SELECT status FROM ParkingSession WHERE uid = ? AND status IN ('PARKED', 'PENDING_IN')",
                (uid,),
            ) as cursor:
                active = await cursor.fetchone()
            if active:
                if active["status"] == "PENDING_IN":
                    return False, "SERVER_BUSY", "Dang cho xe qua cong", vehicle_dict
                return False, "ALREADY_INSIDE", "Xe da co trong bai", vehicle_dict
            return True, "OK", "Du dieu kien kiem tra bien so", vehicle_dict

    async def precheck_exit(self, uid: str) -> tuple[bool, str, str, dict | None]:
        """Kiểm tra điều kiện ra nhưng chưa đóng session."""
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT enabled FROM Vehicle WHERE rfid_uid = ?", (uid,)
            ) as cursor:
                vehicle = await cursor.fetchone()
            if vehicle is not None and not vehicle["enabled"]:
                return False, "CARD_DISABLED", "The da bi vo hieu hoa", None
            async with db.execute(
                "SELECT * FROM ParkingSession WHERE uid = ? AND status IN ('PARKED', 'PENDING_IN')",
                (uid,),
            ) as cursor:
                session = await cursor.fetchone()
            if not session:
                return False, "NO_SESSION", "Khong tim thay luot vao", None
            if session["status"] == "PENDING_IN" or session["pending_action"]:
                return False, "SERVER_BUSY", "Dang cho xe qua cong", dict(session)
            return True, "OK", "Da tim thay luot vao", dict(session)

    async def update_slots(self, slots_dict: dict[str, int]) -> int:
        """Cập nhật ô đỗ. Mỗi lần một ô chuyển FREE->OCCUPIED xác nhận đúng một phiên đang chờ chỗ."""
        now_str = get_now_iso()
        async with self.get_connection() as db:
            async with db.execute("SELECT slot_id, status FROM ParkingSlot") as cursor:
                old_status = {
                    row["slot_id"]: row["status"] for row in await cursor.fetchall()
                }
            newly_occupied = 0
            for i in range(1, TOTAL_SLOTS + 1):
                key = f"s{i}"
                if key in slots_dict:
                    status = "OCCUPIED" if slots_dict[key] == 1 else "FREE"
                    if status == "OCCUPIED" and old_status.get(i, "FREE") == "FREE":
                        newly_occupied += 1
                    await db.execute(
                        "UPDATE ParkingSlot SET status = ?, updated_at = ? WHERE slot_id = ?",
                        (status, now_str, i),
                    )
            if newly_occupied:
                await db.execute(
                    """UPDATE ParkingSession SET slot_confirmed = 1
                       WHERE session_id IN (
                           SELECT session_id FROM ParkingSession
                           WHERE status IN ('PARKED', 'PENDING_IN') AND slot_confirmed = 0
                           ORDER BY CASE WHEN status = 'PARKED' THEN 0 ELSE 1 END,
                                    COALESCE(entry_time, created_at) ASC LIMIT ?
                       )""",
                    (newly_occupied,),
                )
            await self._expire_slot_confirmations(db)
            await db.commit()
        return await self.get_available_slots_count()

    async def _expire_slot_confirmations(self, db) -> int:
        cursor = await db.execute(
            """UPDATE ParkingSession SET slot_confirmed = 1
               WHERE status = 'PARKED' AND slot_confirmed = 0
                 AND julianday(COALESCE(entry_time, created_at))
                     < julianday('now') - ? / 86400.0""",
            (SLOT_CONFIRM_TIMEOUT_S,),
        )
        return cursor.rowcount

    async def expire_slot_confirmations(self) -> int:
        """Hết hạn chờ IR ô đỗ: phiên không còn giữ chỗ vô thời hạn."""
        async with self.get_connection() as db:
            count = await self._expire_slot_confirmations(db)
            await db.commit()
        return count

    @staticmethod
    async def _find_plate_conflict(
        db: aiosqlite.Connection, plate: str | None, exclude_uid: str
    ) -> tuple[str, dict | None]:
        """
        Tìm phiên đang hoạt động (PARKED/PENDING_IN) của UID KHÁC có biển trùng biển này.
        Trả về (verdict, phiên): EXACT được ưu tiên hơn NEAR; không có thì (DIFFERENT, None).
        """
        if not normalize_plate(plate):
            return PLATE_DIFFERENT, None
        async with db.execute(
            "SELECT * FROM ParkingSession WHERE status IN ('PARKED', 'PENDING_IN') "
            "AND uid <> ? AND entry_plate IS NOT NULL AND entry_plate <> '' "
            "ORDER BY entry_time",
            (exclude_uid,),
        ) as cursor:
            rows = await cursor.fetchall()
        near_match = None
        for row in rows:
            verdict = compare_plates(row["entry_plate"], plate)
            if verdict == PLATE_EXACT:
                return PLATE_EXACT, dict(row)
            if verdict == PLATE_NEAR and near_match is None:
                near_match = dict(row)
        if near_match is not None:
            return PLATE_NEAR, near_match
        return PLATE_DIFFERENT, None

    async def find_plate_conflict(
        self, plate: str | None, exclude_uid: str
    ) -> tuple[str, dict | None]:
        """Bản công khai của _find_plate_conflict, dùng để dựng cảnh báo gửi Dashboard."""
        async with self.get_connection() as db:
            return await self._find_plate_conflict(db, plate, exclude_uid)

    async def check_in_vehicle(
        self,
        uid: str,
        plate: str | None = None,
        image_path: str | None = None,
        session_id: str | None = None,
        verified: bool = True,
        allow_without_plate: bool = False,
        allow_near_plate_conflict: bool = False,
        skip_registered_plate_check: bool = False,
    ) -> tuple[bool, str, str, str | None, str]:
        """
        Xác thực xe vào theo Bảng quyết định (AGENTS.md mục 5).
        Quyết định ALLOW chỉ tạo phiên PENDING_IN (session_id = transaction_id);
        phiên chỉ thành PARKED khi firmware gửi PASS_EVENT PASSED (confirm_pass).
        UID chưa đăng ký là khách vãng lai và không tự tạo bản ghi Vehicle.
        Biển đã thuộc phiên đang hoạt động của thẻ KHÁC (dùng thẻ khác lấy xe):
        trùng chính xác -> PLATE_MISMATCH; lệch 1 ký tự nhầm quang học -> REVIEW_PENDING,
        trừ khi nhân viên đã duyệt tay (allow_near_plate_conflict=True).
        Thẻ đã đăng ký (có Vehicle) mà biển khác biển đăng ký (kể cả gần khớp) -> REVIEW_PENDING,
        trừ khi nhân viên đã duyệt tay (skip_registered_plate_check=True).
        Trả về: (allow, code, reason, registered_plate, session_id)
        """
        now_str = get_now_iso()
        if not session_id:
            session_id = (
                f"SES-{datetime.now(TZ_VN).strftime('%Y%m%d%H%M%S%f')}-{uid[:4]}"
            )

        async with self.get_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT * FROM Vehicle WHERE rfid_uid = ?", (uid,)
            ) as cursor:
                vehicle = await cursor.fetchone()

            registered_plate = vehicle["license_plate"] if vehicle else None
            if vehicle and not vehicle["enabled"]:
                await self.log_event_with_connection(
                    db, "CHECK_IN_DENIED", "WARN", f"The bi khoa: {uid}"
                )
                await db.commit()
                return (
                    False,
                    "CARD_DISABLED",
                    "The da bi vo hieu hoa",
                    vehicle["license_plate"],
                    session_id,
                )

            async with db.execute(
                "SELECT status FROM ParkingSession WHERE uid = ? AND status IN ('PARKED', 'PENDING_IN')",
                (uid,),
            ) as cursor:
                active_session = await cursor.fetchone()

            if active_session:
                await self.log_event_with_connection(
                    db, "CHECK_IN_DENIED", "WARN", f"Xe da o trong bai: {uid}"
                )
                await db.commit()
                return (
                    False,
                    "ALREADY_INSIDE",
                    "Xe da co trong bai",
                    registered_plate,
                    session_id,
                )

            # Chống dùng thẻ khác lấy xe: kiểm tra trước LOT_FULL để vẫn cảnh báo khi bãi đầy.
            conflict_verdict, conflict = await self._find_plate_conflict(db, plate, uid)
            if conflict_verdict == PLATE_EXACT or (
                conflict_verdict == PLATE_NEAR and not allow_near_plate_conflict
            ):
                exact = conflict_verdict == PLATE_EXACT
                await self.log_event_with_connection(
                    db,
                    "PLATE_IN_USE",
                    "CRITICAL" if exact else "WARN",
                    f"Bien {plate} {'trung' if exact else 'gan trung'} xe dang trong bai: "
                    f"the quet={uid}, the cua phien={conflict['uid']}, "
                    f"bien phien={conflict['entry_plate']}, phien={conflict['session_id']}",
                )
                await db.commit()
                if exact:
                    return (
                        False,
                        "PLATE_MISMATCH",
                        f"Bien {plate} dang thuoc phien cua the khac",
                        plate,
                        session_id,
                    )
                return (
                    False,
                    "REVIEW_PENDING",
                    f"Bien {plate} gan trung bien {conflict['entry_plate']} dang trong bai",
                    plate,
                    session_id,
                )

            # Thẻ cư dân/thuê dài hạn chỉ tự động cho vào đúng xe đã đăng ký.
            if (
                registered_plate
                and normalize_plate(registered_plate)
                and normalize_plate(plate)
                and not skip_registered_plate_check
                and compare_plates(registered_plate, plate) != PLATE_EXACT
            ):
                await self.log_event_with_connection(
                    db,
                    "REGISTERED_PLATE_MISMATCH",
                    "WARN",
                    f"The {uid} dang ky bien {registered_plate} nhung quet voi bien {plate}: cho nhan vien duyet",
                )
                await db.commit()
                return (
                    False,
                    "REVIEW_PENDING",
                    f"Bien {plate} khac bien dang ky {registered_plate}",
                    registered_plate,
                    session_id,
                )

            # Chỗ còn lại = ô FREE trừ các phiên (PARKED/PENDING_IN) chưa được IR ô đỗ xác nhận.
            async with db.execute(
                "SELECT COUNT(*) AS free_cnt FROM ParkingSlot WHERE status = 'FREE'"
            ) as cursor:
                free_slots = await cursor.fetchone()
            available = free_slots["free_cnt"] if free_slots else 0
            async with db.execute(
                "SELECT COUNT(*) AS pending FROM ParkingSession "
                "WHERE status IN ('PARKED', 'PENDING_IN') AND slot_confirmed = 0"
            ) as cursor:
                pending_slots = await cursor.fetchone()
            available -= pending_slots["pending"] if pending_slots else 0
            if available <= 0:
                await self.log_event_with_connection(
                    db, "CHECK_IN_DENIED", "WARN", f"Bai xe da day khi the {uid} vao"
                )
                await db.commit()
                return (
                    False,
                    "LOT_FULL",
                    "Bai xe da het cho",
                    registered_plate,
                    session_id,
                )

            if not plate and not allow_without_plate:
                await db.commit()
                return (
                    False,
                    "AI_ERROR",
                    "Khong doc duoc bien so",
                    registered_plate,
                    session_id,
                )

            async with db.execute(
                "SELECT * FROM TariffVersion ORDER BY version_id DESC LIMIT 1"
            ) as cursor:
                tariff = await cursor.fetchone()

            async with db.execute(
                "SELECT 1 FROM ParkingSession WHERE session_id = ?", (session_id,)
            ) as cursor:
                if await cursor.fetchone():
                    session_id = f"{session_id}_{int(datetime.now(TZ_VN).timestamp())}"

            effective_plate = plate if plate else None
            try:
                await db.execute(
                    """
                INSERT INTO ParkingSession (
                    session_id, uid, entry_plate, entry_time, entry_image, verified,
                    status, fee, slot_confirmed, tariff_version_id, tariff_unit, tariff_price_vnd,
                    pending_action, pending_tx, pending_since, pending_verified, time_uncertain, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING_IN', 0, 0, ?, ?, ?, 'IN', ?, ?, ?, 0, ?)
                """,
                    (
                        session_id,
                        uid,
                        effective_plate,
                        now_str,
                        image_path,
                        verified,
                        tariff["version_id"],
                        tariff["unit"],
                        tariff["price_vnd"],
                        session_id,
                        now_str,
                        verified,
                        now_str,
                    ),
                )
            except aiosqlite.IntegrityError:
                await db.rollback()
                return (
                    False,
                    "ALREADY_INSIDE",
                    "Xe da co trong bai",
                    registered_plate,
                    session_id,
                )

            card_type = "RESIDENT" if vehicle else "GUEST"
            await self.log_event_with_connection(
                db,
                "CHECK_IN_ALLOWED",
                "INFO",
                f"Cho xe vao (cho qua cong): UID={uid}, Plate={effective_plate}, CardType={card_type}",
            )
            await db.commit()
            return True, "OK", "Hop le, moi vao", effective_plate, session_id

    async def check_out_vehicle(
        self,
        uid: str,
        plate: str | None = None,
        image_path: str | None = None,
        verified: bool = True,
        allow_without_plate: bool = False,
        transaction_id: str | None = None,
        skip_plate_check: bool = False,
        entry_time_override: str | None = None,
    ) -> tuple[bool, str, str, int, dict | None]:
        """
        Xác thực xe ra và tính cước theo Bảng quyết định (AGENTS.md mục 5).
        Phí và exit_time cố định tại thời điểm quyết định, nhưng phiên vẫn PARKED
        (pending_action='OUT') cho đến khi confirm_pass nhận PASS_EVENT PASSED.
        skip_plate_check chỉ dành cho nhân viên đã duyệt tay (biển được lưu là biển vào và ra).
        Trả về: (allow, code, reason, fee, session_dict)
        """
        now = datetime.now(TZ_VN)
        now_str = now.isoformat()
        if not transaction_id:
            transaction_id = f"OUT-{now.strftime('%Y%m%d%H%M%S%f')}-{uid[:4]}"

        async with self.get_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT * FROM ParkingSession WHERE uid = ? AND status IN ('PARKED', 'PENDING_IN')",
                (uid,),
            ) as cursor:
                session = await cursor.fetchone()

            if not session:
                await self.log_event_with_connection(
                    db,
                    "CHECK_OUT_DENIED",
                    "WARN",
                    f"Khong tim thay session cho UID: {uid}",
                )
                await db.commit()
                return False, "NO_SESSION", "Khong tim thay luot vao", 0, None

            session_dict = dict(session)
            if session["status"] == "PENDING_IN" or session["pending_action"]:
                await db.commit()
                return False, "SERVER_BUSY", "Dang cho xe qua cong", 0, session_dict

            async with db.execute(
                "SELECT enabled FROM Vehicle WHERE rfid_uid = ?", (uid,)
            ) as cursor:
                vehicle = await cursor.fetchone()
            if vehicle is not None and not vehicle["enabled"]:
                await db.commit()
                return False, "CARD_DISABLED", "The da bi vo hieu hoa", 0, session_dict

            if not plate and not allow_without_plate:
                await db.commit()
                return False, "AI_ERROR", "Khong doc duoc bien so", 0, session_dict

            entry_plate = session["entry_plate"]
            exit_plate = plate if plate else (entry_plate or "XE_RA")

            if not skip_plate_check:
                if not entry_plate and not allow_without_plate:
                    await db.commit()
                    return (
                        False,
                        "REVIEW_PENDING",
                        "Phien vao thieu bien so, can nhan vien duyet",
                        0,
                        session_dict,
                    )
                if plate and entry_plate:
                    verdict = compare_plates(entry_plate, plate)
                    if verdict == PLATE_NEAR:
                        await db.commit()
                        return (
                            False,
                            "REVIEW_PENDING",
                            "Bien so lech 1 ky tu quang hoc, can nhan vien duyet",
                            0,
                            session_dict,
                        )
                    if verdict != PLATE_EXACT:
                        await self.log_event_with_connection(
                            db,
                            "PLATE_MISMATCH",
                            "CRITICAL",
                            f"Bien so khong khop! Vao: {entry_plate}, Ra: {plate}, UID: {uid}",
                        )
                        await db.commit()
                        return (
                            False,
                            "PLATE_MISMATCH",
                            "Nham the hoac bien so khong khop",
                            0,
                            session_dict,
                        )

            # Giờ vào: ưu tiên giờ đã lưu; phiên vào offline cần giờ do nhân viên nhập.
            entry_time_value = session["entry_time"]
            tariff_unit, tariff_price = (
                session["tariff_unit"],
                session["tariff_price_vnd"],
            )
            override_used = False
            if not entry_time_value and entry_time_override:
                entry_time_value = entry_time_override
                override_used = True
                if tariff_unit is None or tariff_price is None:
                    async with db.execute(
                        "SELECT * FROM TariffVersion ORDER BY version_id DESC LIMIT 1"
                    ) as cursor:
                        current_tariff = await cursor.fetchone()
                    tariff_unit, tariff_price = (
                        current_tariff["unit"],
                        current_tariff["price_vnd"],
                    )
            try:
                entry_dt = datetime.fromisoformat(entry_time_value)
                fee = calculate_fee(entry_dt, now, tariff_unit, tariff_price)
            except (TypeError, ValueError):
                await db.commit()
                return (
                    False,
                    "TIME_UNCERTAIN",
                    "Thoi gian gui xe can doi soat",
                    0,
                    session_dict,
                )

            final_entry_plate = entry_plate or (
                exit_plate if skip_plate_check else entry_plate
            )
            cursor = await db.execute(
                """
                UPDATE ParkingSession SET
                    entry_plate = ?,
                    entry_time = ?,
                    tariff_unit = ?,
                    tariff_price_vnd = ?,
                    time_uncertain = CASE WHEN ? THEN 0 ELSE time_uncertain END,
                    exit_plate = ?,
                    exit_time = ?,
                    exit_image = ?,
                    fee = ?,
                    pending_action = 'OUT',
                    pending_tx = ?,
                    pending_since = ?,
                    pending_verified = ?
                WHERE session_id = ? AND status = 'PARKED' AND pending_action IS NULL
            """,
                (
                    final_entry_plate,
                    entry_time_value,
                    tariff_unit,
                    tariff_price,
                    1 if override_used else 0,
                    exit_plate,
                    now_str,
                    image_path,
                    fee,
                    transaction_id,
                    now_str,
                    verified,
                    session["session_id"],
                ),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                return False, "NO_SESSION", "Luot xe da duoc xu ly", 0, session_dict

            session_dict.update(
                {
                    "entry_plate": final_entry_plate,
                    "entry_time": entry_time_value,
                    "exit_plate": exit_plate,
                    "exit_time": now_str,
                    "fee": fee,
                    "pending_action": "OUT",
                    "pending_tx": transaction_id,
                }
            )
            await self.log_event_with_connection(
                db,
                "CHECK_OUT_ALLOWED",
                "INFO",
                f"Cho xe ra (cho qua cong): UID={uid}, Cuoc phi={fee}d",
            )
            await db.commit()
            return True, "OK", "Hop le, moi ra", fee, session_dict

    # ---- Vòng đời phiên chờ PASSED ------------------------------------------------

    async def _confirm_row(self, db, row) -> str:
        """Áp dụng PASSED cho một phiên đã tìm thấy theo pending_tx. Trả về outcome."""
        session_id, uid = row["session_id"], row["uid"]
        if row["pending_action"] == "IN" and row["status"] == "PENDING_IN":
            await db.execute(
                "UPDATE ParkingSession SET status = 'PARKED', pending_action = NULL, "
                "verified = COALESCE(pending_verified, verified) WHERE session_id = ?",
                (session_id,),
            )
            await self.log_event_with_connection(
                db,
                "CHECK_IN_CONFIRMED",
                "INFO",
                f"Xe da vao bai: UID={uid}, tx={row['pending_tx']}",
            )
            return "IN_CONFIRMED"
        if row["pending_action"] == "OUT" and row["status"] == "PARKED":
            await db.execute(
                "UPDATE ParkingSession SET status = 'EXITED', pending_action = NULL, "
                "verified = COALESCE(pending_verified, verified), slot_confirmed = 1 WHERE session_id = ?",
                (session_id,),
            )
            await self.log_event_with_connection(
                db,
                "CHECK_OUT_CONFIRMED",
                "INFO",
                f"Xe da ra khoi bai: UID={uid}, Cuoc phi={row['fee']}d, tx={row['pending_tx']}",
            )
            return "OUT_CONFIRMED"
        if (
            row["status"] == "PARKED"
            and row["pending_action"] is None
            and row["exit_time"] is not None
        ):
            # PASSED đến muộn sau khi giao dịch chờ ra (OUT) đã hết hạn PASS_TIMEOUT: xe thực tế đã ra khỏi bãi.
            await db.execute(
                "UPDATE ParkingSession SET status = 'EXITED', pending_action = NULL, "
                "verified = COALESCE(pending_verified, verified), slot_confirmed = 1 WHERE session_id = ?",
                (session_id,),
            )
            await self.log_event_with_connection(
                db,
                "LATE_PASS_RECOVERED",
                "WARN",
                f"PASSED den muon, khoi phuc phien ra: UID={uid}, Cuoc phi={row['fee']}d, tx={row['pending_tx']}",
            )
            return "LATE_OUT_RECOVERED"
        if row["status"] == "CANCELED":
            # PASSED đến muộn sau khi phiên vào đã bị hủy: xe thực tế đã vào bãi.
            try:
                await db.execute(
                    "UPDATE ParkingSession SET status = 'PARKED', pending_action = NULL, "
                    "slot_confirmed = 0, cancel_reason = NULL, "
                    "verified = COALESCE(pending_verified, verified) "
                    "WHERE session_id = ?",
                    (session_id,),
                )
            except aiosqlite.IntegrityError:
                await self.log_event_with_connection(
                    db,
                    "LATE_PASS_CONFLICT",
                    "CRITICAL",
                    f"PASSED muon nhung UID {uid} da co phien khac, tx={row['pending_tx']}",
                )
                return "LATE_CONFLICT"
            await self.log_event_with_connection(
                db,
                "LATE_PASS_RECOVERED",
                "WARN",
                f"PASSED den muon, khoi phuc phien vao: UID={uid}, tx={row['pending_tx']}",
            )
            return "LATE_IN_RECOVERED"
        return "ALREADY"

    async def confirm_pass(self, transaction_id: str) -> dict:
        """PASS_EVENT PASSED: chốt phiên đang chờ. Idempotent theo transaction_id."""
        async with self.get_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT * FROM ParkingSession WHERE pending_tx = ?", (transaction_id,)
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                await self.log_event_with_connection(
                    db,
                    "PASS_UNKNOWN_TX",
                    "WARN",
                    f"PASSED cho giao dich khong co phien cho: {transaction_id}",
                )
                await db.commit()
                return {"outcome": "UNKNOWN", "session": None}
            outcome = await self._confirm_row(db, row)
            await db.commit()
            async with db.execute(
                "SELECT * FROM ParkingSession WHERE session_id = ?",
                (row["session_id"],),
            ) as cursor:
                session = dict(await cursor.fetchone())
        return {"outcome": outcome, "session": session}

    async def _cancel_row(self, db, row, reason: str) -> str:
        session_id, uid = row["session_id"], row["uid"]
        if row["pending_action"] == "IN":
            await db.execute(
                "UPDATE ParkingSession SET status = 'CANCELED', pending_action = NULL, "
                "slot_confirmed = 1, cancel_reason = ? WHERE session_id = ?",
                (reason, session_id),
            )
            action = "IN"
        elif reason in ("PASS_TIMEOUT", "NO_VEHICLE"):
            # Giữ lại pending_tx và thông tin ra đã chốt để nếu PASSED đến muộn vẫn khôi phục được EXITED.
            # NO_VEHICLE cũng vậy: barrier đang hạ mà IR bị che thì firmware mở lại (AGENTS.md 4.2),
            # xe đi qua và firmware gửi PASSED cho chính giao dịch đã báo NO_VEHICLE.
            # Phiên vẫn PARKED, pending_action=NULL nên quẹt ra lại được (check_out ghi đè dữ liệu ra).
            await db.execute(
                "UPDATE ParkingSession SET pending_action = NULL, pending_since = NULL "
                "WHERE session_id = ?",
                (session_id,),
            )
            action = "OUT"
        else:
            await db.execute(
                "UPDATE ParkingSession SET exit_plate = NULL, exit_time = NULL, exit_image = NULL, "
                "fee = 0, pending_action = NULL, pending_tx = NULL, pending_since = NULL, "
                "pending_verified = NULL WHERE session_id = ?",
                (session_id,),
            )
            action = "OUT"
        await self.log_event_with_connection(
            db,
            "PENDING_CANCELED",
            "WARN",
            f"Huy giao dich cho qua cong ({action}) UID={uid}, tx={row['pending_tx']}, ly do={reason}",
        )
        return action

    async def cancel_pending(self, transaction_id: str, reason: str) -> dict | None:
        """NO_VEHICLE hoặc quá hạn: hoàn tác giao dịch chưa có PASSED."""
        async with self.get_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT * FROM ParkingSession WHERE pending_tx = ? AND pending_action IS NOT NULL",
                (transaction_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                await db.rollback()
                return None
            action = await self._cancel_row(db, row, reason)
            await db.commit()
        return {"action": action, "session_id": row["session_id"], "uid": row["uid"]}

    async def recover_timed_out_entry(self, uid: str, scan_gate: str) -> dict | None:
        """
        Một lượt gửi xe = một giao dịch. Nếu phiên vào vừa bị hủy chỉ vì PASS_TIMEOUT
        (không có PASSED lẫn NO_VEHICLE) mà cùng thẻ quẹt ở đầu đọc ĐỐI DIỆN trong
        ENTRY_RECOVERY_WINDOW_S, lần quẹt này là bằng chứng xe đã vào: đưa phiên về PARKED
        để lượt ra được tính trên chính dòng đó thay vì sinh thêm một lượt vào mới.
        NO_VEHICLE (firmware xác nhận xe không đi qua) thì KHÔNG khôi phục.
        """
        scan_prefix = "EN-" if scan_gate == "ENTRY" else "EX-"
        async with self.get_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT 1 FROM ParkingSession WHERE uid = ? AND status IN ('PARKED', 'PENDING_IN')",
                (uid,),
            ) as cursor:
                if await cursor.fetchone():
                    await db.rollback()
                    return None
            async with db.execute(
                "SELECT * FROM ParkingSession "
                "WHERE uid = ? AND status = 'CANCELED' AND pending_action IS NULL "
                "AND cancel_reason = 'PASS_TIMEOUT' AND entry_time IS NOT NULL "
                "AND pending_tx IS NOT NULL AND substr(pending_tx, 1, 3) != ? "
                "AND julianday(pending_since) >= julianday('now') - ? / 86400.0 "
                "ORDER BY created_at DESC LIMIT 1",
                (uid, scan_prefix, ENTRY_RECOVERY_WINDOW_S),
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                await db.rollback()
                return None
            try:
                await db.execute(
                    "UPDATE ParkingSession SET status = 'PARKED', cancel_reason = NULL, "
                    "slot_confirmed = 1, verified = COALESCE(pending_verified, verified) "
                    "WHERE session_id = ?",
                    (row["session_id"],),
                )
            except aiosqlite.IntegrityError:
                await db.rollback()
                return None
            await self.log_event_with_connection(
                db,
                "ENTRY_RECOVERED",
                "WARN",
                f"Khoi phuc phien vao khong co PASSED do quet the doi dien: UID={uid}, "
                f"session={row['session_id']}, gate={scan_gate}",
            )
            await db.commit()
            return {**dict(row), "status": "PARKED", "cancel_reason": None}

    async def extend_pending(self, transaction_id: str) -> bool:
        """BLOCKED: xe còn đang chắn barrier, gia hạn thêm PENDING_PASS_TIMEOUT_S."""
        async with self.get_connection() as db:
            cursor = await db.execute(
                "UPDATE ParkingSession SET pending_since = ? "
                "WHERE pending_tx = ? AND pending_action IS NOT NULL",
                (get_now_iso(), transaction_id),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def expire_pending(self) -> list[dict]:
        """Hủy mọi giao dịch chờ PASSED quá PENDING_PASS_TIMEOUT_S."""
        expired: list[dict] = []
        async with self.get_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT * FROM ParkingSession WHERE pending_action IS NOT NULL "
                "AND julianday(pending_since) < julianday('now') - ? / 86400.0",
                (PENDING_PASS_TIMEOUT_S,),
            ) as cursor:
                rows = await cursor.fetchall()
            for row in rows:
                action = await self._cancel_row(db, row, "PASS_TIMEOUT")
                expired.append(
                    {
                        "action": action,
                        "session_id": row["session_id"],
                        "uid": row["uid"],
                        "transaction_id": row["pending_tx"],
                    }
                )
            await db.commit()
        return expired

    async def reset_active_sessions(self) -> int:
        """Đóng cưỡng bức mọi phiên đang giữ chỗ: FORCE_CLOSED, không tính phí, không sửa biển."""
        now_str = get_now_iso()
        async with self.get_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                """
                UPDATE ParkingSession SET status = 'FORCE_CLOSED', exit_time = ?, fee = NULL,
                    pending_action = NULL, slot_confirmed = 1
                WHERE status IN ('PARKED', 'PENDING_IN')
            """,
                (now_str,),
            )
            count = cursor.rowcount
            await db.commit()
            return count

    async def log_event(self, event_type: str, severity: str, message: str):
        now_str = get_now_iso()
        async with self.get_connection() as db:
            await db.execute(
                "INSERT INTO SystemEvent (type, severity, message, timestamp) VALUES (?, ?, ?, ?)",
                (event_type, severity, message, now_str),
            )
            await db.commit()

    async def get_active_sessions(self) -> list[dict]:
        async with (
            self.get_connection() as db,
            db.execute(
                "SELECT * FROM ParkingSession WHERE status = 'PARKED' ORDER BY COALESCE(entry_time, created_at) DESC"
            ) as cursor,
        ):
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_active_session_by_plate(self, plate: str | None) -> dict | None:
        if not plate:
            return None
        norm = normalize_plate(plate)
        async with (
            self.get_connection() as db,
            db.execute(
                "SELECT * FROM ParkingSession WHERE status = 'PARKED'"
            ) as cursor,
        ):
            rows = await cursor.fetchall()
            for row in rows:
                if row["entry_plate"] and normalize_plate(row["entry_plate"]) == norm:
                    return dict(row)
        return None

    async def get_vehicle_by_uid(self, uid: str) -> dict | None:
        if not uid:
            return None
        async with self.get_connection() as db, db.execute(
            "SELECT * FROM Vehicle WHERE rfid_uid = ?", (uid,)
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_all_logs(self, limit: int = 50, offset: int = 0) -> list[dict]:
        async with (
            self.get_connection() as db,
            db.execute(
                "SELECT * FROM ParkingSession ORDER BY COALESCE(entry_time, created_at) DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ) as cursor,
        ):
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_recent_events(self, limit: int = 20) -> list[dict]:
        async with (
            self.get_connection() as db,
            db.execute(
                "SELECT * FROM SystemEvent ORDER BY timestamp DESC LIMIT ?", (limit,)
            ) as cursor,
        ):
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def update_device_status(self, device_id: str, dev_type: str, online: bool):
        now_str = get_now_iso()
        async with self.get_connection() as db:
            await db.execute(
                """
                INSERT INTO DeviceStatus (device_id, type, online, last_seen)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    online = excluded.online,
                    last_seen = excluded.last_seen
            """,
                (device_id, dev_type, online, now_str),
            )
            await db.commit()

    async def history_preview_candidates(self, include_inactive: bool = False) -> list[dict]:
        async with self.get_connection() as db, db.execute(
            f"SELECT s.session_id, s.status, {PURGE_DATE_SQL} AS history_time "
            f"FROM ParkingSession s WHERE {PURGE_ELIGIBLE_SQL} AND (? OR s.status='EXITED')",
            (ENTRY_RECOVERY_WINDOW_S, include_inactive),
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def save_history_preview(self, token, selection_json, count, now, expires_before):
        async with self.get_connection() as db:
            await db.execute("DELETE FROM HistoryPurge WHERE created_at < ?", (expires_before,))
            await db.execute(
                "INSERT INTO HistoryPurge(token,created_at,session_ids,session_count) VALUES (?,?,?,?)",
                (token, now, selection_json, count),
            )
            await db.commit()

    async def history_ticket(self, db, token, expires_before):
        async with db.execute(
            "SELECT * FROM HistoryPurge WHERE token=? AND created_at >= ?", (token, expires_before)
        ) as cursor:
            return await cursor.fetchone()

    async def history_ticket_rows(self, db, selection_json):
        # Các phiếu phiên bản cũ chỉ lưu giờ ra và chỉ cho phép trạng thái EXITED.
        selection = json.loads(selection_json)
        selected = {
            sid: value if isinstance(value, list) else ["EXITED", value]
            for sid, value in selection.items()
        }
        async with db.execute(
            "SELECT s.* FROM json_each(?) chosen JOIN ParkingSession s ON s.session_id=chosen.key "
            f"WHERE {PURGE_ELIGIBLE_SQL} AND s.status=json_extract(chosen.value,'$[0]') "
            f"AND ({PURGE_DATE_SQL}) IS json_extract(chosen.value,'$[1]') ORDER BY s.session_id",
            (json.dumps(selected), ENTRY_RECOVERY_WINDOW_S),
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def finish_history_purge(self, db, ticket, path):
        await db.execute(
            "DELETE FROM ParkingSession WHERE pending_action IS NULL "
            "AND status IN ('EXITED','CANCELED','FORCE_CLOSED') "
            "AND session_id IN (SELECT key FROM json_each(?))", (ticket["session_ids"],)
        )
        await db.execute(
            "UPDATE HistoryPurge SET saved_path=?, session_ids='[]' WHERE token=?",
            (str(path), ticket["token"]),
        )
        await self.log_event_with_connection(
            db, "SESSION_HISTORY_PURGED", "WARN",
            f"Đã xuất và xóa {ticket['session_count']} phiên trong lịch sử. File Excel: {path}",
        )
        await db.commit()

    async def get_all_sessions(self) -> list[dict]:
        """Toàn bộ lịch sử gửi xe (xuất Excel), mới nhất trước."""
        async with self.get_connection() as db, db.execute(
            "SELECT * FROM ParkingSession ORDER BY COALESCE(entry_time, created_at) DESC"
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def upsert_vehicles(self, rows: list[dict]) -> dict:
        """Nhập thẻ/cư dân trong MỘT transaction: UID có sẵn thì cập nhật, UID mới thì thêm.
        Thẻ không có trong danh sách giữ nguyên."""
        created = updated = 0
        async with self.get_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                for row in rows:
                    cursor = await db.execute(
                        """UPDATE Vehicle SET license_plate = ?, owner_name = ?,
                               is_resident = ?, enabled = ?
                           WHERE rfid_uid = ?""",
                        (
                            row["license_plate"],
                            row["owner_name"],
                            1 if row["is_resident"] else 0,
                            1 if row["enabled"] else 0,
                            row["rfid_uid"],
                        ),
                    )
                    if cursor.rowcount:
                        updated += 1
                        continue
                    await db.execute(
                        """INSERT INTO Vehicle
                           (rfid_uid, license_plate, owner_name, is_resident, enabled)
                           VALUES (?, ?, ?, ?, ?)""",
                        (
                            row["rfid_uid"],
                            row["license_plate"],
                            row["owner_name"],
                            1 if row["is_resident"] else 0,
                            1 if row["enabled"] else 0,
                        ),
                    )
                    created += 1
                await self.log_event_with_connection(
                    db,
                    "VEHICLES_IMPORTED",
                    "INFO",
                    f"Nhap Excel: them {created} the, cap nhat {updated} the",
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        return {"created": created, "updated": updated}

    async def list_vehicles(self) -> list[dict]:
        async with self.get_connection() as db, db.execute(
            "SELECT * FROM Vehicle ORDER BY vehicle_id"
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def create_vehicle(
        self,
        rfid_uid: str,
        license_plate: str,
        owner_name: str,
        is_resident: bool,
        enabled: bool,
    ) -> dict:
        async with self.get_connection() as db:
            cursor = await db.execute(
                """INSERT INTO Vehicle
                   (rfid_uid, license_plate, owner_name, is_resident, enabled)
                   VALUES (?, ?, ?, ?, ?)""",
                (rfid_uid, license_plate, owner_name, is_resident, enabled),
            )
            await db.commit()
            return {
                "vehicle_id": cursor.lastrowid,
                "rfid_uid": rfid_uid,
                "license_plate": license_plate,
                "owner_name": owner_name,
                "is_resident": is_resident,
                "enabled": enabled,
            }

    async def get_vehicle_by_id(self, vehicle_id: int) -> dict | None:
        async with self.get_connection() as db, db.execute(
            "SELECT * FROM Vehicle WHERE vehicle_id = ?", (vehicle_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def update_vehicle(
        self,
        vehicle_id: int,
        license_plate: str,
        owner_name: str,
        is_resident: bool,
        rfid_uid: str | None = None,
        enabled: bool | None = None,
    ) -> dict | None:
        async with self.get_connection() as db:
            current = await self.get_vehicle_by_id(vehicle_id)
            if not current:
                return None
            final_enabled = (
                current["enabled"] if enabled is None else (1 if enabled else 0)
            )
            if rfid_uid:
                await db.execute(
                    """UPDATE Vehicle SET
                        license_plate = ?,
                        owner_name = ?,
                        is_resident = ?,
                        rfid_uid = ?,
                        enabled = ?
                    WHERE vehicle_id = ?""",
                    (
                        license_plate,
                        owner_name,
                        is_resident,
                        rfid_uid,
                        final_enabled,
                        vehicle_id,
                    ),
                )
            else:
                await db.execute(
                    """UPDATE Vehicle SET
                        license_plate = ?,
                        owner_name = ?,
                        is_resident = ?,
                        enabled = ?
                    WHERE vehicle_id = ?""",
                    (license_plate, owner_name, is_resident, final_enabled, vehicle_id),
                )
            await db.commit()
            return await self.get_vehicle_by_id(vehicle_id)

    async def toggle_vehicle_status(
        self,
        vehicle_id: int,
        enabled: bool | None = None,
    ) -> dict | None:
        async with self.get_connection() as db:
            vehicle = await self.get_vehicle_by_id(vehicle_id)
            if not vehicle:
                return None
            new_status = not vehicle["enabled"] if enabled is None else enabled
            await db.execute(
                "UPDATE Vehicle SET enabled = ? WHERE vehicle_id = ?",
                (new_status, vehicle_id),
            )
            await db.commit()
            vehicle["enabled"] = new_status
            return vehicle

    async def delete_vehicle(self, vehicle_id: int) -> bool:
        async with self.get_connection() as db:
            cursor = await db.execute(
                "DELETE FROM Vehicle WHERE vehicle_id = ?", (vehicle_id,)
            )
            await db.commit()
            return cursor.rowcount > 0

    async def purge_registered_data(self) -> dict:
        """Xóa dữ liệu đăng ký và phiên gửi xe, nhưng giữ nhật ký hệ thống."""
        now_str = get_now_iso()
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT entry_image, exit_image FROM ParkingSession"
            ) as cursor:
                rows = await cursor.fetchall()
            image_paths = sorted(
                {
                    path
                    for row in rows
                    for path in (row["entry_image"], row["exit_image"])
                    if path
                }
            )

            async with db.execute("SELECT COUNT(*) FROM Vehicle") as cursor:
                vehicle_count = (await cursor.fetchone())[0]
            async with db.execute("SELECT COUNT(*) FROM ParkingSession") as cursor:
                session_count = (await cursor.fetchone())[0]

            await db.execute("DELETE FROM ParkingSession")
            await db.execute("DELETE FROM Vehicle")
            await db.execute("DELETE FROM OfflineEventReceipt")
            await db.execute("DELETE FROM OfflineEventPending")
            await db.execute(
                "UPDATE ParkingSlot SET status = 'FREE', updated_at = ?",
                (now_str,),
            )
            await db.execute("DELETE FROM sqlite_sequence WHERE name = 'Vehicle'")
            await db.commit()

        return {
            "deleted_vehicles": vehicle_count,
            "deleted_sessions": session_count,
            "image_paths": image_paths,
        }

    async def get_protected_image_urls(self, cutoff: datetime | None) -> set[str]:
        """
        URL ảnh không được xóa khi dọn ảnh.

        - Phiên chưa kết thúc: `PARKED` (kể cả đang chờ ra, đã có exit_time),
          `PENDING_IN`, `TIME_UNCERTAIN` (lượt offline chờ đối soát), hoặc chưa có exit_time.
        - Phiên đã kết thúc nhưng mốc kết thúc >= `cutoff` (còn trong hạn lưu). Mốc kết
          thúc là exit_time; phiên `CANCELED` (hủy vì không có PASSED) không có exit_time
          nên dùng pending_since, rồi entry_time, rồi created_at.
          `cutoff=None` (tắt hạn theo ngày) thì chỉ bảo vệ phiên chưa kết thúc.
        Mốc kết thúc không đọc được thì giữ ảnh (không đoán).
        """
        async with (
            self.get_connection() as db,
            db.execute(
                "SELECT status, exit_time, pending_since, entry_time, created_at, "
                "entry_image, exit_image FROM ParkingSession "
                "WHERE entry_image IS NOT NULL OR exit_image IS NOT NULL"
            ) as cursor,
        ):
            rows = await cursor.fetchall()
        protected: set[str] = set()
        for row in rows:
            keep = row["status"] in ("PARKED", "PENDING_IN", "TIME_UNCERTAIN")
            if not keep:
                ended_at = row["exit_time"]
                if row["status"] == "CANCELED":
                    ended_at = row["pending_since"] or row["entry_time"] or row["created_at"]
                try:
                    exit_dt = datetime.fromisoformat(ended_at)
                except (TypeError, ValueError):
                    keep = True
                else:
                    if exit_dt.tzinfo is None:
                        exit_dt = exit_dt.replace(tzinfo=TZ_VN)
                    keep = cutoff is not None and exit_dt >= cutoff
            if keep:
                protected.update(
                    url for url in (row["entry_image"], row["exit_image"]) if url
                )
        return protected

    async def mark_images_purged(self, urls: list[str]) -> int:
        """Đặt entry_image/exit_image = NULL cho các ảnh đã bị xóa khỏi đĩa. Trả số phiên bị sửa."""
        if not urls:
            return 0
        changed: set[str] = set()
        async with self.get_connection() as db:
            for start in range(0, len(urls), 500):
                chunk = urls[start : start + 500]
                marks = ",".join("?" * len(chunk))
                for column in ("entry_image", "exit_image"):
                    async with db.execute(
                        f"SELECT session_id FROM ParkingSession WHERE {column} IN ({marks})",
                        chunk,
                    ) as cursor:
                        changed.update(row[0] for row in await cursor.fetchall())
                    await db.execute(
                        f"UPDATE ParkingSession SET {column} = NULL WHERE {column} IN ({marks})",
                        chunk,
                    )
            await db.commit()
        return len(changed)

    async def get_sessions_by_image_urls(self, urls: list[str]) -> list[dict]:
        """Các phiên có entry_image hoặc exit_image nằm trong `urls` (để đóng vào file lưu trữ)."""
        if not urls:
            return []
        found: dict[str, dict] = {}
        async with self.get_connection() as db:
            for start in range(0, len(urls), 400):
                chunk = urls[start : start + 400]
                marks = ",".join("?" * len(chunk))
                async with db.execute(
                    f"SELECT * FROM ParkingSession WHERE entry_image IN ({marks}) "
                    f"OR exit_image IN ({marks})",
                    (*chunk, *chunk),
                ) as cursor:
                    for row in await cursor.fetchall():
                        found[row["session_id"]] = dict(row)
        return sorted(found.values(), key=lambda s: s.get("entry_time") or s.get("created_at") or "")

    async def get_events(self, after_event_id: int | None = None) -> list[dict]:
        """Nhật ký hệ thống theo thứ tự cũ → mới; `after_event_id` để lấy phần chưa lưu trữ."""
        async with (
            self.get_connection() as db,
            db.execute(
                "SELECT * FROM SystemEvent WHERE event_id > ? ORDER BY event_id",
                (after_event_id or 0,),
            ) as cursor,
        ):
            return [dict(row) for row in await cursor.fetchall()]

    async def add_archive_record(self, record: dict) -> None:
        async with self.get_connection() as db:
            await db.execute(
                "INSERT INTO ArchiveLog (seq, file_name, sha256, prev_sha256, created_at, reason, "
                "session_count, image_count, event_count, size_bytes, last_event_id, archive_dir) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record["seq"], record["file_name"], record["sha256"], record["prev_sha256"],
                    record["created_at"], record["reason"], record["session_count"],
                    record["image_count"], record["event_count"], record["size_bytes"],
                    record["last_event_id"], record["archive_dir"],
                ),
            )
            await db.commit()

    async def list_archive_records(self) -> list[dict]:
        async with (
            self.get_connection() as db,
            db.execute("SELECT * FROM ArchiveLog ORDER BY seq") as cursor,
        ):
            return [dict(row) for row in await cursor.fetchall()]

    async def get_last_archive_record(self) -> dict | None:
        async with (
            self.get_connection() as db,
            db.execute("SELECT * FROM ArchiveLog ORDER BY seq DESC LIMIT 1") as cursor,
        ):
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def claim_offline_event(self, event_id: str) -> bool:
        """Trả về False nếu event đã được xử lý trước đó."""
        async with self.get_connection() as db:
            try:
                await db.execute(
                    "INSERT INTO OfflineEventReceipt (event_id, processed_at) VALUES (?, ?)",
                    (event_id, get_now_iso()),
                )
                await db.commit()
                return True
            except aiosqlite.IntegrityError:
                return False

    async def process_offline_event(
        self,
        event_id: str,
        gate: str,
        uid: str,
        offline_uptime_ms: int | None = None,
        transaction_id: str | None = None,
    ) -> bool:
        """Lưu lượt offline để đối soát; ghi nhận vào ParkingSession idempotent.
        Nếu transaction_id đã có phiên chờ thì sự kiện chỉ xác nhận PASSED cho phiên đó."""
        now_str = get_now_iso()
        async with self.get_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                await db.execute(
                    "INSERT INTO OfflineEventReceipt (event_id, processed_at) VALUES (?, ?)",
                    (event_id, now_str),
                )
            except aiosqlite.IntegrityError:
                await db.rollback()
                return False

            if transaction_id:
                async with db.execute(
                    "SELECT * FROM ParkingSession WHERE pending_tx = ?",
                    (transaction_id,),
                ) as cursor:
                    known = await cursor.fetchone()
                if known:
                    outcome = await self._confirm_row(db, known)
                    await self.log_event_with_connection(
                        db,
                        "OFFLINE_BATCH_EVENT",
                        "INFO",
                        f"Offline event {event_id} xac nhan giao dich da biet {transaction_id}: {outcome}",
                    )
                    await db.commit()
                    return True

            # Kiểm tra xem UID này có đang có session PARKED hoặc PENDING_IN hay không
            async with db.execute(
                "SELECT session_id, status FROM ParkingSession WHERE uid = ? AND status IN ('PARKED', 'PENDING_IN')",
                (uid,),
            ) as cursor:
                active_session = await cursor.fetchone()

            if not active_session:
                # Lượt vào offline: không dùng received_at làm entry_time thực tế (entry_time=NULL,
                # time_uncertain=1); không gán biển đăng ký làm biển OCR; fee NULL.
                session_id = f"OFF-{event_id}"
                await db.execute(
                    """
                    INSERT INTO ParkingSession (
                        session_id, uid, entry_plate, entry_time, entry_image, verified,
                        status, fee, slot_confirmed, tariff_version_id, tariff_unit, tariff_price_vnd,
                        pending_tx, time_uncertain, created_at
                    ) VALUES (?, ?, NULL, NULL, NULL, 0, 'PARKED', NULL, 1, NULL, NULL, NULL, ?, 1, ?)
                """,
                    (session_id, uid, transaction_id, now_str),
                )
            elif active_session["status"] == "PENDING_IN":
                # Phiên đang chờ qua cổng vào lúc mất mạng: chốt thành PARKED theo sự kiện offline
                await db.execute(
                    """
                    UPDATE ParkingSession SET
                        status = 'PARKED',
                        pending_action = NULL,
                        verified = COALESCE(pending_verified, verified)
                    WHERE session_id = ?
                """,
                    (active_session["session_id"],),
                )
            else:
                # Lượt ra offline: exit_time=NULL + cờ time_uncertain, fee=NULL, chờ đối soát.
                await db.execute(
                    """
                    UPDATE ParkingSession SET
                        exit_plate = NULL,
                        exit_time = NULL,
                        status = 'TIME_UNCERTAIN',
                        fee = NULL,
                        verified = 0,
                        time_uncertain = 1
                    WHERE session_id = ? AND status = 'PARKED'
                """,
                    (active_session["session_id"],),
                )

            # Đồng thời lưu vào OfflineEventPending để phục vụ đối soát
            await db.execute(
                """INSERT INTO OfflineEventPending
                (event_id, gate, uid, offline_uptime_ms, received_at, reason)
                VALUES (?, ?, ?, ?, ?, 'TIME_UNCERTAIN')""",
                (event_id, gate, uid, offline_uptime_ms, now_str),
            )

            await self.log_event_with_connection(
                db,
                "OFFLINE_BATCH_EVENT",
                "INFO",
                f"Ghi nhan offline event {event_id} cho UID {uid} tai {gate}",
            )
            await db.commit()

        return True

    async def get_pending_offline_events(self) -> list[dict]:
        """Lấy danh sách các sự kiện ngoại tuyến cần đối soát."""
        async with self.get_connection() as db, db.execute(
            "SELECT * FROM OfflineEventPending ORDER BY received_at DESC"
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def reconcile_offline_session(
        self,
        session_id: str,
        verified_entry_time: str,
        verified_exit_time: str,
        verified_plate: str | None = None,
        verified_tariff_unit: str | None = None,
        verified_tariff_price_vnd: int | None = None,
    ) -> dict | None:
        """
        Đối soát phiên offline khi có thời gian đủ tin cậy.
        Dùng chung calculate_fee(); phiên thiếu snapshot cần biểu phí được xác minh rõ.
        """
        async with self.get_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT * FROM ParkingSession WHERE session_id = ?", (session_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    await db.rollback()
                    return None
                session = dict(row)

            if session["status"] not in {"PARKED", "TIME_UNCERTAIN"} or (
                session["status"] == "PARKED" and not session_id.startswith("OFF-")
            ):
                await db.rollback()
                return None

            unit = session.get("tariff_unit")
            price = session.get("tariff_price_vnd")
            if unit is None or price is None:
                unit, price = verified_tariff_unit, verified_tariff_price_vnd
            elif (
                verified_tariff_unit is not None
                or verified_tariff_price_vnd is not None
            ) and (verified_tariff_unit, verified_tariff_price_vnd) != (unit, price):
                await db.rollback()
                raise ValueError("Bieu phi doi soat khac snapshot cua phien")

            try:
                entry_dt = datetime.fromisoformat(verified_entry_time)
                exit_dt = datetime.fromisoformat(verified_exit_time)
                fee = calculate_fee(
                    entry_dt,
                    exit_dt,
                    unit,
                    price,
                )
            except (TypeError, ValueError) as e:
                await db.rollback()
                raise ValueError(f"Thoi gian hoac bieu phi doi soat khong hop le: {e}")

            final_entry_plate = verified_plate or session.get("entry_plate")
            final_exit_plate = (
                verified_plate or session.get("exit_plate") or final_entry_plate
            )

            await db.execute(
                """
                UPDATE ParkingSession SET
                    entry_time = ?,
                    exit_time = ?,
                    entry_plate = ?,
                    exit_plate = ?,
                    fee = ?,
                    tariff_unit = ?,
                    tariff_price_vnd = ?,
                    status = 'EXITED',
                    verified = 1,
                    time_uncertain = 0
                WHERE session_id = ?
            """,
                (
                    verified_entry_time,
                    verified_exit_time,
                    final_entry_plate,
                    final_exit_plate,
                    fee,
                    unit,
                    price,
                    session_id,
                ),
            )

            event_id_candidate = session_id.replace("OFF-", "")
            await db.execute(
                "DELETE FROM OfflineEventPending WHERE event_id = ?",
                (event_id_candidate,),
            )
            await self.log_event_with_connection(
                db,
                "OFFLINE_RECONCILED",
                "INFO",
                f"Doi soat thanh cong phien {session_id}: Phi={fee}d, Vao={verified_entry_time}, Ra={verified_exit_time}",
            )
            await db.commit()
            async with db.execute(
                "SELECT * FROM ParkingSession WHERE session_id = ?", (session_id,)
            ) as cursor:
                return dict(await cursor.fetchone())

    # ---- Bổ sung: đồng bộ offline, đối soát, đóng phiên thủ công, thống kê ----------

    async def get_inside_uids(self, uids: list[str]) -> set[str]:
        """Các UID (trong danh sách cho trước) đang có xe trong bãi: PARKED hoặc PENDING_IN."""
        if not uids:
            return set()
        placeholders = ",".join("?" for _ in uids)
        async with self.get_connection() as db, db.execute(
            f"SELECT uid FROM ParkingSession WHERE status IN ('PARKED', 'PENDING_IN') "
            f"AND uid IN ({placeholders})",
            tuple(uids),
        ) as cursor:
            return {row["uid"] for row in await cursor.fetchall()}

    async def get_session(self, session_id: str) -> dict | None:
        async with self.get_connection() as db, db.execute(
            "SELECT * FROM ParkingSession WHERE session_id = ?", (session_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def list_sessions_to_reconcile(self) -> list[dict]:
        """Phiên TIME_UNCERTAIN (xe ra lúc mất mạng) cần nhân viên nhập giờ để tính phí.
        offline_received_at: thời điểm Backend nhận sự kiện offline, là cận trên của giờ ra thực tế."""
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT * FROM ParkingSession WHERE status = 'TIME_UNCERTAIN' "
                "ORDER BY created_at DESC"
            ) as cursor:
                sessions = [dict(row) for row in await cursor.fetchall()]
            for session in sessions:
                async with db.execute(
                    "SELECT received_at, gate FROM OfflineEventPending WHERE uid = ? "
                    "AND julianday(received_at) >= julianday(?) ORDER BY received_at DESC LIMIT 1",
                    (session["uid"], session["created_at"]),
                ) as cursor:
                    hint = await cursor.fetchone()
                session["offline_received_at"] = hint["received_at"] if hint else None
                session["offline_gate"] = hint["gate"] if hint else None
            return sessions

    async def clear_offline_pending_for(self, uid: str, since: str) -> int:
        """Xóa các sự kiện offline chờ đối soát của UID sau mốc tạo phiên."""
        async with self.get_connection() as db:
            cursor = await db.execute(
                "DELETE FROM OfflineEventPending WHERE uid = ? "
                "AND julianday(received_at) >= julianday(?)",
                (uid, since),
            )
            await db.commit()
            return cursor.rowcount

    async def force_close_session(
        self, session_id: str, charge_fee: bool, reason: str
    ) -> dict | None:
        """Nhân viên đóng một phiên đang giữ chỗ (vd xe đã ra bằng mở cổng tay).

        charge_fee=True: xe đã rời bãi -> EXITED, tính phí tới hiện tại theo snapshot biểu phí
        (cần biết giờ vào). charge_fee=False: hủy -> FORCE_CLOSED, không tính phí.
        Trả về None nếu phiên không tồn tại hoặc không còn giữ chỗ."""
        now = datetime.now(TZ_VN)
        now_str = now.isoformat()
        async with self.get_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT * FROM ParkingSession WHERE session_id = ? "
                "AND status IN ('PARKED', 'PENDING_IN')",
                (session_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                await db.rollback()
                return None
            if charge_fee:
                try:
                    fee = calculate_fee(
                        datetime.fromisoformat(row["entry_time"]),
                        now,
                        row["tariff_unit"],
                        row["tariff_price_vnd"],
                    )
                except (TypeError, ValueError) as exc:
                    await db.rollback()
                    raise ValueError(
                        "Phien thieu gio vao hoac bieu phi: dung Doi soat/Huy khong tinh phi"
                    ) from exc
                await db.execute(
                    """UPDATE ParkingSession SET status = 'EXITED', exit_time = ?, fee = ?,
                       exit_plate = COALESCE(exit_plate, entry_plate), verified = 0,
                       pending_action = NULL, pending_since = NULL, slot_confirmed = 1
                       WHERE session_id = ?""",
                    (now_str, fee, session_id),
                )
            else:
                fee = None
                await db.execute(
                    """UPDATE ParkingSession SET status = 'FORCE_CLOSED', exit_time = ?,
                       fee = NULL, pending_action = NULL, pending_since = NULL, slot_confirmed = 1
                       WHERE session_id = ?""",
                    (now_str, session_id),
                )
            await self.log_event_with_connection(
                db,
                "SESSION_FORCE_CLOSED",
                "WARN",
                f"Nhan vien dong phien {session_id} UID={row['uid']} "
                f"({'thu phi ' + str(fee) + 'd' if charge_fee else 'khong tinh phi'}): {reason}",
            )
            await db.commit()
            async with db.execute(
                "SELECT * FROM ParkingSession WHERE session_id = ?", (session_id,)
            ) as cursor:
                return dict(await cursor.fetchone())

    async def get_today_stats(self) -> dict:
        """Thống kê trong ngày theo giờ Việt Nam (so sánh bằng julianday để đúng mọi múi giờ)."""
        start = datetime.now(TZ_VN).replace(hour=0, minute=0, second=0, microsecond=0)
        start_str = start.isoformat()
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT COUNT(*) AS exits, COALESCE(SUM(fee), 0) AS revenue FROM ParkingSession "
                "WHERE status = 'EXITED' AND exit_time IS NOT NULL "
                "AND julianday(exit_time) >= julianday(?)",
                (start_str,),
            ) as cursor:
                exits_row = await cursor.fetchone()
            async with db.execute(
                "SELECT COUNT(*) AS entries FROM ParkingSession "
                "WHERE status IN ('PARKED', 'EXITED', 'TIME_UNCERTAIN') "
                "AND julianday(COALESCE(entry_time, created_at)) >= julianday(?)",
                (start_str,),
            ) as cursor:
                entries_row = await cursor.fetchone()
            async with db.execute(
                "SELECT "
                "SUM(CASE WHEN status = 'PARKED' THEN 1 ELSE 0 END) AS parked, "
                "SUM(CASE WHEN status = 'PENDING_IN' OR pending_action IS NOT NULL THEN 1 ELSE 0 END) AS pending, "
                "SUM(CASE WHEN status = 'TIME_UNCERTAIN' THEN 1 ELSE 0 END) AS uncertain "
                "FROM ParkingSession"
            ) as cursor:
                counts = await cursor.fetchone()
        return {
            "date": start.date().isoformat(),
            "revenue_vnd": int(exits_row["revenue"] or 0),
            "exits": int(exits_row["exits"] or 0),
            "entries": int(entries_row["entries"] or 0),
            "parked": int(counts["parked"] or 0),
            "pending_pass": int(counts["pending"] or 0),
            "to_reconcile": int(counts["uncertain"] or 0),
        }


db_manager = DatabaseManager()
