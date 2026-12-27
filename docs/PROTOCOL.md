# docs/PROTOCOL.md — Giao thức JSON (v1)

Mọi message là một JSON object, có `"v":1` và `"type"`. Backend kiểm tra schema bằng Pydantic. Trường thừa hoặc trường thiếu đều làm message sai schema; Backend log lỗi rồi bỏ message.

## Quy ước chung
- Kết nối thiết bị: `ws://<host>:8000/ws/device` kèm header `X-Device-Token: <DEVICE_TOKEN>` (bắt buộc). Firmware từ `U1-20261114.1` gửi token qua header để token không lọt vào access log; Backend vẫn nhận dạng cũ `?token=<DEVICE_TOKEN>` cho firmware cũ và công cụ kiểm thử. Ngay sau khi nối, thiết bị **phải** gửi `DEVICE_HELLO` trước mọi bản tin khác: Backend cần `boot_id` để ký lệnh.
- Dashboard mở trực tiếp từ `http://127.0.0.1:8000` hoặc `http://localhost:8000`: Backend cấp cookie phiên `HttpOnly`, `SameSite=Strict` chỉ cho kết nối loopback thực tế. WebSocket `/ws/dashboard` và API điều khiển sử dụng cookie phiên kèm kiểm tra cùng origin. Không cần nhập token trên giao diện.
- Khi truy cập từ máy khác, Dashboard vẫn cần token qua `/ws/dashboard?token=<DASHBOARD_TOKEN>` và header API `X-Token`; có thể nạp Dashboard qua URL `/?token=<DASHBOARD_TOKEN>` (tham số URL được JavaScript xóa khỏi thanh địa chỉ ngay sau khi đọc). Không cấp cookie nội bộ cho kết nối mạng LAN.
- ESP32 không có RTC: message từ thiết bị mang `uptime_ms` (số nguyên). Backend tự gắn `timestamp` (ISO8601, múi giờ +07:00) khi nhận. Backend gửi `server_time` trong `HELLO_ACK`.
- `transaction_id` do **ESP32 sinh**: `"{EN|EX}-{boot_id 4 hex}-{counter 4 số}"`, ví dụ `EN-3F2A-0007`. `boot_id` ngẫu nhiên mỗi lần khởi động.
- UID RFID: chuỗi HEX in hoa, không dấu cách, ví dụ `"DEADBEEF"`.
- `gate`: `"ENTRY"` hoặc `"EXIT"`.
- `gate` trong `RFID_EVENT` là vị trí RC522 và barrier vật lý. Cả hai RC522 đều có thể xử lý xe vào hoặc xe ra linh hoạt (Phương án B đã được phê duyệt): backend dùng phiên PARKED đang hoạt động của UID để quyết định: nếu UID đã có phiên PARKED thì thực hiện `CHECK_OUT`, nếu chưa có thì thực hiện `CHECK_IN`. Barrier được mở (khi cho phép) luôn là barrier tại `gate` đã quét. Camera OCR luôn là camera cùng vị trí reader đã quét. Khi mất kết nối Backend, chỉ thẻ trong whitelist NVS được qua; ESP32 dùng danh sách `inside` (thẻ đang trong bãi, do Backend gửi trong `WHITELIST_SYNC` và cập nhật cục bộ sau mỗi lượt PASSED) để biết lượt kế tiếp là vào (cần còn chỗ theo IR ô đỗ) hay ra.
- Camera OCR phải là camera cùng vị trí với RC522 đã quét. Không dùng kết quả OCR cache hoặc camera từ cổng kia để quyết định giao dịch này.
- Các trường `code` (lý do): `OK, CARD_DISABLED, ALREADY_INSIDE, LOT_FULL, NO_SESSION, PLATE_MISMATCH, AI_ERROR, SERVER_BUSY, REVIEW_PENDING, REVIEW_REJECTED, REVIEW_TIMEOUT, FIRE, OFFLINE_ALLOW, ENROLL_CAPTURED`.
- ESP32 gửi lại cùng `RFID_EVENT` theo `transaction_id` khi chưa nhận kết quả; Backend
  loại trùng và phát lại kết quả đã lưu trong cache khi có. Nếu hàng đợi xử lý đã đầy,
  Backend trả `VERIFY_RESULT` với `code=SERVER_BUSY`.

## A. Thiết bị → Backend (`/ws/device`)

**DEVICE_HELLO** (ngay sau khi kết nối)
```json
{"v":1,"type":"DEVICE_HELLO","device_id":"esp32s3-01","fw_version":"P1-20261024.1","boot_id":"3F2A","whitelist_version":3,"reset_reason":"POWERON"}
```
`reset_reason` (tùy chọn, firmware từ `U1-20261201.3`) là nguyên nhân lần khởi động gần nhất theo `esp_reset_reason()`: `POWERON, EXT, SW, PANIC, INT_WDT, TASK_WDT, WDT, DEEPSLEEP, BROWNOUT, SDIO, UNKNOWN`. Backend ghi SystemEvent `DEVICE_BOOT` một lần cho mỗi `boot_id`; `BROWNOUT`, `PANIC` và các watchdog là reset bất thường (mức `CRITICAL`, Dashboard cảnh báo).
**HEARTBEAT** (mỗi 5 giây)
```json
{"v":1,"type":"HEARTBEAT","uptime_ms":123456,"rssi":-58,"entry_state":"IDLE","exit_state":"IDLE","fire":false,"queued_events":0,"rfid_entry_online":true,"rfid_exit_online":true}
```
`rfid_entry_online` và `rfid_exit_online` phản ánh kiểm tra reader khi chạy, có ba giá trị JSON: `true` (ONLINE: VersionReg hợp lệ), `false` (OFFLINE: nhiều lần kiểm tra lỗi liên tiếp), `null` (UNKNOWN: chưa đủ bằng chứng). Firmware kiểm tra VersionReg có giới hạn; không tự đổi sang OFFLINE chỉ vì chưa quét được UID. Backend chỉ cho phép định tuyến một đầu đọc khi đầu còn lại có giá trị `false` tường minh; `null`/trường thiếu không kích hoạt fallback. Heartbeat cũ không có hai trường vẫn được nhận, và không ghi đè giá trị reader đã biết trong cache.
**RFID_EVENT**
```json
{"v":1,"type":"RFID_EVENT","transaction_id":"EN-3F2A-0007","gate":"ENTRY","uid":"DEADBEEF","uptime_ms":123456}
```
RFID được quét độc lập với toàn bộ cảm biến IR; IR không phải điều kiện để tạo `RFID_EVENT`.

**PASS_EVENT** (kết quả xe qua cổng)
```json
{"v":1,"type":"PASS_EVENT","transaction_id":"EN-3F2A-0007","gate":"ENTRY","result":"PASSED","uptime_ms":125000}
```
`result` ∈ `PASSED | NO_VEHICLE | BLOCKED`.
Backend là nơi **chốt phiên theo PASS_EVENT** và luôn trả `ACK` (`ref=transaction_id`, `ok:true`) cho mỗi PASS_EVENT, kể cả bản gửi lại hoặc transaction đã xử lý. Firmware giữ PASS_EVENT chưa được ACK trong RAM và gửi lại như `RFID_EVENT`.
- `PASSED`: phiên `PENDING_IN` chuyển `PARKED`; phiên `PARKED` có `pending_action='OUT'` chuyển `EXITED`.
- `NO_VEHICLE`: hủy phiên `PENDING_IN` (`CANCELED`) hoặc bỏ trạng thái chờ ra (giữ `PARKED`); ghi SystemEvent `WARN`. Backend giữ `pending_tx` (và với lượt ra, giữ cả biển ra/giờ ra/phí đã chốt): nếu barrier mở lại vì IR chống kẹt bị che và xe đi qua, `PASSED` đến sau cho cùng giao dịch vẫn khôi phục phiên (`LATE_IN_RECOVERED` → `PARKED`, `LATE_OUT_RECOVERED` → `EXITED`). Quẹt thẻ ra lại thì giao dịch mới ghi đè dữ liệu này.
- `BLOCKED`: gia hạn thêm `PENDING_PASS_TIMEOUT_S` (30 giây), chưa chốt.
- Quá `PENDING_PASS_TIMEOUT_S` không có PASSED: hoàn tác như `NO_VEHICLE` và ghi `WARN`.

**MANUAL_OPEN** (nút BT1/BT2 mở cổng tay; thông báo, không cần ACK)
```json
{"v":1,"type":"MANUAL_OPEN","gate":"ENTRY","source":"BUTTON","uptime_ms":126000}
```
Backend ghi SystemEvent `WARN` và phát cho Dashboard.

**GATE_STATE** (khi FSM đổi trạng thái hoặc IR chống kẹt đổi mức ổn định; gửi cả hai cổng khi WebSocket kết nối lại)
```json
{"v":1,"type":"GATE_STATE","gate":"ENTRY","fsm_state":"WAIT_PASS","barrier":"OPEN","angle":90,"pass_blocked":false}
```
`pass_blocked` là trạng thái cảm biến IR chống kẹt tại cổng tương ứng (GPIO16/21, active LOW).
Khi chỉ có IR thay đổi, firmware giữ nguyên `fsm_state`, `barrier`, `angle` và gửi `pass_blocked` mới sau debounce 25 ms. Kiểm tra chống kẹt của barrier vẫn đọc GPIO trực tiếp để phản ứng tức thời.
Backend chuyển tiếp `GATE_STATE` với `timestamp` từ đồng hồ máy chủ và lưu `pass_updated_at` trong `STATE_SNAPSHOT`. Khi thiết bị ngắt kết nối, cache IR và reader bị xóa về chưa biết; khi nối lại firmware gửi snapshot cả hai IR độc lập FSM. `angle` là góc điều khiển ước tính, không phải cảm biến góc thật của SG90.
**SLOT_UPDATE** (khi có thay đổi)
```json
{"v":1,"type":"SLOT_UPDATE","slots":{"s1":0,"s2":1,"s3":0,"s4":0},"available":3}
```
(1 = có xe, 0 = trống.) Dữ liệu này đến từ bốn IR ô đỗ GPIO4/5/6/15 và chỉ dùng cho trạng thái chỗ đỗ/số chỗ trống.

**LIGHT_STATE**
```json
{"v":1,"type":"LIGHT_STATE","on":true,"ldr":812,"mode":"AUTO"}
```
**FIRE_ALERT**
```json
{"v":1,"type":"FIRE_ALERT","active":true,"uptime_ms":130000}
```
**ACK** (cho `GATE_CMD`, `FIRE_RESET`, `WHITELIST_SYNC`)
```json
{"v":1,"type":"ACK","ref":"cmd-0012","ok":true,"detail":""}
```
**OFFLINE_BATCH** (gửi bù sau khi nối lại; Backend xử lý idempotent theo `event_id`)
```json
{"v":1,"type":"OFFLINE_BATCH","batch_id":"BATCH-3F2A-0001","events":[{"event_id":"off-3F2A-0001","gate":"ENTRY","uid":"DEADBEEF","transaction_id":"EN-3F2A-0007","result":"PASSED","offline_uptime_ms":99000,"offline":true}]}
```
`transaction_id` của sự kiện offline là mã giao dịch ESP32 đã sinh. Nếu Backend đã biết transaction này thì sự kiện chỉ xác nhận `PASSED` cho phiên tương ứng; nếu chưa biết thì xử lý theo luồng offline (suy chiều từ phiên PARKED của UID, thời điểm ghi `NULL` kèm cờ `time_uncertain`).
Firmware chỉ xóa batch khỏi NVS sau khi nhận `ACK` có `ref` bằng `batch_id` và `ok:true`.

## B. Backend → Thiết bị

**HELLO_ACK**
```json
{"v":1,"type":"HELLO_ACK","server_time":"2026-10-05T09:30:00+07:00","config":{"heartbeat_ms":5000,"verify_timeout_ms":20000,"review_timeout_ms":60000},"whitelist_version":3}
```
**VERIFY_RESULT**
```json
{"v":1,"type":"VERIFY_RESULT","transaction_id":"EN-3F2A-0007","action":"CHECK_IN","allow":true,"code":"OK","reason":"Hợp lệ","plate":"43A-123.45","lcd":["XIN MOI VAO","43A-12345"]}
```
`lcd` là 2 dòng ASCII không dấu, tối đa 16 ký tự mỗi dòng.
`action` là `CHECK_IN` hoặc `CHECK_OUT` do Backend quyết định; `EN`/`EX` trong `transaction_id` vẫn định danh reader vật lý. Firmware dùng `transaction_id` để chọn FSM/barrier. Dashboard hiển thị riêng nghiệp vụ và cổng quét.

Khi Dashboard đang mở phiên lấy UID để đăng ký thẻ, RFID_EVENT kế tiếp được dùng **chỉ để đọc UID**. Backend trả `VERIFY_RESULT` với `allow:false`, `code:"ENROLL_CAPTURED"` để firmware thoát khỏi trạng thái chờ mà không mở barrier. Giao dịch này không chạy OCR, không tạo/đóng ParkingSession và không được coi là lượt xe vào/ra.

**REVIEW_PENDING** (giữ cổng, gia hạn timeout)
```json
{"v":1,"type":"REVIEW_PENDING","transaction_id":"EX-3F2A-0003","timeout_s":60}
```
Backend gửi message này thay vì `VERIFY_RESULT` khi model/camera/OCR lỗi hoặc confidence thấp. Bản tin `REVIEW_REQUIRED` cho Dashboard có thêm `action` (`CHECK_IN`/`CHECK_OUT`); khi duyệt, backend dùng `action` đã lưu, không suy ra nghiệp vụ từ `gate`.
Database chưa tạo hoặc đóng session trong lúc chờ. Sau quyết định của nhân viên, Backend gửi
`VERIFY_RESULT` cuối cùng với `OK`, `REVIEW_REJECTED` hoặc `REVIEW_TIMEOUT`.
**Xác thực lệnh từ Backend (ký lệnh v2).** Mọi lệnh có tác dụng vật lý hoặc thay đổi dữ liệu NVS — `GATE_CMD`, `FIRE_RESET`, `DATA_RESET`, `DEVICE_REBOOT`, `WHITELIST_SYNC` — mang trường `token`:

```
token = hex(HMAC-SHA256(GATE_CMD_SECRET, "boot_id|type|cmd_id|arg1|arg2"))
```

| `type` | `arg1` | `arg2` |
|---|---|---|
| `GATE_CMD` | `gate` | `command` |
| `LIGHT_CMD` | `mode` | rỗng |
| `FIRE_RESET`, `DATA_RESET`, `DEVICE_REBOOT` | rỗng | rỗng |
| `WHITELIST_SYNC` | `version` (số thập phân) | `uids` nối bằng `,` + `;` + `inside` nối bằng `,` (đúng thứ tự trong mảng) |

- `boot_id` là giá trị trong `DEVICE_HELLO` gần nhất của kết nối hiện tại: lệnh bị bắt lại mất hiệu lực khi ESP32 khởi động lại. Chưa có HELLO thì Backend không ký được và trả `DEVICE_NOT_READY`.
- `type` nằm trong chuỗi ký nên chữ ký của loại lệnh này không dùng được cho loại khác (vd `FIRE_RESET` → `DATA_RESET`).
- Firmware kiểm tra bằng mbedtls, so sánh thời gian không đổi. Sai/thiếu token: `ACK ok:false detail:BAD_TOKEN`, không thực thi. Firmware nhớ 16 `cmd_id` gần nhất trong lần khởi động: trùng thì `ACK ok:false detail:REPLAY`. Vì vậy Backend sinh `cmd_id` duy nhất cho mọi lệnh (kể cả `WHITELIST_SYNC`).
- Dashboard không giữ khóa; chỉ Backend ký sau khi đã xác thực người gọi.

**GATE_CMD** (mở/đóng khẩn cấp)
```json
{"v":1,"type":"GATE_CMD","cmd_id":"cmd-0012","gate":"ENTRY","command":"OPEN","token":"<hex HMAC-SHA256>"}
```
`command` ∈ `OPEN | CLOSE`. CLOSE bị từ chối (ACK `ok:false`) nếu IR chống kẹt tại cổng đang bị che. OPEN khi chưa có quyết định hợp lệ (đang chờ xác thực, lỗi, sai biển) làm firmware bỏ giao dịch đó, nên xe đi qua không sinh `PASSED` cho giao dịch bị từ chối.

**LIGHT_CMD** (Dashboard → Backend → ESP32, điều khiển đèn bãi xe GPIO47)
```json
{"v":1,"type":"LIGHT_CMD","cmd_id":"light-0014","mode":"ON","token":"<hex HMAC-SHA256>"}
```
`mode` ∈ `ON | OFF | AUTO`. `ON`/`OFF` chuyển sang chế độ thủ công (`LIGHT_STATE.mode = "MANUAL"`), `AUTO` trả về điều khiển theo LDR. Đang báo cháy thì firmware từ chối (`ACK ok:false detail:FIRE_ACTIVE`) vì đèn luôn bật. Khi chấp nhận, firmware gửi ngay `LIGHT_STATE` mới và `ACK detail:LIGHT_CMD_ACCEPTED`. Chế độ thủ công không lưu qua lần khởi động lại (về `AUTO`).

**FIRE_RESET**: `{"v":1,"type":"FIRE_RESET","cmd_id":"cmd-0013","token":"<hex HMAC-SHA256>"}`. Firmware bỏ giao dịch dở dang, xóa thẻ đã quét trong lúc báo cháy và đưa hai cổng về trạng thái `CLOSE` (tự mở lại/chờ nếu IR chống kẹt đang bị che), không bỏ mặc cổng mở.

**WHITELIST_SYNC** (gửi sau `HELLO_ACK`, khi danh sách thẻ đổi, và sau mỗi `PASS_EVENT`/`OFFLINE_BATCH` làm thay đổi tập thẻ đang trong bãi; Backend bỏ qua nếu `version` trùng bản đã gửi)
```json
{"v":1,"type":"WHITELIST_SYNC","cmd_id":"sync-pass-1a2b3c4d","version":4193917345,"uids":["DEADBEEF","CAFEBABE"],"inside":["DEADBEEF"],"token":"<hex HMAC-SHA256>"}
```
`inside` là các UID trong `uids` đang có phiên `PARKED`/`PENDING_IN`. `version` = CRC32 của danh sách thẻ và `inside`, nên khi không đổi ESP32 không ghi lại flash NVS. Bản tin có thể đến bất kỳ lúc nào; thiết bị trả `ACK detail:WHITELIST_SYNCED`.

**DATA_RESET** (Backend → ESP32, xóa whitelist và hàng đợi offline trong NVS)

```json
{"v":1,"type":"DATA_RESET","cmd_id":"data-reset-5f1c2a9e0b3d","token":"<hex HMAC-SHA256>"}
```

ESP32 phản hồi `ACK` với `detail="DATA_RESET_COMPLETED"`.

**DEVICE_REBOOT** (Backend → ESP32, khởi động lại MCU, không xóa NVS; gửi từ `POST /api/system-restart`)

```json
{"v":1,"type":"DEVICE_REBOOT","cmd_id":"reboot-5f1c2a9e0b3d","token":"<hex HMAC-SHA256>"}
```

- Chấp nhận: `ACK ok:true detail:REBOOTING`, rồi khởi động lại sau `Timing::DEVICE_REBOOT_DELAY_MS` (500 ms) để ACK kịp gửi đi. Báo cháy xuất hiện trong khoảng chờ thì hủy.
- Từ chối (`ACK ok:false`): `FIRE_ACTIVE` khi đang báo cháy (khởi động lại sẽ xóa trạng thái chốt, AGENTS.md 4.1); `GATE_BUSY` khi một cổng không rảnh hoặc barrier chưa đóng.
- Backend chờ ACK tối đa 3 s. Trừ khi bị từ chối, Backend cũng làm mới luồng camera/AI.

## C. Backend → Dashboard (`/ws/dashboard`)
Ngay khi kết nối, Backend gửi **STATE_SNAPSHOT** (gồm slots, `available` do Backend tính, trạng thái 2 cổng kèm `pass_blocked`/`pass_updated_at`, `rfid_readers` dạng `{entry: true|false|null, exit: true|false|null}`, `fw_version` hoặc `null`, `device` `{rssi, uptime_ms, queued_events}` từ HEARTBEAT gần nhất (null khi chưa có), fire, đèn, 50 phiên gần nhất, 20 sự kiện gần nhất, trạng thái kết nối và `pending_reviews` chưa hết hạn, mỗi mục có `remaining_s` tính theo đồng hồ Backend). Sau đó chuyển tiếp các message A (đã gắn `timestamp`) và thêm:

- **CONNECTION_STATUS** `{"type":"CONNECTION_STATUS","esp32":true,"ai":true,"cameras":{"entry":true,"exit":false}}`
- **DEVICE_INFO** `{"v":1,"type":"DEVICE_INFO","fw_version":"P1-20261024.1","reset_reason":"BROWNOUT","new_boot":true,"abnormal_reset":true}` gửi khi Backend nhận `DEVICE_HELLO`; Dashboard dùng để đối chiếu bản nhị phân thực tế đã chạy và cảnh báo khi `new_boot` và `abnormal_reset` cùng đúng (nối lại Wi-Fi cùng lần khởi động có `new_boot:false`).
- **AI_RESULT**
```json
{"v":1,"type":"AI_RESULT","transaction_id":"EN-3F2A-0007","gate":"ENTRY","status":"OK","plate":"43A-123.45","confidence":0.91,"frame_url":"/images/EN-3F2A-0007_frame.jpg","crop_url":"/images/EN-3F2A-0007_crop.jpg"}
```
`status` ∈ `OK | LOW_CONFIDENCE | AI_ERROR`. Khi lỗi thì `plate:null`.
- **DECISION** (bản sao của VERIFY_RESULT kèm `gate` vật lý và `action` nghiệp vụ)
- **MISMATCH** `{"type":"MISMATCH","transaction_id":"EX-...","uid":"...","entry_plate":"43A-123.45","exit_plate":"43A-123.46"}`
- **REVIEW_REQUIRED** `{"type":"REVIEW_REQUIRED","transaction_id":"...","gate":"EXIT","plate":null,"reason":"AI_ERROR","frame_url":"...","timeout_s":60,"remaining_s":60}`. Dashboard tính hạn duyệt = giờ máy mình lúc nhận + `remaining_s`, không dùng `timestamp` của máy chủ (tránh lệch đồng hồ).
- **SLOT_UPDATE** `available` luôn là số chỗ Backend còn nhận xe (ô IR trống trừ các phiên vừa vào chưa được IR ô đỗ xác nhận), cũng là con số quyết định `LOT_FULL`. Backend cũng phát lại bản tin này sau khi đóng phiên thủ công.
- **SESSIONS_CHANGED** `{"type":"SESSIONS_CHANGED","reason":"PASS_PASSED|PENDING_EXPIRED|OFFLINE_BATCH|RECONCILED|FORCE_CLOSED|..."}`: Dashboard nạp lại bảng phiên và thống kê.
- **SESSION_UPDATE** `{"type":"SESSION_UPDATE","session":{...}}`
- **SYSTEM_EVENT** `{"type":"SYSTEM_EVENT","severity":"INFO|WARN|CRITICAL","code":"DISK_LOW","label":"Ổ đĩa sắp đầy","message":"..."}`. Cảnh báo lưu trữ dùng `code` ∈ `DISK_LOW | ARCHIVE_FAILED | ARCHIVE_SKIPPED | ARCHIVE_NO_IMAGES`; cùng một `code` không phát lại quá 1 lần/giờ. `STATE_SNAPSHOT` có thêm `storage` (`disk_free_mb`, `min_free_disk_mb`, `archive_dir`, `last_cleanup`, `last_archive`, `alerts` theo `code`) để Dashboard hiện lại cảnh báo khi kết nối lại.
- **RFID_ENROLL_STATUS** báo trạng thái phiên lấy UID riêng của tab Dashboard đã yêu cầu:
```json
{"v":1,"type":"RFID_ENROLL_STATUS","request_id":"rfid-enroll-a1b2","status":"ACTIVE","timeout_s":15}
```
`status` ∈ `ACTIVE | TIMEOUT | CANCELED | REPLACED`.
- **RFID_ENROLL_CAPTURED** trả UID đọc được cho đúng tab đã bắt đầu phiên:
```json
{"v":1,"type":"RFID_ENROLL_CAPTURED","request_id":"rfid-enroll-a1b2","uid":"A1B2C3D4","gate":"ENTRY","already_registered":false}
```
`already_registered:true` nghĩa là UID đã có trong bảng Vehicle; Dashboard phải chặn lưu trùng. Một thời điểm chỉ có một phiên lấy UID toàn hệ thống; phiên mới sẽ thay phiên cũ và tab cũ nhận `REPLACED`.

## D. Dashboard → Backend
Kết nối cần token Dashboard hoặc cookie phiên nội bộ hợp lệ như quy ước trên. Message sai schema bị log và bỏ qua.
- `GATE_CMD` (như mục B, Backend chuyển tiếp cho thiết bị).
- `FIRE_RESET`.
- **REVIEW_DECISION** `{"type":"REVIEW_DECISION","transaction_id":"...","approve":true,"plate_override":"43A-123.45"}` (`plate_override` và `entry_time_override` (ISO8601, chỉ dùng cho phiên vào offline) không bắt buộc).
- **RFID_ENROLL_START** `{"v":1,"type":"RFID_ENROLL_START","request_id":"rfid-enroll-a1b2"}` mở cửa sổ ngắn để lần quét RC522 kế tiếp chỉ lấy UID đăng ký. Phiên gắn với chính WebSocket Dashboard đã gửi yêu cầu.
- **RFID_ENROLL_CANCEL** `{"v":1,"type":"RFID_ENROLL_CANCEL","request_id":"rfid-enroll-a1b2"}` hủy phiên của chính Dashboard đó.

Backend ký rồi chuyển tiếp `GATE_CMD`/`FIRE_RESET` tới ESP32 và Dashboard nhận `ACK` cùng `ref=cmd_id`. Nếu ESP32 offline, Backend trả ngay `ACK ok:false detail:DEVICE_OFFLINE`; nếu ESP32 đã nối nhưng chưa gửi `DEVICE_HELLO`, trả `detail:DEVICE_NOT_READY`. Với `REVIEW_DECISION`, Dashboard nhận `ACK` có `ref=transaction_id` sau khi xử lý.

Luồng đăng ký thẻ trên Dashboard chỉ yêu cầu tên chủ xe/người thuê, biển số và UID quét thực tế. UID không nhập tay: người dùng bấm **Quét thẻ RFID**, quét tại RC522 ENTRY hoặc EXIT, chờ `RFID_ENROLL_CAPTURED`, rồi mới gọi `POST /api/vehicles`.

**Vòng đời phiên.** Quyết định `ALLOW` chỉ tạo trạng thái chờ: CHECK_IN tạo phiên `PENDING_IN` (`session_id` = `transaction_id`), CHECK_OUT giữ phiên `PARKED` kèm `pending_action='OUT'`, `pending_tx`, `pending_since`, biển/ảnh/phí tạm. Phí và `exit_time` cố định tại thời điểm quyết định. Trạng thái phiên: `PENDING_IN → PARKED → EXITED`, hoặc `CANCELED` (không qua cổng), `FORCE_CLOSED` (reset bãi, không tính phí). `PENDING_IN` vẫn tính vào số chỗ. Quét lại UID đang có giao dịch chờ nhận `SERVER_BUSY`. Lượt ra lúc mất mạng (gửi bù qua `OFFLINE_BATCH`) chuyển phiên sang `TIME_UNCERTAIN` (không có giờ ra, chưa tính phí) cho tới khi nhân viên đối soát. Nhân viên có thể đóng một phiên đang giữ chỗ: thu phí tới hiện tại (`EXITED`, cần có giờ vào) hoặc hủy không tính phí (`FORCE_CLOSED`), bắt buộc ghi lý do (SystemEvent `SESSION_FORCE_CLOSED`).

**Firmware xác nhận xe qua.** IR chống kẹt được theo dõi từ khi cần đã nâng ≥ 45° (xe thường đi khi cần đang lên). `PASSED` được gửi ngay khi IR bị che liên tục ≥ 60 ms (có xe) rồi thoáng liên tục ≥ 500 ms (xe đã đi hết), **trước** khi barrier hạ; barrier giữ thêm 1,5 s rồi hạ (~1,8 s). Mỗi giao dịch chỉ gửi `PASSED` một lần, kể cả khi barrier mở lại vì IR bị che. An toàn chống kẹt vẫn dùng mức GPIO tức thời: đang hạ mà IR bị che thì mở lại ngay.

**Đối soát biển số.** So sánh chuẩn hóa cho ra `EXACT` (cho qua), `NEAR` (lệch đúng một ký tự nhầm quang học, vd 8↔B → `REVIEW_PENDING`, ngữ cảnh có biển vào) hoặc `DIFFERENT` (`PLATE_MISMATCH`). CHECK_IN và CHECK_OUT đều cần `status=OK`, nếu không thì `REVIEW_PENDING`. Phiên có `entry_plate` rỗng (vào offline) luôn qua REVIEW khi ra. Duyệt tay bỏ qua kiểm tra mismatch, ghi SystemEvent `REVIEW_OVERRIDE` kèm hai biển.

**Biển đang thuộc phiên của thẻ khác (CHECK_IN).** Khi UID chưa có phiên nhưng biển AI đọc (`status=OK`) trùng `entry_plate` của một phiên `PARKED`/`PENDING_IN` thuộc UID KHÁC (vd thẻ A đưa xe vào, thẻ C quét để lấy xe ra): `EXACT` → DENY `PLATE_MISMATCH` (LCD `CANH BAO!`/`SAI BIEN SO`, FSM vào `MISMATCH` 5 s), Dashboard nhận `MISMATCH` có thêm `kind:"PLATE_IN_USE"` và `owner_uid` (UID chủ phiên); `entry_plate`/`entry_image` lấy từ phiên đang đỗ, `exit_plate`/`exit_image` từ lượt quét. `NEAR` → `REVIEW_PENDING`, bản tin `REVIEW_REQUIRED` có `reason:"PLATE_IN_USE_NEAR"`, `entry_plate`, `entry_time` của phiên đang đỗ và `conflict_uid`. Nhân viên duyệt tay được bỏ qua `NEAR` nhưng không bỏ qua `EXACT` (phải đóng phiên cũ trước). Kiểm tra này chạy trước `LOT_FULL`; SystemEvent `PLATE_IN_USE` ghi cả hai UID. Biển được giải phóng khi phiên cũ `EXITED`, `CANCELED` hoặc `FORCE_CLOSED`.

**Thẻ đã đăng ký quét với xe khác biển đăng ký (CHECK_IN).** UID có bản ghi `Vehicle` mà biển AI đọc (`status=OK`) không khớp CHÍNH XÁC `license_plate` (khác hẳn hoặc gần khớp) → `REVIEW_PENDING`, `REVIEW_REQUIRED` có `reason:"REGISTERED_PLATE_MISMATCH"`; không phát `MISMATCH`. Kiểm tra sau "biển đang thuộc phiên của thẻ khác" và trước `LOT_FULL`; SystemEvent `REGISTERED_PLATE_MISMATCH`. Mọi `REVIEW_REQUIRED` của CHECK_IN với thẻ đã đăng ký đều có `registered_plate`. Nhân viên duyệt được (xe mượn/xe thuê), Backend ghi `REVIEW_OVERRIDE` kèm biển đăng ký và biển duyệt. Thẻ khách không bị ảnh hưởng.

Ngoài phiên đăng ký, UID chưa có trong `Vehicle` được coi là **thẻ khách vãng lai**. Backend vẫn chạy OCR; nếu biển số hợp lệ và bãi còn chỗ thì tạo `ParkingSession` bằng UID + biển số + thời gian + ảnh nhưng không tự tạo `Vehicle`. Khi ra, cùng UID phải có session `PARKED` và biển số ra phải khớp biển số vào. Thẻ đã đăng ký nhưng `enabled=0` vẫn nhận `CARD_DISABLED`.

## E. REST dự phòng
`GET /api/health` · `GET /api/logs?limit=&offset=` · `GET /api/config` · `POST /api/manual-gate` (chỉ token Dashboard hoặc cookie phiên nội bộ; **không** nhận token thiết bị; trả `{ok, cmd_id, detail}` với `detail` ∈ `SENT | DEVICE_OFFLINE | DEVICE_NOT_READY`) · `GET /api/stats` (doanh thu, số lượt ra/vào trong ngày giờ VN, số xe đang đỗ, giao dịch chờ, phiên chờ đối soát, `available`, `total_slots`) · `GET /api/reconcile` (danh sách phiên `TIME_UNCERTAIN`, kèm `offline_received_at` = lúc Backend nhận sự kiện gửi bù, là cận trên của giờ ra) · `POST /api/sessions/{session_id}/reconcile` body `{"entry_time","exit_time","plate"?}` (ISO8601 bắt buộc múi giờ, lưu về +07:00; giờ ra phải sau giờ vào và không ở tương lai; phí theo snapshot biểu phí của phiên, thiếu snapshot thì dùng biểu phí hiện hành) · `POST /api/sessions/{session_id}/close` body `{"charge_fee":true|false,"reason":"..."}` (409 nếu phiên không còn giữ chỗ, 422 nếu thu phí mà phiên không có giờ vào) · `POST /api/vehicles` · `GET /api/vehicles` · `GET /api/sessions` · `GET /api/sessions/export.csv?from=&to=` (toàn bộ phiên, tiêu đề tiếng Việt, UTF-8 có BOM) · `GET /api/events/export.csv?from=&to=&severity=` (nhật ký hệ thống) · `GET /api/export.xlsx?from=&to=` (sheet Thẻ cư dân, Lịch sử gửi xe, Biểu phí, Nhật ký hệ thống, Lưu trữ đối soát; `from`/`to` dạng `YYYY-MM-DD` giờ VN, sai định dạng ⇒ 422) · `POST /api/exports` body `{"kind":"xlsx"|"sessions_csv"|"events_csv","from"?,"to"?,"severity"?}` (tạo cùng nội dung với ba API GET ở trên rồi **lưu** vào `EXPORT_DIR/YYYY-MM/` trên máy chạy Backend, mặc định `data/exports`; trùng tên thì thêm `-2`, `-3`; ghi sự kiện `DATA_EXPORTED`; trả `{ok, path, folder, file, size, download_url}`; không ghi được thư mục ⇒ 500) · `GET /api/exports/{YYYY-MM}/{tên file}` (tải lại file đã lưu; tên sai mẫu hoặc không có ⇒ 404) · `GET /api/archives` · `POST /api/archives/verify` · `GET /api/archives/{seq}/download` (kho lưu trữ đối soát; các API xuất và ba API lưu trữ đều cần token Dashboard hoặc cookie phiên nội bộ) · `GET /stream/entry` và `/stream/exit` (MJPEG) · `/images/*` (ảnh tĩnh). Endpoint ghi/điều khiển yêu cầu header `X-Token` hợp lệ hoặc cookie phiên nội bộ hợp lệ (cùng origin và loopback, không có header chuyển tiếp `cf-connecting-ip`/`x-forwarded-for`). Truy cập từ Internet (qua tunnel/proxy hoặc IP công khai) tới `/api/logs`, `/api/sessions*`, `/api/stats`, `/api/reconcile`, `/api/vehicles`, `/stream/*`, `/images/*` cũng phải có token hoặc cookie phiên từ xa. Lệnh mở cổng vẫn được xác thực tại Backend.

## F. Ánh xạ tên trạng thái cho báo cáo
Luồng hệ thống (báo cáo) gồm `EXIT_LOAD_SESSION` và `EXIT_COMPARE`, thực hiện ở **Backend**, không phải ở ESP32.
Firmware cổng ra chỉ có: `IDLE → WAIT_RFID → WAIT_VERIFY → OPEN → WAIT_PASS → CLOSE`, cùng `MISMATCH` và `ERROR`.
Firmware cổng vào: `IDLE → WAIT_RFID → WAIT_VERIFY → OPEN → WAIT_PASS → CLOSE`, cùng `MISMATCH` và `ERROR`.

Từ firmware `U1-20261114.1` hai cổng dùng chung một lớp `GateFsm`. `IDLE` chỉ tồn tại một vòng `loop()` nên không được gửi qua `GATE_STATE`; việc `WAIT_RFID` tự tái vũ trang mỗi 10 s (bảng timeout AGENTS.md) cũng không gửi lặp.

Với cả hai RC522, Backend chọn nghiệp vụ `CHECK_IN`/`CHECK_OUT` theo phiên đỗ của UID; vị trí reader xác định camera và barrier vật lý. Nếu lượt `CHECK_OUT` bị từ chối với `PLATE_MISMATCH`, FSM của chính reader đó vào `MISMATCH` trong 5 giây, sau đó chỉ đóng barrier khi IR chống kẹt không bị che.

Hai camera USB và OCR quét liên tục theo cấu hình Backend, độc lập với IR cổng và IR ô đỗ. Các IR chỉ cung cấp trạng thái an toàn barrier hoặc tình trạng chỗ đỗ; chúng không kích hoạt hay khóa pipeline camera/OCR.
