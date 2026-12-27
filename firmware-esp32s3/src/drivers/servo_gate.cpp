#include "servo_gate.h"

ServoGateDriver servoGateDriver;

ServoGateDriver::ServoGateDriver() {
    activeGate = -1;
    entryServo.pin = Pin::SERVO_ENTRY;
    entryServo.currentAngle = Config::SERVO_CLOSE_ANGLE;
    entryServo.targetAngle = Config::SERVO_CLOSE_ANGLE;
    entryServo.isMoving = false;
    entryServo.isAttached = false;
    entryServo.moveStartTime = 0;
    entryServo.lastStepTime = 0;

    exitServo.pin = Pin::SERVO_EXIT;
    exitServo.currentAngle = Config::SERVO_CLOSE_ANGLE;
    exitServo.targetAngle = Config::SERVO_CLOSE_ANGLE;
    exitServo.isMoving = false;
    exitServo.isAttached = false;
    exitServo.moveStartTime = 0;
    exitServo.lastStepTime = 0;
}

void ServoGateDriver::init(bool entryBlocked, bool exitBlocked) {
    // Khởi tạo tần số tiêu chuẩn cho servo SG90
    ESP32PWM::allocateTimer(0);
    ESP32PWM::allocateTimer(1);

    // Không biết vị trí cơ khí lúc cấp nguồn: đưa barrier về vị trí xác định.
    // Nếu IR chống kẹt đang bị che thì giữ MỞ, FSM sẽ đóng khi IR thoáng.
    // Lần lượt từng servo (AGENTS.md 3.6), giữ xung đủ lâu cho servo tới vị trí rồi mới detach.
    const int entryAngle = entryBlocked ? Config::SERVO_OPEN_ANGLE : Config::SERVO_CLOSE_ANGLE;
    const int exitAngle = exitBlocked ? Config::SERVO_OPEN_ANGLE : Config::SERVO_CLOSE_ANGLE;

    entryServo.servo.setPeriodHertz(50);
    entryServo.servo.attach(entryServo.pin, 500, 2400);
    entryServo.servo.write(entryAngle);
    delay(Timing::SERVO_BOOT_SETTLE_MS);
    entryServo.servo.detach();

    exitServo.servo.setPeriodHertz(50);
    exitServo.servo.attach(exitServo.pin, 500, 2400);
    exitServo.servo.write(exitAngle);
    delay(Timing::SERVO_BOOT_SETTLE_MS);
    exitServo.servo.detach();

    entryServo.currentAngle = entryServo.targetAngle = entryAngle;
    exitServo.currentAngle = exitServo.targetAngle = exitAngle;
}

void ServoGateDriver::openGate(GateType gate) {
    setAngle(gate, Config::SERVO_OPEN_ANGLE);
}

void ServoGateDriver::closeGate(GateType gate) {
    setAngle(gate, Config::SERVO_CLOSE_ANGLE);
}

void ServoGateDriver::setAngle(GateType gate, int angle) {
    ServoState &s = (gate == GATE_ENTRY) ? entryServo : exitServo;
    angle = constrain(angle, 0, 90);
    // GateFsm gọi openGate()/closeGate() ở MỌI vòng loop() khi đang OPEN/CLOSE. Lệnh trùng
    // đích (đang chạy tới đó hoặc đã đứng ở đó) phải bỏ qua; nếu làm mới mốc thời gian ở đây
    // thì updateServo() không bao giờ đủ 15ms để bước 1 độ, servo kẹt -> SERVO_TIMEOUT.
    if (s.targetAngle == angle) {
        return;
    }

    const bool reversing = s.isMoving;
    s.targetAngle = angle;
    s.isMoving = true;
    // Servo được đưa vào hàng đợi; tick() chỉ cho phép một servo chuyển động.
    if (activeGate < 0) {
        activeGate = static_cast<int8_t>(gate);
        startServo(s, millis());
    } else if (activeGate == static_cast<int8_t>(gate) && reversing) {
        // Đảo chiều thật sự khi đang chạy (vd chống kẹt IR): làm mới thời gian giữ ổn định 300ms.
        startServo(s, millis());
    }
}

// Thời gian trôi qua an toàn: mốc `since` có thể lấy từ millis() SAU mốc `now` của vòng loop().
static unsigned long elapsedMs(unsigned long now, unsigned long since) {
    return static_cast<long>(now - since) > 0 ? now - since : 0;
}

void ServoGateDriver::startServo(ServoState &s, unsigned long now) {
    if (!s.isAttached) {
        s.servo.attach(s.pin, 500, 2400);
        s.isAttached = true;
    }
    s.moveStartTime = now;
    s.lastStepTime = now;
}

void ServoGateDriver::updateServo(ServoState &s, unsigned long now) {
    if (!s.isMoving) {
        return;
    }

    // Quay đúng 1 độ mỗi bước để giảm dòng đỉnh; hạ chậm hơn nâng (Timing::SERVO_STEP_*).
    const uint32_t stepMs = (s.currentAngle > s.targetAngle)
        ? Timing::SERVO_STEP_CLOSE_MS : Timing::SERVO_STEP_OPEN_MS;
    if (elapsedMs(now, s.lastStepTime) >= stepMs) {
        s.lastStepTime = now;
        if (s.currentAngle < s.targetAngle) {
            s.currentAngle += 1;
            if (s.currentAngle > s.targetAngle) s.currentAngle = s.targetAngle;
            s.servo.write(s.currentAngle);
        } else if (s.currentAngle > s.targetAngle) {
            s.currentAngle -= 1;
            if (s.currentAngle < s.targetAngle) s.currentAngle = s.targetAngle;
            s.servo.write(s.currentAngle);
        }
    }

    // Khi đã đạt góc đích và đã ổn định tối thiểu 300ms kể từ khi bắt đầu
    if (s.currentAngle == s.targetAngle && elapsedMs(now, s.moveStartTime) >= 300) {
        s.isMoving = false;
        if (s.isAttached) {
            s.servo.detach();
            s.isAttached = false;
        }
    }
}

void ServoGateDriver::tick(unsigned long now) {
    if (activeGate < 0) {
        if (entryServo.isMoving) {
            activeGate = GATE_ENTRY;
            startServo(entryServo, now);
        } else if (exitServo.isMoving) {
            activeGate = GATE_EXIT;
            startServo(exitServo, now);
        }
    }

    if (activeGate == GATE_ENTRY) {
        updateServo(entryServo, now);
        if (!entryServo.isMoving) activeGate = -1;
    } else if (activeGate == GATE_EXIT) {
        updateServo(exitServo, now);
        if (!exitServo.isMoving) activeGate = -1;
    }
}

bool ServoGateDriver::isMoving(GateType gate) const {
    const ServoState &s = (gate == GATE_ENTRY) ? entryServo : exitServo;
    return s.isMoving;
}

int ServoGateDriver::getAngle(GateType gate) const {
    const ServoState &s = (gate == GATE_ENTRY) ? entryServo : exitServo;
    return s.currentAngle;
}

BarrierState ServoGateDriver::getBarrierState(GateType gate) const {
    const ServoState &s = (gate == GATE_ENTRY) ? entryServo : exitServo;
    if (s.isMoving) return BARRIER_MOVING;
    return (s.currentAngle >= 80) ? BARRIER_OPEN : BARRIER_CLOSED;
}
