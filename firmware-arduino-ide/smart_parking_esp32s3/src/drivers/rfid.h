#ifndef DRIVER_RFID_H
#define DRIVER_RFID_H

#include <Arduino.h>
#include <SPI.h>
#include <MFRC522.h>
#include "../../config.h"
#include "../../system_state.h"

/**
 * @file rfid.h
 * @brief Điều khiển 2 đầu đọc thẻ RFID MFRC522 chung bus SPI, quét luân phiên.
 */

class RfidDriver {
public:
    enum class Health : uint8_t { UNKNOWN, ONLINE, OFFLINE };
    RfidDriver();
    void init();
    void tick(unsigned long now, bool pollEntry, bool pollExit);
    bool scanCard(GateType gate, String &outUID);
    void resetCooldown(GateType gate);
    // Bỏ UID đã quét nhưng FSM chưa nhận (vd thẻ quẹt trong lúc báo cháy).
    void clearPending(GateType gate);
    void requestHealthCheck();
    bool isReaderOnline(GateType gate) const;
    Health getReaderHealth(GateType gate) const;

private:
    MFRC522 mfrc522Entry;
    MFRC522 mfrc522Exit;

    String lastEntryUID;
    unsigned long lastEntryScanTime;

    String lastExitUID;
    unsigned long lastExitScanTime;
    unsigned long lastPollTime;
    GateType nextGate;
    String pendingEntryUID;
    String pendingExitUID;
    Health readerHealth[2];
    uint8_t invalidHealthReads[2];
    uint8_t validHealthReads[2];
    unsigned long lastHealthProbe[2];

    String formatUID(MFRC522::Uid *uid);
    bool initReader(GateType gate);
    bool pollReader(GateType gate, String &outUID, unsigned long now);
    void probeReader(GateType gate, unsigned long now);
    void recoverRegisters(MFRC522 &reader);
};

extern RfidDriver rfidDriver;

#endif // DRIVER_RFID_H
