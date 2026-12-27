#include "gate_fsm.h"
#include "../drivers/rfid.h"
#include "../drivers/servo_gate.h"
#include "../drivers/slots.h"
#include "../drivers/lcd.h"
#include "../drivers/safety.h"
#include "../services/offline_storage.h"

GateFsm entryFsm(GATE_ENTRY);
GateFsm exitFsm(GATE_EXIT);

// Thời gian trôi qua an toàn. loop() lấy `now` ở ĐẦU vòng, nhưng callback mạng (VERIFY_RESULT,
// REVIEW_PENDING, GATE_CMD) chạy sau đó trong cùng vòng và đặt mốc bằng millis() > now.
// Phép trừ không dấu now - since khi đó tràn thành ~4 tỷ: OPEN báo SERVO_TIMEOUT ngay lập tức,
// không bao giờ tới WAIT_PASS nên không gửi PASSED/NO_VEHICLE. Mốc ở "tương lai" coi như 0.
static unsigned long elapsedSince(unsigned long now, unsigned long since) {
    return static_cast<long>(now - since) > 0 ? now - since : 0;
}

// Mốc muộn hơn trong hai mốc millis() (an toàn khi tràn số).
static unsigned long laterOf(unsigned long a, unsigned long b) {
    return static_cast<long>(a - b) > 0 ? a : b;
}

// Nội dung LCD khi Backend không gửi kèm dòng hiển thị: ASCII không dấu, <= 16 ký tự.
static String denyText(const String &code) {
    if (code == "PLATE_MISMATCH") return "SAI BIEN SO";
    if (code == "CARD_DISABLED") return "THE BI KHOA";
    if (code == "LOT_FULL") return "BAI XE DA DAY";
    if (code == "SERVER_BUSY") return "HE THONG BAN";
    if (code == "AI_ERROR") return "LOI NHAN DIEN";
    if (code == "ALREADY_INSIDE") return "XE DA TRONG BAI";
    if (code == "NO_SESSION") return "KHONG CO PHIEN";
    if (code == "TIME_UNCERTAIN") return "CAN DOI SOAT";
    if (code == "REVIEW_REJECTED") return "NV TU CHOI";
    if (code == "REVIEW_TIMEOUT") return "HET GIO DUYET";
    return code.length() > 0 ? code : String("TU CHOI");
}

GateFsm::GateFsm(GateType gateType)
    : gate(gateType),
      state(GATE_IDLE),
      lastReportedState(GATE_IDLE),
      stateStartTime(0),
      stateTimeoutMs(0),
      reviewPending(false),
      txAction(""),
      vehicleTriggeredPass(false),
      passRawBlockedSince(0),
      passClearSince(0),
      blockedAlertSent(false),
      passCommitted(false),
      openCycleActive(false),
      vehiclePassed(false),
      holdClearSince(0),
      offlineAuthorized(false),
      offlineReservation(false),
      offlineEntering(true) {
    currentTx.active = false;
    currentTx.gate = gateType;
    currentTx.startTime = 0;
}

void GateFsm::init() {
    if (offlineReservation) offlineStorage.releaseOfflineSlot();
    offlineReservation = false;
    offlineAuthorized = false;
    state = GATE_IDLE;
    lastReportedState = GATE_IDLE;
    reviewPending = false;
    stateStartTime = millis();
    currentTx.active = false;
    txAction = "";
    vehicleTriggeredPass = false;
    passCommitted = false;
    openCycleActive = false;
    vehiclePassed = false;
    holdClearSince = 0;
    resetPassTracking();
}

GateFsmState GateFsm::getState() const {
    return state;
}

GateType GateFsm::getGate() const {
    return gate;
}

bool GateFsm::isIdle() const {
    return (state == GATE_IDLE || state == GATE_WAIT_RFID) &&
           !servoGateDriver.isMoving(gate) &&
           servoGateDriver.getAngle(gate) == Config::SERVO_CLOSE_ANGLE;
}

String GateFsm::gateLabel() const {
    return gate == GATE_ENTRY ? "VAO" : "RA";
}

void GateFsm::showLcd(const String &line1, const String &line2) {
    lcdDriver.showLines(line1, line2);
}

void GateFsm::resetPassTracking() {
    passRawBlockedSince = 0;
    passClearSince = 0;
    blockedAlertSent = false;
}

void GateFsm::changeState(GateFsmState newState, unsigned long now) {
    if (state != newState) reviewPending = false;
    // Mọi đường nâng cần (xác thực, offline, lệnh tay, sự cố servo) đều đi qua OPEN.
    if (newState == GATE_OPEN) openCycleActive = true;
    state = newState;
    stateStartTime = now;

    // IDLE chỉ tồn tại một vòng loop() trước khi chuyển WAIT_RFID: không báo.
    // WAIT_RFID tự tái vũ trang mỗi 10s (bảng timeout AGENTS.md): không báo lặp lại.
    if (newState == GATE_IDLE) return;
    if (newState == GATE_WAIT_RFID && lastReportedState == GATE_WAIT_RFID) return;
    lastReportedState = newState;
    networkWs.sendGateState(
        gate,
        gateStateToString(state),
        servoGateDriver.getBarrierState(gate),
        servoGateDriver.getAngle(gate),
        safetyDriver.isPassBlocked(gate)
    );
}

void GateFsm::abandonTransaction() {
    if (currentTx.active) networkWs.cancelPendingRfid(currentTx.transactionId);
    currentTx.active = false;
    txAction = "";
    if (offlineReservation) {
        offlineStorage.releaseOfflineSlot();
        offlineReservation = false;
    }
    offlineAuthorized = false;
    vehicleTriggeredPass = false;
    passCommitted = false;
    vehiclePassed = false;
    reviewPending = false;
}

void GateFsm::finishCycle(unsigned long now) {
    // Dự phòng: xe đã qua nhưng chưa chốt (vd lệnh CLOSE từ Dashboard trước khi IR thoáng đủ lâu).
    if (vehicleTriggeredPass && currentTx.active && !passCommitted) commitPassed(now);
    if (offlineReservation) {
        offlineStorage.releaseOfflineSlot();
        offlineReservation = false;
    }
    offlineAuthorized = false;
    currentTx.active = false;
    txAction = "";
    vehicleTriggeredPass = false;
    passCommitted = false;
    vehiclePassed = false;
    openCycleActive = false;
    resetPassTracking();
}

void GateFsm::commitPassed(unsigned long now) {
    // Xe đã qua barrier của một giao dịch hợp lệ.
    if (!offlineAuthorized && networkWs.isConnected()) {
        networkWs.sendPassEvent(currentTx.transactionId, gate, "PASSED");
    } else {
        const bool stored = offlineStorage.pushOfflineEvent(
            gate, currentTx.uid, "PASSED", now, currentTx.transactionId
        );
        if (!stored) Serial.printf("[OFFLINE] Khong the luu su kien %s\n", gateName(gate));
        offlineReservation = false; // Chỗ đặt trước đã được dùng bởi pushOfflineEvent
    }
    // Cập nhật trạng thái trong/ngoài bãi cục bộ cho chế độ offline (Backend sẽ đồng bộ lại).
    if (offlineAuthorized) {
        offlineStorage.setInside(currentTx.uid, offlineEntering);
    } else if (txAction == "CHECK_IN" || txAction == "CHECK_OUT") {
        offlineStorage.setInside(currentTx.uid, txAction == "CHECK_IN");
    }
}

void GateFsm::trackPassSensor(unsigned long now) {
    // IR nằm TRƯỚC barrier (đầu đọc RFID -> IR -> barrier): xe đứng quét thẻ thường đã che IR
    // từ trước khi cần nâng. Vì vậy IR được theo dõi ngay từ khi bắt đầu nâng (mọi góc), còn mốc
    // "xe đã đi hết IR" chỉ được tính khi cần đã đủ cao để xe lọt qua.
    if (safetyDriver.isPassBlocked(gate)) {
        passClearSince = 0;
        if (passRawBlockedSince == 0) passRawBlockedSince = now;
        const unsigned long blockedFor = elapsedSince(now, passRawBlockedSince);
        // Lọc nhiễu: phải che liên tục mới tính là có xe trước barrier.
        if (!vehicleTriggeredPass && blockedFor >= Timing::PASS_CONFIRM_BLOCKED_MS) {
            vehicleTriggeredPass = true;
        }
        // Cảnh báo xe chắn chỉ đếm từ khi barrier đã mở hết (WAIT_PASS), không tính thời gian
        // xe đứng chờ xác thực/nâng cần.
        const unsigned long alarmFor = state == GATE_WAIT_PASS
            ? elapsedSince(now, laterOf(passRawBlockedSince, stateStartTime)) : 0;
        if (!blockedAlertSent && alarmFor >= Timing::TIMEOUT_WAIT_PASS_BLOCKED_MS) {
            // Xe đứng chắn cảm biến liên tục quá 20s: cảnh báo, KHÔNG đóng.
            safetyDriver.setBuzzerMode(BUZZER_ERROR_BEEP);
            showLcd("CANH BAO!", "XE CHAN CONG " + gateLabel());
            if (currentTx.active) {
                networkWs.sendPassEvent(currentTx.transactionId, gate, "BLOCKED");
            }
            blockedAlertSent = true;
        }
    } else {
        passRawBlockedSince = 0;
        // Xe rời IR khi cần còn thấp thì vẫn đang ở giữa IR và barrier: chưa tính là đã qua,
        // mốc thoáng bắt đầu khi cần đạt PASS_TRACK_MIN_ANGLE (lượt sau gọi lại hàm này).
        if (vehicleTriggeredPass && passClearSince == 0 &&
            servoGateDriver.getAngle(gate) >= Config::PASS_TRACK_MIN_ANGLE) {
            passClearSince = now;
        }
    }
}

void GateFsm::handleVerifyResult(const VerifyResultMsg &msg) {
    if (state != GATE_WAIT_VERIFY || !currentTx.active) {
        Serial.printf("[VERIFY] %s ignored state=%s active=%u\n",
                      gateName(gate), gateStateToString(state), currentTx.active ? 1U : 0U);
        return;
    }
    if (msg.transactionId != currentTx.transactionId) {
        Serial.printf("[VERIFY] %s ignored transaction mismatch\n", gateName(gate));
        return;
    }

    if (msg.allow) {
        txAction = msg.action;
        safetyDriver.setBuzzerMode(BUZZER_SINGLE_BEEP);
        const String fallback1 = txAction == "CHECK_OUT" ? "TAM BIET!" : "XIN MOI VAO";
        showLcd(msg.lcdLine1.length() > 0 ? msg.lcdLine1 : fallback1,
                msg.lcdLine2.length() > 0 ? msg.lcdLine2 : msg.plate);
        Serial.printf("[GATE] %s authorized tx=%s action=%s; opening\n",
                      gateName(gate), currentTx.transactionId.c_str(), txAction.c_str());
        changeState(GATE_OPEN, millis());
    } else {
        safetyDriver.setBuzzerMode(BUZZER_ERROR_BEEP);
        const bool mismatch = msg.code == "PLATE_MISMATCH";
        if (msg.lcdLine1.length() > 0) {
            showLcd(msg.lcdLine1, msg.lcdLine2.length() > 0 ? msg.lcdLine2 : denyText(msg.code));
        } else {
            showLcd(mismatch ? "CANH BAO!" : "TU CHOI (" + gateLabel() + ")", denyText(msg.code));
        }
        changeState(mismatch ? GATE_MISMATCH : GATE_ERROR, millis());
    }
}

void GateFsm::handleReviewPending(const String &txId, uint32_t timeoutS) {
    (void)timeoutS; // Firmware luôn dùng mốc 60s của AGENTS.md, không gia hạn theo Backend.
    if (state != GATE_WAIT_VERIFY || !currentTx.active) return;
    if (txId != currentTx.transactionId) return;
    // Bản tin gửi lại cùng transaction không được gia hạn vô hạn.
    if (reviewPending) return;

    stateTimeoutMs = Timing::TIMEOUT_REVIEW_PENDING_MS;
    reviewPending = true;
    stateStartTime = millis();
    showLcd("DANG CHO DUYET", "VUI LONG CHO...");
}

bool GateFsm::handleGateCommand(const String &cmd) {
    if (cmd == "OPEN") {
        // Mở tay khi chưa có quyết định hợp lệ: bỏ giao dịch để không gửi PASSED cho lượt
        // bị từ chối/hết hạn. Lượt đang được phép (OPEN/WAIT_PASS/CLOSE) giữ nguyên giao dịch.
        const bool authorizedInProgress =
            currentTx.active && (state == GATE_OPEN || state == GATE_WAIT_PASS || state == GATE_CLOSE);
        if (!authorizedInProgress) {
            abandonTransaction();
            // IR được theo dõi từ lúc nâng cần: xóa mốc che/thoáng còn sót của lượt trước.
            resetPassTracking();
        }
        // Mở tay là chờ một xe mới đi qua: IR bị che lúc đóng sẽ mở lại thay vì giữ cần.
        vehiclePassed = false;
        servoGateDriver.openGate(gate);
        changeState(GATE_OPEN, millis());
        return true;
    }
    if (cmd == "CLOSE") {
        if (safetyDriver.isFireAlert()) return false;
        if (safetyDriver.isPassBlocked(gate)) return false; // AGENTS.md 4.2: không đóng khi IR bị che
        if (state == GATE_WAIT_PASS && currentTx.active && !vehicleTriggeredPass) {
            networkWs.sendPassEvent(currentTx.transactionId, gate, "NO_VEHICLE");
        }
        if (state == GATE_WAIT_VERIFY || state == GATE_ERROR || state == GATE_MISMATCH ||
            (state == GATE_WAIT_PASS && !vehicleTriggeredPass)) {
            abandonTransaction();
        }
        servoGateDriver.closeGate(gate);
        changeState(GATE_CLOSE, millis());
        return true;
    }
    return false;
}

void GateFsm::recoverAfterFire(unsigned long now) {
    if (currentTx.active) {
        Serial.printf("[FIRE] %s bo giao dich dang do tx=%s sau bao chay\n",
                      gateName(gate), currentTx.transactionId.c_str());
    }
    abandonTransaction();
    resetPassTracking();
    // Không còn lượt xe được phép nào: nếu IR đang bị che, CLOSE giữ cần và cho quét thẻ.
    openCycleActive = false;
    rfidDriver.clearPending(gate);
    changeState(GATE_CLOSE, now);
}

void GateFsm::tick(unsigned long now) {
    // 1. Báo cháy ghi đè mọi trạng thái: giữ barrier mở cho tới FIRE_RESET.
    if (safetyDriver.isFireAlert()) {
        servoGateDriver.openGate(gate);
        return;
    }

    switch (state) {
        case GATE_IDLE: {
            stateTimeoutMs = Timing::TIMEOUT_WAIT_RFID_MS;
            changeState(GATE_WAIT_RFID, now);
            break;
        }

        case GATE_WAIT_RFID: {
            // Cổng rảnh mà barrier chưa hạ hết (dừng giữa chừng vì xe kế tiếp che IR, sau báo cháy,
            // khởi động khi IR bị che): giữ nguyên cần và VẪN cho quét thẻ khi IR bị che; IR thoáng
            // liên tục CLOSE_HOLD_AFTER_PASS_MS thì hạ qua CLOSE. Chờ thêm vì IR nằm trước barrier,
            // không thấy xe có thể đã tiến vào dưới cần.
            if (!servoGateDriver.isMoving(gate) &&
                servoGateDriver.getAngle(gate) > Config::SERVO_CLOSE_ANGLE) {
                if (safetyDriver.isPassBlocked(gate)) {
                    holdClearSince = 0;
                } else {
                    if (holdClearSince == 0) holdClearSince = now;
                    if (elapsedSince(now, holdClearSince) >= Timing::CLOSE_HOLD_AFTER_PASS_MS) {
                        holdClearSince = 0;
                        changeState(GATE_CLOSE, now);
                        break;
                    }
                }
            } else {
                holdClearSince = 0;
            }
            if (elapsedSince(now, stateStartTime) >= stateTimeoutMs) {
                changeState(GATE_IDLE, now);
                break;
            }

            String uid = "";
            if (!rfidDriver.scanCard(gate, uid)) break;

            currentTx.active = true;
            currentTx.gate = gate;
            currentTx.uid = uid;
            currentTx.startTime = now;
            currentTx.transactionId = networkWs.generateTransactionId(gate);
            txAction = "";
            vehicleTriggeredPass = false; // Không dùng lại cờ xe qua của lượt trước.
            passCommitted = false;
            resetPassTracking();

            if (networkWs.isConnected()) {
                offlineAuthorized = false;
                if (!networkWs.sendRfidEvent(currentTx.transactionId, gate, uid)) {
                    safetyDriver.setBuzzerMode(BUZZER_ERROR_BEEP);
                    showLcd("LOI KET NOI", "GUI RFID LOI");
                    changeState(GATE_ERROR, now);
                    break;
                }
                showLcd("DANG XAC THUC..", gateLabel() + ":" + uid);
                stateTimeoutMs = Timing::TIMEOUT_WAIT_VERIFY_MS;
                changeState(GATE_WAIT_VERIFY, now);
                break;
            }

            // Chế độ OFFLINE (Local Fallback, AGENTS.md 4.3): chỉ thẻ trong whitelist NVS.
            // Phương án B: thẻ đang trong bãi -> lượt ra; ngược lại -> lượt vào (cần còn chỗ).
            const bool whitelisted = offlineStorage.isWhitelisted(uid);
            const bool entering = !offlineStorage.isInside(uid);
            const bool slotOk = !entering || slotsDriver.getState().availableCount > 0;
            if (whitelisted && slotOk && offlineStorage.reserveOfflineSlot()) {
                offlineAuthorized = true;
                offlineReservation = true;
                offlineEntering = entering;
                safetyDriver.setBuzzerMode(BUZZER_SINGLE_BEEP);
                showLcd("OFFLINE: HOP LE", entering ? "XIN MOI VAO" : "XIN MOI RA");
                changeState(GATE_OPEN, now);
            } else {
                safetyDriver.setBuzzerMode(BUZZER_ERROR_BEEP);
                showLcd("OFFLINE:TU CHOI",
                        !whitelisted ? "THE KHONG HOP LE" : (!slotOk ? "BAI XE DA DAY" : "HANG DOI DAY"));
                changeState(GATE_ERROR, now);
            }
            break;
        }

        case GATE_WAIT_VERIFY: {
            // Chờ VERIFY_RESULT từ Backend + AI, quá hạn thì báo lỗi riêng cho chờ duyệt/chờ xác thực.
            if (elapsedSince(now, stateStartTime) >= stateTimeoutMs) {
                safetyDriver.setBuzzerMode(BUZZER_ERROR_BEEP);
                const bool review = reviewPending;
                showLcd("HET THOI GIAN", review ? "CHUA DUOC DUYET" : "KHONG PHAN HOI");
                Serial.printf("[GATE] %s %s tx=%s\n", gateName(gate),
                              review ? "REVIEW_TIMEOUT" : "VERIFY_TIMEOUT",
                              currentTx.transactionId.c_str());
                abandonTransaction();
                changeState(GATE_ERROR, now);
            }
            break;
        }

        case GATE_OPEN: {
            servoGateDriver.openGate(gate);
            // IR trước barrier: xe đang chờ ở IR từ lúc quét thẻ và thường lăn bánh khi cần đang
            // nâng. Theo dõi IR ngay từ góc 0 để không bỏ sót xe (trước đây chờ tới 45° nên xe
            // rời IR sớm bị tính NO_VEHICLE).
            trackPassSensor(now);
            if (!servoGateDriver.isMoving(gate) &&
                servoGateDriver.getAngle(gate) == Config::SERVO_OPEN_ANGLE) {
                // Giữ nguyên trạng thái IR đã theo dõi trong lúc nâng (không reset).
                changeState(GATE_WAIT_PASS, now);
            } else if (elapsedSince(now, stateStartTime) >= Timing::TIMEOUT_SERVO_OPEN_MS) {
                Serial.printf("[GATE] %s SERVO_TIMEOUT\n", gateName(gate));
                showLcd("LOI SERVO " + gateLabel(), "SERVO_TIMEOUT");
                changeState(GATE_ERROR, now);
            }
            break;
        }

        case GATE_WAIT_PASS: {
            trackPassSensor(now);
            const bool cleared = vehicleTriggeredPass && passClearSince != 0;
            const unsigned long clearFor = cleared ? elapsedSince(now, passClearSince) : 0;
            // Xe của lượt mở này đã đi hết IR (kể cả lượt mở tay không có giao dịch).
            if (cleared && clearFor >= Timing::PASS_CONFIRM_CLEAR_MS) vehiclePassed = true;

            // Xe đã che rồi thoáng liên tục PASS_CONFIRM_CLEAR_MS -> đã đi hết qua barrier:
            // chốt phiên NGAY (Dashboard đổi trạng thái), không chờ barrier hạ xong.
            if (cleared && !passCommitted && currentTx.active &&
                clearFor >= Timing::PASS_CONFIRM_CLEAR_MS) {
                commitPassed(now);
                passCommitted = true;
                Serial.printf("[GATE] %s PASSED tx=%s (xe da qua IR)\n",
                              gateName(gate), currentTx.transactionId.c_str());
            }
            // Xe của lượt này đã đi hết mà IR lại bị che liên tục: đó là xe kế tiếp tiến tới đầu
            // đọc. CLOSE sẽ giữ cần tại chỗ và cho xe đó quét thẻ thay vì giữ lượt cũ mở mãi.
            if (vehiclePassed && passRawBlockedSince != 0 &&
                elapsedSince(now, passRawBlockedSince) >= Timing::PASS_CONFIRM_BLOCKED_MS) {
                changeState(GATE_CLOSE, now);
                break;
            }
            // Giữ mở thêm CLOSE_HOLD_AFTER_PASS_MS rồi hạ; IR bị che lại thì tính lại từ đầu.
            if (cleared && clearFor >= Timing::PASS_CONFIRM_CLEAR_MS + Timing::CLOSE_HOLD_AFTER_PASS_MS) {
                changeState(GATE_CLOSE, now);
                break;
            }

            // Mở cổng nhưng quá 12s chưa từng thấy xe đi qua
            if (!vehicleTriggeredPass && (elapsedSince(now, stateStartTime) >= Timing::TIMEOUT_WAIT_PASS_NO_CAR_MS)) {
                if (currentTx.active) {
                    networkWs.sendPassEvent(currentTx.transactionId, gate, "NO_VEHICLE");
                }
                changeState(GATE_CLOSE, now);
            }
            break;
        }

        case GATE_CLOSE: {
            // QUY TẮC AN TOÀN 4.2 (IR nằm trước barrier): đang hạ hoặc chuẩn bị hạ mà IR bị che
            // thì KHÔNG hạ tiếp.
            if (safetyDriver.isPassBlocked(gate)) {
                if (openCycleActive && !vehiclePassed) {
                    // Xe được mở cổng chưa đi qua (vd hết 12s, lệnh CLOSE): mở lại ngay.
                    servoGateDriver.openGate(gate);
                    passRawBlockedSince = now;
                    passClearSince = 0;
                    changeState(GATE_WAIT_PASS, now);
                    break;
                }
                if (servoGateDriver.isMoving(gate) ||
                    servoGateDriver.getAngle(gate) > Config::SERVO_CLOSE_ANGLE) {
                    // Xe của lượt này đã qua (hoặc không có lượt nào): IR bị che bởi xe kế tiếp.
                    // Dừng cần tại góc hiện tại, KHÔNG mở lại để xe sau không đi kèm, kết thúc lượt
                    // cũ và cho xe sau quét thẻ; WAIT_RFID hạ tiếp khi IR thoáng.
                    servoGateDriver.setAngle(gate, servoGateDriver.getAngle(gate));
                    Serial.printf("[GATE] %s IR bi che khi dang ha: dung can o %d do, cho quet the\n",
                                  gateName(gate), servoGateDriver.getAngle(gate));
                    finishCycle(now);
                    showLcd("XE TIEP THEO", "MOI QUET THE");
                    changeState(GATE_IDLE, now);
                    break;
                }
                // Cần đã hạ hết: không còn gì để dừng, kết thúc lượt như bình thường.
            }

            servoGateDriver.closeGate(gate);

            // Khi servo đã về 0 độ an toàn
            if (!servoGateDriver.isMoving(gate)) {
                finishCycle(now);
                changeState(GATE_IDLE, now);
            }
            break;
        }

        case GATE_MISMATCH:
        case GATE_ERROR: {
            // Giữ cảnh báo lệch biển 5s, lỗi khác 3s; sau đó đóng an toàn nếu cần.
            const uint32_t holdMs = state == GATE_MISMATCH
                ? Timing::TIMEOUT_MISMATCH_HOLD_MS : Timing::TIMEOUT_ERROR_HOLD_MS;
            if (elapsedSince(now, stateStartTime) >= holdMs) {
                if (servoGateDriver.getAngle(gate) > Config::SERVO_CLOSE_ANGLE) {
                    // CLOSE tự xử lý IR bị che (mở lại hoặc giữ cần và cho quét thẻ); trước đây
                    // ở lại ERROR mãi khi IR bị che, LCD kẹt ở thông báo lỗi.
                    changeState(GATE_CLOSE, now);
                    break;
                }
                abandonTransaction();
                rfidDriver.resetCooldown(gate);
                changeState(GATE_IDLE, now);
            }
            break;
        }
    }
}
