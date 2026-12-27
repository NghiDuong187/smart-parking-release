"""Schema Pydantic v2 cho toàn bộ giao thức WebSocket và REST."""

from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

Uid = Annotated[str, Field(pattern=r"^[0-9A-F]{4,20}$")]
TransactionId = Annotated[str, Field(pattern=r"^(EN|EX)-[0-9A-F]{4}-[0-9]{4}$")]
CommandId = Annotated[str, Field(min_length=1, max_length=80)]


class ProtocolMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    v: Literal[1] = 1
    type: str


class DeviceHello(ProtocolMessage):
    type: Literal["DEVICE_HELLO"]
    device_id: Annotated[str, Field(min_length=1, max_length=64)]
    fw_version: Annotated[str, Field(min_length=1, max_length=32)]
    boot_id: Annotated[str, Field(pattern=r"^[0-9A-F]{4}$")]
    whitelist_version: Annotated[int, Field(ge=0)]
    # Firmware cũ không gửi trường này.
    reset_reason: Annotated[str, Field(pattern=r"^[A-Z_]{1,16}$")] | None = None


class Heartbeat(ProtocolMessage):
    type: Literal["HEARTBEAT"]
    uptime_ms: Annotated[int, Field(ge=0)]
    rssi: Annotated[int, Field(ge=-127, le=0)]
    entry_state: str
    exit_state: str
    fire: bool
    queued_events: Annotated[int, Field(ge=0)]
    rfid_entry_online: bool | None = None
    rfid_exit_online: bool | None = None


class RfidEvent(ProtocolMessage):
    type: Literal["RFID_EVENT"]
    transaction_id: TransactionId
    gate: Literal["ENTRY", "EXIT"]
    uid: Uid
    uptime_ms: Annotated[int, Field(ge=0)]


class PassEvent(ProtocolMessage):
    type: Literal["PASS_EVENT"]
    transaction_id: TransactionId
    gate: Literal["ENTRY", "EXIT"]
    result: Literal["PASSED", "NO_VEHICLE", "BLOCKED"]
    uptime_ms: Annotated[int, Field(ge=0)]


class ManualOpen(ProtocolMessage):
    """Thông báo nút cứng BT1/BT2 đã mở cổng tay; chỉ để ghi nhật ký và cảnh báo."""

    type: Literal["MANUAL_OPEN"]
    gate: Literal["ENTRY", "EXIT"]
    source: Literal["BUTTON"]
    uptime_ms: Annotated[int, Field(ge=0)]


class GateState(ProtocolMessage):
    type: Literal["GATE_STATE"]
    gate: Literal["ENTRY", "EXIT"]
    fsm_state: Annotated[str, Field(min_length=1, max_length=32)]
    barrier: Literal["OPEN", "CLOSED", "MOVING"]
    angle: Annotated[int, Field(ge=0, le=90)]
    pass_blocked: bool


class Slots(BaseModel):
    model_config = ConfigDict(extra="forbid")

    s1: Literal[0, 1]
    s2: Literal[0, 1]
    s3: Literal[0, 1]
    s4: Literal[0, 1]


class SlotUpdate(ProtocolMessage):
    type: Literal["SLOT_UPDATE"]
    slots: Slots
    available: Annotated[int, Field(ge=0, le=4)]


class LightState(ProtocolMessage):
    type: Literal["LIGHT_STATE"]
    on: bool
    ldr: Annotated[int, Field(ge=0, le=4095)]
    mode: Literal["AUTO", "MANUAL"]


class FireAlert(ProtocolMessage):
    type: Literal["FIRE_ALERT"]
    active: bool
    uptime_ms: Annotated[int, Field(ge=0)]


class Ack(ProtocolMessage):
    type: Literal["ACK"]
    ref: CommandId
    ok: bool
    detail: Annotated[str, Field(max_length=200)] = ""


class OfflineEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gate: Literal["ENTRY", "EXIT"]
    uid: Uid
    result: Literal["PASSED"]
    offline_uptime_ms: Annotated[int, Field(ge=0)]
    transaction_id: TransactionId | None = None
    event_id: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    offline: Literal[True] = True


class OfflineBatch(ProtocolMessage):
    type: Literal["OFFLINE_BATCH"]
    batch_id: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    events: Annotated[list[OfflineEvent], Field(max_length=100)]


DeviceInbound = (
    DeviceHello
    | Heartbeat
    | RfidEvent
    | PassEvent
    | ManualOpen
    | GateState
    | SlotUpdate
    | LightState
    | FireAlert
    | Ack
    | OfflineBatch
)

DEVICE_ADAPTER = TypeAdapter(DeviceInbound)


class GateCommand(ProtocolMessage):
    type: Literal["GATE_CMD"]
    cmd_id: CommandId
    gate: Literal["ENTRY", "EXIT"]
    command: Literal["OPEN", "CLOSE"]


class FireReset(ProtocolMessage):
    type: Literal["FIRE_RESET"]
    cmd_id: CommandId


class LightCommand(ProtocolMessage):
    type: Literal["LIGHT_CMD"]
    cmd_id: CommandId
    mode: Literal["ON", "OFF", "AUTO"]


TZ_VN = timezone(timedelta(hours=7))


def _normalize_time(value: str, field: str) -> str:
    """Giờ do nhân viên nhập: ISO8601 bắt buộc có múi giờ, lưu thống nhất theo giờ Việt Nam
    để so sánh chuỗi/julianday trong CSDL nhất quán với giờ hệ thống ghi."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} phai la ISO8601") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} phai co mui gio")
    return parsed.astimezone(TZ_VN).isoformat()


def _validate_entry_time(value: str | None) -> str | None:
    if value is None:
        return value
    return _normalize_time(value, "entry_time_override")


class ReviewDecision(ProtocolMessage):
    type: Literal["REVIEW_DECISION"]
    transaction_id: TransactionId
    approve: bool
    plate_override: Annotated[str, Field(min_length=6, max_length=16)] | None = None
    entry_time_override: str | None = None

    _check_entry_time = field_validator("entry_time_override")(_validate_entry_time)


class RfidEnrollStart(ProtocolMessage):
    type: Literal["RFID_ENROLL_START"]
    request_id: CommandId


class RfidEnrollCancel(ProtocolMessage):
    type: Literal["RFID_ENROLL_CANCEL"]
    request_id: CommandId


DashboardInbound = (
    GateCommand
    | FireReset
    | LightCommand
    | ReviewDecision
    | RfidEnrollStart
    | RfidEnrollCancel
)
DASHBOARD_ADAPTER = TypeAdapter(DashboardInbound)


class ManualGateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gate: Literal["ENTRY", "EXIT"]
    command: Literal["OPEN", "CLOSE"]


class ReviewDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transaction_id: TransactionId
    approve: bool
    plate_override: Annotated[str, Field(min_length=6, max_length=16)] | None = None
    entry_time_override: str | None = None

    _check_entry_time = field_validator("entry_time_override")(_validate_entry_time)


class VehicleCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rfid_uid: Uid
    license_plate: Annotated[str, Field(min_length=6, max_length=16)]
    owner_name: Annotated[str, Field(min_length=1, max_length=120)]
    is_resident: bool = True
    enabled: bool = True


class VehicleUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    license_plate: Annotated[str, Field(min_length=6, max_length=16)]
    owner_name: Annotated[str, Field(min_length=1, max_length=120)]
    is_resident: bool = True
    rfid_uid: Uid | None = None
    enabled: bool | None = None


class VehicleStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class TariffUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    unit: Literal["HOUR", "DAY", "WEEK", "MONTH"]
    price_vnd: Annotated[int, Field(strict=True, ge=1, le=100_000_000)]


class HistoryRange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_inactive: bool = Field(default=False, strict=True)
    date_from: str | None = None
    date_to: str | None = None


class HistoryConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(pattern=r"^[0-9a-f]{32}$")


class ExportRequest(BaseModel):
    """Yêu cầu xuất dữ liệu và lưu vào EXPORT_DIR trên máy chạy Backend."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    kind: Literal["xlsx", "sessions_csv", "events_csv"]
    date_from: str | None = Field(None, alias="from")
    date_to: str | None = Field(None, alias="to")
    severity: Literal["INFO", "WARN", "CRITICAL"] | None = None


class ReconcileRequest(BaseModel):
    """Đối soát phiên TIME_UNCERTAIN (xe ra lúc mất mạng): nhân viên nhập giờ vào/ra thực tế."""

    model_config = ConfigDict(extra="forbid")

    entry_time: str
    exit_time: str
    plate: Annotated[str, Field(min_length=6, max_length=16)] | None = None

    @field_validator("entry_time")
    @classmethod
    def _entry(cls, value: str) -> str:
        return _normalize_time(value, "entry_time")

    @field_validator("exit_time")
    @classmethod
    def _exit(cls, value: str) -> str:
        return _normalize_time(value, "exit_time")


class ForceCloseRequest(BaseModel):
    """Đóng một phiên đang giữ chỗ. charge_fee=True: xe đã ra, thu phí tới hiện tại."""

    model_config = ConfigDict(extra="forbid")

    charge_fee: bool
    reason: Annotated[str, Field(min_length=3, max_length=200)]
