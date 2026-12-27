"""
Đóng gói Smart Parking thành MỘT file ZIP chạy ngay trên Windows 64-bit (kèm Python, thư viện, model AI).

Chạy: .venv\\Scripts\\python.exe tools\\build_release.py --version 1.1.0
Kết quả: launcher/build/release/SmartParking-win64.zip và file .sha256 (tên cố định để link tải bản mới nhất không đổi).

Chỉ lấy file nguồn theo danh sách cho phép và không bị .gitignore loại trừ. Trước khi nén, quét toàn bộ gói:
có .env, secrets.h, CSDL, ảnh xe hoặc giá trị bí mật của máy build thì dừng, không tạo ZIP.
"""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOP_FOLDER = "SmartParking"
INCLUDED = (
    "ai", "backend", "dashboard", "firmware-arduino-ide", "firmware-esp32s3", "launcher", "models", "tools",
    "docs/HUONG_DAN_CAI_DAT.md", "docs/PROTOCOL.md", "README.md",
    "CAI_DAT.bat", "run_backend.bat", "flash_esp32.bat", "flash_esp32.ps1",
)
REQUIRED = (
    "SmartParking.exe", "CAI_DAT.bat", "run_backend.bat", "HUONG_DAN_CAI_DAT.md", "backend/app.py",
    "backend/.env.example", "dashboard/index.html", "models/plate_best.pt", "python/python.exe",
    "models/easyocr/model/craft_mlt_25k.pth", "models/easyocr/model/english_g2.pth",
)
FORBIDDEN = re.compile(r"(^|/)(\.env|secrets\.h|.*\.(db|db-wal|db-shm|sqlite3?|bak.*))$|^data/", re.IGNORECASE)
TEXT_SUFFIXES = {
    ".py", ".js", ".cjs", ".html", ".css", ".json", ".md", ".txt", ".bat", ".ps1", ".h", ".cpp", ".ino", ".ini",
    ".example", ".svg",
}
# Thư mục của Python gốc không cần khi chạy Backend.
PYTHON_SKIPPED = (
    "Doc", "Tools", "include", "libs", "share", "Scripts", "tcl",
    r"Lib\site-packages", r"Lib\test", r"Lib\idlelib", r"Lib\turtledemo", r"Lib\lib2to3\tests",
)

PTH_CONTENT = "Lib\nDLLs\nLib\\site-packages\n..\n..\\tools\nimport site\n"
# Chỉ tìm backend.app chứ không nạp: Backend đòi token mà gói chưa cài thì chưa có backend/.env.
SMOKE_TEST = (
    "import importlib.util, cv2, easyocr, fastapi, torch, ultralytics, uvicorn, test_video_source; "
    "assert importlib.util.find_spec('backend.app')"
)


def run_git(root: Path, *args: str, stdin: bytes | None = None) -> bytes:
    result = subprocess.run(["git", *args], cwd=root, input=stdin, capture_output=True, check=False)
    if result.returncode not in (0, 1):  # check-ignore trả 1 khi không file nào bị loại trừ
        raise RuntimeError(result.stderr.decode("utf-8", "replace"))
    return result.stdout


def source_files(root: Path) -> list[str]:
    """File nguồn được phép phát hành: nằm trong INCLUDED và không khớp .gitignore (kể cả file lỡ được theo dõi)."""
    listed = run_git(root, "ls-files", "-co", "--exclude-standard", "-z", "--", *INCLUDED)
    ignored = set(run_git(root, "check-ignore", "--no-index", "-z", "--stdin", stdin=listed).split(b"\0"))
    names = sorted({name for name in listed.split(b"\0") if name and name not in ignored})
    return [name.decode("utf-8") for name in names if (root / name.decode("utf-8")).is_file()]


def local_secrets(root: Path) -> dict[str, str]:
    """Giá trị bí mật của máy build, chỉ dùng để dò rò rỉ (không bao giờ in ra)."""
    values = {}
    env_path = root / "backend" / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if re.search("TOKEN|SECRET|KEY", key) and not key.lstrip().startswith("#") and len(value.strip()) >= 8:
                values[f".env {key.strip()}"] = value.strip()
    for folder in ("firmware-esp32s3/include", "firmware-arduino-ide/smart_parking_esp32s3"):
        path = root / folder / "secrets.h"
        if path.exists():
            defines = re.findall(r'#define\s+(\w+)\s+"([^"]+)"', path.read_text(encoding="utf-8"))
            for key, value in defines:
                if re.search("SSID|PASSWORD|TOKEN|SECRET", key) and len(value) >= 4:
                    values[f"{folder} {key}"] = value
    return values


def find_leaks(stage: Path, secrets_map: dict[str, str], user: str = "") -> list[str]:
    """Danh sách vấn đề trong gói: file cấm, giá trị bí mật, đường dẫn cá nhân của máy build."""
    problems = []
    personal = re.compile(rb"Users[\\/]+" + re.escape(user.encode()), re.IGNORECASE) if user else None
    for path in stage.rglob("*"):
        if not path.is_file():
            continue
        name = path.relative_to(stage).as_posix()
        if not name.startswith("python/") and FORBIDDEN.search(name):
            problems.append(f"File không được phát hành: {name}")
        data = path.read_bytes()
        is_text = path.suffix.lower() in TEXT_SUFFIXES
        for label, value in secrets_map.items():
            # Chuỗi ngắn (mật khẩu Wi-Fi) trùng ngẫu nhiên trong file nhị phân và thư viện nên chỉ dò ở mã nguồn.
            if len(value) < 16 and (not is_text or name.startswith("python/")):
                continue
            if value.encode("utf-8") in data:
                problems.append(f"Lộ bí mật [{label}] trong {name}")
        if personal and personal.search(data):
            problems.append(f"Lộ đường dẫn cá nhân trong {name}")
    return problems


def robocopy(source: Path, target: Path, skipped: tuple[str, ...]) -> None:
    command = ["robocopy", str(source), str(target), "/E", "/MT:16", "/NFL", "/NDL", "/NJH", "/NJS", "/NP",
               "/XD", "__pycache__", *(str(source / name) for name in skipped)]
    code = subprocess.run(command, stdout=subprocess.DEVNULL, check=False).returncode
    if code >= 8:  # robocopy: 0-7 là thành công
        raise RuntimeError(f"robocopy lỗi {code} khi chép {source}")


def build_python(root: Path, stage: Path) -> None:
    """Python chạy độc lập: bản Python gốc của .venv cộng thư viện trong .venv."""
    config = (root / ".venv" / "pyvenv.cfg").read_text(encoding="utf-8")
    home = Path(re.search(r"(?m)^home\s*=\s*(.+)$", config)[1].strip())
    target = stage / "python"
    robocopy(home, target, PYTHON_SKIPPED)
    robocopy(root / ".venv" / "Lib" / "site-packages", target / "Lib" / "site-packages", (r"torch\include",))
    # File ._pth cô lập Python của gói: không đọc PYTHONPATH, registry hay thư viện người dùng của máy đích.
    # Ở chế độ này thư mục chứa script không tự vào sys.path nên phải khai báo thư mục gốc và tools.
    (target / "python311._pth").write_text(PTH_CONTENT, encoding="ascii")
    # Biên dịch sẵn để lần chạy đầu nhanh; unchecked-hash để không phụ thuộc giờ sửa file sau khi giải nén.
    subprocess.run(
        [str(target / "python.exe"), "-m", "compileall", "-q", "-j", "0", "--invalidation-mode", "unchecked-hash",
         "-x", r"py312_intrinsics\.py", "-s", str(target), str(target / "Lib")],
        check=True,
    )
    subprocess.run([str(target / "python.exe"), "-B", "-c", SMOKE_TEST], cwd=stage, check=True)


def build_exe(root: Path, stage: Path, work: Path) -> None:
    """Tạo SmartParking.exe mới vào gói, không đụng tới file exe đang dùng ở thư mục dự án."""
    pyinstaller = root / "launcher" / ".build-venv" / "Scripts" / "pyinstaller.exe"
    if not pyinstaller.exists():
        raise RuntimeError("Thiếu launcher/.build-venv: chạy launcher/build_exe.ps1 một lần trước.")
    subprocess.run(
        [str(pyinstaller), "--noconfirm", "--log-level", "ERROR", "--onefile", "--windowed", "--name", "SmartParking",
         "--distpath", str(stage), "--workpath", str(work), "--specpath", str(work),
         str(root / "launcher" / "smart_parking_app.py")],
        check=True,
    )


def copy_sources(root: Path, stage: Path) -> None:
    for name in source_files(root):
        target = stage / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / name, target)
    shutil.copy2(root / "docs" / "HUONG_DAN_CAI_DAT.md", stage / "HUONG_DAN_CAI_DAT.md")
    models = Path.home() / ".EasyOCR" / "model"
    (stage / "models" / "easyocr" / "model").mkdir(parents=True, exist_ok=True)
    for name in ("craft_mlt_25k.pth", "english_g2.pth"):
        shutil.copy2(models / name, stage / "models" / "easyocr" / "model" / name)
    tunnel = root / "launcher" / "bin" / "cloudflared.exe"
    if tunnel.exists():
        (stage / "launcher" / "bin").mkdir(parents=True, exist_ok=True)
        shutil.copy2(tunnel, stage / "launcher" / "bin" / "cloudflared.exe")


def make_zip(stage: Path, target: Path) -> str:
    """Nén gói và trả về mã SHA-256."""
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=5) as archive:
        for path in sorted(stage.rglob("*")):
            if path.is_file():
                archive.write(path, f"{TOP_FOLDER}/{path.relative_to(stage).as_posix()}")
    digest = hashlib.sha256()
    with target.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Đóng gói Smart Parking thành một file ZIP")
    parser.add_argument("--version", required=True, help="Ví dụ 1.1.0")
    parser.add_argument("--out", type=Path, default=ROOT / "launcher" / "build" / "release")
    args = parser.parse_args()
    if not re.fullmatch(r"\d+\.\d+\.\d+", args.version):
        parser.error("--version phải có dạng 1.1.0")

    stage = args.out / "stage"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    print("[1/4] Chép mã nguồn, model và cloudflared")
    copy_sources(ROOT, stage)
    (stage / "PHIEN_BAN.txt").write_text(f"Smart Parking v{args.version}\n", encoding="utf-8")
    print("[2/4] Dựng Python chạy độc lập và SmartParking.exe")
    with ThreadPoolExecutor(max_workers=2) as pool:  # hai việc ghi vào hai nơi khác nhau trong gói
        tasks = [
            pool.submit(build_python, ROOT, stage),
            pool.submit(build_exe, ROOT, stage, args.out / "pyinstaller"),
        ]
        for task in tasks:
            task.result()
    print("[3/4] Kiểm tra gói")
    problems = [f"Thiếu file: {name}" for name in REQUIRED if not (stage / name).is_file()]
    problems += find_leaks(stage, local_secrets(ROOT), os.environ.get("USERNAME", ""))
    if problems:
        print("\n".join(f"[-] {item}" for item in problems[:40]))
        print(f"[-] Dừng: {len(problems)} vấn đề, không tạo ZIP.")
        return 1
    longest = max(len(path.relative_to(stage).as_posix()) for path in stage.rglob("*"))
    print(f"      Sạch. Đường dẫn dài nhất trong gói: {longest} ký tự")
    print("[4/4] Nén ZIP")
    target = args.out / "SmartParking-win64.zip"
    digest = make_zip(stage, target)
    (args.out / f"{target.name}.sha256").write_text(f"{digest}  {target.name}\n", encoding="ascii")
    print(f"[+] {target} ({target.stat().st_size / 1048576:.0f} MB)\n[+] SHA-256 {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
