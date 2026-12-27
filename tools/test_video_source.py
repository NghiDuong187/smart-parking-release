"""Tạo video kiểm thử cục bộ để không mở camera USB thật."""

from pathlib import Path

import cv2
import numpy as np


def create_test_video(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = cv2.VideoWriter(
        str(path), cv2.VideoWriter_fourcc(*"MJPG"), 10.0, (320, 240)
    )
    if not writer.isOpened():
        raise RuntimeError(f"Không tạo được nguồn video kiểm thử: {path}")
    try:
        for frame_number in range(30):
            frame = np.zeros((240, 320, 3), dtype=np.uint8)
            cv2.putText(
                frame,
                "TEST VIDEO",
                (46, 110),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.75,
                (255, 255, 255),
                2,
            )
            cv2.putText(
                frame,
                f"FRAME {frame_number:02d}",
                (65, 145),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.5,
                (200, 200, 200),
                1,
            )
            writer.write(frame)
    finally:
        writer.release()
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"Video kiểm thử trống: {path}")
    # Mở/đọc/đóng trên cùng thread để kiểm chứng codec, tránh tranh chấp read/release.
    reader = cv2.VideoCapture(str(path))
    try:
        if not reader.isOpened():
            raise RuntimeError(f"Không mở được video kiểm thử: {path}")
        ok, frame = reader.read()
        if not ok or frame is None or frame.shape[:2] != (240, 320):
            raise RuntimeError(f"Không đọc được frame kiểm thử: {path}")
    finally:
        reader.release()
    return path
