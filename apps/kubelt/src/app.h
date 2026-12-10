#pragma once

// State shared between main.cpp and the web handlers.

#include <otaserver.h>

#include "fetch.h"
#include "settings.h"

#define KUBELT_VERSION "0.1.0"

enum class Mode { Station, Portal };

extern OTAServer otaserver;
extern Settings cfg;
extern ScreenState states[MAX_SCREENS];
extern Mode mode;
extern int current;          // screen on display
extern bool redrawNeeded;
extern String apName;        // setup hotspot name in portal mode

// Replace the running settings (already validated and saved).
void applySettings(const Settings& next);

// Restart after the current HTTP response has gone out.
void requestRestart(uint32_t delayMs);
