#ifndef SYSTEM_STATE_H
#define SYSTEM_STATE_H

#include <Arduino.h>

/**
 * @file system_state.h
 * @brief Định nghĩa các enum trạng thái, cấu trúc dữ liệu toàn cục cho Firmware ESP32-S3.
 */

// Định danh cổng
enum GateType {
    GATE_ENTRY = 0,
    GATE_EXIT  = 1
};

// Trạng thái FSM dùng chung cho cả hai cổng (một lớp GateFsm cho mỗi cổng).
// Chuỗi gửi lên Backend giữ nguyên như bản cũ để Dashboard/PROTOCOL.md không đổi.
enum GateFsmState {
    GATE_IDLE = 0,
    GATE_WAIT_RFID,
    GATE_WAIT_VERIFY,
    GATE_OPEN,
    GATE_WAIT_PASS,
    GATE_CLOSE,
    GATE_MISMATCH,
    GATE_ERROR
};

// Trạng thái Barrier Servo
enum BarrierState {
    BARRIER_CLOSED = 0,
    BARRIER_OPEN   = 1,
    BARRIER_MOVING = 2
};

// Cấu trúc trạng thái 4 vị trí đỗ
struct SlotState {
    bool slots[4];          // true = có xe (1), false = trống (0)
    uint8_t availableCount; // Số chỗ trống (0 - 4)
    bool hasChanged;        // Đánh dấu có sự thay đổi để gửi WebSocket
};

// Cấu trúc một giao dịch tại cổng
struct GateTransaction {
    String transactionId;
    GateType gate;
    String uid;
    unsigned long startTime;
    bool active;
};

// Cấu trúc sự kiện offline lưu trong hàng đợi.
// KHÔNG đổi bố cục: hàng đợi được lưu nguyên khối trong NVS ("ev_q").
struct OfflineEvent {
    GateType gate;
    char eventId[24];
    char uid[24];
    char txId[24];          // transaction_id đã sinh lúc quẹt thẻ (rỗng nếu không có)
    char result[16];        // "PASSED"
    unsigned long offlineUptimeMs;
};

inline const char* gateName(GateType gate) {
    return gate == GATE_ENTRY ? "ENTRY" : "EXIT";
}

// Chuyển đổi tên trạng thái sang chuỗi cho JSON
inline const char* gateStateToString(GateFsmState s) {
    switch (s) {
        case GATE_IDLE:        return "IDLE";
        case GATE_WAIT_RFID:   return "WAIT_RFID";
        case GATE_WAIT_VERIFY: return "WAIT_VERIFY";
        case GATE_OPEN:        return "OPEN";
        case GATE_WAIT_PASS:   return "WAIT_PASS";
        case GATE_CLOSE:       return "CLOSE";
        case GATE_MISMATCH:    return "MISMATCH";
        case GATE_ERROR:       return "ERROR";
        default:               return "UNKNOWN";
    }
}

#endif // SYSTEM_STATE_H
