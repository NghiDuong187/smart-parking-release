"""
Smart Parking Desktop Launcher.

Chạy Backend (dùng .venv của dự án hoặc Python kèm gói phát hành), mở Dashboard trong cửa sổ riêng và
tạo link chia sẻ qua Cloudflare Tunnel. Không đóng gói AI vào exe.
"""
import base64
import http.client
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import webview

PORT = int(os.getenv("BACKEND_PORT", "8000"))
LOCAL_URL = f"http://127.0.0.1:{PORT}"
TUNNEL_PATTERN = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def find_project_root() -> Path:
    """Tìm thư mục dự án: SMART_PARKING_HOME, thư mục chứa exe, hoặc thư mục cha của launcher/."""
    candidates = []
    if os.getenv("SMART_PARKING_HOME"):
        candidates.append(Path(os.environ["SMART_PARKING_HOME"]))
    base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    candidates += [base, base.parent, base.parent.parent]
    for path in candidates:
        if (path / "backend" / "app.py").exists():
            return path
    raise SystemExit("Không tìm thấy thư mục dự án (thiếu backend/app.py). Hãy đặt biến SMART_PARKING_HOME.")


def ensure_env(root: Path) -> dict:
    """Tạo backend/.env từ .env.example với token ngẫu nhiên nếu chưa có; trả về các giá trị."""
    env_path = root / "backend" / ".env"
    if not env_path.exists():
        text = (root / "backend" / ".env.example").read_text(encoding="utf-8")
        for key in ("DEVICE_TOKEN", "DASHBOARD_TOKEN", "GATE_CMD_SECRET", "ARCHIVE_SIGNING_KEY"):
            text = re.sub(rf"(?m)^{key}=.*$", f"{key}={secrets.token_urlsafe(24)}", text)
        env_path.write_text(text, encoding="utf-8")
    else:
        # .env tạo từ bản cũ chưa có khóa ký file lưu trữ: bổ sung khóa ngẫu nhiên, giữ nguyên phần còn lại.
        text = env_path.read_text(encoding="utf-8")
        if not re.search(r"(?m)^ARCHIVE_SIGNING_KEY=\S", text):
            suffix = "" if text.endswith("\n") or not text else "\n"
            env_path.write_text(
                f"{text}{suffix}ARCHIVE_SIGNING_KEY={secrets.token_urlsafe(32)}\n", encoding="utf-8"
            )
    values = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def find_python(root: Path) -> Path | None:
    """Python chạy Backend: ưu tiên .venv (máy phát triển), sau đó python/ kèm gói phát hành."""
    for path in (root / ".venv" / "Scripts" / "python.exe", root / "python" / "python.exe"):
        if path.exists():
            return path
    return None


def backend_environ(root: Path) -> dict:
    """Biến môi trường cho Backend; gói phát hành có sẵn model EasyOCR nên không cần tải khi chạy lần đầu."""
    env = os.environ.copy()
    bundled = root / "models" / "easyocr"
    if (bundled / "model").is_dir():
        env.setdefault("EASYOCR_MODULE_PATH", str(bundled))
    return env


def wait_for_backend(timeout: float = 300.0, process: subprocess.Popen | None = None) -> bool:
    """Chờ Backend sẵn sàng (lần đầu nạp AI có thể lâu); dừng chờ ngay nếu tiến trình đã thoát."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{LOCAL_URL}/api/health", timeout=2):
                return True
        except (OSError, http.client.HTTPException):
            if process is not None and process.poll() is not None:
                return False
            # Backend chưa mở cổng hoặc trả lỗi tạm thời: thử lại sau 1 giây.
            time.sleep(1)
    return False


class Launcher:
    def __init__(self) -> None:
        self.root = find_project_root()
        self.env = ensure_env(self.root)
        self.backend = None
        self.tunnel = None
        self.share_url = ""

    def start_backend(self) -> None:
        python = find_python(self.root)
        if python is None:
            raise SystemExit(
                f"Không tìm thấy Python trong {self.root}. Hãy giải nén lại gói phát hành, "
                "hoặc tạo .venv và cài backend/requirements.txt."
            )
        self.backend = subprocess.Popen(
            [str(python), "-m", "uvicorn", "backend.app:app", "--host", "0.0.0.0", "--port", str(PORT)],
            cwd=self.root, env=backend_environ(self.root), creationflags=CREATE_NO_WINDOW,
        )

    def start_tunnel(self) -> str:
        """Bật Cloudflare quick tunnel, trả về link kèm token. Rỗng nếu chưa có cloudflared."""
        if self.share_url:
            return self.share_url
        candidates = (self.root / "launcher" / "bin" / "cloudflared.exe",
                      Path(sys.executable).parent / "cloudflared.exe")
        exe = next((p for p in candidates if p.exists()), None)
        if exe is None:
            return ""
        self.tunnel = subprocess.Popen(
            [str(exe), "tunnel", "--url", LOCAL_URL, "--no-autoupdate"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, creationflags=CREATE_NO_WINDOW,
        )
        deadline = time.time() + 45
        while time.time() < deadline and self.tunnel.poll() is None:
            line = self.tunnel.stdout.readline()
            match = TUNNEL_PATTERN.search(line or "")
            if match:
                token = self.env.get("DASHBOARD_TOKEN", "")
                self.share_url = f"{match.group(0)}/?token={token}"
                # Tiếp tục đọc stdout để ống không bị đầy.
                threading.Thread(target=lambda: [None for _ in self.tunnel.stdout], daemon=True).start()
                return self.share_url
        return ""

    def stop(self) -> None:
        for proc in (self.tunnel, self.backend):
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()


def lan_ip() -> str:
    """Địa chỉ IPv4 của máy trong mạng nội bộ (không gửi dữ liệu ra ngoài)."""
    import socket
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("10.255.255.255", 1))
        return probe.getsockname()[0]
    except OSError:
        return ""
    finally:
        probe.close()


class Api:
    """Hàm Dashboard gọi qua window.pywebview.api (chỉ có trong app desktop)."""

    def __init__(self, launcher: Launcher) -> None:
        self._launcher = launcher
        self._window = None  # Gán sau create_window (hộp thoại lưu file cần cửa sổ)

    def save_file(self, filename: str, data_base64: str) -> dict:
        """pywebview chặn tải file: Dashboard gửi nội dung (base64) để lưu qua hộp thoại Windows."""
        safe_name = Path(filename).name or "smart_parking.xlsx"
        if self._window is None:
            return {"error": "Cửa sổ chưa sẵn sàng"}
        result = self._window.create_file_dialog(
            webview.SAVE_DIALOG,
            save_filename=safe_name,
            file_types=self._file_types(safe_name),
        )
        if not result:
            return {"canceled": True}
        target = Path(result[0] if isinstance(result, (list, tuple)) else result)
        try:
            target.write_bytes(base64.b64decode(data_base64, validate=True))
        except (OSError, ValueError) as exc:
            return {"error": f"Không lưu được file: {exc}"}
        return {"path": str(target)}

    @staticmethod
    def _file_types(name: str) -> tuple[str, ...]:
        """Bộ lọc hộp thoại "Lưu thành" theo đuôi file (trước đây luôn là Excel)."""
        suffix = Path(name).suffix.lower()
        labels = {".xlsx": "Excel (*.xlsx)", ".csv": "CSV (*.csv)", ".zip": "File lưu trữ (*.zip)"}
        first = labels.get(suffix)
        return (first, "Tất cả (*.*)") if first else ("Tất cả (*.*)",)

    def export_dir(self) -> Path:
        """Thư mục lưu file xuất: EXPORT_DIR trong backend/.env, bỏ trống thì data/exports."""
        value = (self._launcher.env.get("EXPORT_DIR") or "").strip()
        path = Path(value) if value else self._launcher.root / "data" / "exports"
        return path if path.is_absolute() else self._launcher.root / path

    def open_export_dir(self) -> dict:
        """Mở thư mục chứa file xuất bằng File Explorer (chỉ máy chạy app desktop)."""
        folder = self.export_dir()
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(folder)  # Đường dẫn lấy từ cấu hình, không từ trang web
        except OSError as exc:
            return {"error": f"Không mở được thư mục {folder}: {exc}"}
        return {"path": str(folder)}

    def get_links(self) -> dict:
        token = self._launcher.env.get("DASHBOARD_TOKEN", "")
        ip = lan_ip()
        return {
            "lan": f"http://{ip}:{PORT}/?token={token}" if ip else "",
            "remote": self._launcher.share_url,
        }

    def create_remote_link(self) -> dict:
        url = self._launcher.start_tunnel()
        if url:
            return {"url": url}
        return {"error": "Chưa có cloudflared.exe hoặc không kết nối được Internet. Chạy launcher\\get_cloudflared.ps1 rồi thử lại."}


LOADING_HTML ="<body style='font-family:Segoe UI;padding:40px;color:#14253f'><h2>Smart Parking</h2><p>Đang khởi động hệ thống, vui lòng chờ…</p></body>"
FAILED_HTML = "<body style='font-family:Segoe UI;padding:40px'><h2>Backend không khởi động được</h2><p>Đóng cửa sổ này rồi chạy <b>run_backend.bat</b> để xem thông báo lỗi. Nguyên nhân thường gặp: cổng 8000 đang bị chương trình khác dùng, hoặc backend/.env thiếu giá trị.</p></body>"


def main() -> None:
    launcher = Launcher()
    launcher.start_backend()
    api = Api(launcher)
    window = webview.create_window("Smart Parking", html=LOADING_HTML, width=1360, height=860,
                                   js_api=api)
    api._window = window

    def boot() -> None:
        if wait_for_backend(process=launcher.backend):
            window.load_url(LOCAL_URL)
        else:
            window.load_html(FAILED_HTML)

    def share() -> None:
        url = launcher.start_tunnel() or "Chưa có cloudflared.exe: chạy launcher\\get_cloudflared.ps1"
        try:
            import tkinter
        except ImportError:
            tkinter = None
        if tkinter is not None:
            try:
                tk = tkinter.Tk()
                tk.withdraw()
                tk.clipboard_clear()
                tk.clipboard_append(url)
                tk.update()
                tk.destroy()
            except tkinter.TclError as exc:
                # Không chép được vào clipboard vẫn hiện link cho người dùng tự chép.
                print(f"Khong chep duoc link vao clipboard: {exc}", file=sys.stderr)
        window.evaluate_js(f"window.prompt('Link chia sẻ (đã sao chép):', {url!r})")

    threading.Thread(target=boot, daemon=True).start()
    menu = [webview.menu.Menu("Chia sẻ", [webview.menu.MenuAction("Tạo link truy cập từ xa", share)])]
    webview.start(menu=menu)
    launcher.stop()


if __name__ == "__main__":
    main()
