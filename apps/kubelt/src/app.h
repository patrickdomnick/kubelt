#pragma once

// State shared between main.cpp, the fetch task and the web handlers.

#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>
#include <otaserver.h>

#include "fetch.h"
#include "settings.h"

#define KUBELT_VERSION "0.3.3"

enum class Mode { Station, Portal };

extern OTAServer otaserver;
extern Settings cfg;
extern ScreenState states[MAX_SCREENS];
extern Mode mode;
extern int current;              // screen on display
extern String buttonLog;         // last button presses and what they did (/api/status)
extern volatile bool redrawNeeded;
extern String apName;            // setup hotspot name in portal mode
extern uint32_t sketchBytes;     // size of the running firmware (measured once: it hashes the image)
extern uint32_t otaSlotBytes;    // room for the next WiFi update

// cfg and states are shared with the fetch task (core 0). Hold this lock to
// read or change them; never hold it across network calls.
extern SemaphoreHandle_t dataLock;
struct DataLock {
  DataLock() { xSemaphoreTake(dataLock, portMAX_DELAY); }
  ~DataLock() { xSemaphoreGive(dataLock); }
  DataLock(const DataLock&) = delete;
  DataLock& operator=(const DataLock&) = delete;
};

// Replace the running settings (already validated and saved).
void applySettings(const Settings& next);

// Restart after the current HTTP response has gone out.
void requestRestart(uint32_t delayMs);
