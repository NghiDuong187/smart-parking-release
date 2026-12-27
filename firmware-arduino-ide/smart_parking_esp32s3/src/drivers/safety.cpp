#include "safety.h"
#include "driver/gpio.h"

SafetyDriver safetyDriver;

SafetyDriver::SafetyDriver()
    : rawFlameState(false),
      debouncedFlameState(false),
      flameDebounceTime(0),
      fireLatched(false),
      fireTriggeredPending(false),
      rawPassBlocked{false, false},
      reportedPassBlocked{false, false},
      passStateChanged{false, false},
      passRawChangedTime{0, 0},
      currentBuzzerMode(BUZZER_OFF),
      buzzerPatternTime(0),
      buzzerStep(0),
      buzzerState(false),
      ldrRawValue(0),
      lightOn(false),
      lightAutoMode(true),
      lightManualOn(false),
      lastLdrCheckTime(0) {}

void SafetyDriver::init() {
    // Cảm biến lửa DO (Active LOW: LOW = có lửa)
    pinMode(Pin::FLAME_DO, INPUT_PULLUP);

    // Cảm biến IR chống kẹt tại cổng (Active LOW: LOW = bị chắn)
    pinMode(Pin::PASS_ENTRY, INPUT_PULLUP);
    pinMode(Pin::PASS_EXIT, INPUT_PULLUP);
    for (uint8_t i = 0; i < 2; ++i) {
        GateType gate = (i == 0) ? GATE_ENTRY : GATE_EXIT;
        bool blocked = isPassBlocked(gate);
        rawPassBlocked[i] = blocked;
        reportedPassBlocked[i] = blocked;
        passRawChangedTime[i] = millis();
        passStateChanged[i] = false;
        Serial.printf("[IR] %s GPIO%u khoi tao: %s\n",
                      i == 0 ? "ENTRY" : "EXIT",
                      i == 0 ? Pin::PASS_ENTRY : Pin::PASS_EXIT,
                      blocked ? "BLOCKED (LOW)" : "CLEAR (HIGH)");
    }

    // Còi báo động và đèn chiếu sáng
    pinMode(Pin::BUZZER, OUTPUT);
    digitalWrite(Pin::BUZZER, LOW);

    pinMode(Pin::LIGHT, OUTPUT);
    digitalWrite(Pin::LIGHT, LOW);

    // PCB DAVT2 nối còi (COI) và header LED thẳng vào GPIO, không qua transistor:
    // đặt dòng ra mạnh nhất (~40mA) để còi kêu đủ to và đèn đủ sáng.
    gpio_set_drive_capability(static_cast<gpio_num_t>(Pin::BUZZER), GPIO_DRIVE_CAP_3);
    gpio_set_drive_capability(static_cast<gpio_num_t>(Pin::LIGHT), GPIO_DRIVE_CAP_3);

    // Cấu hình chân ADC đọc LDR
    analogReadResolution(12); // 0 - 4095
}

bool SafetyDriver::isFireAlert() const {
    return fireLatched;
}

void SafetyDriver::triggerFireAlert() {
    fireLatched = true;
    fireTriggeredPending = true;
    setBuzzerMode(BUZZER_FIRE_ALARM);
    digitalWrite(Pin::LIGHT, HIGH);
    lightOn = true;
}

bool SafetyDriver::consumeFireTriggered() {
    bool pending = fireTriggeredPending;
    fireTriggeredPending = false;
    return pending;
}

void SafetyDriver::resetFireAlert() {
    fireLatched = false;
    fireTriggeredPending = false;
    setBuzzerMode(BUZZER_OFF);
    debouncedFlameState = false;
}

bool SafetyDriver::isPassBlocked(GateType gate) const {
    uint8_t pin = (gate == GATE_ENTRY) ? Pin::PASS_ENTRY : Pin::PASS_EXIT;
    // Cảm biến vật cản hồng ngoại: LOW = có xe đang chắn ngang
    return (digitalRead(pin) == LOW);
}

bool SafetyDriver::getReportedPassBlocked(GateType gate) const {
    return reportedPassBlocked[gate == GATE_ENTRY ? 0 : 1];
}

bool SafetyDriver::consumePassStateChange(GateType gate) {
    uint8_t index = gate == GATE_ENTRY ? 0 : 1;
    bool changed = passStateChanged[index];
    passStateChanged[index] = false;
    return changed;
}

void SafetyDriver::tickPassSensors(unsigned long now) {
    for (uint8_t i = 0; i < 2; ++i) {
        GateType gate = (i == 0) ? GATE_ENTRY : GATE_EXIT;
        bool blocked = isPassBlocked(gate);
        if (blocked != rawPassBlocked[i]) {
            rawPassBlocked[i] = blocked;
            passRawChangedTime[i] = now;
        }
        if (reportedPassBlocked[i] != rawPassBlocked[i] &&
            now - passRawChangedTime[i] >= Timing::DEBOUNCE_PASS_MS) {
            reportedPassBlocked[i] = rawPassBlocked[i];
            passStateChanged[i] = true;
            Serial.printf("[IR] %s GPIO%u: %s\n",
                          i == 0 ? "ENTRY" : "EXIT",
                          i == 0 ? Pin::PASS_ENTRY : Pin::PASS_EXIT,
                          blocked ? "BLOCKED (LOW)" : "CLEAR (HIGH)");
        }
    }
}

void SafetyDriver::setBuzzerMode(BuzzerMode mode) {
    if (fireLatched && mode != BUZZER_FIRE_ALARM) {
        // Đang có cháy thì không cho phép ghi đè chế độ còi khác
        return;
    }
    currentBuzzerMode = mode;
    buzzerStep = 0;
    buzzerPatternTime = millis();
    buzzerState = false;
    digitalWrite(Pin::BUZZER, LOW);
}

void SafetyDriver::updateBuzzer(unsigned long now) {
    switch (currentBuzzerMode) {
        case BUZZER_OFF:
            if (buzzerState) {
                digitalWrite(Pin::BUZZER, LOW);
                buzzerState = false;
            }
            break;

        case BUZZER_SINGLE_BEEP:
            // Bíp đơn 100ms
            if (buzzerStep == 0) {
                digitalWrite(Pin::BUZZER, HIGH);
                buzzerState = true;
                buzzerStep = 1;
                buzzerPatternTime = now;
            } else if (buzzerStep == 1 && (now - buzzerPatternTime >= 100)) {
                digitalWrite(Pin::BUZZER, LOW);
                buzzerState = false;
                currentBuzzerMode = BUZZER_OFF;
                buzzerStep = 0;
            }
            break;

        case BUZZER_ERROR_BEEP:
            // 3 hồi bíp: 150ms ON, 150ms OFF
            if (now - buzzerPatternTime >= 150) {
                buzzerPatternTime = now;
                buzzerStep++;
                if (buzzerStep >= 6) {
                    digitalWrite(Pin::BUZZER, LOW);
                    buzzerState = false;
                    currentBuzzerMode = BUZZER_OFF;
                    buzzerStep = 0;
                } else {
                    buzzerState = !buzzerState;
                    digitalWrite(Pin::BUZZER, buzzerState ? HIGH : LOW);
                }
            }
            break;

        case BUZZER_FIRE_ALARM:
            // Báo cháy ưu tiên cao nhất: còi bật liên tục cho tới FIRE_RESET.
            if (!buzzerState) {
                digitalWrite(Pin::BUZZER, HIGH);
                buzzerState = true;
            }
            break;
    }
}

void SafetyDriver::updateLight(unsigned long now) {
    if (now - lastLdrCheckTime < Timing::LDR_FLAME_POLL_MS) {
        return;
    }
    lastLdrCheckTime = now;

    ldrRawValue = analogRead(Pin::LDR);

    if (fireLatched) {
        // Có báo cháy luôn bật đèn
        digitalWrite(Pin::LIGHT, HIGH);
        lightOn = true;
        return;
    }

    if (!lightAutoMode) {
        // Thủ công: giữ đúng trạng thái người vận hành chọn (khôi phục sau khi hủy báo cháy).
        if (lightOn != lightManualOn) {
            digitalWrite(Pin::LIGHT, lightManualOn ? HIGH : LOW);
            lightOn = lightManualOn;
        }
        return;
    }

    {
        // Trễ Hysteresis: Trời tối (> 2500) -> Bật đèn; Trời sáng (< 1800) -> Tắt đèn
        if (!lightOn && ldrRawValue > 2500) {
            digitalWrite(Pin::LIGHT, HIGH);
            lightOn = true;
        } else if (lightOn && ldrRawValue < 1800) {
            digitalWrite(Pin::LIGHT, LOW);
            lightOn = false;
        }
    }
}

void SafetyDriver::tick(unsigned long now) {
    // Phát hiện cạnh hai IR cho Dashboard; FSM vẫn kiểm tra GPIO tức thời để chống kẹt.
    tickPassSensors(now);

    // 1. Đọc và lọc debounce cảm biến lửa (500ms)
    bool flameReading = (digitalRead(Pin::FLAME_DO) == LOW); // LOW = có lửa
    if (flameReading != rawFlameState) {
        rawFlameState = flameReading;
        flameDebounceTime = now;
    }

    if ((now - flameDebounceTime) >= Timing::DEBOUNCE_FLAME_MS) {
        if (debouncedFlameState != rawFlameState) {
            debouncedFlameState = rawFlameState;
            if (debouncedFlameState && !fireLatched) {
                triggerFireAlert();
            }
        }
    }

    // 2. Cập nhật Buzzer và Đèn chiếu sáng
    updateBuzzer(now);
    updateLight(now);
}

uint16_t SafetyDriver::getLdrValue() const {
    return ldrRawValue;
}

bool SafetyDriver::isLightOn() const {
    return lightOn;
}

void SafetyDriver::setLightManual(bool on) {
    lightAutoMode = false;
    lightManualOn = on;
    lightOn = on;
    digitalWrite(Pin::LIGHT, on ? HIGH : LOW);
}

void SafetyDriver::setLightAuto() {
    lightAutoMode = true;
}

bool SafetyDriver::isLightAuto() const {
    return lightAutoMode;
}
