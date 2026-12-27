#include <Arduino.h>
#include "../config.h"
#include "../build_info.h"
#include "../system_state.h"
#include "drivers/rfid.h"
#include "drivers/servo_gate.h"
#include "drivers/slots.h"
#include "drivers/lcd.h"
#include "drivers/safety.h"
#include "services/offline_storage.h"
#include "services/network_ws.h"
#include "services/watchdog.h"
#include "fsm/gate_fsm.h"

// Thời điểm định thời các chu kỳ trong loop()
static unsigned long lastSlotPoll = 0;
static unsigned long lastHeartbeat = 0;
static unsigned long lastLightStateSend = 0;
static unsigned long lastIdleScreen = 0;
static bool wasBackendConnected = false;
static bool wasServoMoving = false;
// Mốc servo dừng gần nhất: BT1/BT2 bị bỏ qua trong Timing::BUTTON_SERVO_GUARD_MS sau đó.
static unsigned long lastServoStopMs = 0;
static bool wasFireAlert = false;
// Mốc millis() sẽ khởi động lại MCU theo lệnh DEVICE_REBOOT (0 = không có lệnh).
static unsigned long rebootAtMs = 0;

// Giá trị lớn nhất trong cửa sổ 5 giây; chỉ có ý nghĩa khi chạy board thật.
static uint32_t maxSafetyGapUs = 0;
static uint32_t maxSafetyUs = 0;
static uint32_t maxNetworkUs = 0;
static uint32_t maxRfidUs = 0;
static uint32_t maxServoUs = 0;
static uint32_t maxFsmUs = 0;
static uint32_t maxNvsReadUs = 0;
static uint32_t previousSafetyAtUs = 0;
static unsigned long lastTimingReport = 0;

struct BoardButton {
    uint8_t pin;
    bool rawPressed;
    bool stablePressed;
    unsigned long changedAt;   // mốc mức đọc thô đổi lần cuối = lúc bắt đầu nhấn khi đang giữ
    bool fired;                // đã tạo sự kiện cho lần nhấn hiện tại (chỉ một sự kiện mỗi lần nhấn)
};

static BoardButton boardButtons[] = {
    {Pin::BUTTON_ENTRY, false, false, 0, false},
    {Pin::BUTTON_EXIT, false, false, 0, false},
    {Pin::BUTTON_ALARM, false, false, 0, false},
};

static void initBoardButtons() {
    for (BoardButton &button : boardButtons) {
        pinMode(button.pin, INPUT_PULLUP);
        button.rawPressed = digitalRead(button.pin) == LOW;
        button.stablePressed = button.rawPressed;
        button.changedAt = millis();
        // Nút đang bị giữ/kẹt lúc khởi động không được tính là một lần nhấn.
        button.fired = button.rawPressed;
        // Chẩn đoán phần cứng: chân đang LOW lúc khởi động (nút kẹt/chạm GND) sẽ bị bỏ qua
        // cho tới khi được nhả ra.
        Serial.printf("[BUTTON] GPIO%u khoi tao: %s\n", button.pin,
                      button.rawPressed ? "LOW (dang giu/ket -> bo qua toi khi nha)" : "HIGH (nha)");
    }
}

// Trả true đúng một lần khi nút được giữ liên tục >= Timing::BUTTON_HOLD_MS.
// allowFire=false (vd servo đang chạy): vẫn theo dõi, sự kiện được hoãn tới khi cho phép
// nếu người dùng còn giữ nút.
static bool consumeButtonPress(BoardButton &button, unsigned long now, bool allowFire = true) {
    const bool pressed = digitalRead(button.pin) == LOW;
    if (pressed != button.rawPressed) {
        button.rawPressed = pressed;
        button.changedAt = now;
    }
    if (button.rawPressed != button.stablePressed &&
        now - button.changedAt >= Timing::DEBOUNCE_BUTTON_MS) {
        button.stablePressed = button.rawPressed;
        if (!button.stablePressed) button.fired = false;
        // Mỗi lần mức đổi ổn định (sau DEBOUNCE_BUTTON_MS): đo được nút có kéo chân xuống GND không.
        Serial.printf("[BUTTON] GPIO%u: %s\n", button.pin, button.stablePressed ? "LOW (nhan)" : "HIGH (nha)");
    }
    if (button.stablePressed && !button.fired && allowFire &&
        now - button.changedAt >= Timing::BUTTON_HOLD_MS) {
        button.fired = true;
        Serial.printf("[BUTTON] GPIO%u giu %lu ms\n", button.pin, now - button.changedAt);
        return true;
    }
    return false;
}

static GateFsm &fsmFor(GateType gate) {
    return gate == GATE_ENTRY ? entryFsm : exitFsm;
}

static void trackMax(uint32_t &maximum, uint32_t elapsed) {
    if (elapsed > maximum) maximum = elapsed;
}

static void sendHeartbeatSnapshot(size_t queuedEvents) {
    networkWs.sendHeartbeat(entryFsm.getState(), exitFsm.getState(),
        safetyDriver.isFireAlert(), queuedEvents,
        rfidDriver.getReaderHealth(GATE_ENTRY), rfidDriver.getReaderHealth(GATE_EXIT));
}

// Gửi trạng thái IR từng cổng, độc lập với thời điểm máy trạng thái đổi pha.
static void sendPassSensorGateState(GateType gate) {
    networkWs.sendGateState(
        gate,
        gateStateToString(fsmFor(gate).getState()),
        servoGateDriver.getBarrierState(gate),
        servoGateDriver.getAngle(gate),
        safetyDriver.getReportedPassBlocked(gate)
    );
}

static void handleManualButton(GateType gate) {
    GateFsm &fsm = fsmFor(gate);
    const GateFsmState state = fsm.getState();
    const bool accepted = (state == GATE_IDLE || state == GATE_WAIT_RFID) &&
                          fsm.handleGateCommand("OPEN");
    Serial.printf("[BUTTON] %s OPEN accepted=%u\n", gateName(gate), accepted ? 1U : 0U);
    if (accepted) {
        lcdDriver.showLines("MO CONG BANG TAY", gate == GATE_ENTRY ? "CONG VAO" : "CONG RA");
        networkWs.sendManualOpen(gate);
    }
}

// Callbacks từ NetworkWs (chạy trong loop()) chuyển tiếp về FSM và Safety
void onVerifyResultReceived(const VerifyResultMsg &msg) {
    Serial.printf("[VERIFY] tx=%s allow=%u code=%s action=%s\n",
                  msg.transactionId.c_str(), msg.allow ? 1U : 0U,
                  msg.code.c_str(), msg.action.c_str());
    if (msg.transactionId.startsWith("EN-")) {
        entryFsm.handleVerifyResult(msg);
    } else if (msg.transactionId.startsWith("EX-")) {
        exitFsm.handleVerifyResult(msg);
    }
}

void onReviewPendingReceived(const String &txId, uint32_t timeoutS) {
    if (txId.startsWith("EN-")) {
        entryFsm.handleReviewPending(txId, timeoutS);
    } else if (txId.startsWith("EX-")) {
        exitFsm.handleReviewPending(txId, timeoutS);
    }
}

void onGateCmdReceived(const GateCmdMsg &cmd) {
    const bool accepted = fsmFor(cmd.gate).handleGateCommand(cmd.command);
    networkWs.sendAck(
        cmd.cmdId,
        accepted,
        accepted ? "GATE_CMD_ACCEPTED" : "PASS_SENSOR_BLOCKED_OR_INVALID"
    );
}

void onFireResetReceived() {
    safetyDriver.resetFireAlert();
    // Không dùng lệnh CLOSE (bị từ chối khi IR bị che -> barrier mở mãi): FSM chuyển CLOSE,
    // trạng thái này tự mở lại/chờ khi IR chống kẹt bị che và đóng khi thoáng.
    const unsigned long now = millis();
    entryFsm.recoverAfterFire(now);
    exitFsm.recoverAfterFire(now);
    wasFireAlert = false;
    networkWs.sendFireAlert(false);
    lcdDriver.clear();
}

static const char *lightModeName() {
    return safetyDriver.isLightAuto() ? "AUTO" : "MANUAL";
}

// LIGHT_CMD: bật/tắt tay đèn bãi xe (ON/OFF) hoặc về chế độ tự động theo LDR (AUTO).
// Báo cháy đang chốt luôn bật đèn (AGENTS.md 4.1) nên từ chối mọi lệnh đèn.
const char *onLightCmdReceived(const String &mode) {
    if (safetyDriver.isFireAlert()) return "FIRE_ACTIVE";
    if (mode == "ON") {
        safetyDriver.setLightManual(true);
    } else if (mode == "OFF") {
        safetyDriver.setLightManual(false);
    } else {
        safetyDriver.setLightAuto();
    }
    // Báo ngay trạng thái mới để Dashboard cập nhật, không chờ chu kỳ gửi định kỳ.
    networkWs.sendLightState(safetyDriver.isLightOn(), safetyDriver.getLdrValue(), lightModeName());
    return nullptr;
}

// DEVICE_REBOOT: chỉ khởi động lại khi an toàn. Báo cháy đang chốt sẽ mất nếu reset
// (AGENTS.md 4.1), cổng đang xử lý xe sẽ mất giao dịch -> từ chối.
const char *onDeviceRebootRequested() {
    if (safetyDriver.isFireAlert()) return "FIRE_ACTIVE";
    if (!entryFsm.isIdle() || !exitFsm.isIdle()) return "GATE_BUSY";
    rebootAtMs = millis() + Timing::DEVICE_REBOOT_DELAY_MS;
    if (rebootAtMs == 0) rebootAtMs = 1;
    lcdDriver.showLines("KHOI DONG LAI", "VUI LONG CHO...");
    return nullptr;
}

void setup() {
    Serial.begin(115200);
    Serial.printf("[BUILD] %s; PlatformIO esp32s3 N16R8 QIO/OPI\n", SMART_PARKING_BUILD_ID);
    Serial.printf("[BOOT] reset_reason=%s\n", resetReasonName());

    // Khởi tạo phần cứng cơ bản (tổng delay() trong setup < 2s theo AGENTS.md 3.1)
    lcdDriver.init();
    safetyDriver.init();
    initBoardButtons();
    servoGateDriver.init(safetyDriver.isPassBlocked(GATE_ENTRY), safetyDriver.isPassBlocked(GATE_EXIT));
    slotsDriver.init();
    rfidDriver.init();

    // Khởi tạo bộ nhớ NVS và Whitelist offline
    offlineStorage.init();

    // Khởi tạo FSM 2 cổng
    entryFsm.init();
    exitFsm.init();

    // Đăng ký Callback mạng WebSocket
    networkWs.onVerifyResult(onVerifyResultReceived);
    networkWs.onReviewPending(onReviewPendingReceived);
    networkWs.onGateCmd(onGateCmdReceived);
    networkWs.onFireReset(onFireResetReceived);
    networkWs.onDeviceReboot(onDeviceRebootRequested);
    networkWs.onLightCmd(onLightCmdReceived);

    // Cấu hình Wi-Fi và WebSocket Client (chưa kết nối)
    networkWs.init();

    // Khởi tạo Task Watchdog bảo vệ treo vi điều khiển (5 giây)
    initWatchdog();

    // Task mạng trên core 0 tự đăng ký watchdog của chính nó
    networkWs.startTask();
}

void loop() {
    unsigned long now = millis();
    uint32_t startUs = micros();

    // Kiểm tra an toàn đầu mỗi lượt. Mạng chạy task riêng nên không còn chặn đoạn này.
    if (previousSafetyAtUs != 0) trackMax(maxSafetyGapUs, startUs - previousSafetyAtUs);
    previousSafetyAtUs = startUs;
    safetyDriver.tick(now);
    trackMax(maxSafetyUs, micros() - startUs);

    // Xử lý báo động trước nút mở cổng; mỗi lần nhấn chỉ tạo một sự kiện.
    const bool alarmPressed = consumeButtonPress(boardButtons[2], now);
    // Servo chạy gây nhiễu trên dây nút: BT1/BT2 chỉ tác động khi cả hai servo đã đứng yên đủ lâu.
    const bool servoQuiet =
        !servoGateDriver.isMoving(GATE_ENTRY) && !servoGateDriver.isMoving(GATE_EXIT) &&
        now - lastServoStopMs >= Timing::BUTTON_SERVO_GUARD_MS;
    const bool entryPressed = consumeButtonPress(boardButtons[0], now, servoQuiet);
    const bool exitPressed = consumeButtonPress(boardButtons[1], now, servoQuiet);
    if (alarmPressed) {
        safetyDriver.triggerFireAlert();
        Serial.println("[BUTTON] BT3 FIRE_ALERT");
    }
    if (!safetyDriver.isFireAlert()) {
        if (entryPressed) handleManualButton(GATE_ENTRY);
        if (exitPressed) handleManualButton(GATE_EXIT);
    }

    if (safetyDriver.consumePassStateChange(GATE_ENTRY)) sendPassSensorGateState(GATE_ENTRY);
    if (safetyDriver.consumePassStateChange(GATE_EXIT)) sendPassSensorGateState(GATE_EXIT);
    if (safetyDriver.consumeFireTriggered()) networkWs.sendFireAlert(true);
    const bool fireNow = safetyDriver.isFireAlert();
    if (fireNow) lcdDriver.showFireAlert();
    if (fireNow && !wasFireAlert) {
        // Thẻ quét ngay trước/trong lúc báo cháy không được xử lý sau khi hủy báo cháy.
        rfidDriver.clearPending(GATE_ENTRY);
        rfidDriver.clearPending(GATE_EXIT);
    }
    wasFireAlert = fireNow;

    // 1. Xử lý bản tin Backend đã nhận (task mạng xếp hàng), gửi lại bản tin chờ ACK
    startUs = micros();
    networkWs.loop();
    trackMax(maxNetworkUs, micros() - startUs);
    const bool backendConnected = networkWs.isConnected();
    if (backendConnected && !wasBackendConnected) {
        networkWs.sendSlotUpdate(slotsDriver.getState());
        networkWs.sendLightState(
            safetyDriver.isLightOn(), safetyDriver.getLdrValue(), lightModeName()
        );
        if (safetyDriver.isFireAlert()) networkWs.sendFireAlert(true);
        // Đồng bộ trạng thái hai IR khi nối lại, kể cả khi FSM không đổi trạng thái.
        safetyDriver.consumePassStateChange(GATE_ENTRY);
        safetyDriver.consumePassStateChange(GATE_EXIT);
        sendPassSensorGateState(GATE_ENTRY);
        sendPassSensorGateState(GATE_EXIT);
        uint32_t nvsStartUs = micros();
        size_t queued = offlineStorage.getOfflineEventCount();
        trackMax(maxNvsReadUs, micros() - nvsStartUs);
        sendHeartbeatSnapshot(queued);
    }
    wasBackendConnected = backendConnected;

    // DEVICE_REBOOT đã chấp nhận: báo cháy xuất hiện trong lúc chờ thì hủy (giữ chốt báo cháy).
    if (rebootAtMs != 0) {
        if (safetyDriver.isFireAlert()) {
            rebootAtMs = 0;
            Serial.println("[SYS] Huy khoi dong lai vi dang bao chay");
        } else if (static_cast<long>(now - rebootAtMs) >= 0) {
            Serial.println("[SYS] Khoi dong lai MCU theo lenh Dashboard");
            Serial.flush();
            ESP.restart();
        }
    }

    // Task mạng không đăng ký TWDT (WiFiClient có thể chặn ~10s khi Wi-Fi mất gói): loop() giám sát thay.
    if (!networkWs.isTaskHealthy(now)) {
        Serial.println("[NET] Task mang khong tien trien qua lau -> khoi dong lai MCU");
        Serial.flush();
        ESP.restart();
    }

    // 2. Cho hai FSM kiểm tra FIRE/IR trực tiếp và hủy lệnh đóng
    // trước khi servo tick() có thể phát xung hạ cần trong lượt này.
    startUs = micros();
    entryFsm.tick(now);
    exitFsm.tick(now);
    trackMax(maxFsmUs, micros() - startUs);

    // 3. Cập nhật chuyển động Servo Barrier (chống sụt áp, non-blocking)
    startUs = micros();
    servoGateDriver.tick(now);
    trackMax(maxServoUs, micros() - startUs);
    // Servo vừa dừng: kiểm tra ngay hai RC522 vì sụt áp ray 3V3 có thể làm chúng reset.
    const bool servoMoving = servoGateDriver.isMoving(GATE_ENTRY) || servoGateDriver.isMoving(GATE_EXIT);
    if (wasServoMoving && !servoMoving) {
        rfidDriver.requestHealthCheck();
        lastServoStopMs = millis();
    }
    wasServoMoving = servoMoving;

    // 4. RFID quét độc lập với toàn bộ cảm biến IR; tạm dừng khi báo cháy.
    startUs = micros();
    rfidDriver.tick(
        now,
        !fireNow && entryFsm.getState() == GATE_WAIT_RFID,
        !fireNow && exitFsm.getState() == GATE_WAIT_RFID
    );
    trackMax(maxRfidUs, micros() - startUs);

    // 5. Quét 4 cảm biến ô đỗ (debounce 150ms bằng millis)
    if (now - lastSlotPoll >= Timing::SLOT_POLL_MS) {
        lastSlotPoll = now;
        if (slotsDriver.tick(now)) {
            // Có vị trí thay đổi trạng thái đỗ -> Gửi ngay SLOT_UPDATE
            networkWs.sendSlotUpdate(slotsDriver.getState());
        }
    }

    // 6. Màn hình chờ chung khi cả hai cổng rảnh (LcdDriver chỉ ghi I2C khi nội dung đổi).
    if (!fireNow && now - lastIdleScreen >= Timing::LCD_IDLE_REFRESH_MS) {
        lastIdleScreen = now;
        if (entryFsm.isIdle() && exitFsm.isIdle()) {
            lcdDriver.showIdle(slotsDriver.getState().availableCount, backendConnected);
        }
    }

    // 7. Cập nhật đèn định kỳ
    if (now - lastLightStateSend >= Timing::LIGHT_STATE_SEND_MS) {
        lastLightStateSend = now;
        networkWs.sendLightState(
            safetyDriver.isLightOn(),
            safetyDriver.getLdrValue(),
            lightModeName()
        );
    }

    // 8. Gửi HEARTBEAT định kỳ 5 giây tới Backend
    if (now - lastHeartbeat >= Timing::HEARTBEAT_MS) {
        lastHeartbeat = now;
        uint32_t nvsStartUs = micros();
        size_t queued = offlineStorage.getOfflineEventCount();
        trackMax(maxNvsReadUs, micros() - nvsStartUs);
        sendHeartbeatSnapshot(queued);
    }

    if (now - lastTimingReport >= 5000UL) {
        lastTimingReport = now;
        Serial.printf("[TIMING] max_safety_gap_us=%lu safety_us=%lu ws_us=%lu rfid_us=%lu servo_us=%lu fsm_including_lcd_us=%lu nvs_count_us=%lu\n",
            (unsigned long)maxSafetyGapUs, (unsigned long)maxSafetyUs,
            (unsigned long)maxNetworkUs, (unsigned long)maxRfidUs,
            (unsigned long)maxServoUs, (unsigned long)maxFsmUs,
            (unsigned long)maxNvsReadUs);
        maxSafetyGapUs = maxSafetyUs = maxNetworkUs = maxRfidUs = maxServoUs = maxFsmUs = maxNvsReadUs = 0;
    }

    // 9. Reset nạp lại Watchdog Timer
    feedWatchdog();
}
