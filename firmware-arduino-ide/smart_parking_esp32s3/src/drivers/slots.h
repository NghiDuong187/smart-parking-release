#ifndef DRIVER_SLOTS_H
#define DRIVER_SLOTS_H

#include <Arduino.h>
#include "../../config.h"
#include "../../system_state.h"

/**
 * @file slots.h
 * @brief Quản lý 4 cảm biến hồng ngoại vị trí đỗ xe với thuật toán Debounce 150ms.
 */

class SlotsDriver {
public:
    SlotsDriver();
    void init();
    bool tick(unsigned long now); // Trả về true nếu trạng thái có sự thay đổi
    const SlotState& getState() const;

private:
    uint8_t slotPins[Config::TOTAL_SLOTS];
    bool rawState[Config::TOTAL_SLOTS];
    bool debouncedState[Config::TOTAL_SLOTS];
    unsigned long lastDebounceTime[Config::TOTAL_SLOTS];

    SlotState currentState;
};

extern SlotsDriver slotsDriver;

#endif // DRIVER_SLOTS_H
