"""
Thiết lập lần đầu cho gói phát hành Smart Parking (chạy qua CAI_DAT.bat).

- Kiểm tra máy: quyền ghi, đường dẫn thư mục, thư viện Visual C++ và WebView2.
- Tạo backend/.env với token ngẫu nhiên riêng cho máy này.
- Tạo secrets.h cho firmware, khớp token và địa chỉ IP của máy này.
- Tạo shortcut "Smart Parking" trên Desktop.

Không bao giờ ghi đè backend/.env hoặc secrets.h đã có.
"""

import argparse
import os
import re
import secrets
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET_KEYS = ("DEVICE_TOKEN", "DASHBOARD_TOKEN", "GATE_CMD_SECRET", "ARCHIVE_SIGNING_KEY")
FIRMWARE_DIRS = ("firmware-esp32s3/include", "firmware-arduino-ide/smart_parking_esp32s3")
# File dài nhất trong gói khoảng 170 ký tự; Windows mặc định giới hạn đường dẫn 260 ký tự.
MAX_ROOT_LENGTH = 80
WEBVIEW2_KEY = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"


def has_webview2() -> bool:
    """WebView2 Runtime (để mở cửa sổ SmartParking.exe) đã cài cho máy hoặc cho người dùng này chưa."""
    import winreg

    locations = (
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\{WEBVIEW2_KEY}"),
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\{WEBVIEW2_KEY}"),
        (winreg.HKEY_CURRENT_USER, rf"Software\{WEBVIEW2_KEY}"),
    )
    for hive, path in locations:
        try:
            with winreg.OpenKey(hive, path) as key:
                if winreg.QueryValueEx(key, "pv")[0] not in ("", "0.0.0.0"):
                    return True
        except OSError:
            continue
    return False


def check_environment(root: Path) -> list[str]:
    """Trả về danh sách cảnh báo bằng tiếng Việt; rỗng nghĩa là máy đạt yêu cầu."""
    warnings = []
    if not str(root).isascii():
        warnings.append(
            f"Đường dẫn '{root}' có dấu tiếng Việt, thư viện ảnh có thể không đọc được file. "
            r"Hãy chuyển thư mục sang nơi khác, ví dụ C:\SmartParking."
        )
    if len(str(root)) > MAX_ROOT_LENGTH:
        warnings.append(
            f"Đường dẫn dài {len(str(root))} ký tự, dễ vượt giới hạn của Windows. "
            r"Hãy chuyển sang thư mục ngắn hơn, ví dụ C:\SmartParking."
        )
    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    if not (system32 / "msvcp140.dll").exists():
        warnings.append(
            "Thiếu Microsoft Visual C++ Redistributable x64 (AI cần thư viện này). "
            "Tải tại: https://aka.ms/vs/17/release/vc_redist.x64.exe"
        )
    if not has_webview2():
        warnings.append(
            "Thiếu WebView2 Runtime nên SmartParking.exe không mở được cửa sổ. "
            "Tải tại: https://developer.microsoft.com/microsoft-edge/webview2/ "
            "hoặc chạy run_backend.bat rồi mở http://127.0.0.1:8000 bằng trình duyệt."
        )
    return warnings


def lan_ip() -> str:
    """Địa chỉ IPv4 của máy trong mạng nội bộ (không gửi dữ liệu ra ngoài)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("10.255.255.255", 1))
            return probe.getsockname()[0]
        except OSError:
            return ""


def create_env(root: Path) -> bool:
    """Tạo backend/.env từ file mẫu với token ngẫu nhiên. Trả về False nếu đã có sẵn."""
    env_path = root / "backend" / ".env"
    if env_path.exists():
        return False
    text = (root / "backend" / ".env.example").read_text(encoding="utf-8")
    for key in SECRET_KEYS:
        text, count = re.subn(rf"(?m)^{key}=.*$", f"{key}={secrets.token_urlsafe(24)}", text)
        if count != 1:
            raise RuntimeError(f"backend/.env.example phải có đúng một dòng {key}=")
    env_path.write_text(text, encoding="utf-8")
    return True


def read_env(root: Path) -> dict[str, str]:
    """Đọc backend/.env thành từ điển, bỏ qua dòng chú thích."""
    values = {}
    for line in (root / "backend" / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def c_string(value: str) -> str:
    """Thoát ký tự đặc biệt để đặt an toàn trong chuỗi C++ (tên/mật khẩu Wi-Fi có thể chứa " hoặc \\)."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def create_firmware_secrets(
    root: Path, env: dict[str, str], host: str, ssid: str = "", password: str = ""
) -> list[Path]:
    """Tạo secrets.h cho PlatformIO và Arduino IDE từ file mẫu. Trả về các file vừa tạo."""
    values = {"DEVICE_TOKEN": env["DEVICE_TOKEN"], "GATE_CMD_SECRET": env["GATE_CMD_SECRET"]}
    if host:
        values["WS_HOST"] = host
    if ssid:
        values["WIFI_SSID"] = ssid
        values["WIFI_PASSWORD"] = password
    created = []
    for folder in FIRMWARE_DIRS:
        example = root / folder / "secrets.example.h"
        target = root / folder / "secrets.h"
        if target.exists() or not example.exists():
            continue
        text = example.read_text(encoding="utf-8")
        for key, value in values.items():
            replacement = c_string(value)
            text = re.sub(
                rf'(?m)^(#define\s+{key}\s+)".*"',
                lambda match, new=replacement: f'{match[1]}"{new}"',
                text,
            )
        target.write_text(text, encoding="utf-8")
        created.append(target)
    return created


def create_shortcut(root: Path) -> bool:
    """Tạo shortcut trên Desktop trỏ tới SmartParking.exe."""
    exe = root / "SmartParking.exe"
    if not exe.exists():
        return False
    script = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut("
        "(Join-Path ([Environment]::GetFolderPath('Desktop')) 'Smart Parking.lnk'));"
        "$s.TargetPath=$env:SP_EXE;$s.WorkingDirectory=$env:SP_ROOT;$s.Save()"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        env={**os.environ, "SP_EXE": str(exe), "SP_ROOT": str(root)},
        check=False,
    )
    return result.returncode == 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Thiết lập lần đầu Smart Parking")
    parser.add_argument("--no-input", action="store_true", help="Không hỏi Wi-Fi")
    parser.add_argument("--no-shortcut", action="store_true", help="Không tạo shortcut Desktop")
    args = parser.parse_args()

    print("=== THIẾT LẬP SMART PARKING ===\n")
    warnings = check_environment(ROOT)
    for item in warnings:
        print(f"[!] {item}")
    if not warnings:
        print("[+] Máy đạt yêu cầu.")

    try:
        created = create_env(ROOT)
    except PermissionError:
        print(f"[-] Không có quyền ghi vào {ROOT}. Hãy chuyển thư mục sang C:\\SmartParking rồi chạy lại.")
        return 1
    print("[+] Đã tạo backend/.env với token ngẫu nhiên." if created else "[=] Giữ nguyên backend/.env đã có.")

    host = lan_ip()
    ssid = password = ""
    missing = [d for d in FIRMWARE_DIRS if not (ROOT / d / "secrets.h").exists()]
    if missing and not args.no_input:
        print("\nWi-Fi cho ESP32 (chỉ băng tần 2,4 GHz). Chưa có mạch thì nhấn Enter để bỏ qua.")
        ssid = input("  Tên Wi-Fi: ").strip()
        password = input("  Mật khẩu : ").strip() if ssid else ""
    for path in create_firmware_secrets(ROOT, read_env(ROOT), host, ssid, password):
        print(f"[+] Đã tạo {path.relative_to(ROOT)}")
    if missing and not ssid:
        print("[!] secrets.h chưa có Wi-Fi: mở file và điền WIFI_SSID, WIFI_PASSWORD trước khi nạp ESP32.")

    if not args.no_shortcut:
        ok = create_shortcut(ROOT)
        print("[+] Đã tạo shortcut Smart Parking trên Desktop." if ok else "[!] Chưa tạo được shortcut Desktop.")

    print(f"\nIP máy này: {host or 'không xác định, hãy kiểm tra kết nối mạng'} (ESP32 kết nối tới địa chỉ này, cổng 8000)")
    print("Xong. Mở SmartParking.exe để chạy. Lần đầu có thể mất 1-2 phút để nạp AI.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
