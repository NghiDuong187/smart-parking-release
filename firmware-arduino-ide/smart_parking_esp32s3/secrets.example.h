#ifndef SECRETS_EXAMPLE_H
#define SECRETS_EXAMPLE_H

// Cấu hình Wi-Fi và Backend Server mẫu
#define WIFI_SSID           "YOUR_WIFI_SSID"
#define WIFI_PASSWORD       "YOUR_WIFI_PASSWORD"

#define WS_HOST             "192.168.1.100"
#define WS_PORT             8000
#define WS_PATH             "/ws/device"

// Gửi qua header X-Device-Token khi nối WebSocket
#define DEVICE_TOKEN        "CHANGE_ME_SAME_AS_BACKEND_DEVICE_TOKEN"
// Khóa HMAC ký lệnh v2 (GATE_CMD/FIRE_RESET/DATA_RESET/WHITELIST_SYNC), phải trùng GATE_CMD_SECRET trong backend/.env
#define GATE_CMD_SECRET     "CHANGE_ME_SAME_AS_BACKEND_GATE_CMD_SECRET"
#define DEVICE_ID           "esp32s3-01"
#define FW_VERSION          "1.0.0"

#endif // SECRETS_EXAMPLE_H
