#ifndef DRIVER_LCD_H
#define DRIVER_LCD_H

#include <Arduino.h>
#include <Wire.h>
#include <LiquidCrystal_I2C.h>
#include "../../config.h"

/**
 * @file lcd.h
 * @brief Điều khiển màn hình LCD1602 giao tiếp I2C hiển thị thông tin bãi xe (ASCII không dấu).
 */

class LcdDriver {
public:
    LcdDriver();
    void init();
    void showLines(const String &line1, const String &line2);
    void showDefault(uint8_t availableSlots, uint8_t totalSlots = Config::TOTAL_SLOTS);
    void showFireAlert();
    // Màn hình chờ chung khi cả hai cổng rảnh.
    void showIdle(uint8_t availableSlots, bool online);
    void clear();

private:
    LiquidCrystal_I2C lcd;
    String currentLine1;
    String currentLine2;
    // false khi LCD mất nguồn/không phản hồi: mọi lệnh hiển thị bỏ qua, không chạm bus I2C.
    // Chỉ khởi tạo lại khi MCU khởi động lại (lcd.init() dùng delay, cấm trong loop()).
    bool available;

    String sanitizeAscii(const String &input);
    // SDA và SCL đều ở mức cao khi bus rảnh (LCD có nguồn, không chạm mass).
    bool busLinesHigh();
    // Phát 9 xung SCL + STOP để giải phóng thiết bị đang giữ SDA (chỉ gọi trong setup()).
    void recoverBus();
    // Gửi gói rỗng tới địa chỉ LCD: true nếu PCF8574 trả ACK.
    bool probe();
    // Trước mỗi lần ghi: LCD còn dùng được không; mất phản hồi thì tắt hẳn và in log.
    bool ensureReady();
};

extern LcdDriver lcdDriver;

#endif // DRIVER_LCD_H
