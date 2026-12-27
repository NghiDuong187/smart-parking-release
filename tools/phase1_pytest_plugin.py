"""Cô lập worker camera của backend trong pytest Phase 1.

CameraService độc lập vẫn được kiểm thử trong tests/test_ai.py. Video mẫu được
tạo và đọc trong tools/test_video_source.py; không truy cập camera USB thật.
"""

import pytest


@pytest.fixture(autouse=True)
def isolate_backend_camera_workers(monkeypatch):
    from ai.camera_service import camera_service

    # Chỉ vô hiệu hóa vòng đời worker camera của singleton backend trong test.
    # Các fixture/test vẫn tự mock frame hoặc kiểm thử CameraService riêng.
    monkeypatch.setattr(camera_service, "start", lambda: None)
    monkeypatch.setattr(camera_service, "stop", lambda: None)
