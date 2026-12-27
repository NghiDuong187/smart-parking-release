# Hướng dẫn tải, cài đặt và cấu hình Smart Parking

Tài liệu dành cho người nhận gói `SmartParking-win64.zip`. Gói đã có sẵn Python, thư viện AI và model nhận diện biển số nên **không cần cài Python**.

- [1. Yêu cầu máy tính](#1-yêu-cầu-máy-tính)
- [2. Tải và cài đặt (khoảng 5 phút)](#2-tải-và-cài-đặt-khoảng-5-phút)
- [3. Cấu hình camera](#3-cấu-hình-camera)
- [4. Cấu hình ESP32](#4-cấu-hình-esp32)
- [5. Bảng thông số đầy đủ](#5-bảng-thông-số-đầy-đủ)
- [6. Sử dụng hằng ngày](#6-sử-dụng-hằng-ngày)
- [7. Chạy thử khi chưa có mạch](#7-chạy-thử-khi-chưa-có-mạch)
- [8. Lỗi thường gặp](#8-lỗi-thường-gặp)
- [9. Cập nhật, sao lưu, gỡ bỏ](#9-cập-nhật-sao-lưu-gỡ-bỏ)

---

## 1. Yêu cầu máy tính

| Hạng mục | Yêu cầu |
|---|---|
| Hệ điều hành | Windows 10 hoặc 11, bản 64-bit |
| RAM | Tối thiểu 8 GB |
| Ổ đĩa trống | Tối thiểu 5 GB |
| Mạng | Chỉ cần Internet khi tải gói, nạp ESP32 lần đầu và tạo link truy cập từ xa |
| Camera | 2 webcam USB (không có camera vẫn mở được Dashboard) |
| Phần cứng | ESP32-S3-WROOM-1 N16R8 cùng RC522, IR, servo… (không có mạch vẫn chạy thử được, xem mục 7) |

Máy mới cài Windows có thể thiếu hai thành phần miễn phí của Microsoft. `CAI_DAT.bat` tự kiểm tra và báo nếu thiếu:

- [Visual C++ Redistributable x64](https://aka.ms/vs/17/release/vc_redist.x64.exe): AI cần thư viện này.
- [WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/): để mở cửa sổ ứng dụng. Windows 11 thường có sẵn.

---

## 2. Tải và cài đặt (khoảng 5 phút)

**Bước 1. Tải file.** Bấm vào link sau, luôn là bản mới nhất:

<https://github.com/NghiDuong187/smart-parking-release/releases/latest/download/SmartParking-win64.zip>

**Bước 2. Kiểm tra file (nên làm).** Mở PowerShell trong thư mục tải về và chạy lệnh dưới. Kết quả phải trùng mã SHA-256 ghi ở [trang phát hành](https://github.com/NghiDuong187/smart-parking-release/releases/latest). Khác mã thì xóa file và tải lại.

```powershell
Get-FileHash .\SmartParking-win64.zip -Algorithm SHA256
```

**Bước 3. Giải nén.** Bấm chuột phải vào file ZIP, chọn **Extract All…**, nhập đích là `C:\` để có thư mục `C:\SmartParking`.

> - Phải giải nén **toàn bộ**, không chạy trực tiếp bên trong file ZIP.
> - Đường dẫn ngắn và **không có dấu tiếng Việt**. Không đặt trong `Program Files` hoặc OneDrive.

**Bước 4. Thiết lập lần đầu.** Mở `C:\SmartParking`, nhấp đúp **`CAI_DAT.bat`**. Chương trình sẽ:

1. Kiểm tra máy và báo thành phần còn thiếu.
2. Tạo `backend\.env` với token ngẫu nhiên, riêng cho máy của bạn.
3. Hỏi tên và mật khẩu Wi-Fi cho ESP32, rồi tạo `secrets.h`. Chưa có mạch thì nhấn **Enter** để bỏ qua.
4. Tạo biểu tượng **Smart Parking** trên Desktop và in địa chỉ IP của máy.

Chạy lại `CAI_DAT.bat` không làm mất cấu hình: file đã có được giữ nguyên.

**Bước 5. Mở ứng dụng.** Nhấp đúp **Smart Parking** trên Desktop. Lần đầu có thể mất 1–2 phút để nạp AI, sau đó Dashboard hiện ra.

Hai thông báo của Windows có thể xuất hiện:

| Thông báo | Lý do | Cách xử lý |
|---|---|---|
| **Windows protected your PC** | Ứng dụng của đồ án chưa có chữ ký số trả phí | Đã kiểm tra mã SHA-256 ở bước 2 thì bấm **More info → Run anyway** |
| **Windows Defender Firewall** hỏi về `python.exe` | ESP32 kết nối tới máy qua cổng 8000 | Chọn **Private networks**, bấm **Allow access**. Không chọn Public networks |

Không mở được cửa sổ ứng dụng? Chạy `run_backend.bat` rồi vào <http://127.0.0.1:8000> bằng trình duyệt. Cửa sổ đen này cũng hiện chi tiết lỗi.

**Kiểm tra đã chạy đúng:** mở <http://127.0.0.1:8000/api/health>. `"ai":true` nghĩa là AI sẵn sàng. `"status":"degraded"` là bình thường khi chưa cắm đủ hai camera.

---

## 3. Cấu hình camera

Mặc định camera số `0` là **cổng vào**, camera số `1` là **cổng ra**. Laptop có webcam sẵn thì webcam đó thường chiếm số `0`, khi đó cần chỉnh lại:

1. Đóng Smart Parking (mỗi camera chỉ một chương trình dùng được).
2. Mở PowerShell tại `C:\SmartParking` và chạy:

   ```powershell
   .\python\python.exe tools\list_cameras.py
   ```

3. Mở `backend\.env` bằng Notepad, sửa số theo kết quả, ví dụ:

   ```ini
   CAMERA_ENTRY_SOURCE=1
   CAMERA_EXIT_SOURCE=2
   ```

4. Lưu file rồi mở lại Smart Parking.

Mẹo lắp đặt: đặt camera nhìn thẳng vào biển số, đủ sáng và không ngược sáng, sao cho biển số chiếm phần lớn khung hình. Hai camera nên cắm vào hai cổng USB khác nhau, không dùng chung hub.

---

## 4. Cấu hình ESP32

### 4.1. Thông số kết nối (`secrets.h`)

`CAI_DAT.bat` đã tạo sẵn file này. Kiểm tra lại `firmware-esp32s3\include\secrets.h`:

| Thông số | Ý nghĩa | Giá trị |
|---|---|---|
| `WIFI_SSID`, `WIFI_PASSWORD` | Wi-Fi mà ESP32 dùng | Chỉ băng tần **2,4 GHz**, cùng mạng với máy tính |
| `WS_HOST` | IP của máy tính chạy Smart Parking | Xem bằng lệnh `ipconfig`, dòng IPv4 |
| `WS_PORT` | Cổng Backend | `8000`, giữ nguyên |
| `WS_PATH` | Đường dẫn WebSocket | `/ws/device`, giữ nguyên |
| `DEVICE_TOKEN` | Mã xác thực thiết bị | **Phải trùng** `DEVICE_TOKEN` trong `backend\.env` |
| `GATE_CMD_SECRET` | Khóa ký lệnh mở cổng | **Phải trùng** `GATE_CMD_SECRET` trong `backend\.env` |
| `DEVICE_ID`, `FW_VERSION` | Tên thiết bị, phiên bản | Giữ nguyên |

> IP của máy tính có thể đổi khi khởi động lại router. Nên đặt IP cố định cho máy tính trong router (DHCP reservation). IP đổi thì phải sửa `WS_HOST` và nạp lại firmware.

### 4.2. Sơ đồ chân

| Chức năng | GPIO | Ghi chú |
|---|---|---|
| LDR (cảm biến sáng) | 1 | Analog |
| IR ô đỗ 1, 2, 3, 4 | 4, 5, 6, 15 | Mức LOW là có xe |
| LCD1602 I2C | SCL 7, SDA 8 | Địa chỉ `0x27`, mức logic 3,3 V |
| RC522 dùng chung | SCK 12, MOSI 11, MISO 13, RST 14 | Nguồn **3,3 V** |
| RC522 chọn chip | Vào 10, Ra 9 | |
| IR chống kẹt | Vào 16, Ra 21 | Đặt **trước** barrier |
| Servo barrier | Vào 17, Ra 18 | Qua trở 220 Ω, nguồn **5 V riêng**, nối chung GND |
| Nút mở cổng vào, cổng ra, báo động | 38, 48, 2 | Một đầu nối GND, giữ 0,3 giây |
| Cảm biến lửa DO | 41 | Mức LOW là có lửa |
| Còi | 42 | Qua transistor/MOSFET |
| Đèn bãi xe | 47 | Qua N-MOSFET |

Không dùng các chân 0, 3, 19, 20, 35, 36, 37, 43, 44, 45, 46. **Không đưa tín hiệu 5 V thẳng vào GPIO.**

### 4.3. Nạp firmware bằng PlatformIO (khuyên dùng)

Việc nạp firmware cần Python 3.11 và PlatformIO trên máy, tách biệt với Python kèm gói. Cài Python 3.11 từ [python.org](https://www.python.org/downloads/) (nhớ chọn **Add python.exe to PATH**), sau đó:

```powershell
pip install platformio
```

Cắm ESP32-S3 vào máy, xem số cổng COM trong **Device Manager → Ports (COM & LPT)**. Tại `C:\SmartParking`, thay `COM5` bằng cổng của bạn:

```powershell
.\flash_esp32.bat -Flash -Port COM5
```

Lần đầu PlatformIO tự tải bộ công cụ nên cần Internet và mất vài phút. Không vào được chế độ nạp thì giữ nút **BOOT**, nhấn **RESET**, thả **BOOT** rồi chạy lại lệnh.

Dùng Arduino IDE: xem `firmware-arduino-ide\README.md` (bắt buộc board package ESP32 đúng bản **2.0.17**).

### 4.4. Kiểm tra kết nối

Mở Smart Parking rồi bật ESP32. Sau vài giây, trạng thái ESP32 trên Dashboard chuyển sang đã kết nối. Chưa được thì xem mục 8.

---

## 5. Bảng thông số đầy đủ

Tất cả nằm trong `backend\.env`. Mỗi dòng có dạng `TÊN=giá trị`, không có dấu cách quanh dấu `=`. **Sửa xong phải đóng và mở lại Smart Parking.**

### Bảo mật

`CAI_DAT.bat` sinh ngẫu nhiên. Không gửi file `.env` cho người khác.

| Tham số | Ý nghĩa |
|---|---|
| `DEVICE_TOKEN` | ESP32 dùng để kết nối. Đổi thì phải sửa `secrets.h` và nạp lại firmware |
| `DASHBOARD_TOKEN` | Mở Dashboard từ máy khác hoặc từ xa. Trên chính máy này không cần nhập |
| `GATE_CMD_SECRET` | Ký lệnh mở cổng. Đổi thì phải sửa `secrets.h` và nạp lại firmware |
| `ARCHIVE_SIGNING_KEY` | Ký file lưu trữ đối soát. **Không đổi** sau khi dùng: file lưu trữ cũ sẽ không xác minh được |

### Bãi xe và phí

| Tham số | Mặc định | Ý nghĩa |
|---|---|---|
| `TOTAL_SLOTS` | 4 | Số ô đỗ. Phần cứng có 4 cảm biến nên giữ 4 |
| `HOURLY_RATE` | 5000 | Giá gợi ý theo giờ (VNĐ) |
| `DAILY_RATE` | 20000 | Giá gợi ý theo ngày |
| `WEEKLY_RATE` | 100000 | Giá gợi ý theo tuần |
| `MONTHLY_RATE` | 300000 | Giá gợi ý theo tháng (30 ngày) |
| `SEED_SAMPLE_DATA` | false | `true` để tạo dữ liệu mẫu khi thử nghiệm |

Đổi biểu phí đang áp dụng ngay trên Dashboard: **Cài đặt tính phí**. Xe đang gửi vẫn tính theo giá lúc vào.

### Camera và nhận diện biển số

| Tham số | Mặc định | Ý nghĩa |
|---|---|---|
| `CAMERA_ENTRY_SOURCE` | 0 | Camera cổng vào: số thứ tự, hoặc đường dẫn file video để thử |
| `CAMERA_EXIT_SOURCE` | 1 | Camera cổng ra |
| `CAMERA_WIDTH`, `CAMERA_HEIGHT` | 1280, 720 | Độ phân giải. Máy yếu thì đặt 640 và 480 |
| `AI_ENABLED` | true | `false` để tắt AI, mọi lượt xe chờ nhân viên duyệt |
| `CONFIDENCE_THRESHOLD` | 0.50 | Độ tin cậy tối thiểu để tự mở cổng. Tăng thì chặt hơn và phải duyệt tay nhiều hơn |
| `PLATE_DETECTION_THRESHOLD` | 0.35 | Ngưỡng tìm vùng biển số. Hay bỏ sót biển thì giảm dần, ví dụ 0.25 |
| `PLATE_INFERENCE_THRESHOLD` | 0.20 | Ngưỡng thô của model, luôn nhỏ hơn dòng trên |
| `PLATE_OCR_FALLBACK_ENABLED` | true | Đọc chữ trên cả khung hình khi không tìm thấy vùng biển |
| `PLATE_MODEL_PATH` | models/plate_best.pt | File model biển số |
| `PRESCAN_SCAN_INTERVAL_S` | 0.25 | Khoảng cách giữa hai lần quét trước (giây). Tăng lên 0.5 nếu CPU quá tải |

### Thời gian chờ

| Tham số | Mặc định | Ý nghĩa |
|---|---|---|
| `PENDING_PASS_TIMEOUT_S` | 30 | Cổng đã mở mà xe không qua thì hủy lượt (giây) |
| `TIMEOUT_REVIEW_S` | 60 | Thời gian chờ nhân viên duyệt. Firmware cũng đặt 60 giây nên giữ nguyên |
| `TIMEOUT_VERIFY_MS` | 20000 | Thời gian chờ AI. Firmware cũng đặt 20 giây nên giữ nguyên |
| `WHITELIST_MAX` | 20 | Số thẻ ESP32 nhớ để dùng khi mất kết nối, tối đa 20 |

### Lưu trữ

| Tham số | Mặc định | Ý nghĩa |
|---|---|---|
| `IMAGE_RETENTION_DAYS` | 30 | Tự xóa ảnh của lượt đã kết thúc sau số ngày này, 0 là tắt |
| `IMAGE_MAX_TOTAL_MB` | 2048 | Dung lượng ảnh tối đa |
| `IMAGE_MIN_FREE_DISK_MB` | 1024 | Ổ đĩa trống dưới mức này thì xóa bớt ảnh cũ |
| `ARCHIVE_DIR` | `data\archive` | Kho lưu trữ đối soát, nên đặt ở ổ khác hoặc USB |
| `EXPORT_DIR` | `data\exports` | Nơi lưu file Excel/CSV khi bấm **Xuất dữ liệu** |

Các tham số còn lại trong file là tinh chỉnh nâng cao, nên giữ mặc định. `SmartParking.exe` và `run_backend.bat` luôn dùng cổng **8000**, không phụ thuộc `BACKEND_PORT`.

---

## 6. Sử dụng hằng ngày

| Việc cần làm | Thao tác trên Dashboard |
|---|---|
| Đăng ký thẻ cư dân | **Quản Lý Cư Dân & Thẻ → Thêm Thẻ → Quét thẻ RFID**, đưa thẻ vào đầu đọc, điền thông tin rồi **Lưu Thẻ** |
| Xe vào, xe ra | Quẹt thẻ ở **bất kỳ** đầu đọc nào. Hệ thống tự biết xe đang vào hay ra và mở đúng cổng vừa quẹt |
| Khách vãng lai | Dùng thẻ chưa đăng ký, hệ thống nhận theo biển số |
| Duyệt khi AI không chắc | Hộp thoại hiện ảnh xe, kiểm tra biển số rồi **Duyệt mở cổng** hoặc **Từ chối** trong 60 giây |
| Đổi giá | **Cài đặt tính phí** |
| Xuất Excel/CSV | **Xuất dữ liệu** |
| Xem từ điện thoại, máy khác | **Link truy cập**. Ai có link đều **điều khiển được cổng**, chỉ gửi cho người tin cậy |
| Tắt báo cháy | Xử lý xong sự cố rồi bấm **Dập Cảnh Báo (Fire Reset)** |

Khi có báo cháy, cả hai barrier tự mở và còi kêu liên tục cho tới khi được tắt.

---

## 7. Chạy thử khi chưa có mạch

Mở PowerShell tại `C:\SmartParking`:

```powershell
.\python\python.exe tools\run_simulator_suite.py
```

Lệnh này giả lập ESP32, chạy 18 kịch bản TC01–TC18 trên dữ liệu tạm rồi tự dọn. Dữ liệu thật không bị ảnh hưởng.

---

## 8. Lỗi thường gặp

| Hiện tượng | Nguyên nhân | Cách xử lý |
|---|---|---|
| "Backend không khởi động được" | Cổng 8000 đang bận hoặc `.env` sai | Chạy `run_backend.bat` để xem lỗi. Kiểm tra chương trình chiếm cổng bằng `netstat -ano` |
| "Không tìm thấy Python" | Chạy trong file ZIP hoặc giải nén thiếu | Giải nén lại toàn bộ gói |
| Báo thiếu `.dll` hoặc lỗi khi nạp `torch` | Thiếu Visual C++ Redistributable | Cài theo link ở mục 1 rồi mở lại |
| `"ai":false` | Phần mềm diệt virus xóa file, hoặc `AI_ENABLED=false` | Kiểm tra `models\plate_best.pt` còn không, giải nén lại nếu mất |
| Camera OFFLINE | Sai số thứ tự hoặc chương trình khác đang dùng | Làm theo mục 3, đóng Zalo/Zoom/Camera, bấm **Làm Mới Camera** |
| ESP32 không kết nối | Sai Wi-Fi, IP, token hoặc bị tường lửa chặn | Kiểm tra lần lượt: Wi-Fi 2,4 GHz, `WS_HOST` đúng IP, token trùng `.env`, tường lửa đã cho phép `python.exe` ở mạng Private |
| Bấm mở cổng báo `BAD_TOKEN` | `GATE_CMD_SECRET` hai bên khác nhau | Sửa `secrets.h` cho trùng `.env` rồi nạp lại |
| Không quẹt được thẻ | RC522 sai dây hoặc cấp 5 V | Đối chiếu mục 4.2, chỉ cấp 3,3 V |
| LCD sáng nhưng không có chữ | Độ tương phản hoặc địa chỉ I2C | Vặn biến trở sau LCD. Module dùng `0x3F` thì sửa `LCD_I2C_ADDR` trong `config.h` |
| Hay phải duyệt tay | Ảnh mờ, tối hoặc nghiêng | Chỉnh vị trí, ánh sáng camera trước khi giảm ngưỡng |
| Không tạo được link từ xa | Không có Internet hoặc mạng chặn Cloudflare | Đổi mạng, hoặc dùng link LAN |

---

## 9. Cập nhật, sao lưu, gỡ bỏ

**Sao lưu:** đóng Smart Parking, chép thư mục `data` và file `backend\.env` sang nơi khác. `.env` chứa bí mật nên cất ở nơi an toàn.

**Cập nhật bản mới:**

1. Đóng Smart Parking, đổi tên `C:\SmartParking` thành `C:\SmartParking_cu`.
2. Tải và giải nén bản mới như mục 2.
3. Chép từ thư mục cũ sang: `data`, `backend\.env`, `firmware-esp32s3\include\secrets.h`.
4. Chạy `CAI_DAT.bat`, mở ứng dụng và kiểm tra dữ liệu. Ổn thì mới xóa thư mục cũ.

**Gỡ bỏ:** xóa thư mục `C:\SmartParking` và biểu tượng trên Desktop. Quy tắc tường lửa cho `python.exe` (nếu đã cho phép) có thể xóa trong Windows Defender Firewall.

---

## Giấy phép thành phần bên thứ ba

Gói kèm Python (PSF), PyTorch (BSD), Ultralytics YOLO (**AGPL-3.0**), EasyOCR (Apache-2.0), OpenCV (Apache-2.0), cloudflared (Apache-2.0) và các thư viện khác. Giấy phép từng thư viện nằm trong `python\Lib\site-packages\*.dist-info`. Mã nguồn dự án có tại <https://github.com/NghiDuong187/smart-parking-release>.
