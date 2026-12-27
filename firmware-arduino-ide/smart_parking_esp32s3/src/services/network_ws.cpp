#include "network_ws.h"
#include "../../build_info.h"
#include "offline_storage.h"
#include "mbedtls/md.h"
#include <esp_task_wdt.h>
#include <esp_system.h>

// Nguyên nhân lần khởi động gần nhất, gửi trong DEVICE_HELLO để Backend/Dashboard phát hiện
// board tự reset (sụt áp khi servo chạy, watchdog, lỗi chương trình).
const char *resetReasonName() {
    switch (esp_reset_reason()) {
        case ESP_RST_POWERON:   return "POWERON";
        case ESP_RST_EXT:       return "EXT";
        case ESP_RST_SW:        return "SW";
        case ESP_RST_PANIC:     return "PANIC";
        case ESP_RST_INT_WDT:   return "INT_WDT";
        case ESP_RST_TASK_WDT:  return "TASK_WDT";
        case ESP_RST_WDT:       return "WDT";
        case ESP_RST_DEEPSLEEP: return "DEEPSLEEP";
        case ESP_RST_BROWNOUT:  return "BROWNOUT";
        case ESP_RST_SDIO:      return "SDIO";
        default:                return "UNKNOWN";
    }
}

// Task mạng KHÔNG đăng ký Task Watchdog 5s (ngoại lệ AGENTS.md 3.4, duyệt 2026-12-07).
// Lý do: WiFiClient::write() của Arduino-ESP32 2.x thử lại 10 lần x select 1s, tức có thể chặn
// tới ~10s khi đường Wi-Fi mất gói, dù WEBSOCKETS_TCP_TIMEOUT chỉ 2000 ms. Log thật ngày
// 2026-12-07: task net_ws quá 5s -> TWDT reset ngay sau VERIFY_RESULT ALLOW, barrier không mở.
// Thay vào đó loop() (đã có TWDT) giám sát tiến triển của task mạng qua isTaskHealthy() với
// ngưỡng NETWORK_STALL_RESTART_MS (15s); trong lúc mạng chậm, kiểm tra an toàn và servo vẫn chạy.
#define NETWORK_TASK_USES_TWDT 0

// ---- Xác thực lệnh từ Backend (AGENTS.md 4.5) ----
// token = hex(HMAC-SHA256(GATE_CMD_SECRET, "boot_id|type|cmd_id|arg1|arg2")).
// boot_id ngẫu nhiên mỗi lần khởi động: lệnh bị bắt lại không dùng được sau khi MCU reset;
// type tách miền chữ ký: chữ ký FIRE_RESET không thể dùng lại cho DATA_RESET.
static bool hmacHexEquals(const String &payload, const char *token) {
    if (token == nullptr || strlen(token) != 64) return false;
    uint8_t mac[32];
    const mbedtls_md_info_t *info = mbedtls_md_info_from_type(MBEDTLS_MD_SHA256);
    if (mbedtls_md_hmac(info, (const uint8_t *)GATE_CMD_SECRET, strlen(GATE_CMD_SECRET),
                        (const uint8_t *)payload.c_str(), payload.length(), mac) != 0) return false;
    char hex[65];
    for (int i = 0; i < 32; i++) snprintf(hex + i * 2, 3, "%02x", mac[i]);
    // So sánh thời gian không đổi để không lộ vị trí byte sai.
    uint8_t diff = 0;
    for (int i = 0; i < 64; i++) diff |= (uint8_t)(hex[i] ^ (char)tolower((unsigned char)token[i]));
    return diff == 0;
}

// Vòng nhớ 16 cmd_id gần nhất để chặn phát lại lệnh đã ký trong cùng một lần khởi động.
static String recentCmdIds[16];
static uint8_t recentCmdHead = 0;
static bool isReplayedCmd(const String &cmdId) {
    for (uint8_t i = 0; i < 16; i++) if (recentCmdIds[i] == cmdId) return true;
    return false;
}
static void rememberCmd(const String &cmdId) {
    recentCmdIds[recentCmdHead] = cmdId;
    recentCmdHead = (recentCmdHead + 1) % 16;
}

NetworkWsService networkWs;

static void wsEventCallback(WStype_t type, uint8_t *payload, size_t length) {
    networkWs.handleWsEvent(type, payload, length);
}

static void networkTaskEntry(void *) {
    networkWs.networkTaskBody();
}

NetworkWsService::NetworkWsService()
    : txQueue(nullptr),
      rxQueue(nullptr),
      wifiUp(false),
      wsUp(false),
      cachedRssi(-127),
      helloWhitelistVersion(1),
      taskProgressMs(0),
      droppedTx(0),
      droppedRx(0),
      taskStarted(false),
      taskUsesWatchdog(false),
      lastWifiRetry(0),
      lastRssiRead(0),
      txCounter(0),
      pendingOfflineBatchId(""),
      pendingOfflineBatchCount(0),
      pendingRfidLastSend{0, 0},
      pendingRfidAttempts{0, 0},
      verifyResultCb(nullptr),
      reviewPendingCb(nullptr),
      gateCmdCb(nullptr),
      fireResetCb(nullptr),
      deviceRebootCb(nullptr),
      lightCmdCb(nullptr) {
    for (PendingPass &p : pendingPass) {
        p.lastSend = 0;
        p.attempts = 0;
    }
}

void NetworkWsService::init() {
    // Sinh bootId ngẫu nhiên 4 ký tự HEX
    randomSeed(esp_random());
    uint16_t randVal = random(0x1000, 0xFFFF);
    bootId = String(randVal, HEX);
    bootId.toUpperCase();
    helloWhitelistVersion.store(offlineStorage.getWhitelistVersion());

    txQueue = xQueueCreate(Config::NET_TX_QUEUE_LEN, sizeof(char *));
    rxQueue = xQueueCreate(Config::NET_RX_QUEUE_LEN, sizeof(char *));

    // Khởi tạo Wi-Fi Station non-blocking
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

    // Token thiết bị gửi trong header thay vì query string để không lọt vào access log của Backend.
    webSocket.begin(WS_HOST, WS_PORT, WS_PATH);
    webSocket.setExtraHeaders("X-Device-Token: " DEVICE_TOKEN);
    webSocket.onEvent(wsEventCallback);
    webSocket.setReconnectInterval(Timing::WS_RECONNECT_MS);
}

void NetworkWsService::startTask() {
    if (taskStarted || txQueue == nullptr || rxQueue == nullptr) return;
    taskProgressMs.store(millis());
    BaseType_t ok = xTaskCreatePinnedToCore(
        networkTaskEntry, "net_ws", Config::NETWORK_TASK_STACK, nullptr,
        Config::NETWORK_TASK_PRIORITY, nullptr, Config::NETWORK_TASK_CORE);
    taskStarted = ok == pdPASS;
    Serial.printf("[NET] Task mang core %u: %s, TWDT=%u, tcp_timeout=%u ms\n",
                  (unsigned)Config::NETWORK_TASK_CORE, taskStarted ? "OK" : "LOI",
                  (unsigned)NETWORK_TASK_USES_TWDT, (unsigned)WEBSOCKETS_TCP_TIMEOUT);
}

void NetworkWsService::networkTaskBody() {
#if NETWORK_TASK_USES_TWDT
    taskUsesWatchdog.store(esp_task_wdt_add(NULL) == ESP_OK);
#endif
    for (;;) {
        const unsigned long now = millis();
        taskProgressMs.store(now);
        if (taskUsesWatchdog.load()) esp_task_wdt_reset();

        const bool wifiNow = WiFi.status() == WL_CONNECTED;
        wifiUp.store(wifiNow);
        if (wifiNow) {
            if (now - lastRssiRead >= 1000) {
                lastRssiRead = now;
                cachedRssi.store(WiFi.RSSI());
            }
            // Có thể chặn tối đa WEBSOCKETS_TCP_TIMEOUT khi Backend không phản hồi;
            // chỉ ảnh hưởng task này, không ảnh hưởng kiểm tra an toàn trong loop().
            webSocket.loop();
        } else if (now - lastWifiRetry >= Timing::WIFI_RETRY_MS) {
            // isConnected() đã trả false vì wifiUp=false. Nếu TCP còn sống sau khi Wi-Fi
            // chập chờn thì wsUp vẫn đúng; nếu TCP gãy thư viện sẽ báo WStype_DISCONNECTED.
            lastWifiRetry = now;
            WiFi.reconnect();
        }

        // Gửi các bản tin loop() đã xếp hàng. Mất kết nối thì bỏ (bản tin quan trọng có cơ chế gửi lại).
        char *msg = nullptr;
        while (xQueueReceive(txQueue, &msg, 0) == pdTRUE) {
            if (msg != nullptr) {
                if (wifiUp.load() && wsUp.load()) webSocket.sendTXT(msg);
                free(msg);
            }
            taskProgressMs.store(millis());
            if (taskUsesWatchdog.load()) esp_task_wdt_reset();
        }
        vTaskDelay(pdMS_TO_TICKS(Timing::NETWORK_TASK_PERIOD_MS));
    }
}

void NetworkWsService::flushTxQueue() {
    char *msg = nullptr;
    while (xQueueReceive(txQueue, &msg, 0) == pdTRUE) free(msg);
}

bool NetworkWsService::isConnected() const {
    return wifiUp.load() && wsUp.load();
}

int NetworkWsService::getRssi() const {
    return cachedRssi.load();
}

bool NetworkWsService::isTaskHealthy(unsigned long now) const {
    if (!taskStarted || taskUsesWatchdog.load()) return true;
    // Task mạng (core 0) ghi mốc millis() có thể MUỘN hơn `now` mà loop() lấy ở đầu vòng:
    // phép trừ không dấu khi đó tràn thành ~4 tỷ và khởi động lại MCU nhầm. Mốc tương lai = khỏe.
    const long stalledMs = static_cast<long>(now - taskProgressMs.load());
    return stalledMs < static_cast<long>(Timing::NETWORK_STALL_RESTART_MS);
}

bool NetworkWsService::enqueue(const String &out) {
    if (!isConnected() || txQueue == nullptr) return false;
    char *copy = static_cast<char *>(malloc(out.length() + 1));
    if (copy == nullptr) return false;
    memcpy(copy, out.c_str(), out.length() + 1);
    if (xQueueSend(txQueue, &copy, 0) != pdTRUE) {
        free(copy);
        const uint32_t dropped = ++droppedTx;
        if (dropped % 20 == 1) Serial.printf("[NET] Hang doi gui day, da bo %lu ban tin\n", (unsigned long)dropped);
        return false;
    }
    return true;
}

String NetworkWsService::generateTransactionId(GateType gate) {
    txCounter++;
    char buf[20];
    const char *prefix = (gate == GATE_ENTRY) ? "EN" : "EX";
    snprintf(buf, sizeof(buf), "%s-%s-%04lu", prefix, bootId.c_str(), (unsigned long)(txCounter % 10000));
    return String(buf);
}

String NetworkWsService::buildDeviceHello() const {
    JsonDocument doc;
    doc["v"] = 1;
    doc["type"] = "DEVICE_HELLO";
    doc["device_id"] = DEVICE_ID;
    doc["fw_version"] = SMART_PARKING_BUILD_ID;
    doc["boot_id"] = bootId;
    doc["whitelist_version"] = helloWhitelistVersion.load();
    doc["reset_reason"] = resetReasonName();
    String out;
    serializeJson(doc, out);
    return out;
}

// Chạy trong task mạng (được gọi từ webSocket.loop()).
void NetworkWsService::handleWsEvent(WStype_t type, uint8_t *payload, size_t length) {
    switch (type) {
        case WStype_DISCONNECTED:
            if (wsUp.exchange(false)) {
                char *marker = nullptr; // nullptr = báo mất kết nối cho loop()
                xQueueSend(rxQueue, &marker, 0);
            }
            break;

        case WStype_CONNECTED: {
            // Bỏ bản tin cũ xếp hàng trước khi mất kết nối; DEVICE_HELLO phải là gói đầu tiên.
            flushTxQueue();
            String hello = buildDeviceHello();
            webSocket.sendTXT(hello);
            wsUp.store(true);
            break;
        }

        case WStype_TEXT: {
            if (length == 0 || length > Config::NET_MAX_RX_BYTES) break;
            char *copy = static_cast<char *>(malloc(length + 1));
            if (copy == nullptr) break;
            memcpy(copy, payload, length);
            copy[length] = '\0';
            if (xQueueSend(rxQueue, &copy, 0) != pdTRUE) {
                free(copy);
                ++droppedRx;
            }
            break;
        }

        default:
            break;
    }
}

// Chạy trong loop().
void NetworkWsService::loop() {
    char *msg = nullptr;
    while (rxQueue != nullptr && xQueueReceive(rxQueue, &msg, 0) == pdTRUE) {
        if (msg == nullptr) {
            // Mất kết nối: batch offline đã gửi chưa được ACK sẽ gửi lại ở HELLO_ACK kế tiếp.
            pendingOfflineBatchId = "";
            pendingOfflineBatchCount = 0;
            continue;
        }
        processIncomingMessage(msg, strlen(msg));
        free(msg);
    }
    if (isConnected()) resendPending(millis());

    static uint32_t reportedRxDrops = 0;
    const uint32_t rxDrops = droppedRx.load();
    if (rxDrops != reportedRxDrops) {
        reportedRxDrops = rxDrops;
        Serial.printf("[NET] Hang doi nhan day, da bo %lu ban tin\n", (unsigned long)rxDrops);
    }
}

void NetworkWsService::resendPending(unsigned long now) {
    for (uint8_t i = 0; i < 2; i++) {
        if (pendingRfidTx[i].length() == 0 || pendingRfidAttempts[i] >= 20 ||
            now - pendingRfidLastSend[i] < 1000) continue;
        pendingRfidLastSend[i] = now;
        pendingRfidAttempts[i]++;
        enqueue(pendingRfidPayload[i]);
    }
    for (PendingPass &p : pendingPass) {
        if (p.txId.length() == 0 || now - p.lastSend < 2000) continue;
        if (p.attempts >= 20) {
            Serial.printf("[WS] Bo PASS_EVENT tx=%s sau 20 lan khong co ACK\n", p.txId.c_str());
            p.txId = "";
            p.payload = "";
            continue;
        }
        p.lastSend = now;
        p.attempts++;
        enqueue(p.payload);
    }
}

bool NetworkWsService::verifySignedCommand(JsonDocument &doc, const char *type, const String &cmdId,
                                           const String &arg1, const String &arg2) {
    const String payload = bootId + "|" + type + "|" + cmdId + "|" + arg1 + "|" + arg2;
    return hmacHexEquals(payload, doc["token"] | "");
}

void NetworkWsService::processIncomingMessage(const char *payload, size_t length) {
    JsonDocument doc;
    DeserializationError error = deserializeJson(doc, payload, length);
    if (error) {
        return;
    }

    const char *type = doc["type"] | "";

    if (strcmp(type, "HELLO_ACK") == 0) {
        // Chỉ gửi batch sau khi Backend đã hoàn tất bắt tay.
        if (offlineStorage.getOfflineEventCount() > 0) {
            sendOfflineBatch();
        }
    }
    else if (strcmp(type, "VERIFY_RESULT") == 0) {
        clearPendingRfid(doc["transaction_id"] | "");
        if (verifyResultCb) {
            VerifyResultMsg msg;
            msg.transactionId = doc["transaction_id"] | "";
            msg.allow = doc["allow"] | false;
            msg.code = doc["code"] | "";
            msg.reason = doc["reason"] | "";
            msg.plate = doc["plate"] | "";
            msg.action = doc["action"] | "";
            if (doc["lcd"].is<JsonArray>()) {
                msg.lcdLine1 = doc["lcd"][0] | "";
                msg.lcdLine2 = doc["lcd"][1] | "";
            }
            verifyResultCb(msg);
        }
    }
    else if (strcmp(type, "REVIEW_PENDING") == 0) {
        String txId = doc["transaction_id"] | "";
        clearPendingRfid(txId);
        if (reviewPendingCb) {
            uint32_t timeoutS = doc["timeout_s"] | 60;
            reviewPendingCb(txId, timeoutS);
        }
    }
    else if (strcmp(type, "GATE_CMD") == 0) {
        GateCmdMsg cmd;
        cmd.cmdId = doc["cmd_id"] | "";
        String gateStr = doc["gate"] | "";
        cmd.command = doc["command"] | "";
        bool valid = cmd.cmdId.length() > 0 &&
            (gateStr == "ENTRY" || gateStr == "EXIT") &&
            (cmd.command == "OPEN" || cmd.command == "CLOSE");
        if (!valid) {
            if (cmd.cmdId.length() > 0) sendAck(cmd.cmdId, false, "INVALID_GATE_CMD");
        } else if (!verifySignedCommand(doc, "GATE_CMD", cmd.cmdId, gateStr, cmd.command)) {
            sendAck(cmd.cmdId, false, "BAD_TOKEN");
        } else if (isReplayedCmd(cmd.cmdId)) {
            sendAck(cmd.cmdId, false, "REPLAY");
        } else if (gateCmdCb) {
            rememberCmd(cmd.cmdId);
            cmd.gate = (gateStr == "EXIT") ? GATE_EXIT : GATE_ENTRY;
            gateCmdCb(cmd);
        }
    }
    else if (strcmp(type, "FIRE_RESET") == 0) {
        String cmdId = doc["cmd_id"] | "";
        if (cmdId.length() == 0) {
            // Không có cmd_id thì không thể ký/ACK: từ chối.
        } else if (!verifySignedCommand(doc, "FIRE_RESET", cmdId, "", "")) {
            sendAck(cmdId, false, "BAD_TOKEN");
        } else if (isReplayedCmd(cmdId)) {
            sendAck(cmdId, false, "REPLAY");
        } else {
            rememberCmd(cmdId);
            if (fireResetCb) fireResetCb();
            sendAck(cmdId, true, "FIRE_RESET_ACCEPTED");
        }
    }
    else if (strcmp(type, "LIGHT_CMD") == 0) {
        // Bật/tắt tay đèn bãi xe hoặc trả về chế độ tự động theo LDR (arg1 = mode).
        String cmdId = doc["cmd_id"] | "";
        String mode = doc["mode"] | "";
        if (cmdId.length() == 0) {
            // Không có cmd_id: không ký/ACK được, bỏ qua.
        } else if (mode != "ON" && mode != "OFF" && mode != "AUTO") {
            sendAck(cmdId, false, "INVALID_LIGHT_CMD");
        } else if (!verifySignedCommand(doc, "LIGHT_CMD", cmdId, mode, "")) {
            sendAck(cmdId, false, "BAD_TOKEN");
        } else if (isReplayedCmd(cmdId)) {
            sendAck(cmdId, false, "REPLAY");
        } else {
            rememberCmd(cmdId);
            const char *refusal = lightCmdCb ? lightCmdCb(mode) : "NOT_SUPPORTED";
            if (refusal != nullptr) {
                sendAck(cmdId, false, refusal);
            } else {
                sendAck(cmdId, true, "LIGHT_CMD_ACCEPTED");
            }
        }
    }
    else if (strcmp(type, "WHITELIST_SYNC") == 0) {
        String cmdId = doc["cmd_id"] | "";
        uint32_t ver = doc["version"] | 0;
        std::vector<String> uids;
        std::vector<String> inside;
        String uidList = "";
        String insideList = "";
        for (JsonVariant v : doc["uids"].as<JsonArray>()) {
            String uid = v.as<String>();
            if (uidList.length() > 0) uidList += ",";
            uidList += uid;
            uids.push_back(uid);
        }
        for (JsonVariant v : doc["inside"].as<JsonArray>()) {
            String uid = v.as<String>();
            if (insideList.length() > 0) insideList += ",";
            insideList += uid;
            inside.push_back(uid);
        }
        if (cmdId.length() == 0) {
            // Whitelist quyết định thẻ nào được qua khi offline: bắt buộc có chữ ký.
        } else if (!verifySignedCommand(doc, "WHITELIST_SYNC", cmdId, String(ver), uidList + ";" + insideList)) {
            sendAck(cmdId, false, "BAD_TOKEN");
        } else if (isReplayedCmd(cmdId)) {
            sendAck(cmdId, false, "REPLAY");
        } else {
            rememberCmd(cmdId);
            offlineStorage.updateWhitelist(ver, uids, inside);
            helloWhitelistVersion.store(offlineStorage.getWhitelistVersion());
            sendAck(cmdId, true, "WHITELIST_SYNCED");
        }
    }
    else if (strcmp(type, "DEVICE_REBOOT") == 0) {
        // Khởi động lại MCU theo yêu cầu Dashboard (không xóa NVS). main.cpp quyết định
        // có an toàn không (báo cháy, cổng đang bận) và lên lịch restart sau khi ACK đã gửi.
        String cmdId = doc["cmd_id"] | "";
        if (cmdId.length() == 0) {
            // Không có cmd_id: bỏ qua.
        } else if (!verifySignedCommand(doc, "DEVICE_REBOOT", cmdId, "", "")) {
            sendAck(cmdId, false, "BAD_TOKEN");
        } else if (isReplayedCmd(cmdId)) {
            sendAck(cmdId, false, "REPLAY");
        } else {
            rememberCmd(cmdId);
            const char *refusal = deviceRebootCb ? deviceRebootCb() : "NOT_SUPPORTED";
            if (refusal != nullptr) {
                sendAck(cmdId, false, refusal);
            } else {
                Serial.println("[SYS] Nhan lenh DEVICE_REBOOT, khoi dong lai sau khi gui ACK");
                sendAck(cmdId, true, "REBOOTING");
            }
        }
    }
    else if (strcmp(type, "DATA_RESET") == 0) {
        String cmdId = doc["cmd_id"] | "";
        if (cmdId.length() == 0) {
            // Lệnh xóa NVS không có cmd_id: bỏ qua.
        } else if (!verifySignedCommand(doc, "DATA_RESET", cmdId, "", "")) {
            sendAck(cmdId, false, "BAD_TOKEN");
        } else if (isReplayedCmd(cmdId)) {
            sendAck(cmdId, false, "REPLAY");
        } else {
            rememberCmd(cmdId);
            offlineStorage.resetAll();
            helloWhitelistVersion.store(offlineStorage.getWhitelistVersion());
            Serial.println("[DATA] Da xoa whitelist va hang doi offline trong NVS");
            sendAck(cmdId, true, "DATA_RESET_COMPLETED");
        }
    }
    else if (strcmp(type, "ACK") == 0) {
        String ref = doc["ref"] | "";
        bool ok = doc["ok"] | false;
        if (!ok || ref.length() == 0) return;
        for (PendingPass &p : pendingPass) {
            if (p.txId == ref) {
                p.txId = "";
                p.payload = "";
            }
        }
        if (pendingOfflineBatchId.length() > 0 && ref == pendingOfflineBatchId) {
            // Không xóa toàn bộ: giao dịch offline đang mở cổng lúc nối lại có thể đã thêm
            // sự kiện mới sau khi batch được gửi; sự kiện đó sẽ gửi ở batch sau.
            offlineStorage.removeFirstOfflineEvents(pendingOfflineBatchCount);
            pendingOfflineBatchId = "";
            pendingOfflineBatchCount = 0;
            if (offlineStorage.getOfflineEventCount() > 0) sendOfflineBatch();
        }
    }
}

void NetworkWsService::sendHeartbeat(GateFsmState entryState, GateFsmState exitState, bool fireAlert,
                                     size_t queuedEvents, RfidDriver::Health entryHealth, RfidDriver::Health exitHealth) {
    if (!isConnected()) return;

    JsonDocument doc;
    doc["v"] = 1;
    doc["type"] = "HEARTBEAT";
    doc["uptime_ms"] = millis();
    doc["rssi"] = constrain(getRssi(), -127, 0);
    doc["entry_state"] = gateStateToString(entryState);
    doc["exit_state"] = gateStateToString(exitState);
    doc["fire"] = fireAlert;
    doc["queued_events"] = queuedEvents;
    if (entryHealth == RfidDriver::Health::UNKNOWN) doc["rfid_entry_online"] = nullptr;
    else doc["rfid_entry_online"] = entryHealth == RfidDriver::Health::ONLINE;
    if (exitHealth == RfidDriver::Health::UNKNOWN) doc["rfid_exit_online"] = nullptr;
    else doc["rfid_exit_online"] = exitHealth == RfidDriver::Health::ONLINE;

    String out;
    serializeJson(doc, out);
    enqueue(out);
}

bool NetworkWsService::sendRfidEvent(const String &txId, GateType gate, const String &uid) {
    if (!isConnected()) return false;
    const uint8_t slot = (gate == GATE_ENTRY) ? 0 : 1;
    // FSM chỉ tạo transaction mới khi đã về WAIT_RFID, tức transaction cũ (vd VERIFY_TIMEOUT)
    // đã bị bỏ. Thay thế bản chờ gửi lại cũ.
    if (pendingRfidTx[slot].length() > 0 && pendingRfidTx[slot] != txId) {
        Serial.printf("[WS] Bo RFID_EVENT cu chua co ket qua tx=%s\n", pendingRfidTx[slot].c_str());
    }

    JsonDocument doc;
    doc["v"] = 1;
    doc["type"] = "RFID_EVENT";
    doc["transaction_id"] = txId;
    doc["gate"] = gateName(gate);
    doc["uid"] = uid;
    doc["uptime_ms"] = millis();

    String out;
    serializeJson(doc, out);
    pendingRfidTx[slot] = txId;
    pendingRfidPayload[slot] = out;
    pendingRfidLastSend[slot] = millis();
    pendingRfidAttempts[slot] = 1;
    enqueue(out);
    Serial.printf("[WS] RFID_EVENT tx=%s gate=%s uid=%s\n", txId.c_str(), gateName(gate), uid.c_str());
    // Gói đã được giữ trong bộ đệm RAM để tự gửi lại nếu hàng đợi/socket vừa lỗi.
    return true;
}

void NetworkWsService::clearPendingRfid(const String &transactionId) {
    for (uint8_t i = 0; i < 2; i++) {
        if (pendingRfidTx[i] == transactionId) {
            pendingRfidTx[i] = "";
            pendingRfidPayload[i] = "";
            pendingRfidLastSend[i] = 0;
            pendingRfidAttempts[i] = 0;
        }
    }
}

void NetworkWsService::cancelPendingRfid(const String &transactionId) {
    if (transactionId.length() > 0) clearPendingRfid(transactionId);
}

void NetworkWsService::sendManualOpen(GateType gate) {
    if (!isConnected()) return;
    JsonDocument doc;
    doc["v"] = 1;
    doc["type"] = "MANUAL_OPEN";
    doc["gate"] = gateName(gate);
    doc["source"] = "BUTTON";
    doc["uptime_ms"] = millis();
    String out;
    serializeJson(doc, out);
    enqueue(out);
}

void NetworkWsService::sendPassEvent(const String &txId, GateType gate, const String &result) {
    JsonDocument doc;
    doc["v"] = 1;
    doc["type"] = "PASS_EVENT";
    doc["transaction_id"] = txId;
    doc["gate"] = gateName(gate);
    doc["result"] = result;
    doc["uptime_ms"] = millis();

    String out;
    serializeJson(doc, out);
    // PASSED/NO_VEHICLE quyết định commit/hủy phiên nên phải được ACK; BLOCKED chỉ là cảnh báo.
    // Lưu cả khi đang offline: loop() sẽ gửi khi nối lại.
    if (result != "BLOCKED") {
        PendingPass *slot = nullptr;
        for (PendingPass &p : pendingPass) {
            if (p.txId == txId) { slot = &p; break; }
        }
        if (slot == nullptr) {
            for (PendingPass &p : pendingPass) {
                if (p.txId.length() == 0) { slot = &p; break; }
            }
        }
        if (slot == nullptr) {
            // Đầy: bỏ bản gửi lần cuối sớm nhất để giữ sự kiện mới.
            slot = &pendingPass[0];
            for (PendingPass &p : pendingPass) {
                if (p.lastSend < slot->lastSend) slot = &p;
            }
            Serial.printf("[WS] Bo PASS_EVENT cu tx=%s de luu ban moi\n", slot->txId.c_str());
        }
        slot->txId = txId;
        slot->payload = out;
        slot->attempts = 1;
        slot->lastSend = millis();
    }
    enqueue(out);
}

void NetworkWsService::sendGateState(GateType gate, const char* fsmState, BarrierState barrier, int angle, bool passBlocked) {
    if (!isConnected()) return;

    JsonDocument doc;
    doc["v"] = 1;
    doc["type"] = "GATE_STATE";
    doc["gate"] = gateName(gate);
    doc["fsm_state"] = fsmState;
    doc["barrier"] = (barrier == BARRIER_OPEN)
        ? "OPEN"
        : ((barrier == BARRIER_MOVING) ? "MOVING" : "CLOSED");
    doc["angle"] = angle;
    doc["pass_blocked"] = passBlocked;

    String out;
    serializeJson(doc, out);
    enqueue(out);
}

void NetworkWsService::sendSlotUpdate(const SlotState &state) {
    if (!isConnected()) return;

    JsonDocument doc;
    doc["v"] = 1;
    doc["type"] = "SLOT_UPDATE";
    JsonObject slots = doc["slots"].to<JsonObject>();
    slots["s1"] = state.slots[0] ? 1 : 0;
    slots["s2"] = state.slots[1] ? 1 : 0;
    slots["s3"] = state.slots[2] ? 1 : 0;
    slots["s4"] = state.slots[3] ? 1 : 0;
    doc["available"] = state.availableCount;

    String out;
    serializeJson(doc, out);
    enqueue(out);
}

void NetworkWsService::sendLightState(bool on, uint16_t ldr, const char* mode) {
    if (!isConnected()) return;

    JsonDocument doc;
    doc["v"] = 1;
    doc["type"] = "LIGHT_STATE";
    doc["on"] = on;
    doc["ldr"] = ldr;
    doc["mode"] = mode;

    String out;
    serializeJson(doc, out);
    enqueue(out);
}

void NetworkWsService::sendFireAlert(bool active) {
    if (!isConnected()) return;

    JsonDocument doc;
    doc["v"] = 1;
    doc["type"] = "FIRE_ALERT";
    doc["active"] = active;
    doc["uptime_ms"] = millis();

    String out;
    serializeJson(doc, out);
    enqueue(out);
}

void NetworkWsService::sendAck(const String &ref, bool ok, const String &detail) {
    if (!isConnected()) return;

    JsonDocument doc;
    doc["v"] = 1;
    doc["type"] = "ACK";
    doc["ref"] = ref;
    doc["ok"] = ok;
    doc["detail"] = detail;

    String out;
    serializeJson(doc, out);
    enqueue(out);
}

void NetworkWsService::sendOfflineBatch() {
    if (!isConnected()) return;

    size_t count = offlineStorage.getOfflineEventCount();
    if (count == 0) return;

    const OfflineEvent* events = offlineStorage.getOfflineEvents();

    JsonDocument doc;
    doc["v"] = 1;
    doc["type"] = "OFFLINE_BATCH";
    pendingOfflineBatchId = "batch-" + bootId + "-" + String(millis(), HEX);
    pendingOfflineBatchId.toUpperCase();
    doc["batch_id"] = pendingOfflineBatchId;
    pendingOfflineBatchCount = count;
    JsonArray arr = doc["events"].to<JsonArray>();

    for (size_t i = 0; i < count; i++) {
        JsonObject ev = arr.add<JsonObject>();
        ev["event_id"] = events[i].eventId;
        ev["gate"] = gateName(events[i].gate);
        ev["uid"] = events[i].uid;
        if (events[i].txId[0] != '\0') ev["transaction_id"] = events[i].txId;
        ev["result"] = events[i].result;
        ev["offline_uptime_ms"] = events[i].offlineUptimeMs;
        ev["offline"] = true;
    }

    String out;
    serializeJson(doc, out);
    enqueue(out);
}

void NetworkWsService::onVerifyResult(VerifyResultCallback cb) {
    verifyResultCb = cb;
}

void NetworkWsService::onReviewPending(ReviewPendingCallback cb) {
    reviewPendingCb = cb;
}

void NetworkWsService::onGateCmd(GateCmdCallback cb) {
    gateCmdCb = cb;
}

void NetworkWsService::onFireReset(FireResetCallback cb) {
    fireResetCb = cb;
}

void NetworkWsService::onDeviceReboot(DeviceRebootCallback cb) {
    deviceRebootCb = cb;
}

void NetworkWsService::onLightCmd(LightCmdCallback cb) {
    lightCmdCb = cb;
}
