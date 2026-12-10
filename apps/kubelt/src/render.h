#pragma once

// Draws every screen into one full-frame 8-bit sprite and pushes it at once,
// so redraws do not flicker.

#include <Arduino.h>
#include <kgfx.h>

#include "fetch.h"
#include "settings.h"

namespace render {

void begin(KGFX& ui);
void setBrightness(uint8_t level);

// Value screen: title, big value + unit, status line, history chart.
void screen(const ScreenCfg& cfg, const ScreenState& st, int index, int count);

// Centered title and up to 6 text lines (setup, info, errors).
void message(const String& title, const String* lines, int n,
             uint16_t titleColor = TFT_WHITE);

// UTF-8 to what the built-in Arial fonts can draw: umlauts become ae/oe/ue,
// the degree sign is kept as a marker and drawn as a small ring.
String displayText(const String& utf8);

}  // namespace render
