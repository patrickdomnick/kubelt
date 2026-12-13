#pragma once

// Fetches one screen's endpoint and keeps what the screen needs to draw:
// the value and its recent history, tiles, list lines, or (image.h) a JPEG.

#include <Arduino.h>
#include <ArduinoJson.h>

#include "settings.h"

#define HISTORY_LEN 60
#define MAX_TILES 4
#define MAX_ITEMS 6
#define MAX_JSON_BYTES (24 * 1024)  // larger responses would starve the heap

// Status a source can attach to a value, tile or line ("ok"/"warn"/"alert").
enum Status : uint8_t { ST_NONE = 0, ST_OK, ST_WARN, ST_ALERT };

struct Tile {
  String label;
  String value;  // already formatted
  String unit;
  uint8_t status = ST_NONE;
};

struct Line {
  String text;
  uint8_t status = ST_NONE;
};

struct ScreenState {
  float history[HISTORY_LEN];
  uint8_t histCount = 0;
  uint8_t histHead = 0;  // index of the next write

  float value = 0;
  bool hasValue = false; // value screens: value or text; others: any data
  String text;           // value screens: non-numeric value, e.g. "All OK"
  String unit;           // unit found in the response, used if the screen has none
  String title;          // title found in the response, used if the screen has none
  uint8_t status = ST_NONE;  // overall: worst of the value / tiles / lines

  Tile tiles[MAX_TILES];
  uint8_t tileCount = 0;
  Line lines[MAX_ITEMS];
  uint8_t lineCount = 0;
  uint16_t more = 0;     // list lines the source left out

  // Image screens (image.cpp)
  String etag;           // validators from the last good download
  String lastModified;
  uint32_t imageVersion = 0;  // bumped when a new picture is stored
  uint32_t imageBytes = 0;
  uint16_t imageW = 0, imageH = 0;
  uint16_t slide = 0;    // slideshow ("{n}" in the URL): the slide shown
  uint16_t slides = 0;   //   and how many the server has (X-Slides); 0 = not known yet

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

// GET the screen's URL and update state from the JSON (value, tiles or list
// screens). Returns true on success; on failure state.error says why and the
// previous data is kept.
bool fetchScreen(const ScreenCfg& cfg, ScreenState& state);

// Dotted-path lookup: "value", "data.temp", "items.0.v", "items[0].v".
// An empty path returns the root.
bool resolvePath(JsonVariantConst root, const String& path, JsonVariantConst& out);

// Numbers, numeric strings ("21.5", Home Assistant states), and booleans.
bool toNumber(JsonVariantConst v, float& out);

// "ok" / "warn" / "alert" (and a few synonyms) to a Status.
uint8_t parseStatus(JsonVariantConst v);

// A number with the given decimals, "--" for NaN, never "-0.0".
String formatNumber(float v, int decimals);
