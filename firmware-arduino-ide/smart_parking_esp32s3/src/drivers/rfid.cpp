#include "rfid.h"

RfidDriver rfidDriver;

RfidDriver::RfidDriver()
    : mfrc522Entry(Pin::RC522_CS_ENTRY, Pin::RC522_RST),
      mfrc522Exit(Pin::RC522_CS_EXIT, Pin::RC522_RST),
      lastEntryUID(""),
      lastEntryScanTime(0),
      lastExitUID(""),
      lastExitScanTime(0),
      lastPollTime(0),
      nextGate(GATE_ENTRY),
      pendingEntryUID(""),
      pendingExitUID(""),
      readerHealth{Health::UNKNOWN, Health::UNKNOWN},
      invalidHealthReads{0, 0},
      validHealthReads{0, 0},
      lastHealthProbe{0, 0} {}

void RfidDriver::init() {
    // 1. Cấu hình các chân CS lên mức HIGH trước để vô hiệu hóa bus SPI
    pinMode(Pin::RC522_CS_ENTRY, OUTPUT);
    digitalWrite(Pin::RC522_CS_ENTRY, HIGH);

    pinMode(Pin::RC522_CS_EXIT, OUTPUT);
    digitalWrite(Pin::RC522_CS_EXIT, HIGH);

    // 2. Thực hiện xung Reset cứng (Hardware Reset) cho RC522 để chip luôn ở trạng thái sạch
    pinMode(Pin::RC522_RST, OUTPUT);
    digitalWrite(Pin::RC522_RST, LOW);
    delay(20);
    digitalWrite(Pin::RC522_RST, HIGH);
    delay(50);

    // 3. Khởi tạo bus SPI chung
    SPI.begin(Pin::RC522_SCK, Pin::RC522_MISO, Pin::RC522_MOSI, -1);
    delay(10);

    // 4. Khởi tạo đầu đọc Cổng Vào
    bool entryOnline = initReader(GATE_ENTRY);

    // 5. Khởi tạo đầu đọc Cổng Ra (nếu có lắp)
    bool exitOnline = initReader(GATE_EXIT);

    // MFRC522::PCD_Init() để chân RST ở INPUT (thả nổi). Nhiễu servo/WiFi có thể kéo RST
    // xuống LOW, chip reset về thanh ghi mặc định (anten tắt) nên không đọc được thẻ.
    // Giữ RST ở mức HIGH chủ động suốt thời gian chạy.
    pinMode(Pin::RC522_RST, OUTPUT);
    digitalWrite(Pin::RC522_RST, HIGH);

    readerHealth[0] = entryOnline ? Health::ONLINE : Health::UNKNOWN;
    readerHealth[1] = exitOnline ? Health::ONLINE : Health::UNKNOWN;

    // Mặc định luôn ưu tiên GATE_ENTRY
    nextGate = GATE_ENTRY;

    Serial.printf("[RFID] KHOI TAO XONG: ENTRY=%s (CS=%u), EXIT=%s (CS=%u)\n",
                  entryOnline ? "ONLINE" : "UNKNOWN", Pin::RC522_CS_ENTRY,
                  exitOnline ? "ONLINE" : "UNKNOWN", Pin::RC522_CS_EXIT);
}

bool RfidDriver::initReader(GateType gate) {
    MFRC522 &reader = (gate == GATE_ENTRY) ? mfrc522Entry : mfrc522Exit;
    uint8_t csPin = (gate == GATE_ENTRY) ? Pin::RC522_CS_ENTRY : Pin::RC522_CS_EXIT;
    uint8_t otherCsPin = (gate == GATE_ENTRY) ? Pin::RC522_CS_EXIT : Pin::RC522_CS_ENTRY;
    const char *gateName = (gate == GATE_ENTRY) ? "ENTRY" : "EXIT";

    digitalWrite(otherCsPin, HIGH);
    digitalWrite(csPin, HIGH);
    delay(5);

    reader.PCD_Init();
    delay(10);
    reader.PCD_SetAntennaGain(MFRC522::RxGain_max);

    byte version = reader.PCD_ReadRegister(MFRC522::VersionReg);
    bool online = (version != 0x00 && version != 0xFF);

    Serial.printf("[RFID] %s CS=GPIO%u version=0x%02X -> %s\n",
                  gateName, csPin, version, online ? "ONLINE" : "OFFLINE");
    return online;
}

String RfidDriver::formatUID(MFRC522::Uid *uid) {
    String str = "";
    str.reserve(uid->size * 2);
    for (byte i = 0; i < uid->size; i++) {
        if (uid->uidByte[i] < 0x10) {
            str += "0";
        }
        str += String(uid->uidByte[i], HEX);
    }
    str.toUpperCase();
    return str;
}

void RfidDriver::tick(unsigned long now, bool pollEntry, bool pollExit) {
    if (now - lastPollTime < Timing::RFID_POLL_MS) return;
    lastPollTime = now;

    // Mot luot / 30ms, quay lai cung cong danh nghia / 60ms.
    // Khong bo cong EXIT chi vi VersionReg loi luc khoi dong.
    GateType gate = nextGate;
    nextGate = (gate == GATE_ENTRY) ? GATE_EXIT : GATE_ENTRY;
    probeReader(gate, now);

    bool shouldPoll = (gate == GATE_ENTRY) ? pollEntry : pollExit;
    String &pending = (gate == GATE_ENTRY) ? pendingEntryUID : pendingExitUID;

    if (shouldPoll && pending.length() == 0 && getReaderHealth(gate) != Health::OFFLINE) {
        String uid;
        if (pollReader(gate, uid, now)) {
            if (gate == GATE_ENTRY) pendingEntryUID = uid;
            else pendingExitUID = uid;
        }
    }
}

void RfidDriver::recoverRegisters(MFRC522 &reader) {
    // Phuc hoi mem cac thanh ghi, khong reset chan RST dung chung,
    // khong PCD_Init() hay delay() trong loop.
    reader.PCD_WriteRegister(MFRC522::TModeReg, 0x80);
    reader.PCD_WriteRegister(MFRC522::TPrescalerReg, 0xA9);
    reader.PCD_WriteRegister(MFRC522::TReloadRegH, 0x03);
    reader.PCD_WriteRegister(MFRC522::TReloadRegL, 0xE8);
    reader.PCD_WriteRegister(MFRC522::TxASKReg, 0x40);
    reader.PCD_WriteRegister(MFRC522::ModeReg, 0x3D);
    reader.PCD_AntennaOn();
    reader.PCD_SetAntennaGain(MFRC522::RxGain_max);
}

void RfidDriver::probeReader(GateType gate, unsigned long now) {
    const uint8_t i = gate == GATE_ENTRY ? 0 : 1;
    if (now - lastHealthProbe[i] < 2000UL) return;
    lastHealthProbe[i] = now;
    MFRC522 &reader = i == 0 ? mfrc522Entry : mfrc522Exit;
    digitalWrite(i == 0 ? Pin::RC522_CS_EXIT : Pin::RC522_CS_ENTRY, HIGH);
    const byte version = reader.PCD_ReadRegister(MFRC522::VersionReg);
    const bool valid = version != 0x00 && version != 0xFF;
    const Health old = readerHealth[i];
    if (valid) {
        invalidHealthReads[i] = 0;
        if (validHealthReads[i] < 3) ++validHealthReads[i];
        if (old != Health::ONLINE && validHealthReads[i] == 1) {
            recoverRegisters(reader);
        } else {
            // VersionReg vẫn hợp lệ sau khi chip tự reset (sụt áp, nhiễu RST) nhưng cấu hình
            // timer/anten đã về mặc định: phải khôi phục, nếu không sẽ không bao giờ thấy thẻ.
            const byte tMode = reader.PCD_ReadRegister(MFRC522::TModeReg);
            const byte tPrescaler = reader.PCD_ReadRegister(MFRC522::TPrescalerReg);
            const byte txControl = reader.PCD_ReadRegister(MFRC522::TxControlReg);
            if (tMode != 0x80 || tPrescaler != 0xA9 || (txControl & 0x03) != 0x03) {
                Serial.printf("[RFID_HEALTH] %s mat cau hinh (TMode=0x%02X TPrescaler=0x%02X TxControl=0x%02X) -> khoi phuc\n",
                              i == 0 ? "ENTRY" : "EXIT", tMode, tPrescaler, txControl);
                recoverRegisters(reader);
            }
        }
        if (validHealthReads[i] >= 2) readerHealth[i] = Health::ONLINE;
    } else {
        validHealthReads[i] = 0;
        if (invalidHealthReads[i] < 3) ++invalidHealthReads[i];
        if (invalidHealthReads[i] >= 3) readerHealth[i] = Health::OFFLINE;
        else readerHealth[i] = Health::UNKNOWN;
    }
    if (old != readerHealth[i]) {
        const char *label = readerHealth[i] == Health::ONLINE ? "ONLINE" :
                            readerHealth[i] == Health::OFFLINE ? "OFFLINE" : "UNKNOWN";
        Serial.printf("[RFID_HEALTH] %s VersionReg=0x%02X status=%s failures=%u\n",
                      i == 0 ? "ENTRY" : "EXIT", version, label, invalidHealthReads[i]);
    }
}

bool RfidDriver::pollReader(GateType gate, String &outUID, unsigned long now) {
    MFRC522 &reader = (gate == GATE_ENTRY) ? mfrc522Entry : mfrc522Exit;
    uint8_t otherCsPin = (gate == GATE_ENTRY) ? Pin::RC522_CS_EXIT : Pin::RC522_CS_ENTRY;

    // Luôn đảm bảo đầu đọc còn lại bị thả nổi / ngắt SPI CS
    digitalWrite(otherCsPin, HIGH);

    // Khong PCD_Init() trong loop vi ham nay co delay() va reset chung.

    // 1. Kiểm tra có thẻ mới xuất hiện trước đầu đọc
    if (!reader.PICC_IsNewCardPresent()) {
        return false;
    }

    // 2. Đọc số Serial UID của thẻ
    if (!reader.PICC_ReadCardSerial()) {
        return false;
    }

    String uidStr = formatUID(&(reader.uid));

    // Đưa thẻ vào trạng thái Halt và dừng mã hóa
    reader.PICC_HaltA();
    reader.PCD_StopCrypto1();

    // 3. Kiểm tra chống quẹt trùng lặp trong thời gian cooldown
    if (gate == GATE_ENTRY) {
        if (uidStr == lastEntryUID && (now - lastEntryScanTime < Timing::RFID_COOLDOWN_MS)) {
            return false;
        }
        lastEntryUID = uidStr;
        lastEntryScanTime = now;
    } else {
        if (uidStr == lastExitUID && (now - lastExitScanTime < Timing::RFID_COOLDOWN_MS)) {
            return false;
        }
        lastExitUID = uidStr;
        lastExitScanTime = now;
    }

    outUID = uidStr;
    Serial.printf("[RFID] >>> QUET THANH CONG <<< Gate=%s UID=%s (size=%u)\n",
                  (gate == GATE_ENTRY) ? "ENTRY" : "EXIT",
                  uidStr.c_str(),
                  reader.uid.size);
    return true;
}

bool RfidDriver::scanCard(GateType gate, String &outUID) {
    String &pending = (gate == GATE_ENTRY) ? pendingEntryUID : pendingExitUID;
    if (pending.length() == 0) return false;
    outUID = pending;
    pending = "";
    return true;
}

void RfidDriver::resetCooldown(GateType gate) {
    if (gate == GATE_ENTRY) {
        lastEntryUID = "";
        lastEntryScanTime = 0;
    } else {
        lastExitUID = "";
        lastExitScanTime = 0;
    }
}

void RfidDriver::clearPending(GateType gate) {
    if (gate == GATE_ENTRY) pendingEntryUID = "";
    else pendingExitUID = "";
}

void RfidDriver::requestHealthCheck() {
    // PCB DAVT2 cấp VCC servo từ cùng ray 3V3 với hai RC522: sau mỗi lần servo chạy,
    // kiểm tra lại thanh ghi ngay ở lượt quét kế tiếp thay vì chờ chu kỳ 2s.
    const unsigned long now = millis();
    lastHealthProbe[0] = now - 2000UL;
    lastHealthProbe[1] = now - 2000UL;
}

bool RfidDriver::isReaderOnline(GateType gate) const {
    return getReaderHealth(gate) == Health::ONLINE;
}

RfidDriver::Health RfidDriver::getReaderHealth(GateType gate) const {
    return readerHealth[gate == GATE_ENTRY ? 0 : 1];
}
