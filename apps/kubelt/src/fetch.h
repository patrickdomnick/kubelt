#pragma once

// Fetches one screen's endpoint and keeps its recent values for the chart.

#include <Arduino.h>
#include <ArduinoJson.h>

#include "settings.h"

#define HISTORY_LEN 60

struct ScreenState {
  float history[HISTORY_LEN];
  uint8_t histCount = 0;
  uint8_t histHead = 0;  // index of the next write

  float value = 0;
  bool hasValue = false;
  String unit;           // unit found in the response, used if the screen has none
  String error;          // last error, empty after a good fetch
  unsigned long lastAttempt = 0;
  unsigned long lastSuccess = 0;
  bool attempted = false;

  void reset();
  void push(float v);
  void replaceHistory(const float* values, int n);
  // Copies the history oldest-first into out; returns the count.
  int copyHistory(float* out, int max) const;
};

// GET the screen's URL, read its value (and history, if configured) and
// update state. Returns true on success; on failure state.error says why and
// the previous value is kept.
bool fetchScreen(const ScreenCfg& cfg, ScreenState& state);

// Dotted-path lookup: "value", "data.temp", "items.0.v", "items[0].v".
// An empty path returns the root.
bool resolvePath(JsonVariantConst root, const String& path, JsonVariantConst& out);

// Numbers, numeric strings ("21.5", Home Assistant states), and booleans.
bool toNumber(JsonVariantConst v, float& out);
