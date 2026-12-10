#include "fetch.h"

#include "net.h"

#include <HTTPClient.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>

void ScreenState::reset() { *this = ScreenState(); }

String formatNumber(float v, int decimals) {
  if (isnan(v) || isinf(v)) return "--";
  float half = 0.5f * powf(10, -decimals);
  if (fabsf(v) < half) v = 0;  // no "-0.0"
  char buf[24];
  dtostrf(v, 0, decimals, buf);
  return String(buf);
}

uint8_t parseStatus(JsonVariantConst v) {
  if (!v.is<const char*>()) return ST_NONE;
  const char* s = v.as<const char*>();
  for (const char* k : {"alert", "error", "critical", "crit", "fail", "failed", "failure", "red", "bad", "down"}) {
    if (!strcasecmp(s, k)) return ST_ALERT;
  }
  for (const char* k : {"warn", "warning", "yellow", "degraded"}) {
    if (!strcasecmp(s, k)) return ST_WARN;
  }
  for (const char* k : {"ok", "good", "green", "success", "up", "normal"}) {
    if (!strcasecmp(s, k)) return ST_OK;
  }
  return ST_NONE;
}

void ScreenState::push(float v) {
  history[histHead] = v;
  histHead = (histHead + 1) % HISTORY_LEN;
  if (histCount < HISTORY_LEN) histCount++;
}

void ScreenState::replaceHistory(const float* values, int n) {
  histCount = 0;
  histHead = 0;
  int start = n > HISTORY_LEN ? n - HISTORY_LEN : 0;
  for (int i = start; i < n; i++) push(values[i]);
}

int ScreenState::copyHistory(float* out, int max) const {
  int n = histCount < max ? histCount : max;
  int first = (histHead - histCount + HISTORY_LEN) % HISTORY_LEN;
  int skip = histCount - n;  // keep the newest when out is short
  for (int i = 0; i < n; i++) {
    out[i] = history[(first + skip + i) % HISTORY_LEN];
  }
  return n;
}

bool toNumber(JsonVariantConst v, float& out) {
  if (v.isNull()) return false;
  if (v.is<bool>()) {
    out = v.as<bool>() ? 1 : 0;
    return true;
  }
  if (v.is<float>() || v.is<long>() || v.is<double>()) {
    out = v.as<float>();
    return true;
  }
  if (v.is<const char*>()) {
    const char* s = v.as<const char*>();
    if (!s) return false;
    while (*s == ' ') s++;
    // Home Assistant switches and binary sensors report "on"/"off"
    if (!strcasecmp(s, "on") || !strcasecmp(s, "true") || !strcasecmp(s, "open")) {
      out = 1;
      return true;
    }
    if (!strcasecmp(s, "off") || !strcasecmp(s, "false") || !strcasecmp(s, "closed")) {
      out = 0;
      return true;
    }
    char* end = nullptr;
    float f = strtof(s, &end);
    if (end == s) return false;
    out = f;
    return true;
  }
  return false;
}

bool resolvePath(JsonVariantConst root, const String& pathIn, JsonVariantConst& out) {
  String path = pathIn;
  path.trim();
  path.replace("[", ".");
  path.replace("]", "");

  JsonVariantConst cur = root;
  int start = 0;
  while (start <= (int)path.length()) {
    int dot = path.indexOf('.', start);
    if (dot < 0) dot = path.length();
    String key = path.substring(start, dot);
    start = dot + 1;
    if (key.length() == 0) {
      if (dot >= (int)path.length()) break;
      continue;
    }

    if (cur.is<JsonArrayConst>()) {
      bool numeric = true;
      for (size_t i = 0; i < key.length(); i++) {
        if (!isdigit((unsigned char)key[i]) && !(i == 0 && key[i] == '-')) numeric = false;
      }
      if (!numeric) return false;
      JsonArrayConst arr = cur.as<JsonArrayConst>();
      int idx = key.toInt();
      if (idx < 0) idx += arr.size();  // -1 is the last element
      if (idx < 0 || idx >= (int)arr.size()) return false;
      cur = arr[idx];
    } else if (cur.is<JsonObjectConst>()) {
      JsonVariantConst next = cur.as<JsonObjectConst>()[key.c_str()];
      if (next.isNull()) return false;  // missing key, or an explicit null
      cur = next;
    } else {
      return false;
    }
  }
  out = cur;
  return !out.isNull();
}

namespace {

// One history element: a number, a [timestamp, value] pair, or an object
// with value / v / y / state.
bool historyItem(JsonVariantConst item, float& out) {
  if (toNumber(item, out)) return true;
  if (item.is<JsonArrayConst>()) {
    JsonArrayConst a = item.as<JsonArrayConst>();
    return a.size() > 0 && toNumber(a[a.size() - 1], out);
  }
  if (item.is<JsonObjectConst>()) {
    for (const char* k : {"value", "v", "y", "state"}) {
      if (toNumber(item[k], out)) return true;
    }
  }
  return false;
}

// A tile value: numbers formatted (whole numbers without decimals, so counts
// read "3", not "3.0"), strings as they are, booleans as on/off.
String tileValue(JsonVariantConst v, int decimals) {
  if (v.is<bool>()) return v.as<bool>() ? "on" : "off";
  if (v.is<float>() || v.is<long>() || v.is<double>()) {
    float f = v.as<float>();
    return formatNumber(f, fabsf(f - roundf(f)) < 1e-6f ? 0 : decimals);
  }
  if (v.is<const char*>()) return v.as<const char*>();
  return "--";
}

String firstString(JsonVariantConst o, std::initializer_list<const char*> keys) {
  for (const char* k : keys) {
    JsonVariantConst v = o[k];
    if (v.is<const char*>()) return v.as<const char*>();
  }
  return "";
}

// The array a tiles / list screen reads: the root itself, or root[key].
bool arrayAt(JsonVariantConst root, const char* key, JsonArrayConst& out) {
  if (root.is<JsonArrayConst>()) {
    out = root.as<JsonArrayConst>();
    return true;
  }
  JsonVariantConst v = root[key];
  if (!v.is<JsonArrayConst>()) return false;
  out = v.as<JsonArrayConst>();
  return true;
}

bool parseValue(const ScreenCfg& cfg, JsonVariantConst root, ScreenState& st) {
  // History first: with no value path, the newest history entry is the value.
  int histN = 0;
  float hist[HISTORY_LEN];
  if (cfg.historyPath.length()) {
    JsonVariantConst h;
    if (!resolvePath(root, cfg.historyPath, h) || !h.is<JsonArrayConst>()) {
      st.error = "no array at '" + cfg.historyPath + "'";
      return false;
    }
    JsonArrayConst arr = h.as<JsonArrayConst>();
    int total = arr.size();
    int skip = total > HISTORY_LEN ? total - HISTORY_LEN : 0;
    int i = 0;
    for (JsonVariantConst item : arr) {
      if (i++ < skip) continue;
      float f;
      if (historyItem(item, f)) hist[histN++] = f;
    }
  }

  float value = 0;
  String text;
  bool haveValue = false;
  if (cfg.valuePath.length()) {
    JsonVariantConst v;
    if (!resolvePath(root, cfg.valuePath, v)) {
      // A hub metric that only has text, e.g. {"value": null, "text": "All OK"}
      text = firstString(root, {"text"});
      if (!text.length()) {
        st.error = "no value at '" + cfg.valuePath + "'";
        return false;
      }
    } else if (toNumber(v, value)) {
      haveValue = true;
    } else if (v.is<const char*>()) {
      text = v.as<const char*>();
    } else {
      st.error = "'" + cfg.valuePath + "' is not a number or text";
      return false;
    }
  } else if (histN > 0) {
    value = hist[histN - 1];
    haveValue = true;
  } else if (toNumber(root, value)) {
    haveValue = true;
  }
  if (!haveValue && !text.length()) {
    st.error = "set a value path";
    return false;
  }

  // Unit from the data when the screen has none: our own contract uses
  // "unit"; Home Assistant puts it in attributes.unit_of_measurement.
  JsonVariantConst u;
  if (resolvePath(root, "unit", u) && u.is<const char*>()) {
    st.unit = u.as<const char*>();
  } else if (resolvePath(root, "attributes.unit_of_measurement", u) && u.is<const char*>()) {
    st.unit = u.as<const char*>();
  }

  st.text = text;
  if (haveValue) st.value = value;
  st.hasValue = true;
  if (cfg.historyPath.length()) {
    st.replaceHistory(hist, histN);
  } else if (haveValue) {
    st.push(value);
  }
  return true;
}

bool parseTiles(const ScreenCfg& cfg, JsonVariantConst root, ScreenState& st) {
  JsonArrayConst arr;
  if (!arrayAt(root, "tiles", arr)) {
    st.error = "no 'tiles' array";
    return false;
  }
  uint8_t n = 0;
  uint8_t worst = parseStatus(root["status"]);
  for (JsonVariantConst item : arr) {
    if (n >= MAX_TILES) break;
    Tile& t = st.tiles[n];
    t = Tile();
    if (item.is<JsonObjectConst>()) {
      t.label = firstString(item, {"label", "name", "title"});
      t.value = tileValue(item["value"], cfg.decimals);
      t.unit = firstString(item, {"unit"});
      t.status = parseStatus(item["status"]);
    } else {
      t.value = tileValue(item, cfg.decimals);
    }
    worst = max(worst, t.status);
    n++;
  }
  st.tileCount = n;
  st.status = worst;
  st.hasValue = true;
  return true;
}

bool parseList(JsonVariantConst root, ScreenState& st) {
  JsonArrayConst arr;
  if (!arrayAt(root, "items", arr)) {
    st.error = "no 'items' array";
    return false;
  }
  uint8_t n = 0;
  uint8_t worst = parseStatus(root["status"]);
  for (JsonVariantConst item : arr) {
    if (n >= MAX_ITEMS) break;
    Line& l = st.lines[n];
    l = Line();
    if (item.is<JsonObjectConst>()) {
      l.text = firstString(item, {"text", "label", "title", "name"});
      l.status = parseStatus(item["status"]);
    } else if (item.is<const char*>()) {
      l.text = item.as<const char*>();
    } else {
      l.text = tileValue(item, 2);
    }
    worst = max(worst, l.status);
    n++;
  }
  int left = (int)arr.size() - n;
  st.lineCount = n;
  st.more = (root["more"] | 0) + (left > 0 ? left : 0);
  st.status = worst;
  st.hasValue = true;
  return true;
}

}  // namespace

bool fetchScreen(const ScreenCfg& cfg, ScreenState& st) {
  st.lastAttempt = millis();
  st.attempted = true;

  if (cfg.url.length() == 0) {
    st.error = "no URL set";
    return false;
  }
  if (WiFi.status() != WL_CONNECTED) {
    st.error = "WiFi offline";
    return false;
  }

  WiFiClient plain;
  WiFiClientSecure secure;
  HTTPClient http;
  String err;
  if (!net::open(http, plain, secure, cfg.url, err)) {
    st.error = err;
    return false;
  }
  http.setConnectTimeout(3000);
  http.setTimeout(4000);
  http.useHTTP10(true);  // no chunked encoding, so the body can be streamed
  http.setFollowRedirects(HTTPC_STRICT_FOLLOW_REDIRECTS);
  http.addHeader("Accept", "application/json");
  if (cfg.auth.length()) http.addHeader("Authorization", cfg.auth);

  int code = http.GET();
  if (code <= 0) {
    st.error = net::connectError(secure);
    http.end();
    return false;
  }
  if (code != HTTP_CODE_OK) {
    st.error = "HTTP " + String(code);
    http.end();
    return false;
  }
  int size = http.getSize();
  if (size > MAX_JSON_BYTES) {
    st.error = "response too large (" + String(size / 1024) + " KB)";
    http.end();
    return false;
  }

  JsonDocument doc;
  DeserializationError e = deserializeJson(doc, http.getStream());
  http.end();
  if (e) {
    st.error = String("bad JSON: ") + e.c_str();
    return false;
  }
  JsonVariantConst root = doc.as<JsonVariantConst>();

  if (root.is<JsonObjectConst>()) {
    st.title = firstString(root, {"title", "label"});
  }
  bool parsed;
  switch (cfg.type) {
    case ScreenType::Tiles: parsed = parseTiles(cfg, root, st); break;
    case ScreenType::List: parsed = parseList(root, st); break;
    default:
      parsed = parseValue(cfg, root, st);
      if (parsed) st.status = parseStatus(root["status"]);
      break;
  }
  if (!parsed) return false;

  st.error = "";
  st.lastSuccess = millis();
  return true;
}
