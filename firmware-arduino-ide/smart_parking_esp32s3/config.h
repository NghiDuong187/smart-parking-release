#ifndef CONFIG_H
#define CONFIG_H

#include <Arduino.h>

/**
 * @file config.h
 * @brief Định nghĩa toàn bộ chân GPIO, thông số thời gian (timing) và ngưỡng cho ESP32-S3.
 * Dự án: Thiết kế mô hình bãi đỗ xe thông minh Single ESP32-S3.
 * Tuân thủ tuyệt đối quy tắc trong AGENTS.md.
 */

// Đã đối chiếu 2026-11-04 với netlist PCB "D:/Altium DAVT2/DAVT2.PcbDoc" (khớp SchDoc):
// ESP32-S3-DevKitC-1 header J1/J3, mọi chân dưới đây trùng 100% với các net trên PCB.
// Nút RESET (net BT 4) nối EN (J1_3) = reset cứng, không cần GPIO.
// Lưu ý phần cứng PCB: VCC servo nối ray 3V3 chung với RC522; COI và LED nối thẳng GPIO.
// Khác AGENTS.md mục 2 (servo cần nguồn 5V_SERVO riêng, còi/đèn qua transistor/MOSFET): xem docs/CHANGELOG.md.
namespace Pin {
    // --- 1. Cảm biến ánh sáng LDR (ADC1) ---
    constexpr uint8_t LDR = 1;                     // ADC1_CH0

    // --- 2. Bốn cảm biến hồng ngoại IR cho vị trí đỗ xe (Active LOW) ---
    constexpr uint8_t SLOT1 = 4;
    constexpr uint8_t SLOT2 = 5;
    constexpr uint8_t SLOT3 = 6;
    constexpr uint8_t SLOT4 = 15;

    // --- 3. Màn hình LCD1602 (Giao tiếp I2C) ---
    constexpr uint8_t LCD_SCL = 7;
    constexpr uint8_t LCD_SDA = 8;

    // --- 4. Hai đầu đọc thẻ RFID RC522 (Giao tiếp SPI chung) ---
    constexpr uint8_t RC522_SCK = 12;
    constexpr uint8_t RC522_MOSI = 11;
    constexpr uint8_t RC522_MISO = 13;
    constexpr uint8_t RC522_RST = 14;              // Chân Reset dùng chung 2 đầu đọc
    constexpr uint8_t RC522_CS_ENTRY = 10;         // Chip Select cổng vào
    constexpr uint8_t RC522_CS_EXIT = 9;           // Chip Select cổng ra

    // --- 5. Hai cảm biến hồng ngoại IR chống kẹt tại barrier (Active LOW) ---
    constexpr uint8_t PASS_ENTRY = 16;
    constexpr uint8_t PASS_EXIT = 21;

    // --- 6. Điều khiển cần chắn Barrier (PWM Servo) ---
    constexpr uint8_t SERVO_ENTRY = 17;
    constexpr uint8_t SERVO_EXIT = 18;

    // Ba nút trên PCB: một đầu nối GND, tác động mức LOW.
    constexpr uint8_t BUTTON_ENTRY = 38;
    constexpr uint8_t BUTTON_EXIT = 48;
    constexpr uint8_t BUTTON_ALARM = 2;

    // GPIO39 và GPIO40 để trống, không gán cho ngoại vi nào.

    // --- 7. Cảm biến lửa, còi báo động và đèn chiếu sáng bãi xe ---
    constexpr uint8_t FLAME_DO = 41;               // Active LOW: LOW = có lửa
    constexpr uint8_t BUZZER = 42;                 // Điều khiển qua NPN/MOSFET
    constexpr uint8_t LIGHT = 47;                  // Đèn chiếu sáng bãi xe qua N-MOSFET
}

namespace Timing {
    // --- Chu kỳ quét tác vụ (non-blocking scheduler) ---
    constexpr uint32_t SLOT_POLL_MS = 50;          // Chu kỳ đọc trạng thái 4 ô đỗ
    constexpr uint32_t LDR_FLAME_POLL_MS = 100;    // Chu kỳ đọc LDR và cảm biến lửa
    constexpr uint32_t RFID_POLL_MS = 30;          // Chu kỳ luân phiên quét giữa 2 đầu đọc (tối ưu siêu tốc)
    constexpr uint32_t HEARTBEAT_MS = 5000;        // Chu kỳ gửi HEARTBEAT tới Backend
    constexpr uint32_t LIGHT_STATE_SEND_MS = 1000; // Báo LDR/đèn định kỳ cho Dashboard

    // --- Thời gian Debounce phần cứng ---
    constexpr uint32_t DEBOUNCE_SLOT_MS = 150;     // Debounce chống nhiễu cảm biến ô đỗ
    constexpr uint32_t DEBOUNCE_PASS_MS = 25;       // Lọc nhiễu tín hiệu IR chống kẹt gửi Dashboard; an toàn đọc GPIO trực tiếp
    constexpr uint32_t DEBOUNCE_FLAME_MS = 500;    // Debounce chống báo cháy giả
    constexpr uint32_t DEBOUNCE_BUTTON_MS = 40;    // Chống dội nút vật lý
    // Nút phải được GIỮ liên tục mới tác động: xung nhiễu ngắn (vd GPIO48 cạnh dây servo, LED RGB
    // trên DevKitC-1) không mở được cổng. Người bấm thật dễ dàng giữ 0,3 s.
    constexpr uint32_t BUTTON_HOLD_MS = 300;
    // BT1/BT2 không tác động khi servo đang chạy và trong khoảng này sau khi servo dừng.
    constexpr uint32_t BUTTON_SERVO_GUARD_MS = 1000;
    constexpr uint32_t RFID_COOLDOWN_MS = 2000;    // Chống quét thẻ lặp lại cùng một UID

    // --- Xác nhận xe đi qua barrier (chỉ dùng cho quyết định PASSED) ---
    // An toàn chống kẹt vẫn đọc GPIO tức thời; riêng việc kết luận "xe đã qua" phải lọc nhiễu
    // vì PASS_EVENT PASSED là thời điểm Backend chốt phiên.
    constexpr uint32_t PASS_CONFIRM_BLOCKED_MS = 60;  // Bị che liên tục >= 60ms mới tính là có xe (150ms bỏ sót xe mô hình đi nhanh)
    constexpr uint32_t PASS_CONFIRM_CLEAR_MS = 500;   // Thoáng liên tục >= 500ms mới coi xe đã đi hết
    // Xe đã đi hết IR vẫn giữ barrier mở thêm khoảng này rồi mới hạ. IR đặt TRƯỚC barrier
    // (đầu đọc RFID -> IR -> barrier) nên lúc IR thoáng xe còn đang ở dưới cần: chờ đủ để xe qua hết.
    // Cũng là thời gian IR phải thoáng liên tục trước khi hạ cần đang dừng giữa chừng.
    constexpr uint32_t CLOSE_HOLD_AFTER_PASS_MS = 3000;

    // --- Tốc độ servo (mỗi bước quay 1 độ) ---
    constexpr uint32_t SERVO_STEP_OPEN_MS = 15;    // Nâng 0->90 độ ~1.4s
    constexpr uint32_t SERVO_STEP_CLOSE_MS = 20;   // Hạ 90->0 độ ~1.8s, chậm hơn nâng; IR bị che thì mở lại hoặc dừng cần (GateFsm CLOSE)

    // --- Mạng (task riêng trên core 0) ---
    constexpr uint32_t WS_RECONNECT_MS = 3000;      // Chu kỳ thử nối lại WebSocket
    constexpr uint32_t WIFI_RETRY_MS = 5000;        // Chu kỳ gọi WiFi.reconnect() khi mất Wi-Fi
    constexpr uint32_t NETWORK_TASK_PERIOD_MS = 2;  // Nhường CPU giữa các vòng task mạng
    constexpr uint32_t NETWORK_STALL_RESTART_MS = 15000; // Task mạng không tiến triển quá 15s -> khởi động lại MCU
    constexpr uint32_t DEVICE_REBOOT_DELAY_MS = 500;     // Chờ ACK DEVICE_REBOOT đi khỏi task mạng rồi mới restart

    // --- Hiển thị ---
    constexpr uint32_t LCD_IDLE_REFRESH_MS = 250;   // Cập nhật màn hình chờ khi cả hai cổng rảnh
    constexpr uint32_t SERVO_BOOT_SETTLE_MS = 400;  // Giữ xung servo lúc khởi động để barrier về đúng vị trí

    // --- Watchdog ---
    constexpr uint32_t TASK_WATCHDOG_TIMEOUT_S = 5;

    // --- Timeout FSM (theo Bảng mục 4 AGENTS.md) ---
    constexpr uint32_t TIMEOUT_WAIT_RFID_MS = 10000;       // Chờ quẹt thẻ RFID (10s)
    constexpr uint32_t TIMEOUT_WAIT_VERIFY_MS = 20000;     // Chờ phản hồi xác thực Backend + AI (20s)
    constexpr uint32_t TIMEOUT_REVIEW_PENDING_MS = 60000;  // Chờ nhân viên duyệt manual trên Dashboard (60s)
    constexpr uint32_t TIMEOUT_SERVO_OPEN_MS = 5000;       // Chờ servo đạt góc mở 90° (5s)
    constexpr uint32_t TIMEOUT_WAIT_PASS_NO_CAR_MS = 12000;// Mở cổng nhưng quá 12s không thấy xe qua -> đóng an toàn
    constexpr uint32_t TIMEOUT_WAIT_PASS_BLOCKED_MS = 20000;// Xe đứng chắn cảm biến qua > 20s -> báo BLOCKED + còi
    constexpr uint32_t TIMEOUT_ERROR_HOLD_MS = 3000;       // Giữ màn hình báo lỗi ERROR 3s
    constexpr uint32_t TIMEOUT_MISMATCH_HOLD_MS = 5000;    // Giữ màn hình cảnh báo MISMATCH 5s
}

namespace Config {
    // --- Góc quay Servo ---
    constexpr int SERVO_CLOSE_ANGLE = 0;           // Đóng barrier
    constexpr int SERVO_OPEN_ANGLE = 90;           // Mở barrier
    constexpr int PASS_TRACK_MIN_ANGLE = 45;       // Cần >= góc này xe mới lọt qua: chỉ từ đây mới tính mốc xe rời IR

    // --- Dung lượng hàng đợi và bộ nhớ đệm ---
    constexpr size_t MAX_OFFLINE_EVENTS = 20;      // Lưu tối đa 20 sự kiện qua cổng offline
    constexpr size_t MAX_WHITELIST_CARDS = 20;     // Lưu tối đa 20 UID thẻ ưu tiên trong NVS
    constexpr uint8_t LCD_I2C_ADDR = 0x27;         // Địa chỉ I2C mặc định LCD1602
    constexpr uint16_t LCD_I2C_TIMEOUT_MS = 20;    // Timeout mỗi giao dịch I2C (mặc định 50): LCD hỏng không chặn loop() lâu
    constexpr uint8_t TOTAL_SLOTS = 4;             // Tổng số vị trí đỗ xe

    // --- Task mạng ---
    constexpr uint8_t NETWORK_TASK_CORE = 0;       // loop() chạy core 1, Wi-Fi/WebSocket chạy core 0
    constexpr uint32_t NETWORK_TASK_STACK = 8192;
    constexpr UBaseType_t NETWORK_TASK_PRIORITY = 1;
    constexpr size_t NET_TX_QUEUE_LEN = 32;        // Bản tin chờ gửi lên Backend
    constexpr size_t NET_RX_QUEUE_LEN = 12;        // Bản tin Backend chờ loop() xử lý
    constexpr size_t NET_MAX_RX_BYTES = 4096;      // Bỏ qua bản tin vào quá lớn
}

#endif // CONFIG_H
