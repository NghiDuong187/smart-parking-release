"""Đo thời gian detector/OCR trên một ảnh có sẵn; không suy ra độ trễ giao dịch."""

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

import cv2

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from backend.app import ocr_service, prepare_plate_crop


def summarize(values):
    ordered = sorted(values)
    return {
        "p50_ms": round(statistics.median(ordered), 2),
        "p95_ms": round(ordered[max(0, (95 * len(ordered) + 99) // 100 - 1)], 2),
        "max_ms": round(ordered[-1], 2),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("image", type=Path)
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    if not 1 <= args.runs <= 20:
        parser.error("runs phải trong khoảng 1..20")
    frame = cv2.imread(str(args.image))
    if frame is None:
        parser.error("không đọc được ảnh")
    detector_times = []
    ocr_times = []
    valid_results = 0
    input_source = None
    crop_shape = None
    for index in range(args.runs):
        start = time.monotonic()
        crop, _, confidence, source = prepare_plate_crop(frame)
        input_source = source
        crop_shape = list(crop.shape[:2]) if crop is not None else None
        detector_times.append((time.monotonic() - start) * 1000)
        if crop is None or crop.size == 0:
            continue
        start = time.monotonic()
        result = ocr_service.recognize_plate(
            frame, crop, f"bench_{index}", "ENTRY", confidence, False, source == "YOLO"
        )
        ocr_times.append((time.monotonic() - start) * 1000)
        valid_results += int(result.get("status") == "OK")
    print(
        json.dumps(
            {
                "scope": "same_still_image_per_frame_only",
                "runs": args.runs,
                "detector": summarize(detector_times),
                "ocr": summarize(ocr_times) if ocr_times else None,
                "ocr_status_ok_count": valid_results,
                "input_source": input_source,
                "crop_shape_hw": crop_shape,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
