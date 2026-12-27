#include "lcd.h"

LcdDriver lcdDriver;

LcdDriver::LcdDriver()
    : lcd(Config::LCD_I2C_ADDR, 16, 2),
      currentLine1(""),
      currentLine2(""),
      available(false) {}

// LCD mất nguồn 5V thì PCF8574 kéo SDA/SCL xuống thấp: mỗi lần ghi I2C chờ hết timeout và
// lcd.init() (hàng trăm lần ghi) làm setup() treo hơn 80s (log thật 2026-12-07). Vì vậy kiểm tra
// bus và địa chỉ LCD trước, LCD hỏng thì hệ thống vẫn chạy không có màn hình.
void LcdDriver::init() {
    available = false;
    if (!busLinesHigh()) {
        recoverBus();
        if (!busLinesHigh()) {
            Serial.printf("[LCD] Bus I2C bi keo thap (SDA=%d SCL=%d): LCD mat nguon/chap day, bo qua LCD\n",
                          digitalRead(Pin::LCD_SDA), digitalRead(Pin::LCD_SCL));
            return;
        }
    }

    // Khởi tạo bus I2C với chân SDA và SCL cố định của ESP32-S3
    Wire.begin(Pin::LCD_SDA, Pin::LCD_SCL);
    Wire.setTimeOut(Config::LCD_I2C_TIMEOUT_MS);
    if (!probe()) {
        Serial.printf("[LCD] Khong phan hoi tai 0x%02X: bo qua LCD\n", Config::LCD_I2C_ADDR);
        return;
    }

    available = true;
    lcd.init();
    lcd.backlight();
    lcd.clear();
    Serial.printf("[LCD] OK tai 0x%02X\n", Config::LCD_I2C_ADDR);

    showLines("SMART PARKING", "KHOI DONG...");
}

bool LcdDriver::busLinesHigh() {
    pinMode(Pin::LCD_SDA, INPUT_PULLUP);
    pinMode(Pin::LCD_SCL, INPUT_PULLUP);
    delayMicroseconds(20);
    return digitalRead(Pin::LCD_SDA) == HIGH && digitalRead(Pin::LCD_SCL) == HIGH;
}

void LcdDriver::recoverBus() {
    // SCL kéo xuống bằng open-drain, thả ra bằng pull-up: không bao giờ đẩy 3.3V vào dây đang bị giữ.
    pinMode(Pin::LCD_SDA, INPUT_PULLUP);
    pinMode(Pin::LCD_SCL, OUTPUT_OPEN_DRAIN);
    for (uint8_t i = 0; i < 9; ++i) {
        digitalWrite(Pin::LCD_SCL, LOW);
        delayMicroseconds(5);
        digitalWrite(Pin::LCD_SCL, HIGH);
        delayMicroseconds(5);
    }
    // Điều kiện STOP: SDA lên cao khi SCL đang cao.
    pinMode(Pin::LCD_SDA, OUTPUT_OPEN_DRAIN);
    digitalWrite(Pin::LCD_SDA, LOW);
    delayMicroseconds(5);
    digitalWrite(Pin::LCD_SDA, HIGH);
    delayMicroseconds(5);
    pinMode(Pin::LCD_SDA, INPUT_PULLUP);
    pinMode(Pin::LCD_SCL, INPUT_PULLUP);
}

bool LcdDriver::probe() {
    Wire.beginTransmission(Config::LCD_I2C_ADDR);
    return Wire.endTransmission() == 0;
}

bool LcdDriver::ensureReady() {
    if (!available) return false;
    if (probe()) return true;
    // Một lần dò tốn tối đa LCD_I2C_TIMEOUT_MS; tắt LCD để các lần ghi sau không chặn loop().
    available = false;
    Serial.printf("[LCD] MAT KET NOI tai 0x%02X: tat LCD den lan khoi dong sau\n", Config::LCD_I2C_ADDR);
    return false;
}

String LcdDriver::sanitizeAscii(const String &input) {
    String out = "";
    out.reserve(16);

    for (size_t i = 0; i < input.length() && out.length() < 16; i++) {
        char c = input.charAt(i);
        // Chỉ chấp nhận ký tự in được ASCII từ 32 đến 126
        if (c >= 32 && c <= 126) {
            out += c;
        } else {
            out += ' ';
        }
    }

    // Đệm khoảng trắng cho đủ 16 ký tự để ghi đè nội dung cũ mà không cần gọi clear()
    while (out.length() < 16) {
        out += ' ';
    }
    return out;
}

void LcdDriver::showLines(const String &line1, const String &line2) {
    String clean1 = sanitizeAscii(line1);
    String clean2 = sanitizeAscii(line2);

    // Chỉ chạm bus I2C khi nội dung đổi, và dò LCD trước khi ghi.
    if (clean1 == currentLine1 && clean2 == currentLine2) return;
    if (!ensureReady()) return;

    if (clean1 != currentLine1) {
        lcd.setCursor(0, 0);
        lcd.print(clean1);
        currentLine1 = clean1;
    }

    if (clean2 != currentLine2) {
        lcd.setCursor(0, 1);
        lcd.print(clean2);
        currentLine2 = clean2;
    }
}

void LcdDriver::showDefault(uint8_t availableSlots, uint8_t totalSlots) {
    String l1 = "TRONG: " + String(availableSlots) + "/" + String(totalSlots);
    String l2 = (availableSlots > 0) ? "XIN MOI VAO" : "BAI XE DA DAY";
    showLines(l1, l2);
}

void LcdDriver::showIdle(uint8_t availableSlots, bool online) {
    // Số chỗ theo IR ô đỗ; Backend vẫn là nơi quyết định LOT_FULL khi online.
    const String l1 = online ? "MOI QUET THE" : "OFFLINE-QUET THE";
    const String l2 = availableSlots > 0
        ? "CON TRONG: " + String(availableSlots) + "/" + String(Config::TOTAL_SLOTS)
        : String("BAI XE DA DAY");
    showLines(l1, l2);
}

void LcdDriver::showFireAlert() {
    showLines("*** BAO CHAY ***", "MO TOAN BO CONG");
}

void LcdDriver::clear() {
    if (ensureReady()) lcd.clear();
    currentLine1 = "";
    currentLine2 = "";
}
