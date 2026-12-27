"""Chạy TC01–TC18 với Backend cô lập và cơ sở dữ liệu SQLite tạm."""

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from test_video_source import create_test_video

ROOT = Path(__file__).resolve().parent.parent


class TestDirectory:
    """Dọn video kiểm thử sau khi backend đóng; Windows có thể nhả handle trễ."""

    def __enter__(self) -> Path:
        self.path = Path(tempfile.mkdtemp(prefix="smart-parking-sim-"))
        return self.path

    def __exit__(self, _exc_type, _exc_value, _traceback) -> None:
        for attempt in range(10):
            try:
                shutil.rmtree(self.path)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.25)


def free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def main() -> int:
    port = free_port()
    with TestDirectory() as temp_dir:
        test_video = create_test_video(Path(temp_dir) / "test_video.avi")
        env = os.environ.copy()
        env.update(
            {
                "DB_PATH": str(Path(temp_dir) / "simulator.sqlite3"),
                "IMAGES_DIR": str(Path(temp_dir) / "images"),
                "SEED_SAMPLE_DATA": "1",
                "AI_ENABLED": "0",
                "CAMERA_ALLOW_SIMULATION": "true",
                "CAMERA_ENTRY_SOURCE": str(test_video),
                "CAMERA_EXIT_SOURCE": str(test_video),
                "BACKEND_HOST": "127.0.0.1",
                "BACKEND_PORT": str(port),
                "FAKE_BACKEND_HOST": "127.0.0.1",
            }
        )
        backend = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "backend.app:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=ROOT,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 45
            health_url = f"http://127.0.0.1:{port}/api/health"
            while time.monotonic() < deadline:
                if backend.poll() is not None:
                    print("Backend exited before becoming ready.", file=sys.stderr)
                    return 1
                try:
                    with urllib.request.urlopen(health_url, timeout=2) as response:
                        if response.status == 200:
                            break
                except (urllib.error.URLError, TimeoutError):
                    time.sleep(0.25)
            else:
                print("Backend readiness timed out.", file=sys.stderr)
                return 1
            return subprocess.run(
                [sys.executable, "tools/fake_esp32.py", "--tc", "ALL"],
                cwd=ROOT,
                env=env,
                check=False,
            ).returncode
        finally:
            backend.terminate()
            try:
                backend.wait(timeout=10)
            except subprocess.TimeoutExpired:
                backend.kill()
                backend.wait()


if __name__ == "__main__":
    raise SystemExit(main())
