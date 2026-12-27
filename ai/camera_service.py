"""
Dịch vụ quản lý Dual Camera USB (DirectShow trên Windows).
Chạy luồng ngầm thu nhận frame liên tục để loại bỏ hiện tượng đọng buffer.
"""

import logging
import sys
import threading
import time

import cv2
import numpy as np

from backend.config import (
    CAMERA_ALLOW_SIMULATION,
    CAMERA_ENTRY_SOURCE,
    CAMERA_EXIT_SOURCE,
    CAMERA_HEIGHT,
    CAMERA_WIDTH,
)

logger = logging.getLogger("smart_parking.camera")


class CameraWorker(threading.Thread):
    def __init__(
        self,
        source: int | str,
        gate_name: str,
        width: int = 1280,
        height: int = 720,
        allow_simulation: bool = False,
    ):
        super().__init__(daemon=True)
        self.source = source
        self.gate_name = gate_name
        self.width = width
        self.height = height

        self.running = False
        self.cap: cv2.VideoCapture | None = None
        self.lock = threading.Lock()
        self.is_online = False
        self.mock_mode = False
        self.allow_simulation = allow_simulation

        self.latest_frame: np.ndarray | None = None
        self.latest_frame_time = 0.0
        self.camera_generation = 0  # Tăng khi disconnect và khi reconnect thành công
        self.frame_identity = 0  # Tăng khi có frame mới (phát hiện ảnh tĩnh trùng)
        if self.allow_simulation:
            dummy = np.zeros((self.height, self.width, 3), dtype=np.uint8)
            dummy[:] = (40, 40, 40)
            cv2.putText(
                dummy,
                f"CAMERA {self.gate_name} (INITIALIZING)",
                (50, 80),
                cv2.FONT_HERSHEY_SIMPLEX,
                1.2,
                (0, 255, 255),
                2,
            )
            self.latest_frame = dummy
            self.latest_frame_time = time.monotonic()

    def open_camera(self) -> bool:
        """
        Mở camera/video/ảnh. Trả True nếu có frame hợp lệ.
        Generation tăng khi mở thành công (reconnect).
        """
        is_camera = isinstance(self.source, int)
        is_video_or_image = isinstance(self.source, str)

        # Giải phóng capture cũ nếu có
        if self.cap:
            try:
                self.cap.release()
            except Exception:
                logger.debug("[%s] Bo qua loi khi dong/tua nguon", self.gate_name, exc_info=True)
            self.cap = None

        backends = (
            [cv2.CAP_DSHOW, cv2.CAP_MSMF, cv2.CAP_ANY]
            if is_camera and sys.platform.startswith("win")
            else [cv2.CAP_ANY]
        )

        for backend in backends:
            try:
                self.cap = cv2.VideoCapture(self.source, backend)
                if self.cap.isOpened():
                    if is_camera:
                        self.cap.set(
                            cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG")
                        )
                        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
                        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)

                    # Đọc thử 1 frame để chắc chắn nguồn sẵn sàng
                    ret, test_frame = self.cap.read()
                    if ret and test_frame is not None and test_frame.size > 0:
                        with self.lock:
                            self.latest_frame = test_frame
                            self.latest_frame_time = time.monotonic()
                            self.camera_generation += (
                                1  # Tăng generation khi mở thành công
                            )
                            self.frame_identity += 1
                            self.is_online = True
                            self.mock_mode = False

                        backend_name = (
                            "DSHOW"
                            if backend == cv2.CAP_DSHOW
                            else ("MSMF" if backend == cv2.CAP_MSMF else "ANY")
                        )
                        source_type = (
                            "camera"
                            if is_camera
                            else ("video" if is_video_or_image else "unknown")
                        )
                        logger.info(
                            f"[{self.gate_name}] Da mo {source_type} {self.source} thanh cong qua {backend_name} (gen={self.camera_generation})"
                        )

                        # Giữ cap cho camera USB và video; đóng cho ảnh tĩnh
                        if is_video_or_image and not self.source.endswith(
                            (".mp4", ".avi", ".mkv", ".mov")
                        ):
                            # Ảnh tĩnh: đóng cap, giữ frame
                            try:
                                self.cap.release()
                            except Exception:
                                logger.debug("[%s] Bo qua loi khi dong/tua nguon", self.gate_name, exc_info=True)
                            self.cap = None

                        return True
                    else:
                        # Đọc frame thất bại
                        try:
                            self.cap.release()
                        except Exception:
                            logger.debug("[%s] Bo qua loi khi dong/tua nguon", self.gate_name, exc_info=True)
                        self.cap = None
                else:
                    # isOpened() == False
                    try:
                        self.cap.release()
                    except Exception:
                        logger.debug("[%s] Bo qua loi khi dong/tua nguon", self.gate_name, exc_info=True)
                    self.cap = None
            except Exception as e:  # noqa: BLE001 - driver camera có thể ném lỗi bất kỳ, thử backend kế tiếp
                logger.warning(
                    f"[{self.gate_name}] Thu backend {backend} that bai: {e}"
                )
                if self.cap:
                    try:
                        self.cap.release()
                    except Exception:
                        logger.debug("[%s] Bo qua loi khi dong/tua nguon", self.gate_name, exc_info=True)
                    self.cap = None

        # Tất cả backend thất bại
        logger.error(
            f"[{self.gate_name}] KHONG THE MO NGUON {self.source}. Camera OFFLINE."
        )
        with self.lock:
            self.is_online = False
            self.mock_mode = self.allow_simulation
        return False

    def run(self):
        """Luồng thu nhận frame liên tục."""
        self.running = True
        self.open_camera()
        last_retry = time.time()

        while self.running:
            if self.is_online and self.cap is None:
                # Nguồn ảnh tĩnh: giữ frame cố định, KHÔNG làm mới captured_at
                time.sleep(0.05)

            elif self.is_online and self.cap and self.cap.isOpened():
                ret, frame = self.cap.read()
                if ret and frame is not None and frame.size > 0:
                    with self.lock:
                        self.latest_frame = frame
                        self.latest_frame_time = time.monotonic()
                        self.frame_identity += 1
                else:
                    if not isinstance(self.source, int):
                        # Video hết file → quay lại đầu
                        try:
                            self.cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                        except Exception:
                            logger.debug("[%s] Bo qua loi khi dong/tua nguon", self.gate_name, exc_info=True)
                    else:
                        # Camera USB mất tín hiệu → disconnect
                        logger.warning(
                            f"[{self.gate_name}] Mat tin hieu camera: {self.source}"
                        )
                        with self.lock:
                            self.is_online = False
                            self.latest_frame = None
                            self.latest_frame_time = 0.0
                            self.camera_generation += (
                                1  # Tăng generation khi disconnect
                            )
                        if self.cap:
                            try:
                                self.cap.release()
                            except Exception:
                                logger.debug("[%s] Bo qua loi khi dong/tua nguon", self.gate_name, exc_info=True)
                            self.cap = None
                        last_retry = time.time()

            elif not self.is_online and not self.allow_simulation:
                # Tự động thử kết nối lại camera USB mỗi 2 giây
                now = time.time()
                if now - last_retry >= 2.0:
                    last_retry = now
                    if self.open_camera():
                        logger.info(
                            f"[{self.gate_name}] Tu dong ket noi lai camera thanh cong (gen={self.camera_generation})!"
                        )
                time.sleep(0.2)

            elif self.allow_simulation:
                # Chế độ simulation (chỉ trong tests/)
                dummy = np.zeros((self.height, self.width, 3), dtype=np.uint8)
                dummy[:] = (40, 40, 40)
                text = f"CAMERA {self.gate_name} (SIMULATION)"
                cv2.putText(
                    dummy,
                    text,
                    (50, 80),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    1.2,
                    (0, 255, 255),
                    2,
                )
                cv2.putText(
                    dummy,
                    time.strftime("%Y-%m-%d %H:%M:%S"),
                    (50, 130),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.8,
                    (200, 200, 200),
                    2,
                )
                with self.lock:
                    self.latest_frame = dummy
                    self.latest_frame_time = time.monotonic()
                    self.frame_identity += 1
                time.sleep(0.05)
            else:
                time.sleep(0.2)

    def get_frame(self) -> np.ndarray | None:
        with self.lock:
            if self.latest_frame is not None:
                return self.latest_frame.copy()
            return None

    def get_frame_snapshot(self):
        """Legacy 2-element return for backward compatibility (deprecated)."""
        with self.lock:
            if self.latest_frame is None:
                return None, 0.0
            return self.latest_frame.copy(), self.latest_frame_time

    def get_frame_with_generation(self):
        """
        Trả (frame, captured_at, generation, is_online, identity) dưới lock.
        Nguồn trạng thái có thẩm quyền cho backend kiểm tra.
        """
        with self.lock:
            if self.latest_frame is None or not self.is_online:
                return None, 0.0, self.camera_generation, self.is_online, 0
            return (
                self.latest_frame.copy(),
                self.latest_frame_time,
                self.camera_generation,
                self.is_online,
                self.frame_identity,
            )

    def stop(self):
        self.running = False
        if self.cap and self.cap.isOpened():
            self.cap.release()
            self.is_online = False
        logger.info(f"[{self.gate_name}] Camera worker da dung.")


class CameraService:
    def __init__(
        self,
        entry_index: int | str = 0,
        exit_index: int | str = 1,
        width: int = 1280,
        height: int = 720,
        allow_simulation: bool = False,
    ):
        # Chuẩn hóa về int nếu cả hai đều là số
        entry_normalized = (
            int(entry_index)
            if isinstance(entry_index, str) and entry_index.strip().isdigit()
            else entry_index
        )
        exit_normalized = (
            int(exit_index)
            if isinstance(exit_index, str) and exit_index.strip().isdigit()
            else exit_index
        )

        # Kiểm tra trùng USB index sau chuẩn hóa
        if (
            isinstance(entry_normalized, int)
            and isinstance(exit_normalized, int)
            and entry_normalized == exit_normalized
        ):
            raise ValueError(
                f"CAMERA_ENTRY_SOURCE and CAMERA_EXIT_SOURCE must be different USB indexes. "
                f"Both are set to: {entry_normalized}"
            )

        self.entry_index = entry_normalized
        self.exit_index = exit_normalized
        self.width = width
        self.height = height
        self.allow_simulation = allow_simulation
        self.entry_worker = CameraWorker(
            entry_normalized, "ENTRY", width, height, allow_simulation
        )
        self.exit_worker = CameraWorker(
            exit_normalized, "EXIT", width, height, allow_simulation
        )
        self._started = False

    def start(self):
        if not self._started:
            # Thread Python chỉ được start một lần; tạo worker mới khi lifespan khởi động lại.
            if (
                self.entry_worker.ident is not None
                or self.exit_worker.ident is not None
            ):
                self.entry_worker = CameraWorker(
                    self.entry_index,
                    "ENTRY",
                    self.width,
                    self.height,
                    self.allow_simulation,
                )
                self.exit_worker = CameraWorker(
                    self.exit_index,
                    "EXIT",
                    self.width,
                    self.height,
                    self.allow_simulation,
                )
            self.entry_worker.start()
            self.exit_worker.start()
            self._started = True
            logger.info("CameraService da khoi dong ca 2 worker (Entry va Exit).")

    def stop(self):
        if self._started:
            self.entry_worker.stop()
            self.exit_worker.stop()
            self.entry_worker.join(timeout=2.0)
            self.exit_worker.join(timeout=2.0)
            self._started = False
            logger.info("CameraService da tat toan bo camera.")

    def get_latest_frame(self, gate: str) -> np.ndarray | None:
        gate_upper = gate.upper()
        if gate_upper == "ENTRY":
            return self.entry_worker.get_frame()
        elif gate_upper == "EXIT":
            return self.exit_worker.get_frame()
        return None

    def get_latest_frame_snapshot(self, gate: str):
        """
        Trả (frame, captured_at, generation, is_online, identity).
        Nguồn trạng thái có thẩm quyền để backend đối chiếu.
        """
        gate_upper = gate.upper()
        if gate_upper == "ENTRY":
            return self.entry_worker.get_frame_with_generation()
        if gate_upper == "EXIT":
            return self.exit_worker.get_frame_with_generation()
        return None, 0.0, 0, False, 0

    def get_status(self) -> dict[str, bool]:
        return {
            "entry": self.entry_worker.is_online,
            "exit": self.exit_worker.is_online,
        }


def _parse_source(value: str) -> int | str:
    return int(value) if value.strip().isdigit() else value


camera_service = CameraService(
    entry_index=_parse_source(CAMERA_ENTRY_SOURCE),
    exit_index=_parse_source(CAMERA_EXIT_SOURCE),
    width=CAMERA_WIDTH,
    height=CAMERA_HEIGHT,
    allow_simulation=CAMERA_ALLOW_SIMULATION,
)
