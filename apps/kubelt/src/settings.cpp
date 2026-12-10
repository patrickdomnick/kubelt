#include "settings.h"

#include <Preferences.h>
#include <WiFi.h>

namespace {

const char* NS = "app";
const char* KEY = "cfg";

String clampStr(const String& s, size_t maxLen) {
  String t = s;
  t.trim();
  if (t.length() > maxLen) t = t.substring(0, maxLen);
  return t;
}

String macSuffix() {
  // The eFuse MAC is readable before WiFi starts; bytes 4 and 5 are the
  // device-specific tail of the station MAC.
  uint64_t mac = ESP.getEfuseMac();
  char buf[5];
  snprintf(buf, sizeof(buf), "%02x%02x", (uint8_t)(mac >> 32), (uint8_t)(mac >> 40));
  return String(buf);
}

void defaults(Settings& s) {
  Preferences p;
  String deviceName, serverUrl;
  if (p.begin(NS, true)) {
    deviceName = p.getString("device_name", "");
    serverUrl = p.getString("server_url", "");
    p.end();
  }

  s = Settings();
  s.name = deviceName.length() ? deviceName : ("cube-" + macSuffix());

  serverUrl.trim();
  if (serverUrl.length()) {
    while (serverUrl.endsWith("/")) serverUrl.remove(serverUrl.length() - 1);
    ScreenCfg& d = s.screens[0];
    d.title = "Demo metric";
    d.url = serverUrl + "/api/metric/demo";
    d.valuePath = "value";
    d.historyPath = "history";
    d.everySec = 10;
    s.count = 1;
  }
}

}  // namespace

namespace settings {

uint16_t hexToRgb565(const String& hex) {
  String h = hex;
  h.trim();
  if (h.startsWith("#")) h = h.substring(1);
  if (h.length() != 6) return 0x07AE;
  long v = strtol(h.c_str(), nullptr, 16);
  uint8_t r = (v >> 16) & 0xFF, g = (v >> 8) & 0xFF, b = v & 0xFF;
  return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3);
}

String hostnameFor(const String& name) {
  String out = "kublet-";
  bool dash = false;
  for (size_t i = 0; i < name.length() && out.length() < 30; i++) {
    char c = tolower((unsigned char)name[i]);
    if ((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9')) {
      out += c;
      dash = false;
    } else if (!dash && out.length() > 7) {
      out += '-';
      dash = true;
    }
  }
  while (out.endsWith("-")) out.remove(out.length() - 1);
  if (out == "kublet") out = "kublet-cube";
  return out;
}

const char* typeName(ScreenType t) {
  switch (t) {
    case ScreenType::Tiles: return "tiles";
    case ScreenType::List: return "list";
    case ScreenType::Image: return "image";
    default: return "value";
  }
}

bool screenFromJson(JsonVariantConst v, ScreenCfg& c, String& err) {
  if (!v.is<JsonObjectConst>()) {
    err = "screen is not an object";
    return false;
  }
  c = ScreenCfg();
  String type = v["type"] | "value";
  if (type == "value") c.type = ScreenType::Value;
  else if (type == "tiles") c.type = ScreenType::Tiles;
  else if (type == "list") c.type = ScreenType::List;
  else if (type == "image") c.type = ScreenType::Image;
  else {
    err = "unknown type '" + type + "'";
    return false;
  }
  c.title = clampStr(v["title"] | "", 40);
  c.url = clampStr(v["url"] | "", 320);  // room for <hub>/img?src=<encoded url>
  c.auth = clampStr(v["auth"] | "", 300);
  c.valuePath = clampStr(v["valuePath"] | "value", 80);
  c.historyPath = clampStr(v["historyPath"] | "", 80);
  c.unit = clampStr(v["unit"] | "", 12);
  c.colorHex = clampStr(v["color"] | "#00e676", 7);
  c.color = hexToRgb565(c.colorHex);
  c.decimals = constrain((int)(v["decimals"] | 1), 0, 4);
  long defEvery = c.type == ScreenType::Image ? 300 : 60;
  c.everySec = constrain((long)(v["every"] | defEvery), 5L, 86400L);

  if (c.url.length() && !c.url.startsWith("http://") && !c.url.startsWith("https://")) {
    err = "URL must start with http:// or https://";
    return false;
  }
  return true;
}

void screenToJson(const ScreenCfg& c, JsonObject o) {
  o["type"] = typeName(c.type);
  o["title"] = c.title;
  o["url"] = c.url;
  o["auth"] = c.auth;
  o["valuePath"] = c.valuePath;
  o["historyPath"] = c.historyPath;
  o["unit"] = c.unit;
  o["color"] = c.colorHex;
  o["decimals"] = c.decimals;
  o["every"] = c.everySec;
}

bool fromJson(const String& json, Settings& s, String& err) {
  JsonDocument doc;
  DeserializationError e = deserializeJson(doc, json);
  if (e) {
    err = String("invalid JSON: ") + e.c_str();
    return false;
  }

  Settings n;
  n.name = clampStr(doc["name"] | "", 24);
  n.rotateSec = constrain((int)(doc["rotate"] | 10), 0, 3600);
  n.brightness = constrain((int)(doc["brightness"] | 200), 10, 255);
  n.hub = clampStr(doc["hub"] | "", 100);
  while (n.hub.endsWith("/")) n.hub.remove(n.hub.length() - 1);
  if (n.hub.length() && !n.hub.startsWith("http://") && !n.hub.startsWith("https://")) {
    err = "hub URL must start with http:// or https://";
    return false;
  }
  n.alertJump = doc["alertJump"] | false;
  n.managed = clampStr(doc["managed"] | "", 200);
  while (n.managed.endsWith("/")) n.managed.remove(n.managed.length() - 1);
  if (n.managed.length() && !n.managed.startsWith("http://") && !n.managed.startsWith("https://")) {
    err = "managed URL must start with https:// (or http:// on the LAN)";
    return false;
  }

  JsonArrayConst arr = doc["screens"].as<JsonArrayConst>();
  for (JsonVariantConst v : arr) {
    if (n.count >= MAX_SCREENS) {
      err = "at most " + String(MAX_SCREENS) + " screens";
      return false;
    }
    if (!screenFromJson(v, n.screens[n.count], err)) {
      err = "screen " + String(n.count + 1) + ": " + err;
      return false;
    }
    n.count++;
  }

  if (n.name.length() == 0) {
    err = "name is required";
    return false;
  }
  s = n;
  return true;
}

String toJson(const Settings& s) {
  JsonDocument doc;
  doc["name"] = s.name;
  doc["rotate"] = s.rotateSec;
  doc["brightness"] = s.brightness;
  doc["hub"] = s.hub;
  doc["alertJump"] = s.alertJump;
  doc["managed"] = s.managed;
  JsonArray arr = doc["screens"].to<JsonArray>();
  for (uint8_t i = 0; i < s.count; i++) {
    screenToJson(s.screens[i], arr.add<JsonObject>());
  }
  String out;
  serializeJson(doc, out);
  return out;
}

void load(Settings& s) {
  Preferences p;
  String json;
  if (p.begin(NS, true)) {
    json = p.getString(KEY, "");
    p.end();
  }

  String err;
  if (json.length() && fromJson(json, s, err)) {
    Serial.printf("Settings: loaded %u screen(s) for '%s'\n", s.count, s.name.c_str());
    return;
  }
  if (json.length()) {
    Serial.printf("Settings: stored config rejected (%s), using defaults\n", err.c_str());
  }
  defaults(s);
  Serial.printf("Settings: defaults for '%s' (%u screen(s))\n", s.name.c_str(), s.count);
}

String loadManaged() {
  Preferences p;
  String url;
  if (p.begin(NS, true)) {
    if (p.isKey("managed")) url = p.getString("managed", "");
    p.end();
  }
  return url;
}

bool save(const Settings& s, String& err) {
  String json = toJson(s);
  if (json.length() > CFG_MAX_BYTES) {
    err = "settings too large (" + String(json.length()) + " bytes)";
    return false;
  }
  Preferences p;
  if (!p.begin(NS, false)) {
    err = "cannot open NVS";
    return false;
  }
  size_t written = p.putString(KEY, json);
  String had = p.isKey("managed") ? p.getString("managed", "") : String();
  if (had != s.managed) p.putString("managed", s.managed);
  p.end();
  if (written != json.length()) {
    err = "NVS write failed";
    return false;
  }
  return true;
}

}  // namespace settings
