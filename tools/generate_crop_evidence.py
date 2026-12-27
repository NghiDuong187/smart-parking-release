"""Tạo ảnh đối chiếu tọa độ crop bằng frame kiểm thử tổng hợp."""

import argparse
from pathlib import Path

import cv2
import numpy as np

from backend.app import plate_crop_from_ocr


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)

    frame = np.full((480, 640, 3), 52, dtype=np.uint8)
    cv2.rectangle(frame, (150, 180), (490, 280), (225, 225, 225), -1)
    cv2.putText(
        frame, "43A-123.45", (175, 245), cv2.FONT_HERSHEY_SIMPLEX, 1.5, (30, 30, 30), 3
    )
    cv2.putText(
        frame, "PHONE", (20, 60), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (180, 180, 180), 2
    )
    detector_bbox = [145, 175, 495, 285]
    ocr_input = frame[175:285, 145:495].copy()
    result = {"_refined_bbox": [22, 18, 328, 88]}
    crop, bbox, source = plate_crop_from_ocr(
        frame, ocr_input, detector_bbox, "YOLO", result
    )
    overlay = frame.copy()
    cv2.rectangle(overlay, (bbox[0], bbox[1]), (bbox[2], bbox[3]), (0, 255, 0), 3)
    cv2.imwrite(str(args.output / "frame.jpg"), frame)
    cv2.imwrite(str(args.output / "frame_bbox.jpg"), overlay)
    cv2.imwrite(str(args.output / "crop.jpg"), crop)
    print(f"bbox={bbox} source={source} crop_size={crop.shape[1]}x{crop.shape[0]}")


if __name__ == "__main__":
    main()
