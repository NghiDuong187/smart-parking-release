# Nạp firmware bằng Arduino IDE

Arduino IDE mở `smart_parking_esp32s3/smart_parking_esp32s3.ino`; file `.ino` chỉ chứa chú thích. `setup()` và `loop()` duy nhất nằm trong `smart_parking_esp32s3/src/main.cpp` được đồng bộ từ PlatformIO.

Nguồn firmware chính là `firmware-esp32s3/`. Sau mỗi sửa đổi tại nguồn chính, chạy `python tools/sync_arduino_firmware.py` từ thư mục gốc để xuất bản Arduino, rồi `python tools/sync_arduino_firmware.py --check` để phát hiện lệch bản. Script chỉ đổi đường dẫn `#include` nội bộ thành đường dẫn tương đối thích hợp cho trình biên dịch Arduino; không sửa logic, không sao chép secrets. Không chỉnh riêng nguồn đã xuất trong sketch. Mã nhận dạng build hiển thị trong Serial/`DEVICE_HELLO` và Dashboard sau khi MCU thực sự được nạp.

Để biên dịch kiểm chứng riêng bằng Arduino core **2.0.17**, chạy `powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\build_arduino_ide.ps1` tại thư mục gốc. Script tạo môi trường core 2.0.17 ở `test-tmp/arduino-cli-core2017/` (tải gói qua mạng ở lần đầu), sử dụng các thư viện đã ghim trong `.pio/libdeps/esp32s3`, chọn `USBMode=hwcdc,CDCOnBoot=cdc`, Flash 16MB/QIO, PSRAM OPI, phân vùng 3MB app. Chỉ build, không nạp ESP32 hay mở cổng COM. Firmware PlatformIO và Arduino biên dịch riêng, nên không mặc định có cùng SHA-256; bản PlatformIO trong `BUILD_MANIFEST.txt` vẫn là binary chuẩn để đối chiếu.

## Phiên bản bắt buộc

- Board package `esp32 by Espressif Systems`: **chính xác `2.0.17`** (Arduino-ESP32 2.x). Nếu máy chỉ có core `3.3.12`, cần cài song song 2.0.17 trước khi biên dịch; không thay API firmware để phù hợp core 3.x.
- `LiquidCrystal_I2C`: `1.1.4` (Marco Schwartz).
- `WebSockets`: `2.4.1` (Markus Sattler / Links2004).
- `ArduinoJson`: `7.0.4` (Benoit Blanchon).
- `MFRC522`: `1.4.11` (GithubCommunity).
- `ESP32Servo`: `3.0.5` (Kevin Harrington / John K. Bennett).

Không nâng phiên bản thư viện hoặc board package khi chưa biên dịch và kiểm thử lại.

## Cấu hình trước khi nạp

1. Build nguồn chính trước bằng `.\flash_esp32.ps1` (mặc định chỉ build và in SHA-256), đồng bộ sketch, kiểm tra `--check`, rồi mở `smart_parking_esp32s3/smart_parking_esp32s3.ino` bằng Arduino IDE.
2. Sửa `smart_parking_esp32s3/secrets.h` cho đúng Wi-Fi, địa chỉ Backend và token. File này bị Git bỏ qua.
3. Chọn board `ESP32S3 Dev Module`.
4. Chọn `Flash Size: 16MB (128Mb)`, `PSRAM: OPI PSRAM`, `Flash Mode: QIO 80MHz` và `Partition Scheme: 16M Flash (3MB APP/9.9MB FATFS)`.
5. Chạy **Verify/Compile** với core 2.0.17 để chắc chắn không có định nghĩa `setup()`/`loop()` trùng. Chỉ chọn COM và Upload khi đã được người vận hành cho phép tác động board; cần đối chiếu build ID sau nạp.

Các file trong thư mục `src/` là bản đồng bộ từ `firmware-esp32s3/`. `config.h` là nơi duy nhất khai báo GPIO; không đưa số chân hoặc bí mật vào file `.ino`. Nếu chưa biên dịch bằng Arduino IDE core 2.0.17 trên máy thực, đánh dấu đường build Arduino **CHƯA KIỂM CHỨNG** riêng với PlatformIO.
