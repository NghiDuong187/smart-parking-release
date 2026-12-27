# Hệ Thống Bãi Đỗ Xe Thông Minh Single ESP32-S3
> **Đồ án Điện tử – Viễn thông 2**: "Thiết kế mô hình bãi đỗ xe thông minh tích hợp RFID, nhận diện biển số bằng AI và hệ thống giám sát".  
> **Nhóm sinh viên thực hiện**: Dương Quang Nghị, Hồ Sỹ Mạnh, Phan Ngọc Đan Phương.  
> **Giảng viên hướng dẫn**: TS. Nguyễn Thị Khánh Hồng.

---

## Tải về và sử dụng ngay

**[Tải SmartParking-win64.zip (bản mới nhất)](https://github.com/NghiDuong187/smart-parking-release/releases/latest/download/SmartParking-win64.zip)** cho Windows 10/11 64-bit, không cần cài Python.

1. Giải nén toàn bộ vào `C:\` để có thư mục `C:\SmartParking`.
2. Chạy `CAI_DAT.bat` một lần (tạo token riêng cho máy và `secrets.h` cho ESP32).
3. Mở **Smart Parking** trên Desktop.

Hướng dẫn chi tiết từng bước, cấu hình camera, ESP32 và bảng thông số: **[docs/HUONG_DAN_CAI_DAT.md](docs/HUONG_DAN_CAI_DAT.md)**.

---

## 1. Tổng quan Kiến trúc Hệ thống

Hệ thống được thiết kế theo mô hình tập trung hiện đại, loại bỏ hoàn toàn việc phân mảnh nhiều vi điều khiển:
- **Vi điều khiển duy nhất (Single MCU)**: ESP32-S3-WROOM-1 N16R8 (16MB Flash QIO, 8MB Octal PSRAM) đảm nhận toàn bộ tác vụ điều khiển I/O phần cứng non-blocking hoàn toàn bằng `millis()` và Task Watchdog Timer.
- **Backend & AI Engine (In-process)**: Chạy trên PC/Server với FastAPI, CSDL SQLite ở chế độ WAL, WebSocket hai chiều (`/ws/device` và `/ws/dashboard`). AI thị giác máy tính tích hợp trực tiếp (YOLO + EasyOCR) mở Dual Camera đúng 01 lần lúc khởi động.
- **Web Dashboard Giám sát Realtime**: Giao diện Dark Mode công nghiệp (Tailwind CSS, WebSockets) hiển thị mặt bằng bãi xe 2D, trạng thái 4 ô đỗ, trạng thái 2 cảm biến IR chống kẹt, mô phỏng cần barrier xoay 0°/90°, ảnh chụp xe và còi báo cháy khẩn cấp.

```
                      +-----------------------------+
                      |   DUAL USB WEBCAM (PC)      |
                      |  Cam 0: Vào  |  Cam 1: Ra   |
                      +--------------+--------------+
                                     | (DirectShow)
                                     v
+------------------+         +-------------------------------+         +---------------------+
|   ESP32-S3 MCU   |  WS     |    FASTAPI BACKEND & AI       |   WS    |    WEB DASHBOARD    |
| (FSM 2 Cổng,     |<------->| (aiosqlite WAL, YOLO v8       |<------->| (2D Lot Map,        |
|  2 RC522, 6 IR,  | /ws/    |  Plate Detector, EasyOCR,     | /ws/    |  Barrier Simulator, |
|  2 Servo)        | device  |  Single Source of Truth)      | dashboard| Logs & Báo cháy)   |
+------------------+         +-------------------------------+         +---------------------+
```

---

## 2. Bảng Sơ đồ Chân Phần cứng GPIO (Bất biến)

| Chức năng | Chân GPIO | Mô tả kỹ thuật |
|---|---|---|
| **Cảm biến ánh sáng LDR** | GPIO 1 | ADC1, điều khiển đóng/ngắt đèn chiếu sáng qua Hysteresis |
| **IR Ô đỗ Slot 1 - 4** | GPIO 4, 5, 6, 15 | Digital IN (Active LOW), Debounce 150ms; chỉ cập nhật trạng thái ô đỗ/số chỗ trống |
| **Màn hình LCD1602** | SCL = 7, SDA = 8 | Giao tiếp I2C qua cầu chuyển mức logic 3.3V |
| **SPI RC522 Chung** | SCK = 12, MOSI = 11, MISO = 13, RST = 14 | Bus SPI chung cho 2 đầu đọc thẻ RFID |
| **CS RFID Cổng Vào / Ra** | CS_ENTRY = 10, CS_EXIT = 9 | Chip Select độc lập, quét luân phiên luân chuyển |
| **IR chống kẹt Vào / Ra** | ENTRY = 16, EXIT = 21 | Active LOW; phát hiện xe chắn/đi qua barrier, dùng cho an toàn khi đóng cổng |
| **Servo Barrier Vào / Ra** | ENTRY = 17, EXIT = 18 | PWM Servo SG90 (trở 220Ω, ray nguồn 5V riêng, tự động `detach()`) |
| **GPIO 39 / 40** | GPIO 39, 40 | Để trống, không gán cho ngoại vi nào |
| **Cảm biến Lửa (Flame DO)** | GPIO 41 | Active LOW (LOW = có lửa), thuật toán Debounce 500ms, chốt cảnh báo |
| **Còi Buzzer** | GPIO 42 | Báo động đa chế độ (Bíp đơn, bíp ngắt quãng, hú liên tục) |
| **Đèn chiếu sáng bãi xe** | GPIO 47 | Điều khiển đèn LED qua N-MOSFET |

*Chân cấm sử dụng*: 0, 3, 45, 46 (Strapping), 19, 20 (USB), 35, 36, 37 (Octal PSRAM), 43, 44 (UART0).

RFID ở hai cổng và hai luồng camera/OCR chạy độc lập với sáu cảm biến IR. IR không kích hoạt, không khóa và không trì hoãn việc quét thẻ hay nhận diện biển số.

---

## 3. Cài đặt Môi trường & Khởi chạy

### 3.1. Cài đặt Phụ thuộc Backend & AI (Python)
```bash
# Tạo môi trường ảo (tùy chọn)
python -m venv .venv
.venv\Scripts\activate

# Cài đặt danh mục thư viện
pip install -r backend/requirements.txt
```

### 3.2. Cấu hình Bí mật Firmware (`firmware-esp32s3/include/secrets.h`)
Sao chép từ `secrets.example.h` và cập nhật thông tin mạng:
```cpp
#define WIFI_SSID           "TEN_WIFI_NHA_BAN"
#define WIFI_PASSWORD       "MAT_KHAU_WIFI"
#define WS_HOST             "192.168.1.100" // IP của máy tính chạy Backend
#define WS_PORT             8000
#define WS_PATH             "/ws/device"
#define DEVICE_TOKEN        "<trùng DEVICE_TOKEN trong backend/.env>"
#define GATE_CMD_SECRET     "<trùng GATE_CMD_SECRET trong backend/.env>"
```

> **Bí mật không có giá trị mặc định.** Backend từ chối khởi động nếu thiếu `DEVICE_TOKEN`, `DASHBOARD_TOKEN`
> hoặc `GATE_CMD_SECRET`. Sao chép `backend/.env.example` thành `backend/.env` (đã nằm trong `.gitignore`) rồi điền
> giá trị ngẫu nhiên riêng cho đồ án của bạn. `GATE_CMD_SECRET` dùng để ký HMAC-SHA256 cho `GATE_CMD` và `FIRE_RESET`;
> ESP32 từ chối lệnh sai chữ ký (`BAD_TOKEN`) hoặc trùng `cmd_id` (`REPLAY`).

### 3.3. App desktop và link truy cập từ xa
```powershell
powershell -ExecutionPolicy Bypass -File launcher\get_cloudflared.ps1   # tải cloudflared, một lần
powershell -ExecutionPolicy Bypass -File launcher\build_exe.ps1         # tạo SmartParking.exe + shortcut Desktop
```
Mở **Smart Parking** từ Desktop: app chạy Backend (dùng `.venv` của dự án, tự tạo `backend/.env` với token ngẫu nhiên nếu thiếu)
và mở Dashboard trong cửa sổ riêng. Menu **Chia sẻ → Tạo link truy cập từ xa** bật Cloudflare Tunnel và sao chép link
dạng `https://xxx.trycloudflare.com/?token=...`; link đổi mỗi lần chạy. Ai có link đều điều khiển được cổng, chỉ gửi cho người tin cậy.
Truy cập từ xa bắt buộc có `DASHBOARD_TOKEN`, kể cả dữ liệu biển số và camera.

Đóng gói bản phát hành một file ZIP (kèm Python, model, tự quét rò rỉ bí mật trước khi nén):
```powershell
.\.venv\Scripts\python.exe tools\build_release.py --version 1.1.0
```

### 3.4. Khởi chạy Hệ thống (thủ công)
1. **Khởi động Backend & AI Service**:
   ```bash
   uvicorn backend.app:app --host 0.0.0.0 --port 8000
   ```
2. **Mở Giao diện Web Dashboard**:
   Truy cập trình duyệt: `http://localhost:8000` (Giao diện tự động kết nối WebSocket và cập nhật thời gian thực).
   Trên chính máy chạy Backend, Dashboard tự tạo phiên cookie `HttpOnly` và không yêu cầu nhập token. Token của ESP32 vẫn bắt buộc; truy cập Dashboard từ thiết bị khác vẫn cần `DASHBOARD_TOKEN`.
3. **Biên dịch & Nạp Firmware lên ESP32-S3**:
   ```bash
   cd firmware-esp32s3
   pio run --target upload
   ```
4. **Kiểm thử Giả lập (Nếu chưa có mạch vật lý)**:
   ```bash
   python tools/run_simulator_suite.py
   ```
   Lệnh này chạy Backend trên cổng trống với SQLite và ảnh nằm trong thư mục tạm,
   bật dữ liệu mẫu chỉ cho lần kiểm thử này, sau đó tự dừng Backend.

---

## 4. Bảng Tra Cứu 18 Kịch Bản Kiểm Thử (TC01 – TC18)

| Mã TC | Tên Kịch Bản | Hành Động & Luồng Dữ Liệu | Kết Quả Mong Đợi |
|---|---|---|---|
| **TC01** | Khởi động & Bắt tay | ESP32 gửi `DEVICE_HELLO` | Backend phản hồi `HELLO_ACK` + `WHITELIST_SYNC` |
| **TC02** | Xe vào hợp lệ | Quẹt thẻ đã đăng ký tại Cổng Vào | Barrier vào nâng 90°, LCD: "XIN MOI VAO" |
| **TC03** | Khách vãng lai | Quẹt thẻ chưa đăng ký tại Cổng Vào | Tiếp tục OCR/duyệt biển số; nếu hợp lệ thì mở barrier và tạo `ParkingSession`, không tạo `Vehicle` |
| **TC04** | Thẻ bị vô hiệu hóa | Quẹt thẻ có `enabled=0` | Barrier đóng, từ chối `CARD_DISABLED` |
| **TC05** | Xe đỗ vào ô | Cảm biến ô đỗ 1-4 kích hoạt xe vào | Gửi `SLOT_UPDATE`, ô đỗ đổi sang màu Đỏ trên Dashboard |
| **TC06** | Ghi nhận xe qua cổng | Giả lập `PASS_EVENT: PASSED` và trạng thái cổng đóng | Dashboard nhận đúng sự kiện qua cổng |
| **TC07** | Xe không qua cổng | Giả lập `PASS_EVENT: NO_VEHICLE` sau timeout | Dashboard nhận đúng kết quả timeout |
| **TC08** | Thẻ đang trong bãi quét ENTRY | UID có phiên `PARKED`, AI tắt nên không đủ `status=OK` | Nghiệp vụ `CHECK_OUT` chuyển `REVIEW_PENDING` kèm biển lúc vào; nhân viên từ chối → `REVIEW_REJECTED`, phiên giữ nguyên |
| **TC09** | Thẻ chưa có phiên quét EXIT | UID chưa có phiên `PARKED` quét tại EXIT | Backend xử lý `CHECK_IN` tại EXIT (Phương án B) |
| **TC10** | Xe ra hợp lệ | Quẹt thẻ EXIT, biển duyệt trùng biển vào, firmware gửi `PASSED` | Cho phép, tính cước 5.000đ/h, phiên chuyển `EXITED` khi nhận `PASSED` |
| **TC11** | Duyệt tay biển khác biển vào | Nhân viên duyệt `CHECK_OUT` với biển khác biển vào | Cho ra và ghi `REVIEW_OVERRIDE`; `PLATE_MISMATCH` tự động được kiểm bằng pytest với OCR giả lập |
| **TC12** | AI lỗi / review | Mô hình AI tắt, Dashboard duyệt giao dịch | ESP32 nhận `REVIEW_PENDING`, sau đó nhận quyết định cuối |
| **TC13** | Báo cháy và reset | Gửi `FIRE_ALERT`, yêu cầu `FIRE_RESET` từ Dashboard | Backend chuyển lệnh và xác nhận qua ACK |
| **TC14** | Bãi xe hết chỗ | 4 ô đỗ đều đầy (`available=0`) | Quẹt thẻ vào bị từ chối `LOT_FULL` |
| **TC15** | Điều khiển cổng có xác thực | Dashboard token gửi `GATE_CMD`, ESP32 trả ACK | Dashboard nhận ACK đúng `cmd_id` |
| **TC16** | Gửi bù offline lặp lại | Gửi cùng `OFFLINE_BATCH` hai lần | ACK cả hai lần, event trùng chỉ xử lý một lần |
| **TC17** | Xe không qua barrier | `VERIFY_RESULT` ALLOW rồi `PASS_EVENT NO_VEHICLE` | Phiên `PENDING_IN` bị `CANCELED`; quét lại khi đang chờ nhận `SERVER_BUSY`, sau khi hủy quét lại được |
| **TC18** | Mất ACK của `PASS_EVENT` | Firmware gửi lại cùng `PASS_EVENT` | Backend ACK cả hai lần, chốt phiên đúng một lần (idempotent) |

---

## 5. Kết quả Kiểm thử Tự động Toàn diện

```bash
python -m pytest -q tests
# ================ 271 passed, 2 skipped ================
```
- **Firmware Compilation**: `pio run -d firmware-esp32s3` biên dịch thành công.
- **Backend / AI / đóng gói**: 271 test tự động đạt PASS (2026-12-27). Thư mục `tests/` nằm trong kho mã nội bộ, không kèm trong gói phát hành.
- **Fake ESP32 Simulator**: chạy bằng `python tools/run_simulator_suite.py`; kiểm tra WebSocket TC01–TC18 trên DB cô lập, không thay thế kiểm thử cảm biến/servo/camera/model thật.
