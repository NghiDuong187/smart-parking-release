#ifndef SERVICE_OFFLINE_STORAGE_H
#define SERVICE_OFFLINE_STORAGE_H

#include <Arduino.h>
#include <Preferences.h>
#include <vector>
#include "../../config.h"
#include "../../system_state.h"

/**
 * @file offline_storage.h
 * @brief Quản lý Whitelist thẻ RFID trong bộ nhớ NVS (Preferences) và hàng đợi sự kiện offline.
 */

class OfflineStorage {
public:
    OfflineStorage();
    void init();

    // Quản lý Whitelist thẻ hợp lệ
    bool isWhitelisted(const String &uid) const;
    // inside: các UID Backend đang ghi nhận có xe trong bãi (PARKED/PENDING_IN).
    void updateWhitelist(uint32_t version, const std::vector<String> &uids,
                         const std::vector<String> &inside);
    // Phương án B khi offline: thẻ đang "trong bãi" thì lượt kế tiếp là ra, ngược lại là vào.
    bool isInside(const String &uid) const;
    void setInside(const String &uid, bool inside);
    uint32_t getWhitelistVersion() const;
    size_t getWhitelistCount() const;

    // Quản lý Hàng đợi sự kiện khi mất mạng (Offline Queue)
    bool pushOfflineEvent(GateType gate, const String &uid, const String &result, unsigned long offlineUptimeMs,
                          const String &transactionId = "");
    bool reserveOfflineSlot();
    void releaseOfflineSlot();
    size_t getOfflineEventCount() const;
    const OfflineEvent* getOfflineEvents() const;
    void clearOfflineEvents();
    // Xóa đúng count sự kiện đầu hàng đợi (đã được Backend ACK), giữ sự kiện phát sinh sau đó.
    void removeFirstOfflineEvents(size_t count);
    void resetAll();

private:
    Preferences prefs;
    uint32_t whitelistVersion;
    std::vector<String> whitelist;
    uint32_t insideMask;            // bit i = whitelist[i] đang trong bãi (tối đa 32 thẻ)

    OfflineEvent eventQueue[Config::MAX_OFFLINE_EVENTS];
    size_t eventCount;
    size_t reservedEventSlots;
    uint32_t nextEventSequence;

    void loadFromNvs();
    void saveToNvs();
    void saveEventQueueToNvs();
    int indexOf(const String &uid) const;
};

extern OfflineStorage offlineStorage;

#endif // SERVICE_OFFLINE_STORAGE_H
