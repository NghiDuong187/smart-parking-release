"""
Quản lý các kết nối WebSocket song song: /ws/device và /ws/dashboard.
Lưu giữ trạng thái thời gian thực để gửi STATE_SNAPSHOT ngay khi Dashboard kết nối.
"""

import json
import logging
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import WebSocket

logger = logging.getLogger("smart_parking.ws")


class WebSocketManager:
    def __init__(self):
        self.device_connections: set[WebSocket] = set()
        self.dashboard_connections: set[WebSocket] = set()
        # boot_id từ DEVICE_HELLO gần nhất: thành phần bắt buộc của chữ ký lệnh v2.
        self.device_boot_id: str | None = None
        # Phiên bản whitelist đã gửi cho kết nối hiện tại, tránh gửi lặp khi không đổi.
        self.last_whitelist_version: int | None = None
        # boot_id đã ghi nhật ký DEVICE_BOOT: nối lại Wi-Fi cùng lần khởi động không ghi lặp.
        self.last_logged_boot_id: str | None = None

        # Lịch sử GATE_STATE gần nhất mỗi cổng: [(monotonic, fsm_state)], dùng kiểm tra board đã mở cổng.
        self.gate_state_history: dict[str, list[tuple[float, str]]] = {
            "ENTRY": [],
            "EXIT": [],
        }

        # Cache trạng thái hệ thống thời gian thực
        self.state_snapshot: dict[str, Any] = {
            "slots": {"s1": 0, "s2": 0, "s3": 0, "s4": 0},
            "available": 4,
            "entry_gate": {
                "fsm_state": "IDLE",
                "barrier": "CLOSED",
                "angle": 0,
                "pass_blocked": None,
            },
            "exit_gate": {
                "fsm_state": "IDLE",
                "barrier": "CLOSED",
                "angle": 0,
                "pass_blocked": None,
            },
            "fire": False,
            "light": {"on": False, "ldr": 0, "mode": "AUTO"},
            "rfid_readers": {"entry": None, "exit": None},
            "fw_version": None,
            "reset_reason": None,
            # Chẩn đoán thiết bị từ HEARTBEAT (None = chưa có dữ liệu)
            "device": {"rssi": None, "uptime_ms": None, "queued_events": None},
            "connection_status": {
                "esp32": False,
                "ai": False,
                "cameras": {"entry": False, "exit": False},
            },
        }

    async def connect_device(self, websocket: WebSocket):
        await websocket.accept()
        self.device_connections.add(websocket)
        # Chưa có HELLO của kết nối mới: không ký lệnh bằng boot_id cũ.
        self.device_boot_id = None
        self.last_whitelist_version = None
        # Luôn làm mới telemetry IR/reader khi có kết nối thiết bị mới để không lưu giá trị cũ nếu socket trước chưa kịp đóng.
        self.clear_device_telemetry()
        self.state_snapshot["connection_status"]["esp32"] = True
        logger.info(
            f"ESP32 da ket noi. Tong so thiet bi: {len(self.device_connections)}"
        )
        await self.broadcast_to_dashboard(
            {
                "v": 1,
                "type": "CONNECTION_STATUS",
                **self.state_snapshot["connection_status"],
            }
        )

    def disconnect_device(self, websocket: WebSocket):
        if websocket in self.device_connections:
            self.device_connections.remove(websocket)
        self.state_snapshot["connection_status"]["esp32"] = (
            len(self.device_connections) > 0
        )
        if not self.device_connections:
            self.clear_device_telemetry()
            self.device_boot_id = None
            self.last_whitelist_version = None
        logger.warning(
            f"ESP32 da ngat ket noi. Con lai: {len(self.device_connections)}"
        )

    async def connect_dashboard(
        self,
        websocket: WebSocket,
        recent_sessions: list[dict],
        recent_events: list[dict],
        pending_reviews: list[dict],
    ):
        await websocket.accept()
        self.dashboard_connections.add(websocket)
        logger.info(
            f"Dashboard client moi da ket noi. Tong so dashboard: {len(self.dashboard_connections)}"
        )

        # Gửi STATE_SNAPSHOT đầy đủ ngay khi mở Dashboard
        snapshot_msg = {
            "v": 1,
            "type": "STATE_SNAPSHOT",
            **self.state_snapshot,
            "recent_sessions": recent_sessions,
            "recent_events": recent_events,
            "pending_reviews": pending_reviews,
        }
        await websocket.send_text(json.dumps(snapshot_msg, ensure_ascii=False))

    def disconnect_dashboard(self, websocket: WebSocket):
        if websocket in self.dashboard_connections:
            self.dashboard_connections.remove(websocket)
        logger.info(
            f"Dashboard client ngat ket noi. Con lai: {len(self.dashboard_connections)}"
        )

    async def broadcast_to_dashboard(self, message: dict[str, Any]):
        """Gửi thông điệp thời gian thực tới tất cả Dashboard đang mở"""
        if not self.dashboard_connections:
            return
        payload = json.dumps(message, ensure_ascii=False)
        disconnected = set()
        # Lặp trên bản sao: trong lúc await send_text, dashboard khác có thể kết nối/ngắt
        # làm set đổi kích thước (RuntimeError) và bỏ dở việc xử lý bản tin đang chạy.
        for ws in list(self.dashboard_connections):
            try:
                await ws.send_text(payload)
            except Exception as e:  # noqa: BLE001 - socket hỏng thì loại khỏi danh sách
                logger.error(f"Loi gui toi dashboard: {e}")
                disconnected.add(ws)
        for ws in disconnected:
            self.dashboard_connections.discard(ws)

    async def send_to_device(self, message: dict[str, Any]):
        """Gửi lệnh hoặc kết quả xác thực tới vi điều khiển ESP32"""
        if not self.device_connections:
            logger.warning("Khong the gui toi ESP32: Khong co thiet bi nao ket noi")
            return False
        payload = json.dumps(message, ensure_ascii=False)
        disconnected = set()
        sent = False
        for ws in list(self.device_connections):
            try:
                await ws.send_text(payload)
                sent = True
            except Exception as e:  # noqa: BLE001 - socket hỏng thì loại khỏi danh sách
                logger.error(f"Loi gui toi ESP32: {e}")
                disconnected.add(ws)
        for ws in disconnected:
            self.device_connections.discard(ws)
        return sent

    def update_cached_slots(self, slots: dict[str, int], available: int):
        self.state_snapshot["slots"] = slots
        self.state_snapshot["available"] = available

    def update_cached_gate(
        self, gate: str, fsm_state: str, barrier: str, angle: int, pass_blocked: bool
    ):
        key = "entry_gate" if gate == "ENTRY" else "exit_gate"
        history = self.gate_state_history.setdefault(gate, [])
        history.append((time.monotonic(), fsm_state))
        del history[:-30]
        self.state_snapshot[key] = {
            "fsm_state": fsm_state,
            "barrier": barrier,
            "angle": angle,
            "pass_blocked": pass_blocked,
            "pass_updated_at": datetime.now(UTC).isoformat(),
        }

    def gate_states_since(self, gate: str, since: float) -> list[str]:
        """Các fsm_state board báo cho cổng này kể từ mốc monotonic `since`."""
        return [st for ts, st in self.gate_state_history.get(gate, []) if ts >= since]

    def update_cached_fire(self, active: bool):
        self.state_snapshot["fire"] = active

    def update_cached_rfid_readers(
        self,
        *,
        entry_online: bool | None = None,
        exit_online: bool | None = None,
        fields: set[str],
    ):
        # Legacy heartbeat co the khong co field; explicit null = UNKNOWN.
        if "rfid_entry_online" in fields:
            self.state_snapshot["rfid_readers"]["entry"] = entry_online
        if "rfid_exit_online" in fields:
            self.state_snapshot["rfid_readers"]["exit"] = exit_online

    def clear_device_telemetry(self):
        for key in ("entry_gate", "exit_gate"):
            self.state_snapshot[key]["pass_blocked"] = None
            self.state_snapshot[key].pop("pass_updated_at", None)
        self.state_snapshot["rfid_readers"] = {"entry": None, "exit": None}
        self.state_snapshot["fw_version"] = None
        self.state_snapshot["reset_reason"] = None
        self.state_snapshot["device"] = {
            "rssi": None,
            "uptime_ms": None,
            "queued_events": None,
        }

    def update_cached_device(self, rssi: int, uptime_ms: int, queued_events: int):
        self.state_snapshot["device"] = {
            "rssi": rssi,
            "uptime_ms": uptime_ms,
            "queued_events": queued_events,
        }

    def update_cached_light(self, on: bool, ldr: int, mode: str):
        self.state_snapshot["light"] = {"on": on, "ldr": ldr, "mode": mode}

    def update_ai_status(self, ai_ready: bool, entry_cam: bool, exit_cam: bool):
        self.state_snapshot["connection_status"]["ai"] = ai_ready
        self.state_snapshot["connection_status"]["cameras"] = {
            "entry": entry_cam,
            "exit": exit_cam,
        }


ws_manager = WebSocketManager()
