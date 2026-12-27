#ifndef FSM_GATE_H
#define FSM_GATE_H

#include <Arduino.h>
#include "../../config.h"
#include "../../system_state.h"
#include "../services/network_ws.h"

/**
 * @file gate_fsm.h
 * @brief Máy trạng thái (FSM) non-blocking cho MỘT cổng; hai đối tượng entryFsm/exitFsm.
 *
 * Gộp từ EntryFsm/ExitFsm cũ (giống nhau ~95%) để mọi sửa lỗi áp dụng đồng thời cho hai cổng.
 * Theo Phương án B, hai cổng chỉ khác vị trí vật lý (reader, camera, barrier, IR chống kẹt);
 * Backend quyết định CHECK_IN/CHECK_OUT.
 */

class GateFsm {
public:
    explicit GateFsm(GateType gate);
    void init();
    void tick(unsigned long now);

    GateFsmState getState() const;
    GateType getGate() const;
    // Cổng rảnh (chờ quẹt thẻ) và barrier đã đóng: được phép vẽ màn hình chờ chung.
    bool isIdle() const;

    void handleVerifyResult(const VerifyResultMsg &msg);
    void handleReviewPending(const String &txId, uint32_t timeoutS);
    // "OPEN" | "CLOSE" từ Dashboard (đã xác thực HMAC) hoặc nút cứng.
    bool handleGateCommand(const String &cmd);
    // Sau FIRE_RESET: bỏ giao dịch dở dang, đóng barrier qua trạng thái CLOSE
    // (CLOSE tự mở lại/chờ nếu IR chống kẹt đang bị che) để không bỏ mặc cổng mở.
    void recoverAfterFire(unsigned long now);

private:
    const GateType gate;
    GateFsmState state;
    GateFsmState lastReportedState;
    unsigned long stateStartTime;
    unsigned long stateTimeoutMs;
    bool reviewPending;

    GateTransaction currentTx;
    String txAction;                   // CHECK_IN/CHECK_OUT do Backend trả về (rỗng nếu chưa biết)
    bool vehicleTriggeredPass;
    unsigned long passRawBlockedSince; // 0 = IR đang thoáng
    unsigned long passClearSince;      // 0 = chưa thoáng trở lại sau khi xe che
    bool blockedAlertSent;
    bool passCommitted;                // đã gửi PASSED cho giao dịch này (gửi khi xe đi hết IR)
    // Bố trí mô hình: đầu đọc RFID -> IR chống kẹt -> barrier. IR nằm TRƯỚC barrier nên
    // xe đứng quét thẻ đã che IR, và xe kế tiếp tiến tới đầu đọc cũng che IR.
    bool openCycleActive;              // barrier đang được mở cho một lượt (OPEN/WAIT_PASS/CLOSE)
    bool vehiclePassed;                // xe của lượt mở hiện tại đã đi hết IR (có hoặc không có giao dịch)
    unsigned long holdClearSince;      // WAIT_RFID với cần chưa hạ hết: mốc IR thoáng (0 = đang che)
    bool offlineAuthorized;
    bool offlineReservation;
    bool offlineEntering;

    void changeState(GateFsmState newState, unsigned long now);
    void abandonTransaction();
    void resetPassTracking();
    void commitPassed(unsigned long now);
    // Kết thúc lượt mở cổng: chốt PASSED dự phòng, giải phóng chỗ offline, xóa giao dịch.
    void finishCycle(unsigned long now);
    // Theo dõi IR chống kẹt: xác nhận có xe (che liên tục), thời điểm thoáng lại, cảnh báo chắn lâu.
    void trackPassSensor(unsigned long now);
    void showLcd(const String &line1, const String &line2);
    String gateLabel() const;
};

extern GateFsm entryFsm;
extern GateFsm exitFsm;

#endif // FSM_GATE_H
