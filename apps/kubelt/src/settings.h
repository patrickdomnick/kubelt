#pragma once

// Persistent configuration: one JSON blob in NVS namespace "app", key "cfg".
// The settings page reads and writes it through /api/settings.

#include <Arduino.h>
#include <ArduinoJson.h>

#define MAX_SCREENS 6
#define CFG_MAX_BYTES 3800  // NVS strings are limited to 4000 bytes

// What a screen shows. Stored as a string ("value", "tiles", ...) so old
// configs without a type keep working as value screens.
enum class ScreenType : uint8_t {
  Value,  // one number (or text) + history chart
  Tiles,  // up to 4 small values: {"tiles":[{"label","value","unit","status"}]}
  List,   // up to 6 lines: {"items":[{"text","status"}], "more": n}
  Image,  // a baseline JPEG, re-fetched only when it changes (ETag)
};

struct ScreenCfg {
  ScreenType type = ScreenType::Value;
  String title;
  String url;          // http:// or https:// endpoint
  String auth;         // optional Authorization header, e.g. "Bearer abc"
  String valuePath;    // dotted path to the value, e.g. "value" or "data.temp"
  String historyPath;  // optional dotted path to an array of numbers
  String unit;         // empty: taken from the response if it has one
  String colorHex = "#00e676";
  uint16_t color = 0x07AE;  // colorHex as RGB565
  uint8_t decimals = 1;
  uint32_t everySec = 60;   // refresh interval
};

struct Settings {
  String name;              // cube name, used for kublet-<name>.local
  uint16_t rotateSec = 10;  // 0 = only the button changes screens
  uint8_t brightness = 200; // backlight PWM, 10..255
  String hub;               // optional hub base URL, for the page's picker
  bool alertJump = false;   // show a screen as soon as it turns "alert"
  String managed;           // feed base URL this cube pulls settings and firmware from
  uint8_t count = 0;
  ScreenCfg screens[MAX_SCREENS];
};

namespace settings {

// Load from NVS. Falls back to defaults: the name written by `tools/dev init`
// (app/device_name) and, when init stored a server_url, one demo screen that
// reads <server_url>/api/metric/demo.
void load(Settings& s);

// Validate and store. On error returns false and sets err.
bool save(const Settings& s, String& err);

bool fromJson(const String& json, Settings& out, String& err);
String toJson(const Settings& s);

bool screenFromJson(JsonVariantConst v, ScreenCfg& out, String& err);
void screenToJson(const ScreenCfg& c, JsonObject o);

const char* typeName(ScreenType t);

// The managed feed URL alone (kept in its own NVS key), so safe mode can pull a
// fixed firmware without parsing the full settings.
String loadManaged();

uint16_t hexToRgb565(const String& hex);

// "Living Room" -> "kublet-living-room"
String hostnameFor(const String& name);

}  // namespace settings
