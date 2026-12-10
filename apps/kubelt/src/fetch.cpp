#include "fetch.h"

#include <HTTPClient.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>

void ScreenState::reset() {
  histCount = 0;
  histHead = 0;
  hasValue = false;
  value = 0;
  unit = "";
  error = "";
  lastAttempt = 0;
  lastSuccess = 0;
  attempted = false;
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

  bool https = cfg.url.startsWith("https://");
  WiFiClient plain;
  WiFiClientSecure secure;
  if (https) secure.setInsecure();  // LAN servers rarely have a trusted cert

  HTTPClient http;
  http.setConnectTimeout(3000);
  http.setTimeout(4000);
  http.useHTTP10(true);  // no chunked encoding, so the body can be streamed
  http.setFollowRedirects(HTTPC_STRICT_FOLLOW_REDIRECTS);

  bool ok = https ? http.begin(secure, cfg.url) : http.begin(plain, cfg.url);
  if (!ok) {
    st.error = "bad URL";
    return false;
  }
  http.addHeader("Accept", "application/json");
  if (cfg.auth.length()) http.addHeader("Authorization", cfg.auth);

  int code = http.GET();
  if (code <= 0) {
    st.error = "connect failed";
    http.end();
    return false;
  }
  if (code != HTTP_CODE_OK) {
    st.error = "HTTP " + String(code);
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

  float value;
  bool haveValue = false;
  if (cfg.valuePath.length()) {
    JsonVariantConst v;
    if (!resolvePath(root, cfg.valuePath, v)) {
      st.error = "no value at '" + cfg.valuePath + "'";
      return false;
    }
    if (!toNumber(v, value)) {
      st.error = "'" + cfg.valuePath + "' is not a number";
      return false;
    }
    haveValue = true;
  } else if (histN > 0) {
    value = hist[histN - 1];
    haveValue = true;
  } else if (toNumber(root, value)) {
    haveValue = true;
  }
  if (!haveValue) {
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

  st.value = value;
  st.hasValue = true;
  if (cfg.historyPath.length()) {
    st.replaceHistory(hist, histN);
  } else {
    st.push(value);
  }
  st.error = "";
  st.lastSuccess = millis();
  return true;
}
