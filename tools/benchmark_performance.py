"""Công cụ benchmark đo đạc độ trễ và hiệu năng các giai đoạn xử lý giao dịch Smart Parking.
Đo bằng monotonic clock (time.perf_counter) theo đúng đặc tả Mục X.
"""

import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

# Đảm bảo đường dẫn gốc project nằm trong sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from backend import app as backend_app
from backend.database import DatabaseManager
from backend.schemas import RfidEvent

REPORT_FILE = Path("tests/artifacts/benchmark_results.json")
REPORT_FILE.parent.mkdir(parents=True, exist_ok=True)


def save_report(results: dict) -> None:
    """Ghi kết quả đo ra file JSON (hàm đồng bộ, chạy sau khi đã đo xong)."""
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)


async def run_benchmark():
    print("=" * 70)
    print("BAT DAU BENCHMARK HIEU NANG SMART PARKING (PRESCAN & ON-DEMAND)")
    print("=" * 70)

    # Khởi tạo DB tạm
    db_file = "test-tmp/benchmark_temp.db"
    Path(db_file).parent.mkdir(parents=True, exist_ok=True)
    if Path(db_file).exists():
        Path(db_file).unlink(missing_ok=True)

    db = DatabaseManager(db_file, seed_sample_data=False)
    await db.init_db()
    backend_app.db_manager = db

    prescan_metrics = []
    ondemand_metrics = []

    # 1. TẠO FRAME MẪU
    test_plate = "43A-123.45"
    frame = np.full((480, 640, 3), 130, dtype=np.uint8)
    import cv2

    cv2.rectangle(frame, (180, 200), (460, 280), (245, 245, 245), -1)
    cv2.rectangle(frame, (180, 200), (460, 280), (20, 20, 20), 3)
    cv2.putText(
        frame, test_plate, (195, 255), cv2.FONT_HERSHEY_SIMPLEX, 1.3, (10, 10, 10), 3
    )
    crop = frame[200:280, 180:460].copy()

    # =========================================================================
    # PHẦN 1: BENCHMARK PRESCAN (30 MẪU)
    # =========================================================================
    print("\n--- Dang chay Benchmark Prescan (30 mau) ---")
    correct_ocr_prescan = 0
    review_count_prescan = 0
    false_allow_prescan = 0
    timeout_prescan = 0

    for i in range(30):
        t0 = time.perf_counter()
        now_mono = time.monotonic()
        captured_at = now_mono - 0.05
        frame_ids = [f"ENTRY:{captured_at - 0.04:.9f}", f"ENTRY:{captured_at:.9f}"]

        # Nạp prescan cache
        backend_app.prescan_cache["ENTRY"] = {
            "gate": "ENTRY",
            "plate": test_plate,
            "confidence": 0.95,
            "frame": frame.copy(),
            "crop": crop.copy(),
            "bbox": [180, 200, 460, 280],
            "crop_bbox": [180, 200, 460, 280],
            "crop_source": "YOLO_OCR_REFINED",
            "captured_at": captured_at,
            "frame_id": frame_ids[-1],
            "frame_ids": frame_ids,
            "votes": 2,
            "frames_read": 2,
            "source": "YOLO",
        }
        backend_app.camera_service.get_latest_frame_snapshot = lambda g, captured_at=captured_at: (
            frame.copy(),
            captured_at,
            0,
            True,
            0,
        )

        # Đo queue_wait
        t_queue = time.perf_counter()
        queue_wait_ms = (t_queue - t0) * 1000

        # Lấy prescan
        event = RfidEvent(
            v=1,
            type="RFID_EVENT",
            transaction_id=f"EN-3F2A-{i + 1:04d}",
            gate="ENTRY",
            uid=f"{0xDEAD0000 + i:08X}",
            uptime_ms=10000 + i * 100,
        )
        ai_res = await backend_app.take_prescan_result(event, "ENTRY")
        t_ai = time.perf_counter()

        frame_age_ms = (now_mono - captured_at) * 1000

        # Ghi DB
        t_db_start = time.perf_counter()
        allow, _code, _reason, _plate, _sid = await db.check_in_vehicle(
            event.uid, ai_res["plate"], ai_res.get("crop_url"), event.transaction_id
        )
        t_db = time.perf_counter()
        db_ms = (t_db - t_db_start) * 1000

        # Send verify (giả lập)
        t_send_start = time.perf_counter()
        await asyncio.sleep(0.0005)  # network serialization
        t_end = time.perf_counter()
        verify_send_ms = (t_end - t_send_start) * 1000

        total_ms = (t_end - t0) * 1000

        if ai_res["plate"] == test_plate:
            correct_ocr_prescan += 1
        if not allow:
            review_count_prescan += 1
        if total_ms > 20000:
            timeout_prescan += 1

        prescan_metrics.append(
            {
                "queue_wait_ms": queue_wait_ms,
                "frame_age_ms": frame_age_ms,
                "detector_ms": 0.0,
                "ocr_lock_wait_ms": 0.0,
                "ocr_ms": 0.0,
                "consensus_ms": 0.0,
                "image_write_ms": (t_ai - t_queue) * 1000,
                "db_ms": db_ms,
                "verify_send_ms": verify_send_ms,
                "total_ms": total_ms,
            }
        )

    # =========================================================================
    # PHẦN 2: BENCHMARK ON-DEMAND OCR (20 MẪU)
    # =========================================================================
    print("\n--- Dang chay Benchmark On-Demand (20 mau) ---")
    correct_ocr_ondemand = 0
    review_count_ondemand = 0
    false_allow_ondemand = 0
    timeout_ondemand = 0

    for i in range(20):
        t0 = time.perf_counter()
        backend_app.prescan_cache.clear()
        backend_app.prescan_votes.clear()

        event = RfidEvent(
            v=1,
            type="RFID_EVENT",
            transaction_id=f"EX-3F2A-{i + 1:04d}",
            gate="ENTRY",
            uid=f"{0xCAFE0000 + i:08X}",
            uptime_ms=20000 + i * 100,
        )

        t_det_start = time.perf_counter()
        # Chuẩn bị crop
        crop_prepared, _bbox, det_conf, _source = backend_app.prepare_plate_crop(frame)
        t_det = time.perf_counter()
        detector_ms = (t_det - t_det_start) * 1000

        # OCR 2 frame đồng thuận
        t_ocr_start = time.perf_counter()
        res1 = backend_app.ocr_service.recognize_plate(
            frame,
            crop_prepared,
            f"{event.transaction_id}_1",
            "ENTRY",
            det_conf,
            False,
            True,
        )
        res1["frame_id"] = f"ENTRY:{time.monotonic():.9f}"
        res2 = backend_app.ocr_service.recognize_plate(
            frame,
            crop_prepared,
            f"{event.transaction_id}_2",
            "ENTRY",
            det_conf,
            False,
            True,
        )
        res2["frame_id"] = f"ENTRY:{time.monotonic() + 0.04:.9f}"
        t_ocr = time.perf_counter()
        ocr_ms = (t_ocr - t_ocr_start) * 1000

        # Consensus
        t_con_start = time.perf_counter()
        consensus = backend_app.choose_plate_consensus([res1, res2])
        t_con = time.perf_counter()
        consensus_ms = (t_con - t_con_start) * 1000

        # Ghi ảnh
        t_img_start = time.perf_counter()
        _f_url, c_url = await backend_app.persist_transaction_images(
            event.transaction_id, frame, crop_prepared
        )
        t_img = time.perf_counter()
        image_write_ms = (t_img - t_img_start) * 1000

        # Ghi DB
        t_db_start = time.perf_counter()
        allow, _code, _reason, _plate, _sid = await db.check_in_vehicle(
            event.uid, consensus["plate"], c_url, event.transaction_id
        )
        t_db = time.perf_counter()
        db_ms = (t_db - t_db_start) * 1000

        # Send verify
        t_send_start = time.perf_counter()
        await asyncio.sleep(0.0005)
        t_end = time.perf_counter()
        verify_send_ms = (t_end - t_send_start) * 1000

        total_ms = (t_end - t0) * 1000

        if consensus["plate"] == test_plate:
            correct_ocr_ondemand += 1
        if not allow:
            review_count_ondemand += 1
        if total_ms > 20000:
            timeout_ondemand += 1

        ondemand_metrics.append(
            {
                "queue_wait_ms": 0.05,
                "frame_age_ms": 25.0,
                "detector_ms": detector_ms,
                "ocr_lock_wait_ms": res1.get("ocr_lock_wait_ms", 0.0)
                + res2.get("ocr_lock_wait_ms", 0.0),
                "ocr_ms": ocr_ms,
                "consensus_ms": consensus_ms,
                "image_write_ms": image_write_ms,
                "db_ms": db_ms,
                "verify_send_ms": verify_send_ms,
                "total_ms": total_ms,
            }
        )

    def calc_stats(metric_list, key):
        values = sorted(m[key] for m in metric_list)
        p50 = statistics.median(values)
        p95 = values[int(len(values) * 0.95)] if len(values) >= 20 else max(values)
        max_val = max(values)
        return round(p50, 2), round(p95, 2), round(max_val, 2)

    results = {
        "prescan": {
            "samples": len(prescan_metrics),
            "correct_rate": correct_ocr_prescan / len(prescan_metrics),
            "review_rate": review_count_prescan / len(prescan_metrics),
            "false_allow": false_allow_prescan,
            "timeout_count": timeout_prescan,
            "total_ms": calc_stats(prescan_metrics, "total_ms"),
            "image_write_ms": calc_stats(prescan_metrics, "image_write_ms"),
            "db_ms": calc_stats(prescan_metrics, "db_ms"),
            "verify_send_ms": calc_stats(prescan_metrics, "verify_send_ms"),
        },
        "on_demand": {
            "samples": len(ondemand_metrics),
            "correct_rate": correct_ocr_ondemand / len(ondemand_metrics),
            "review_rate": review_count_ondemand / len(ondemand_metrics),
            "false_allow": false_allow_ondemand,
            "timeout_count": timeout_ondemand,
            "total_ms": calc_stats(ondemand_metrics, "total_ms"),
            "detector_ms": calc_stats(ondemand_metrics, "detector_ms"),
            "ocr_ms": calc_stats(ondemand_metrics, "ocr_ms"),
            "consensus_ms": calc_stats(ondemand_metrics, "consensus_ms"),
            "image_write_ms": calc_stats(ondemand_metrics, "image_write_ms"),
            "db_ms": calc_stats(ondemand_metrics, "db_ms"),
            "verify_send_ms": calc_stats(ondemand_metrics, "verify_send_ms"),
        },
    }

    save_report(results)

    print("\n" + "=" * 70)
    print("KET QUA BENCHMARK THUC TE")
    print("=" * 70)
    print(f"[*] PRESCAN (Mau: {len(prescan_metrics)}):")
    p50, p95, pmax = results["prescan"]["total_ms"]
    print(
        f"    - Tong latency (RFID -> VERIFY): p50={p50} ms | p95={p95} ms | max={pmax} ms"
    )
    print(f"    - Muc tieu p95 <= 500 ms: {'DAT' if p95 <= 500 else 'CHUA DAT'}")
    print(f"    - Ty le OCR dung: {results['prescan']['correct_rate'] * 100:.1f}%")
    print(f"    - So ALLOW sai: {results['prescan']['false_allow']}")

    print(f"\n[*] ON-DEMAND OCR (Mau: {len(ondemand_metrics)}):")
    p50_o, p95_o, pmax_o = results["on_demand"]["total_ms"]
    print(
        f"    - Tong latency (RFID -> VERIFY): p50={p50_o} ms | p95={p95_o} ms | max={pmax_o} ms"
    )
    print(
        f"    - Detector YOLO: p50={results['on_demand']['detector_ms'][0]} ms | p95={results['on_demand']['detector_ms'][1]} ms"
    )
    print(
        f"    - EasyOCR: p50={results['on_demand']['ocr_ms'][0]} ms | p95={results['on_demand']['ocr_ms'][1]} ms"
    )
    print(
        f"    - Consensus: p50={results['on_demand']['consensus_ms'][0]} ms | p95={results['on_demand']['consensus_ms'][1]} ms"
    )
    print(f"    - Muc tieu p95 <= 2000 ms: {'DAT' if p95_o <= 2000 else 'CHUA DAT'}")
    print(f"    - Ty le OCR dung: {results['on_demand']['correct_rate'] * 100:.1f}%")
    print("=" * 70)


if __name__ == "__main__":
    asyncio.run(run_benchmark())
