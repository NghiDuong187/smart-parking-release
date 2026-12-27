#ifndef SERVICE_WATCHDOG_H
#define SERVICE_WATCHDOG_H

#include <Arduino.h>

/**
 * @file watchdog.h
 * @brief Quản lý Task Watchdog Timer (WDT) 5000ms đảm bảo hệ thống không bị treo.
 */

void initWatchdog();
void feedWatchdog();

#endif // SERVICE_WATCHDOG_H
