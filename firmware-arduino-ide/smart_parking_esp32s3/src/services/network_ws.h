#ifndef SERVICE_NETWORK_WS_H
#define SERVICE_NETWORK_WS_H

#include <Arduino.h>
#include <WiFi.h>
#include <WebSocketsClient.h>
#include <ArduinoJson.h>
#include <atomic>
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "../../secrets.h"
#include "../../config.h"
#include "../../system_state.h"
#include "../drivers/rfid.h"

/**
 * @file network_ws.h
 * @brief Quản lý kết nối Wi-Fi và WebSocket Client truyền nhận gói tin JSON chuẩn PROTOCOL.md.
 *
 * Kiến trúc hai task:
 *  - Task mạng (core 0) là nơi DUY NHẤT gọi WiFi/WebSocketsClient. Thư viện WebSockets mở TCP
 *    theo kiểu chặn (tối đa WEBSOCKETS_TCP_TIMEOUT), nên nếu chạy trong loop() sẽ làm treo
 *    kiểm tra báo cháy/IR chống kẹt khi PC Backend tắt.
 *  - loop() (core 1) chỉ đẩy bản tin vào hàng đợi gửi và xử lý bản tin nhận qua hàng đợi nhận,
 *    nên toàn bộ FSM/callback vẫn chạy đơn luồng như trước.
 */

// Cấu trúc gói tin VERIFY_RESULT nhận từ Backend
struct VerifyResultMsg {
    String transactionId;
    bool allow;
    String code;
    String reason;
    String plate;
    String action;   // CHECK_IN | CHECK_OUT (Backend quyết định theo Phương án B)
    String lcdLine1;
    String lcdLine2;
};

// Cấu trúc lệnh GATE_CMD nhận từ Backend
struct GateCmdMsg {
    String cmdId;
    GateType gate;
    String command; // "OPEN" | "CLOSE"
};

// Callback định tuyến sự kiện từ Backend sang FSM
typedef void (*VerifyResultCallback)(const VerifyResultMsg &msg);
typedef void (*ReviewPendingCallback)(const String &txId, uint32_t timeoutS);
typedef void (*GateCmdCallback)(const GateCmdMsg &cmd);
typedef void (*FireResetCallback)();
// Tên nguyên nhân reset gần nhất (POWERON, BROWNOUT, TASK_WDT, PANIC, ...).
const char *resetReasonName();
// Trả về nullptr nếu chấp nhận khởi động lại, ngược lại là mã từ chối (vd "FIRE_ACTIVE").
typedef const char *(*DeviceRebootCallback)();
// mode: "ON" | "OFF" | "AUTO". Trả về nullptr nếu chấp nhận, ngược lại là mã từ chối.
typedef const char *(*LightCmdCallback)(const String &mode);

class NetworkWsService {
public:
    NetworkWsService();
    // Cấu hình Wi-Fi/WebSocket (gọi trong setup(), trước khi khởi động task).
    void init();
    // Tạo task mạng trên core 0 (gọi sau initWatchdog()).
    void startTask();
    // Gọi từ loop(): xử lý bản tin nhận, gửi lại RFID_EVENT/PASS_EVENT chờ phản hồi.
    void loop();

    bool isConnected() const;
    int getRssi() const;
    // false nếu task mạng không tiến triển quá lâu (chỉ dùng khi task không đăng ký TWDT).
    bool isTaskHealthy(unsigned long now) const;
    String generateTransactionId(GateType gate);

    // Gửi các thông điệp theo docs/PROTOCOL.md
    void sendHeartbeat(GateFsmState entryState, GateFsmState exitState, bool fireAlert,
                       size_t queuedEvents, RfidDriver::Health entryHealth, RfidDriver::Health exitHealth);
    bool sendRfidEvent(const String &txId, GateType gate, const String &uid);
    // FSM bỏ giao dịch (timeout/mở tay/báo cháy): ngừng gửi lại RFID_EVENT cũ.
    void cancelPendingRfid(const String &transactionId);
    void sendPassEvent(const String &txId, GateType gate, const String &result);
    void sendManualOpen(GateType gate);
    void sendGateState(GateType gate, const char* fsmState, BarrierState barrier, int angle, bool passBlocked);
    void sendSlotUpdate(const SlotState &state);
    void sendLightState(bool on, uint16_t ldr, const char* mode = "AUTO");
    void sendFireAlert(bool active);
    void sendAck(const String &ref, bool ok, const String &detail = "");
    void sendOfflineBatch();

    // Đăng ký callback xử lý dữ liệu từ Backend
    void onVerifyResult(VerifyResultCallback cb);
    void onReviewPending(ReviewPendingCallback cb);
    void onGateCmd(GateCmdCallback cb);
    void onFireReset(FireResetCallback cb);
    void onDeviceReboot(DeviceRebootCallback cb);
    void onLightCmd(LightCmdCallback cb);

    // Chỉ được gọi trong task mạng (callback của WebSocketsClient).
    void handleWsEvent(WStype_t type, uint8_t *payload, size_t length);
    // Thân task mạng.
    void networkTaskBody();

private:
    static constexpr uint8_t MAX_PENDING_PASS = 6;

    struct PendingPass {
        String txId;
        String payload;
        unsigned long lastSend;
        uint8_t attempts;
    };

    // ---- Dùng chung giữa hai task (chỉ kiểu nguyên tử/hàng đợi) ----
    WebSocketsClient webSocket;              // CHỈ task mạng truy cập
    QueueHandle_t txQueue;                   // char* do loop() cấp phát, task mạng giải phóng
    QueueHandle_t rxQueue;                   // char* do task mạng cấp phát, loop() giải phóng
    std::atomic<bool> wifiUp;
    std::atomic<bool> wsUp;
    std::atomic<int> cachedRssi;
    std::atomic<uint32_t> helloWhitelistVersion;
    std::atomic<uint32_t> taskProgressMs;
    std::atomic<uint32_t> droppedTx;
    std::atomic<uint32_t> droppedRx;
    bool taskStarted;
    std::atomic<bool> taskUsesWatchdog;

    // ---- Chỉ task mạng ----
    unsigned long lastWifiRetry;
    unsigned long lastRssiRead;

    // ---- Chỉ loop() ----
    String bootId;
    uint32_t txCounter;
    String pendingOfflineBatchId;
    size_t pendingOfflineBatchCount;   // số sự kiện đầu hàng đợi nằm trong batch chờ ACK
    String pendingRfidTx[2];
    String pendingRfidPayload[2];
    unsigned long pendingRfidLastSend[2];
    uint8_t pendingRfidAttempts[2];
    // PASS_EVENT chốt (PASSED/NO_VEHICLE) chờ ACK của Backend, gửi lại mỗi 2s tối đa 20 lần.
    PendingPass pendingPass[MAX_PENDING_PASS];

    VerifyResultCallback verifyResultCb;
    ReviewPendingCallback reviewPendingCb;
    GateCmdCallback gateCmdCb;
    FireResetCallback fireResetCb;
    DeviceRebootCallback deviceRebootCb;
    LightCmdCallback lightCmdCb;

    bool enqueue(const String &out);
    void flushTxQueue();
    String buildDeviceHello() const;
    void processIncomingMessage(const char *payload, size_t length);
    void clearPendingRfid(const String &transactionId);
    void resendPending(unsigned long now);
    bool verifySignedCommand(JsonDocument &doc, const char *type, const String &cmdId,
                             const String &arg1, const String &arg2);
};

extern NetworkWsService networkWs;

#endif // SERVICE_NETWORK_WS_H
