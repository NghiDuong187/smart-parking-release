#ifndef DRIVER_SAFETY_H
#define DRIVER_SAFETY_H

#include <Arduino.h>
#include "../../config.h"
#include "../../system_state.h"

/**
 * @file safety.h
 * @brief Quản lý an toàn phần cứng: Cảm biến lửa (chốt lùi), Pass sensor, Buzzer và Đèn chiếu sáng.
 */

enum BuzzerMode {
    BUZZER_OFF = 0,
    BUZZER_SINGLE_BEEP,      // Kêu 1 tiếng 100ms (thẻ hợp lệ)
    BUZZER_ERROR_BEEP,       // Kêu ngắt quãng cảnh báo lỗi
    BUZZER_FIRE_ALARM        // Kêu liên tục báo cháy
};

class SafetyDriver {
public:
    SafetyDriver();
    void init();
    void tick(unsigned long now);

    // Xử lý báo cháy
    bool isFireAlert() const;
    bool consumeFireTriggered();
    void resetFireAlert();
    void triggerFireAlert();

    // Cảm biến IR chống kẹt tại cổng
    bool isPassBlocked(GateType gate) const;
    bool getReportedPassBlocked(GateType gate) const;
    bool consumePassStateChange(GateType gate);

    // Điều khiển còi Buzzer
    void setBuzzerMode(BuzzerMode mode);

    // Cảm biến ánh sáng LDR và đèn
    uint16_t getLdrValue() const;
    bool isLightOn() const;
    void setLightManual(bool on);
    void setLightAuto();
    bool isLightAuto() const;

private:
    // Cảm biến lửa
    bool rawFlameState;
    bool debouncedFlameState;
    unsigned long flameDebounceTime;
    bool fireLatched;
    bool fireTriggeredPending;

    // Trạng thái báo Web cho hai IR, tách khỏi đường an toàn đọc trực tiếp
    bool rawPassBlocked[2];
    bool reportedPassBlocked[2];
    bool passStateChanged[2];
    unsigned long passRawChangedTime[2];

    // Buzzer
    BuzzerMode currentBuzzerMode;
    unsigned long buzzerPatternTime;
    uint8_t buzzerStep;
    bool buzzerState;

    // LDR và Đèn
    uint16_t ldrRawValue;
    bool lightOn;
    bool lightAutoMode;
    bool lightManualOn;   // trạng thái người vận hành chọn ở chế độ thủ công
    unsigned long lastLdrCheckTime;

    void updateBuzzer(unsigned long now);
    void updateLight(unsigned long now);
    void tickPassSensors(unsigned long now);
};

extern SafetyDriver safetyDriver;

#endif // DRIVER_SAFETY_H
