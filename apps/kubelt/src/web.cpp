#include "web.h"

#include "slides.h"

#include <DNSServer.h>
#include <LittleFS.h>
#include <functional>
#include <Preferences.h>
#include <WiFi.h>

#include "app.h"
#include "image.h"
#include "manage.h"
#include "page_gz.h"  // generated from page/index.html by gen_page.py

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

const char* STATUS_NAMES[] = {"", "ok", "warn", "alert"};

// One line describing what a screen currently shows, for the page.
String summarize(const ScreenCfg& c, const ScreenState& st) {
  if (!st.hasValue) return "";
  String s;
  switch (c.type) {
    case ScreenType::Tiles:
      for (int i = 0; i < st.tileCount; i++) {
        if (i) s += " | ";
        s += st.tiles[i].label + " " + st.tiles[i].value + st.tiles[i].unit;
      }
      if (!st.tileCount) s = "no tiles";
      break;
    case ScreenType::List:
      s = String(st.lineCount) + " line(s)";
      if (st.lineCount) s += ": " + st.lines[0].text;
      if (st.more) s += " (+" + String(st.more) + " more)";
      break;
    case ScreenType::Image:
      s = String(st.imageW) + "x" + String(st.imageH) + " JPEG";
      if (st.imageBytes) s += ", " + String(st.imageBytes / 1024) + " KB";
      if (st.slides) s += ", slide " + String(st.slide + 1) + "/" + String(st.slides);
      if (slides::screen() >= 0 && &st == &states[slides::screen()]) s += ", " + String(slides::cached()) + " stored";
      break;
    default:
      s = st.text.length() ? st.text : formatNumber(st.value, c.decimals);
      if (!st.text.length()) s += c.unit.length() ? c.unit : st.unit;
      break;
  }
  if (st.status != ST_NONE) s += String(" [") + STATUS_NAMES[st.status] + "]";
  return s;
}

// State-changing requests: refuse those a page on another site sends from a
// browser on the LAN (the cube's own page and tools/dev pass).
WebServer::THandlerFunction sameOrigin(WebServer::THandlerFunction h) {
  return [h]() {
    if (OTAServer::foreignOrigin()) {
      sendError(403, "cross-site request refused");
      return;
    }
    h();
  };
}

void handlePage() {
  srv().sendHeader("Cache-Control", "no-store");
  srv().sendHeader("Content-Encoding", "gzip");
  srv().send_P(200, "text/html", (const char*)PAGE_GZ, PAGE_GZ_LEN);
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
  {
    DataLock lock;  // fetchTask writes it
    doc["button"] = buttonLog;
    if (slides::screen() >= 0) doc["slides"] = slides::status();
  }
  if (srv().hasArg("files") && image::mount()) {  // /api/status?files: what fills the storage
    DataLock lock;
    doc["storage"] = String(LittleFS.usedBytes() / 1024) + " of " + String(LittleFS.totalBytes() / 1024) + " KB used";
    JsonArray files = doc["files"].to<JsonArray>();
    std::function<void(const String&, int)> walk = [&](const String& dir, int depth) {
      File d = LittleFS.open(dir);
      if (!d || !d.isDirectory()) return;
      for (File f = d.openNextFile(); f && files.size() < 200; f = d.openNextFile()) {
        String p = String(f.path());
        if (f.isDirectory()) {
          files.add(p + "/");
          if (depth < 3) walk(p, depth + 1);
        } else {
          files.add(p + " " + String(f.size()));
        }
      }
    };
    walk("/", 0);
  }
  // Firmware size and room for the next WiFi update (one OTA slot).
  doc["sketch"] = sketchBytes;
  doc["otaFree"] = otaSlotBytes;
  // Managed feed: where settings and firmware come from, and the last check.
  doc["managed"] = cfg.managed;
  if (cfg.managed.length()) doc["manage"] = manage::status();
  if (mode == Mode::Portal) {
    doc["ip"] = WiFi.softAPIP().toString();
    doc["ap"] = apName;
  } else {
    doc["ip"] = WiFi.localIP().toString();
    doc["ssid"] = WiFi.SSID();
    doc["rssi"] = WiFi.RSSI();
  }
  JsonArray arr = doc["screens"].to<JsonArray>();
  {
    DataLock lock;
    for (int i = 0; i < cfg.count; i++) {
      JsonObject o = arr.add<JsonObject>();
      const ScreenState& st = states[i];
      o["type"] = settings::typeName(cfg.screens[i].type);
      o["summary"] = summarize(cfg.screens[i], st);
      if (st.hasValue && cfg.screens[i].type == ScreenType::Value && !st.text.length()) {
        o["value"] = st.value;
      }
      o["points"] = st.histCount;
      o["error"] = st.error;
      o["age"] = st.hasValue ? (long)((millis() - st.lastSuccess) / 1000) : -1;
    }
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
  JsonDocument doc;
  if (sc.type == ScreenType::Image) {
    String summary;
    bool ok = image::test(sc, summary, err);
    doc["ok"] = ok;
    if (ok) doc["summary"] = summary;
    else doc["error"] = err;
    sendJson(200, doc);
    return;
  }
  ScreenState* st = new ScreenState();
  bool ok = fetchScreen(sc, *st);
  doc["ok"] = ok;
  if (ok) {
    String summary = summarize(sc, *st);
    if (sc.type == ScreenType::Value) summary += ", " + String(st->histCount) + " chart point(s)";
    doc["summary"] = summary;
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
  s.on("/api/settings", HTTP_POST, sameOrigin(handlePostSettings));
  s.on("/api/test", HTTP_POST, sameOrigin(handleTest));
  s.on("/api/scan", HTTP_GET, handleScan);
  s.on("/api/wifi", HTTP_POST, sameOrigin(handleWifi));
  s.on("/api/restart", HTTP_POST, sameOrigin(handleRestart));
  // OTAServer's /gif keeps a 96 KB upload in heap until the app collects it.
  // kubelt never plays pushed GIFs, so refuse them instead of leaking memory
  // that a later firmware update would need. (First registered route wins.)
  s.on("/gif", HTTP_POST, []() { srv().send(410, "text/plain", "kubelt does not show pushed GIFs"); });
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
