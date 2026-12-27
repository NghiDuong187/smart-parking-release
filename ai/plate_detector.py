"""
Bộ nhận diện và cắt vùng biển số xe (PlateDetector).
Nạp mô hình YOLO từ models/plate_best.pt với cơ chế dự phòng an toàn.
"""

import logging
import threading
from pathlib import Path

import cv2
import numpy as np

from backend.config import (
    PLATE_DETECTION_THRESHOLD,
    PLATE_INFERENCE_THRESHOLD,
    PLATE_MODEL_PATH,
)

logger = logging.getLogger("smart_parking.detector")


class PlateDetector:
    def __init__(self, model_path: str = "models/plate_best.pt"):
        self.model_path = Path(model_path)
        self.model = None
        self.is_loaded = False
        self.last_candidate_confidence = 0.0
        self._inference_lock = threading.Lock()

        self._load_model()

    def _load_model(self):
        if not self.model_path.exists():
            logger.warning(
                f"[AI CẢNH BÁO] Không tìm thấy file mô hình biển số: '{self.model_path}'. "
                f"AI biển số bị vô hiệu hóa cho tới khi cung cấp đúng trọng số."
            )
            self.is_loaded = False
            return

        try:
            from ultralytics import YOLO

            self.model = YOLO(str(self.model_path))
            self.is_loaded = True
            self._warmup()
            logger.info(f"Đã nạp thành công mô hình YOLO biển số từ: {self.model_path}")
        except Exception as e:  # noqa: BLE001 - lỗi nạp model chỉ tắt AI, không làm sập Backend
            logger.error(f"Lỗi khi nạp mô hình YOLO: {e}")
            self.is_loaded = False

    def _warmup(self) -> None:
        """Chạy thử 1 frame giả để khởi tạo sẵn graph/tensor cho YOLO, giảm độ trễ lần quét đầu."""
        if not self.is_loaded or self.model is None:
            return
        try:
            dummy = np.zeros((160, 160, 3), dtype=np.uint8)
            with self._inference_lock:
                self.model(dummy, conf=0.5, verbose=False)
        except Exception as e:  # noqa: BLE001 - warmup chỉ để tăng tốc, lỗi không ảnh hưởng kết quả
            logger.debug(f"Bỏ qua lỗi warmup YOLO: {e}")

    # Tỉ lệ thu nhỏ khung khi thử lại: biển rộng 100% khung còn 25%, vùng YOLO nhận tốt.
    SHRINK_SCALE = 0.25

    def _detect_best_box(self, image: np.ndarray) -> tuple[list[int] | None, float]:
        """Chạy YOLO, trả box có confidence cao nhất (đã kẹp trong ảnh) và confidence."""
        h, w = image.shape[:2]
        with self._inference_lock:
            # Chỉ giữ một biên dự phòng vừa đủ dưới ngưỡng chấp nhận cuối.
            # Mức 0.05 trước đây tạo quá nhiều box yếu và tăng chi phí hậu xử lý.
            inference_threshold = max(
                0.01,
                min(PLATE_DETECTION_THRESHOLD, PLATE_INFERENCE_THRESHOLD),
            )
            results = self.model(image, conf=inference_threshold, verbose=False)
        best_box = None
        best_conf = 0.0
        for r in results:
            for box in r.boxes:
                conf = float(box.conf[0])
                if conf > best_conf:
                    best_conf = conf
                    x1, y1, x2, y2 = map(int, box.xyxy[0])
                    # Đảm bảo bounding box nằm trong ảnh
                    x1, y1 = max(0, x1), max(0, y1)
                    x2, y2 = min(w, x2), min(h, y2)
                    best_box = [x1, y1, x2, y2]
        return best_box, best_conf

    def _detect_on_shrunk_canvas(
        self, image: np.ndarray
    ) -> tuple[list[int] | None, float]:
        """Thu nhỏ khung vào giữa nền cùng kích thước, chạy YOLO, quy đổi box về khung gốc."""
        h, w = image.shape[:2]
        sw, sh = (
            max(1, round(w * self.SHRINK_SCALE)),
            max(1, round(h * self.SHRINK_SCALE)),
        )
        canvas = np.full_like(image, 114)
        ox, oy = (w - sw) // 2, (h - sh) // 2
        canvas[oy : oy + sh, ox : ox + sw] = cv2.resize(
            image, (sw, sh), interpolation=cv2.INTER_AREA
        )
        box, conf = self._detect_best_box(canvas)
        if box is None:
            return None, 0.0
        x1, y1, x2, y2 = box
        mapped = [
            max(0, min(w, round((x1 - ox) / self.SHRINK_SCALE))),
            max(0, min(h, round((y1 - oy) / self.SHRINK_SCALE))),
            max(0, min(w, round((x2 - ox) / self.SHRINK_SCALE))),
            max(0, min(h, round((y2 - oy) / self.SHRINK_SCALE))),
        ]
        return mapped, conf

    def detect_and_crop(
        self, image: np.ndarray
    ) -> tuple[np.ndarray | None, list[int] | None, float]:
        """
        Phát hiện và cắt vùng biển số xe.
        Trả về: (crop_image, [x1, y1, x2, y2], confidence)
        """
        if image is None or image.size == 0 or not self.is_loaded or self.model is None:
            return None, None, 0.0

        h, w = image.shape[:2]

        # 1. Chạy YOLO nếu đã nạp trọng số thành công
        try:
            best_box, best_conf = self._detect_best_box(image)
            if best_conf < PLATE_DETECTION_THRESHOLD:
                # Mô hình huấn luyện trên ảnh biển nhỏ trong khung (xe nhìn từ xa); biển đặt
                # sát camera chiếm gần hết khung thì YOLO bỏ sót (đo: rộng 100% khung → 0.01,
                # rộng 25% → 0.44). Thử lại một lần trên ảnh thu nhỏ đặt giữa nền xám.
                retry_box, retry_conf = self._detect_on_shrunk_canvas(image)
                if retry_conf > best_conf:
                    best_box, best_conf = retry_box, retry_conf

            self.last_candidate_confidence = best_conf

            if (
                best_conf >= PLATE_DETECTION_THRESHOLD
                and best_box is not None
                and (best_box[2] > best_box[0])
                and (best_box[3] > best_box[1])
            ):
                x1, y1, x2, y2 = best_box
                # Mở rộng nhẹ 5% viền
                pad_w = int((x2 - x1) * 0.05)
                pad_h = int((y2 - y1) * 0.05)
                # Bbox phải trùng với vùng pixel thực sự trả về cho OCR.
                padded_box = [
                    max(0, x1 - pad_w),
                    max(0, y1 - pad_h),
                    min(w, x2 + pad_w),
                    min(h, y2 + pad_h),
                ]
                px1, py1, px2, py2 = padded_box
                crop = image[py1:py2, px1:px2]
                return crop, padded_box, best_conf
        except Exception as e:  # noqa: BLE001 - lỗi suy luận trả về "không có biển", Backend chuyển duyệt tay
            logger.error(f"Lỗi suy luận YOLO: {e}")
            self.last_candidate_confidence = 0.0

        # Detector chỉ trả crop khi đạt ngưỡng. Backend có thể áp dụng fallback
        # OCR toàn khung riêng, vẫn qua vote/confidence trước khi chấp nhận.
        return None, None, 0.0


plate_detector = PlateDetector(str(PLATE_MODEL_PATH))
