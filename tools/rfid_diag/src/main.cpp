// Chẩn đoán hai RC522 trên PCB DAVT2 (chỉ dùng trong tools/, không phải luồng chạy thật).
// In cấu hình thanh ghi RF và thống kê kết quả lệnh WUPA cho từng đầu đọc, quét lần lượt
// nhiều cấu hình {độ khuếch đại thu, công suất phát} để tìm cấu hình thẻ phản hồi tốt nhất.
#include <Arduino.h>
#include <SPI.h>
#include <MFRC522.h>
#include "config.h"

static MFRC522 readers[2] = {
    MFRC522(Pin::RC522_CS_ENTRY, Pin::RC522_RST),
    MFRC522(Pin::RC522_CS_EXIT, Pin::RC522_RST),
};
static const char *NAMES[2] = {"ENTRY", "EXIT"};

// Cột thống kê: 0=ok, 1=timeout, 2=error, 3=collision, 4=khác.
static uint32_t counts[2][5];
static uint32_t configTotals[2][5];
static unsigned long lastReport = 0;
static unsigned long lastPoll = 0;
static unsigned long configStart = 0;
static uint8_t nextReader = 0;

struct RfConfig {
    byte gain;
    byte cwGsP;
    const char *label;
};

// Mỗi cấu hình chạy 6 giây. CWGsPReg: độ dẫn đầu ra TX khi phát sóng mang (0x20 mặc định, 0x3F tối đa).
static const RfConfig CONFIGS[] = {
    {MFRC522::RxGain_48dB, 0x20, "gain48_tx_mac_dinh"},
    {MFRC522::RxGain_48dB, 0x3F, "gain48_tx_max"},
    {MFRC522::RxGain_43dB, 0x3F, "gain43_tx_max"},
    {MFRC522::RxGain_38dB, 0x3F, "gain38_tx_max"},
    {MFRC522::RxGain_33dB, 0x3F, "gain33_tx_max"},
    {MFRC522::RxGain_23dB, 0x3F, "gain23_tx_max"},
};
static constexpr uint8_t CONFIG_COUNT = sizeof(CONFIGS) / sizeof(CONFIGS[0]);
static uint8_t configIndex = 0;

static void selectOnly(uint8_t i) {
    digitalWrite(i == 0 ? Pin::RC522_CS_EXIT : Pin::RC522_CS_ENTRY, HIGH);
}

static void dumpRegisters(uint8_t i) {
    MFRC522 &r = readers[i];
    selectOnly(i);
    Serial.printf("[DIAG] %s Version=0x%02X TxControl=0x%02X TxASK=0x%02X RFCfg=0x%02X CWGsP=0x%02X "
                  "TMode=0x%02X TPrescaler=0x%02X Mode=0x%02X\n",
                  NAMES[i], r.PCD_ReadRegister(MFRC522::VersionReg),
                  r.PCD_ReadRegister(MFRC522::TxControlReg), r.PCD_ReadRegister(MFRC522::TxASKReg),
                  r.PCD_ReadRegister(MFRC522::RFCfgReg), r.PCD_ReadRegister(MFRC522::CWGsPReg),
                  r.PCD_ReadRegister(MFRC522::TModeReg), r.PCD_ReadRegister(MFRC522::TPrescalerReg),
                  r.PCD_ReadRegister(MFRC522::ModeReg));
}

static void applyConfig(uint8_t idx) {
    for (uint8_t i = 0; i < 2; i++) {
        selectOnly(i);
        readers[i].PCD_SetAntennaGain(CONFIGS[idx].gain);
        readers[i].PCD_WriteRegister(MFRC522::CWGsPReg, CONFIGS[idx].cwGsP);
    }
    memset(configTotals, 0, sizeof(configTotals));
    Serial.printf("[CFG] === %s ===\n", CONFIGS[idx].label);
}

void setup() {
    Serial.begin(115200);
    const unsigned long start = millis();
    while (!Serial && millis() - start < 3000) {}
    pinMode(Pin::RC522_CS_ENTRY, OUTPUT);
    pinMode(Pin::RC522_CS_EXIT, OUTPUT);
    digitalWrite(Pin::RC522_CS_ENTRY, HIGH);
    digitalWrite(Pin::RC522_CS_EXIT, HIGH);
    pinMode(Pin::RC522_RST, OUTPUT);
    digitalWrite(Pin::RC522_RST, LOW);
    delay(20);
    digitalWrite(Pin::RC522_RST, HIGH);
    delay(50);
    SPI.begin(Pin::RC522_SCK, Pin::RC522_MISO, Pin::RC522_MOSI, -1);
    for (uint8_t i = 0; i < 2; i++) {
        selectOnly(i);
        readers[i].PCD_Init();
        pinMode(Pin::RC522_RST, OUTPUT);
        digitalWrite(Pin::RC522_RST, HIGH);
    }
    applyConfig(0);
    dumpRegisters(0);
    dumpRegisters(1);
    configStart = millis();
    Serial.println("[DIAG] Bat dau. Ap the vao dau doc.");
}

void loop() {
    const unsigned long now = millis();
    if (now - lastPoll >= 30) {
        lastPoll = now;
        const uint8_t i = nextReader;
        nextReader ^= 1;
        MFRC522 &r = readers[i];
        selectOnly(i);
        byte atqa[2];
        byte size = sizeof(atqa);
        // WUPA đánh thức cả thẻ đang HALT nên thẻ áp liên tục vẫn được đếm mỗi lượt.
        const MFRC522::StatusCode st = r.PICC_WakeupA(atqa, &size);
        if (st == MFRC522::STATUS_OK) {
            counts[i][0]++;
            if (r.PICC_ReadCardSerial()) {
                Serial.printf("[DIAG] %s THE UID=", NAMES[i]);
                for (byte k = 0; k < r.uid.size; k++) Serial.printf("%02X", r.uid.uidByte[k]);
                Serial.printf(" SAK=0x%02X\n", r.uid.sak);
                r.PICC_HaltA();
            }
        } else if (st == MFRC522::STATUS_TIMEOUT) {
            counts[i][1]++;
        } else if (st == MFRC522::STATUS_ERROR) {
            counts[i][2]++;
        } else if (st == MFRC522::STATUS_COLLISION) {
            counts[i][3]++;
        } else {
            counts[i][4]++;
        }
    }

    if (now - lastReport >= 1000) {
        lastReport = now;
        for (uint8_t i = 0; i < 2; i++) {
            for (uint8_t k = 0; k < 5; k++) configTotals[i][k] += counts[i][k];
            memset(counts[i], 0, sizeof(counts[i]));
        }
        if (now - configStart >= 6000) {
            for (uint8_t i = 0; i < 2; i++) {
                Serial.printf("[CFG] %s %s: ok=%lu timeout=%lu error=%lu collision=%lu other=%lu\n",
                              CONFIGS[configIndex].label, NAMES[i],
                              (unsigned long)configTotals[i][0], (unsigned long)configTotals[i][1],
                              (unsigned long)configTotals[i][2], (unsigned long)configTotals[i][3],
                              (unsigned long)configTotals[i][4]);
            }
            configIndex = (configIndex + 1) % CONFIG_COUNT;
            configStart = now;
            applyConfig(configIndex);
        }
    }
}
