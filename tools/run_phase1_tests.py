"""Chạy pytest với DB, ảnh và video cục bộ tạm, không mở camera thật."""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from test_video_source import create_test_video

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="smart-parking-phase1-") as temporary:
        root = Path(temporary)
        video = create_test_video(root / "test_video.avi")
        env = os.environ.copy()
        env.update(
            {
                "DB_PATH": str(root / "tests.sqlite3"),
                "IMAGES_DIR": str(root / "images"),
                "CAMERA_ENTRY_SOURCE": str(video),
                "CAMERA_EXIT_SOURCE": str(video),
                "CAMERA_ALLOW_SIMULATION": "true",
                "AI_ENABLED": "0",
                "SEED_SAMPLE_DATA": "0",
            }
        )
        selection = sys.argv[1:] or ["tests"]
        print(
            f"[PHASE1_TEST] pytest targets: {selection}; isolated video/DB/images",
            flush=True,
        )
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "tools.phase1_pytest_plugin",
                *selection,
            ],
            env=env,
            cwd=ROOT,
            check=False,
        ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
