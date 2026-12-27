"""
Dịch vụ OCR bóc tách ký tự biển số xe (EasyOCR).
Tiền xử lý ảnh đa biến thể (Grayscale, CLAHE) và chuẩn hóa ký tự theo vị trí.
Tối ưu hiệu năng: warmup khi khởi động, chạy 2 biến thể ảnh song song trên thread riêng.
"""

import logging
import re
import threading
import time
from typing import Any, Protocol

import cv2
import easyocr
import numpy as np
import torch

from backend.config import CONFIDENCE_THRESHOLD, IMAGES_DIR, OCR_EARLY_STOP_CONFIDENCE

logger = logging.getLogger("smart_parking.ocr")

# Bảng hoán đổi ký tự quang học nhầm lẫn phổ biến
CHAR_TO_NUM = {
    "B": "8",
    "D": "0",
    "O": "0",
    "Q": "0",
    "I": "1",
    "L": "1",
    "S": "5",
    "Z": "2",
    "G": "6",
    "T": "7",
    "A": "4",
}

NUM_TO_CHAR = {"8": "B", "0": "D", "1": "I", "5": "S", "2": "Z", "6": "G", "4": "A"}


class OCRService:
    def __init__(self):
        use_gpu = torch.cuda.is_available()
        logger.info(f"Khoi tao EasyOCR Reader (GPU: {use_gpu})...")
        self.reader = easyocr.Reader(["en"], gpu=use_gpu, verbose=False)
        self._reader_lock = threading.Lock()
        self._timings = threading.local()
        logger.info("EasyOCR da san sang.")
        # Warmup JIT: chạy OCR một lần trên ảnh trắng nhỏ để tránh độ trễ lần đầu
        self._warmup()

    def _warmup(self) -> None:
        """Chạy OCR warmup trên ảnh dummy để JIT compile xong trước khi có RFID thật."""
        try:
            dummy = np.full((40, 120, 3), 220, dtype=np.uint8)
            with self._reader_lock:
                self.reader.readtext(
                    dummy,
                    decoder="greedy",
                    batch_size=1,
                    workers=0,
                    detail=1,
                    paragraph=False,
                )
            logger.info("EasyOCR warmup hoan tat.")
        except Exception as exc:  # noqa: BLE001 - warmup lỗi không được chặn khởi động
            logger.warning("EasyOCR warmup that bai (bo qua): %s", exc)

    def preprocess_image(self, crop_bgr: np.ndarray) -> np.ndarray:
        """Tiền xử lý Grayscale + CLAHE tăng tương phản"""
        gray = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY)
        # Tăng kích thước ảnh nếu ảnh quá nhỏ để OCR nhận diện tốt hơn
        h, w = gray.shape[:2]
        if h < 60 or w < 140:
            scale = max(2.0, 120.0 / h)
            gray = cv2.resize(
                gray, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC
            )

        clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
        enhanced = clahe.apply(gray)
        # Khử nhiễu nhẹ
        denoised = cv2.bilateralFilter(enhanced, 9, 75, 75)
        return denoised

    @staticmethod
    def order_ocr_results(results: list) -> list:
        """Sắp xếp token OCR theo 1 hoặc 2 dòng, rồi từ trái sang phải."""
        if len(results) <= 1:
            return list(results)

        geometries = []
        for item in results:
            points = item[0]
            xs = [float(point[0]) for point in points]
            ys = [float(point[1]) for point in points]
            geometries.append(
                {
                    "item": item,
                    "cx": (min(xs) + max(xs)) / 2.0,
                    "cy": (min(ys) + max(ys)) / 2.0,
                    "height": max(1.0, max(ys) - min(ys)),
                }
            )

        by_y = sorted(geometries, key=lambda value: value["cy"])
        median_height = float(np.median([value["height"] for value in by_y]))
        gaps = [
            by_y[index + 1]["cy"] - by_y[index]["cy"] for index in range(len(by_y) - 1)
        ]
        largest_gap = max(gaps, default=0.0)
        split_index = gaps.index(largest_gap) + 1 if gaps else 0

        # Chỉ tách thành hai dòng khi khoảng cách tâm theo Y đủ lớn so với chiều cao chữ.
        if split_index and largest_gap >= median_height * 0.60:
            rows = (by_y[:split_index], by_y[split_index:])
        else:
            rows = (by_y,)

        ordered = []
        for row in rows:
            ordered.extend(
                value["item"] for value in sorted(row, key=lambda value: value["cx"])
            )
        return ordered

    def _read_variant(self, image: np.ndarray) -> list:
        """Đọc một biến thể ảnh bằng cấu hình ổn định và tối ưu tốc độ của EasyOCR."""
        waiting_at = time.perf_counter()
        with self._reader_lock:
            self._timings.lock_wait_ms = (time.perf_counter() - waiting_at) * 1000
            return self.reader.readtext(
                image,
                decoder="greedy",
                batch_size=1,
                workers=0,
                detail=1,
                paragraph=False,
                mag_ratio=1.0,
                allowlist="0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-.",
                width_ths=0.5,
                height_ths=0.5,
            )

    def _read_variant_timed(self, image: np.ndarray) -> tuple[list, float, float]:
        """Đo qua cùng giao diện đọc OCR, giữ thời gian riêng cho mỗi thread."""
        waiting_at = time.perf_counter()
        self._timings.lock_wait_ms = 0.0
        results = self._read_variant(image)
        lock_wait_ms = self._timings.lock_wait_ms
        variant_ms = max(0.0, (time.perf_counter() - waiting_at) * 1000 - lock_wait_ms)
        return results, variant_ms, lock_wait_ms

    def plate_token_groups(self, results: list) -> list:
        """Chỉ thử nhóm token liền kề có định dạng biển hợp lệ, bỏ chữ ngoài biển."""
        ordered = self.order_ocr_results(results)
        groups = []
        for start in range(len(ordered)):
            for end in range(start + 1, min(len(ordered), start + 4) + 1):
                group = ordered[start:end]
                plate, positional = self.normalize_plate_by_position(
                    "".join(str(token[1]) for token in group)
                )
                if plate is None:
                    continue
                xs = [float(point[0]) for token in group for point in token[0]]
                ys = [float(point[1]) for token in group for point in token[0]]
                if not xs or not ys:
                    continue
                # Một nhóm biển số phải nằm trong tối đa hai dòng gần nhau.
                widths = [
                    max(float(p[0]) for p in t[0]) - min(float(p[0]) for p in t[0])
                    for t in group
                ]
                heights = [
                    max(float(p[1]) for p in t[0]) - min(float(p[1]) for p in t[0])
                    for t in group
                ]
                if (
                    max(ys) - min(ys) > max(heights) * 3.5
                    or max(xs) - min(xs) > max(sum(widths), 1) * 2.5
                ):
                    continue
                groups.append(
                    (plate, positional, group, (min(xs), min(ys), max(xs), max(ys)))
                )
        return groups

    def normalize_plate_by_position(self, raw_text: str) -> tuple[str | None, float]:
        """
        Chuẩn hóa chuỗi ký tự theo vị trí và định dạng biển số xe Việt Nam.
        Định dạng xe con: 2 số + 1 chữ + 4 hoặc 5 số (ví dụ: 43A-123.45 hoặc 43A-1234)
        Định dạng xe máy: 2 số + 1 chữ + 1 số/chữ + 4 hoặc 5 số (ví dụ: 92B1-456.78)
        """
        # 1. Làm sạch chỉ giữ chữ hoa và số
        clean = re.sub(r"[^A-Za-z0-9]", "", raw_text).upper()
        if len(clean) not in (7, 8, 9):
            return None, 0.0

        chars = list(clean)
        corrections = 0

        # 2. Hai ký tự đầu BẮT BUỘC là chữ số (Mã tỉnh thành: 11 - 99)
        for i in range(2):
            if chars[i] in CHAR_TO_NUM:
                chars[i] = CHAR_TO_NUM[chars[i]]
                corrections += 1
            elif not chars[i].isdigit():
                return None, 0.0

        province = int("".join(chars[:2]))
        if not 11 <= province <= 99:
            return None, 0.0

        # 3. Ký tự thứ 3 BẮT BUỘC là chữ cái (Seri: A, B, C...)
        if chars[2] in NUM_TO_CHAR:
            chars[2] = NUM_TO_CHAR[chars[2]]
            corrections += 1
        elif not chars[2].isalpha():
            return None, 0.0

        # 4. Xác định vị trí bắt đầu của dãy số:
        # Biển ô tô chuẩn (7 hoặc 8 ký tự: 2 số tỉnh + 1 chữ + 4 hoặc 5 số): start_digits_idx = 3
        # Biển xe máy (9 ký tự trở lên: 2 số tỉnh + 1 chữ + 1 ký tự seri + 4/5 số): start_digits_idx = 4
        start_digits_idx = 3
        if len(chars) == 9:
            start_digits_idx = 4
            if chars[3] in ("I", "L"):
                chars[3] = "1"
                corrections += 1
            elif chars[3] in ("O", "Q", "D"):
                chars[3] = "0"
                corrections += 1
            elif not chars[3].isalnum():
                return None, 0.0

        # 5. Các ký tự còn lại BẮT BUỘC là chữ số
        for i in range(start_digits_idx, len(chars)):
            if chars[i] in CHAR_TO_NUM:
                chars[i] = CHAR_TO_NUM[chars[i]]
                corrections += 1
            elif not chars[i].isdigit():
                return None, 0.0

        result_str = "".join(chars)

        # 6. Định dạng đẹp có dấu gạch nối và dấu chấm: 43A-123.45
        prefix = result_str[:start_digits_idx]
        numbers = result_str[start_digits_idx:]

        if len(numbers) == 5:
            formatted = f"{prefix}-{numbers[:3]}.{numbers[3:]}"
        elif len(numbers) == 4:
            formatted = f"{prefix}-{numbers}"
        else:
            formatted = f"{prefix}-{numbers}"

        positional_confidence = max(0.65, 0.96 - corrections * 0.08)
        return formatted, positional_confidence

    def recognize_plate(
        self,
        full_frame: np.ndarray,
        crop_image: np.ndarray,
        transaction_id: str,
        gate: str,
        detection_confidence: float = 1.0,
        save_images: bool = True,
        use_detection_confidence: bool = True,
    ) -> dict[str, Any]:
        """
        Thực thi trọn vẹn quy trình OCR và lưu trữ ảnh chụp.
        Tuyệt đối không sinh biển số ngẫu nhiên khi OCR lỗi.
        """
        # Quét realtime có thể chạy hoàn toàn trong RAM để tránh I/O đĩa liên tục.
        frame_filename = f"{transaction_id}_frame.jpg"
        crop_filename = f"{transaction_id}_crop.jpg"

        frame_path = IMAGES_DIR / frame_filename
        crop_path = IMAGES_DIR / crop_filename

        # Ảnh toàn cảnh không bao giờ được giả làm ảnh crop.
        if save_images and full_frame is not None and full_frame.size > 0:
            cv2.imwrite(str(frame_path), full_frame)
        frame_url = (
            f"/images/{frame_filename}"
            if save_images and full_frame is not None and full_frame.size > 0
            else None
        )
        crop_url = None

        if crop_image is None or crop_image.size == 0:
            return {
                "plate": None,
                "confidence": 0.0,
                "status": "AI_ERROR",
                "frame_url": frame_url,
                "crop_url": crop_url,
            }

        # Giữ cả màu và CLAHE theo chính sách; hai biến thể vẫn chỉ là một vote frame.
        # Chỉ tính toán biến thể CLAHE khi biến thể COLOR chưa đạt ngưỡng dừng sớm (OCR_EARLY_STOP_CONFIDENCE).
        candidates = []
        variant_timings = []
        lock_wait_ms = 0.0

        for variant_name in ("COLOR", "CLAHE"):
            try:
                img_variant = (
                    crop_image
                    if variant_name == "COLOR"
                    else self.preprocess_image(crop_image)
                )
                results, v_ms, lw_ms = self._read_variant_timed(img_variant)
                variant_timings.append(round(v_ms, 2))
                lock_wait_ms += lw_ms
                if not results:
                    continue
                found_high_conf = False
                for norm_plate, pos_conf, group, token_bbox in self.plate_token_groups(
                    results
                ):
                    avg_conf = float(np.mean([r[2] for r in group]))
                    ocr_confidence = avg_conf * 0.7 + pos_conf * 0.3
                    final_conf = round(
                        (ocr_confidence * 0.85 + detection_confidence * 0.15)
                        if use_detection_confidence
                        else ocr_confidence,
                        2,
                    )
                    candidates.append(
                        (norm_plate, final_conf, group, img_variant, token_bbox)
                    )
                    if final_conf >= OCR_EARLY_STOP_CONFIDENCE:
                        found_high_conf = True

                # Biến thể màu đã đạt ngưỡng dừng sớm: bỏ qua CLAHE để tiết kiệm thời gian
                if found_high_conf and variant_name == "COLOR":
                    break

            except Exception as e:  # noqa: BLE001 - một biến thể lỗi vẫn thử biến thể còn lại
                logger.error(f"Loi doc OCR bien the {variant_name}: {e}")
        if not candidates:
            # OCR thất bại: Không sinh biển số giả!
            return {
                "plate": None,
                "confidence": 0.0,
                "status": "AI_ERROR",
                "frame_url": frame_url,
                "crop_url": crop_url,
            }

        # Chọn ứng viên có độ tin cậy cao nhất
        candidates.sort(key=lambda c: c[1], reverse=True)
        best_plate, best_conf, _best_results, best_img, token_bbox = candidates[0]

        # Tinh chỉnh lại ảnh crop theo bounding box của chữ để giao diện hiển thị gọn đẹp
        refined_crop = None
        refined_bbox = None
        try:
            # Tọa độ OCR có thể thuộc CLAHE đã resize; đổi về crop BGR ban đầu.
            h_original, w_original = crop_image.shape[:2]
            h_ocr, w_ocr = best_img.shape[:2]
            xs = (
                token_bbox[0] * w_original / w_ocr,
                token_bbox[2] * w_original / w_ocr,
            )
            ys = (
                token_bbox[1] * h_original / h_ocr,
                token_bbox[3] * h_original / h_ocr,
            )
            pad_x = max(2, round((xs[1] - xs[0]) * 0.06))
            pad_y = max(2, round((ys[1] - ys[0]) * 0.12))
            x1, y1 = max(0, int(xs[0]) - pad_x), max(0, int(ys[0]) - pad_y)
            x2, y2 = (
                min(w_original, int(xs[1]) + pad_x),
                min(h_original, int(ys[1]) + pad_y),
            )
            if x2 > x1 and y2 > y1:
                refined_bbox = [x1, y1, x2, y2]
                refined_crop = crop_image[y1:y2, x1:x2].copy()
                if save_images:
                    cv2.imwrite(str(crop_path), refined_crop)
                    crop_url = f"/images/{crop_filename}"
        except (ValueError, cv2.error) as e:
            logger.debug("Loi tinh chinh crop: %s", e)

        ai_status = "OK" if best_conf >= CONFIDENCE_THRESHOLD else "LOW_CONFIDENCE"

        return {
            "plate": best_plate,
            "confidence": best_conf,
            "status": ai_status,
            "frame_url": frame_url,
            "crop_url": crop_url,
            "_refined_crop": refined_crop,
            "_refined_bbox": refined_bbox,
            "ocr_lock_wait_ms": round(lock_wait_ms, 2),
            "ocr_variant_ms": variant_timings,
        }


class OcrEngine(Protocol):
    """Giao diện OCR để có thể thay EasyOCR mà không đổi luồng AI."""

    def recognize_plate(
        self,
        full_frame: np.ndarray,
        crop_image: np.ndarray,
        transaction_id: str,
        gate: str,
        detection_confidence: float = 1.0,
        save_images: bool = True,
        use_detection_confidence: bool = True,
    ) -> dict[str, Any]: ...


ocr_service: OcrEngine = OCRService()
