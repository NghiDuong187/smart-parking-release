#include "slots.h"

SlotsDriver slotsDriver;

SlotsDriver::SlotsDriver() {
    slotPins[0] = Pin::SLOT1;
    slotPins[1] = Pin::SLOT2;
    slotPins[2] = Pin::SLOT3;
    slotPins[3] = Pin::SLOT4;

    for (uint8_t i = 0; i < Config::TOTAL_SLOTS; i++) {
        rawState[i] = false;
        debouncedState[i] = false;
        lastDebounceTime[i] = 0;
        currentState.slots[i] = false;
    }
    currentState.availableCount = Config::TOTAL_SLOTS;
    currentState.hasChanged = false;
}

void SlotsDriver::init() {
    for (uint8_t i = 0; i < Config::TOTAL_SLOTS; i++) {
        pinMode(slotPins[i], INPUT_PULLUP);
        // Đọc giá trị ban đầu (Active LOW: LOW = có xe = true)
        bool initialOccupied = (digitalRead(slotPins[i]) == LOW);
        rawState[i] = initialOccupied;
        debouncedState[i] = initialOccupied;
        currentState.slots[i] = initialOccupied;
    }

    uint8_t count = 0;
    for (uint8_t i = 0; i < Config::TOTAL_SLOTS; i++) {
        if (!currentState.slots[i]) count++;
    }
    currentState.availableCount = count;
    currentState.hasChanged = true;
}

bool SlotsDriver::tick(unsigned long now) {
    bool anyChange = false;

    for (uint8_t i = 0; i < Config::TOTAL_SLOTS; i++) {
        // Cảm biến hồng ngoại vật cản: LOW khi có xe chắn, HIGH khi trống
        bool reading = (digitalRead(slotPins[i]) == LOW);

        if (reading != rawState[i]) {
            rawState[i] = reading;
            lastDebounceTime[i] = now;
        }

        if ((now - lastDebounceTime[i]) >= Timing::DEBOUNCE_SLOT_MS) {
            if (debouncedState[i] != reading) {
                debouncedState[i] = reading;
                currentState.slots[i] = reading;
                anyChange = true;
            }
        }
    }

    if (anyChange) {
        uint8_t count = 0;
        for (uint8_t i = 0; i < Config::TOTAL_SLOTS; i++) {
            if (!currentState.slots[i]) {
                count++;
            }
        }
        currentState.availableCount = count;
        currentState.hasChanged = true;
        return true;
    }

    currentState.hasChanged = false;
    return false;
}

const SlotState& SlotsDriver::getState() const {
    return currentState;
}
