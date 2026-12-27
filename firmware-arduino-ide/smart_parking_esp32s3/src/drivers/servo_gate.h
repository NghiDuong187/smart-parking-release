#ifndef DRIVER_SERVO_GATE_H
#define DRIVER_SERVO_GATE_H

#include <Arduino.h>
#include <ESP32Servo.h>
#include "../../config.h"
#include "../../system_state.h"

/**
 * @file servo_gate.h
 * @brief Điều khiển 2 Servo nâng hạ cần barrier cổng vào và cổng ra.
 * Tự động detach() sau khi xoay để triệt tiêu dòng xung gây sụt áp MCU.
 */

struct ServoState {
    Servo servo;
    uint8_t pin;
    int currentAngle;
    int targetAngle;
    bool isMoving;
    bool isAttached;
    unsigned long moveStartTime;
    unsigned long lastStepTime;
};

class ServoGateDriver {
public:
    ServoGateDriver();
    // entryBlocked/exitBlocked: IR chống kẹt đang bị che lúc khởi động -> giữ barrier mở (AGENTS.md 4.2).
    void init(bool entryBlocked, bool exitBlocked);
    void openGate(GateType gate);
    void closeGate(GateType gate);
    void setAngle(GateType gate, int angle);
    void tick(unsigned long now);

    bool isMoving(GateType gate) const;
    int getAngle(GateType gate) const;
    BarrierState getBarrierState(GateType gate) const;

private:
    ServoState entryServo;
    ServoState exitServo;
    int8_t activeGate;

    void updateServo(ServoState &s, unsigned long now);
    void startServo(ServoState &s, unsigned long now);
};

extern ServoGateDriver servoGateDriver;

#endif // DRIVER_SERVO_GATE_H
