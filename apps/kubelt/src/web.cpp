#include "web.h"

#include <DNSServer.h>
#include <Preferences.h>
#include <WiFi.h>

#include "app.h"
#include "page.h"

namespace {

DNSServer dns;
bool portalRunning = false;

WebServer& srv() { return otaserver.web(); }

void sendJson(int code, JsonDocument& doc) {
  String out;
  serializeJson(doc, out);
  srv().sendHeader("Cache-Control", "no-store");
  srv().send(code, "application/json", out);
}

void sendError(int code, const String& msg) {
  JsonDocument doc;
  doc["ok"] = false;
  doc["error"] = msg;
  sendJson(code, doc);
}

void handlePage() {
  srv().sendHeader("Cache-Control", "no-store");
  srv().send_P(200, "text/html", PAGE_HTML);
}

void handleStatus() {
  JsonDocument doc;
  doc["version"] = KUBELT_VERSION;
  doc["mode"] = mode == Mode::Portal ? "setup" : "station";
  doc["name"] = cfg.name;
  doc["hostname"] = String(otaserver.hostname()) + ".local";
  doc["uptime"] = millis() / 1000;
  doc["heap"] = ESP.getFreeHeap();
  doc["current"] = current;
  if (mode == Mode::Portal) {
    doc["ip"] = WiFi.softAPIP().toString();
    doc["ap"] = apName;
  } else {
    doc["ip"] = WiFi.localIP().toString();
    doc["ssid"] = WiFi.SSID();
    doc["rssi"] = WiFi.RSSI();
  }
  JsonArray arr = doc["screens"].to<JsonArray>();
  for (int i = 0; i < cfg.count; i++) {
    JsonObject o = arr.add<JsonObject>();
    const ScreenState& st = states[i];
    if (st.hasValue) o["value"] = st.value;
    o["points"] = st.histCount;
    o["error"] = st.error;
    o["age"] = st.hasValue ? (long)((millis() - st.lastSuccess) / 1000) : -1;
  }
  sendJson(200, doc);
}

void handleGetSettings() {
  srv().sendHeader("Cache-Control", "no-store");
  srv().send(200, "application/json", settings::toJson(cfg));
}

void handlePostSettings() {
  Settings next;
  String err;
  if (!settings::fromJson(srv().arg("plain"), next, err)) {
    sendError(400, err);
    return;
  }
  if (!settings::save(next, err)) {
    sendError(500, err);
    return;
  }

  // A new name means a new mDNS hostname, which needs a restart.
  bool renamed = settings::hostnameFor(next.name) != otaserver.hostname();
  JsonDocument doc;
  doc["ok"] = true;
  doc["restart"] = renamed;
  if (renamed) doc["hostname"] = settings::hostnameFor(next.name) + ".local";
  sendJson(200, doc);

  if (renamed) {
    requestRestart(1500);
  } else {
    applySettings(next);
  }
}

// Fetch a screen config once without saving it, so the page can show what
// the value path resolves to.
void handleTest() {
  JsonDocument in;
  if (deserializeJson(in, srv().arg("plain"))) {
    sendError(400, "invalid JSON");
    return;
  }
  ScreenCfg sc;
  String err;
  if (!settings::screenFromJson(in.as<JsonVariantConst>(), sc, err)) {
    sendError(400, err);
    return;
  }
  ScreenState* st = new ScreenState();
  bool ok = fetchScreen(sc, *st);
  JsonDocument doc;
  doc["ok"] = ok;
  if (ok) {
    doc["value"] = st->value;
    doc["points"] = st->histCount;
    doc["unit"] = sc.unit.length() ? sc.unit : st->unit;
  } else {
    doc["error"] = st->error;
  }
  delete st;
  sendJson(200, doc);
}

void handleScan() {
  int n = WiFi.scanNetworks();
  JsonDocument doc;
  JsonArray arr = doc.to<JsonArray>();
  for (int i = 0; i < n; i++) {
    String ssid = WiFi.SSID(i);
    if (!ssid.length()) continue;
    bool dup = false;
    for (JsonObject o : arr) {
      if (ssid == o["ssid"].as<String>()) dup = true;
    }
    if (dup) continue;
    JsonObject o = arr.add<JsonObject>();
    o["ssid"] = ssid;
    o["rssi"] = WiFi.RSSI(i);
    o["secure"] = WiFi.encryptionType(i) != WIFI_AUTH_OPEN;
  }
  WiFi.scanDelete();
  sendJson(200, doc);
}

void handleWifi() {
  JsonDocument in;
  if (deserializeJson(in, srv().arg("plain"))) {
    sendError(400, "invalid JSON");
    return;
  }
  String ssid = in["ssid"] | "";
  String pw = in["pw"] | "";
  ssid.trim();
  if (!ssid.length() || ssid.length() > 32 || pw.length() > 63) {
    sendError(400, "SSID must be 1-32 characters, password at most 63");
    return;
  }

  Preferences p;
  if (!p.begin("core", false)) {
    sendError(500, "cannot open NVS");
    return;
  }
  // Same network and an empty password field: keep the stored password.
  if (pw.length() == 0 && p.getString("ssid", "") == ssid) {
    pw = p.getString("pw", "");
  }
  p.putString("ssid", ssid);
  p.putString("pw", pw);
  p.end();

  JsonDocument doc;
  doc["ok"] = true;
  doc["restart"] = true;
  sendJson(200, doc);
  requestRestart(1500);
}

void handleRestart() {
  JsonDocument doc;
  doc["ok"] = true;
  sendJson(200, doc);
  requestRestart(500);
}

void handleNotFound() {
  // Captive portal: send every foreign host (connectivity checks from
  // phones and laptops) to the setup page.
  if (portalRunning) {
    String ip = WiFi.softAPIP().toString();
    if (srv().hostHeader() != ip) {
      srv().sendHeader("Location", "http://" + ip + "/", true);
      srv().send(302, "text/plain", "");
      return;
    }
  }
  srv().send(404, "text/plain", "not found");
}

}  // namespace

namespace web {

void registerRoutes() {
  WebServer& s = srv();
  s.on("/", HTTP_GET, handlePage);
  s.on("/api/status", HTTP_GET, handleStatus);
  s.on("/api/settings", HTTP_GET, handleGetSettings);
  s.on("/api/settings", HTTP_POST, handlePostSettings);
  s.on("/api/test", HTTP_POST, handleTest);
  s.on("/api/scan", HTTP_GET, handleScan);
  s.on("/api/wifi", HTTP_POST, handleWifi);
  s.on("/api/restart", HTTP_POST, handleRestart);
  s.onNotFound(handleNotFound);
}

void startPortal() {
  uint64_t mac = ESP.getEfuseMac();
  char name[16];
  snprintf(name, sizeof(name), "Kublet-%02X%02X", (uint8_t)(mac >> 32), (uint8_t)(mac >> 40));
  apName = name;

  // AP+STA so /api/scan can list networks while the hotspot is up
  WiFi.mode(WIFI_AP_STA);
  WiFi.softAP(apName.c_str());
  delay(100);
  dns.setErrorReplyCode(DNSReplyCode::NoError);
  dns.start(53, "*", WiFi.softAPIP());
  portalRunning = true;
  Serial.printf("Portal: join WiFi '%s', open http://%s/\n", apName.c_str(),
                WiFi.softAPIP().toString().c_str());
}

void portalLoop() {
  if (portalRunning) dns.processNextRequest();
}

}  // namespace web
