#include "watchdog.h"
#include <esp_task_wdt.h>
#include "../../config.h"

void initWatchdog() {
    // Khởi tạo Watchdog 5 giây, reset MCU nếu quá hạn
    esp_task_wdt_init(Timing::TASK_WATCHDOG_TIMEOUT_S, true);
    esp_task_wdt_add(NULL);
}

void feedWatchdog() {
    esp_task_wdt_reset();
}
