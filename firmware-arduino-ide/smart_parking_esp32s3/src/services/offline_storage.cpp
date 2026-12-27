#include "offline_storage.h"

OfflineStorage offlineStorage;

static_assert(Config::MAX_WHITELIST_CARDS <= 32, "insideMask chi chua toi da 32 the");

OfflineStorage::OfflineStorage()
    : whitelistVersion(1),
      insideMask(0),
      eventCount(0),
      reservedEventSlots(0),
      nextEventSequence(1) {}

void OfflineStorage::init() {
    loadFromNvs();
}

void OfflineStorage::loadFromNvs() {
    prefs.begin("parking_nvs", true); // Mở chế độ Read-only
    whitelistVersion = prefs.getUInt("wl_ver", 1);
    uint32_t count = prefs.getUInt("wl_cnt", 0);
    insideMask = prefs.getUInt("wl_in", 0);
    nextEventSequence = prefs.getUInt("ev_seq", 1);

    whitelist.clear();
    for (uint32_t i = 0; i < count && i < Config::MAX_WHITELIST_CARDS; i++) {
        String key = "u_" + String(i);
        String uid = prefs.getString(key.c_str(), "");
        if (uid.length() > 0) {
            whitelist.push_back(uid);
        }
    }
    size_t storedEventCount = prefs.getUInt("ev_cnt", 0);
    eventCount = min(storedEventCount, Config::MAX_OFFLINE_EVENTS);
    size_t expectedBytes = eventCount * sizeof(OfflineEvent);
    if (expectedBytes > 0 && prefs.getBytesLength("ev_q") == expectedBytes) {
        prefs.getBytes("ev_q", eventQueue, expectedBytes);
    } else {
        eventCount = 0;
    }
    prefs.end();

    // Thiết bị mới chưa từng đồng bộ sẽ có whitelist rỗng và từ chối offline an toàn.
}

void OfflineStorage::saveEventQueueToNvs() {
    prefs.begin("parking_nvs", false);
    prefs.putUInt("ev_cnt", static_cast<uint32_t>(eventCount));
    prefs.putUInt("ev_seq", nextEventSequence);
    if (eventCount > 0) {
        prefs.putBytes("ev_q", eventQueue, eventCount * sizeof(OfflineEvent));
    } else {
        prefs.remove("ev_q");
    }
    prefs.end();
}

void OfflineStorage::saveToNvs() {
    prefs.begin("parking_nvs", false); // Mở chế độ Read-Write
    prefs.putUInt("wl_ver", whitelistVersion);
    prefs.putUInt("wl_cnt", (uint32_t)whitelist.size());
    prefs.putUInt("wl_in", insideMask);

    for (size_t i = 0; i < whitelist.size() && i < Config::MAX_WHITELIST_CARDS; i++) {
        String key = "u_" + String(i);
        prefs.putString(key.c_str(), whitelist[i]);
    }
    prefs.end();
}

int OfflineStorage::indexOf(const String &uid) const {
    for (size_t i = 0; i < whitelist.size(); i++) {
        if (whitelist[i].equalsIgnoreCase(uid)) return static_cast<int>(i);
    }
    return -1;
}

bool OfflineStorage::isWhitelisted(const String &uid) const {
    return indexOf(uid) >= 0;
}

bool OfflineStorage::isInside(const String &uid) const {
    const int i = indexOf(uid);
    return i >= 0 && (insideMask & (1UL << i)) != 0;
}

void OfflineStorage::setInside(const String &uid, bool inside) {
    const int i = indexOf(uid);
    if (i < 0) return;
    const uint32_t updated = inside ? (insideMask | (1UL << i)) : (insideMask & ~(1UL << i));
    if (updated == insideMask) return;
    insideMask = updated;
    prefs.begin("parking_nvs", false);
    prefs.putUInt("wl_in", insideMask);
    prefs.end();
}

void OfflineStorage::updateWhitelist(uint32_t version, const std::vector<String> &uids,
                                     const std::vector<String> &inside) {
    // So sánh sau khi cắt về giới hạn NVS, tránh ghi lại flash khi Backend gửi nhiều hơn 20 thẻ.
    const size_t keep = min(uids.size(), Config::MAX_WHITELIST_CARDS);
    uint32_t mask = 0;
    for (size_t i = 0; i < keep; i++) {
        for (const String &in : inside) {
            if (uids[i].equalsIgnoreCase(in)) {
                mask |= (1UL << i);
                break;
            }
        }
    }
    if (version == whitelistVersion && keep == whitelist.size() && mask == insideMask) {
        bool unchanged = true;
        for (size_t i = 0; i < keep; i++) {
            if (!uids[i].equalsIgnoreCase(whitelist[i])) {
                unchanged = false;
                break;
            }
        }
        if (unchanged) return;
    }
    whitelistVersion = version;
    insideMask = mask;
    whitelist.clear();

    for (size_t i = 0; i < keep; i++) {
        whitelist.push_back(uids[i]);
    }
    saveToNvs();
}

uint32_t OfflineStorage::getWhitelistVersion() const {
    return whitelistVersion;
}

size_t OfflineStorage::getWhitelistCount() const {
    return whitelist.size();
}

bool OfflineStorage::pushOfflineEvent(GateType gate, const String &uid, const String &result, unsigned long offlineUptimeMs,
                                      const String &transactionId) {
    if (eventCount >= Config::MAX_OFFLINE_EVENTS) {
        if (reservedEventSlots == 0) return false;
    }
    if (reservedEventSlots > 0) reservedEventSlots--;

    OfflineEvent &ev = eventQueue[eventCount++];
    ev.gate = gate;
    snprintf(
        ev.eventId,
        sizeof(ev.eventId),
        "off-%08lX-%04lu",
        offlineUptimeMs,
        static_cast<unsigned long>(nextEventSequence++ % 10000)
    );
    strncpy(ev.uid, uid.c_str(), sizeof(ev.uid) - 1);
    ev.uid[sizeof(ev.uid) - 1] = '\0';

    strncpy(ev.txId, transactionId.c_str(), sizeof(ev.txId) - 1);
    ev.txId[sizeof(ev.txId) - 1] = '\0';

    strncpy(ev.result, result.c_str(), sizeof(ev.result) - 1);
    ev.result[sizeof(ev.result) - 1] = '\0';

    ev.offlineUptimeMs = offlineUptimeMs;
    saveEventQueueToNvs();
    return true;
}

bool OfflineStorage::reserveOfflineSlot() {
    if (eventCount + reservedEventSlots >= Config::MAX_OFFLINE_EVENTS) return false;
    reservedEventSlots++;
    return true;
}

void OfflineStorage::releaseOfflineSlot() {
    if (reservedEventSlots > 0) reservedEventSlots--;
}

size_t OfflineStorage::getOfflineEventCount() const {
    return eventCount;
}

const OfflineEvent* OfflineStorage::getOfflineEvents() const {
    return eventQueue;
}

void OfflineStorage::clearOfflineEvents() {
    // Giữ nguyên các chỗ đã đặt trước cho giao dịch offline đang mở cổng.
    eventCount = 0;
    saveEventQueueToNvs();
}

void OfflineStorage::removeFirstOfflineEvents(size_t count) {
    if (count == 0) return;
    if (count >= eventCount) {
        clearOfflineEvents();
        return;
    }
    memmove(eventQueue, eventQueue + count, (eventCount - count) * sizeof(OfflineEvent));
    eventCount -= count;
    saveEventQueueToNvs();
}

void OfflineStorage::resetAll() {
    whitelistVersion = 1;
    whitelist.clear();
    insideMask = 0;
    eventCount = 0;
    reservedEventSlots = 0;
    nextEventSequence = 1;

    prefs.begin("parking_nvs", false);
    prefs.clear();
    prefs.end();
}
