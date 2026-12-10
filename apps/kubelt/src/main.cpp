// kubelt: one firmware for all cubes.
//
// Each screen polls an HTTP endpoint for JSON and shows one value plus a
// history chart. Screens rotate on a timer; the button cycles them (short
// press) or shows device info (long press). Everything is configured in the
// browser at http://kublet-<name>.local/. With no working WiFi the cube opens
// a setup hotspot "Kublet-xxxx" instead.

#include <Arduino.h>
#include <WiFi.h>
#include <kgfx.h>
#include <otaserver.h>

#include "app.h"
#include "fetch.h"
#include "render.h"
#include "settings.h"
#include "web.h"

#define BUTTON_PIN 19            // active LOW, internal pull-up
#define LONG_PRESS_MS 1500
#define WIFI_TIMEOUT_MS 20000
#define PORTAL_RETRY_MS (5UL * 60 * 1000)  // retry WiFi when nobody uses the hotspot

OTAServer otaserver;
KGFX ui;

Settings cfg;
ScreenState states[MAX_SCREENS];
Mode mode = Mode::Station;
int current = 0;
bool redrawNeeded = true;
String apName;

static bool showInfo = false;
static unsigned long lastRotate = 0;
static unsigned long lastDraw = 0;
static unsigned long restartAt = 0;
static unsigned long portalSince = 0;
static int nextFetch = 0;

// --- callbacks used by web.cpp ---------------------------------------------

void applySettings(const Settings& next) {
  cfg = next;
  for (auto& st : states) st.reset();
  if (current >= cfg.count) current = 0;
  nextFetch = 0;
  render::setBrightness(cfg.brightness);
  lastRotate = millis();
  redrawNeeded = true;
  Serial.printf("Settings applied: %u screen(s)\n", cfg.count);
}

void requestRestart(uint32_t delayMs) { restartAt = millis() + delayMs; }

// --- screens -------------------------------------------------------------------

static void drawInfo() {
  String lines[6];
  int n = 0;
  if (mode == Mode::Portal) {
    lines[n++] = "Setup mode";
    lines[n++] = "WiFi: " + apName;
    lines[n++] = "http://" + WiFi.softAPIP().toString();
  } else {
    lines[n++] = String(otaserver.hostname()) + ".local";
    lines[n++] = WiFi.localIP().toString();
    lines[n++] = WiFi.SSID() + " (" + WiFi.RSSI() + " dBm)";
  }
  lines[n++] = "heap " + String(ESP.getFreeHeap() / 1024) + " KB, up " + String(millis() / 60000) + " min";
  lines[n++] = "kubelt v" KUBELT_VERSION;
  render::message(cfg.name, lines, n, 0x07FF);
}

static void draw() {
  lastDraw = millis();
  redrawNeeded = false;
  if (showInfo) {
    drawInfo();
    return;
  }
  if (mode == Mode::Portal) {
    String lines[] = {"1. Join WiFi " + apName, "2. Open http://" + WiFi.softAPIP().toString(),
                      "3. Enter your WiFi"};
    render::message("WiFi setup", lines, 3, 0xFFE0);
    return;
  }
  if (cfg.count == 0) {
    String lines[] = {"No screens yet.", "Open in a browser:", "http://" + String(otaserver.hostname()) + ".local",
                      WiFi.localIP().toString()};
    render::message(cfg.name, lines, 4, 0x07FF);
    return;
  }
  render::screen(cfg.screens[current], states[current], current, cfg.count);
}

// Refresh at most one due screen per loop pass, so the button and the web
// page stay responsive. Every screen is refreshed, not just the visible one,
// so charts keep filling in the background.
static void refreshDue() {
  if (cfg.count == 0 || WiFi.status() != WL_CONNECTED) return;
  unsigned long now = millis();
  for (int k = 0; k < cfg.count; k++) {
    int i = (nextFetch + k) % cfg.count;
    ScreenState& st = states[i];
    if (st.attempted && now - st.lastAttempt < cfg.screens[i].everySec * 1000UL) continue;

    bool ok = fetchScreen(cfg.screens[i], st);
    Serial.printf("Fetch %d '%s': %s\n", i, cfg.screens[i].title.c_str(),
                  ok ? String(st.value, 3).c_str() : st.error.c_str());
    nextFetch = (i + 1) % cfg.count;
    if (i == current) redrawNeeded = true;
    return;
  }
}

static void handleButton() {
  static bool down = false;
  static bool longFired = false;
  static unsigned long downAt = 0;

  bool pressed = digitalRead(BUTTON_PIN) == LOW;
  unsigned long now = millis();
  if (pressed && !down) {
    if (now - downAt < 40) return;  // debounce
    down = true;
    longFired = false;
    downAt = now;
  } else if (pressed && down && !longFired && now - downAt > LONG_PRESS_MS) {
    longFired = true;
    showInfo = !showInfo;
    redrawNeeded = true;
  } else if (!pressed && down) {
    down = false;
    if (!longFired && now - downAt > 40) {
      if (showInfo) {
        showInfo = false;
      } else if (cfg.count > 1) {
        current = (current + 1) % cfg.count;
      }
      lastRotate = now;
      redrawNeeded = true;
    }
    downAt = now;
  }
}

// --- setup / loop --------------------------------------------------------------

// --- crash-loop safe mode ---------------------------------------------------
//
// Some cubes cannot be put into the USB bootloader (the serial chip resets
// the ESP32 but does not drive GPIO0), so WiFi OTA is their only way back.
// If the app crashes on 3 boots in a row, boot into a minimal mode that only
// joins WiFi and serves /update, so a fixed build can always be deployed.
// RTC_NOINIT memory survives panics and watchdog resets but not power-off.

#define CRASH_MAGIC 0x6b75626cUL  // "kubl"
#define CRASHES_FOR_SAFE_MODE 3
#define STABLE_AFTER_MS 60000

RTC_NOINIT_ATTR static uint32_t crashMagic;
RTC_NOINIT_ATTR static uint32_t crashCount;
static bool safeMode = false;
static bool markedStable = false;

static void checkCrashLoop() {
  esp_reset_reason_t why = esp_reset_reason();
  bool crashed = why == ESP_RST_PANIC || why == ESP_RST_INT_WDT ||
                 why == ESP_RST_TASK_WDT || why == ESP_RST_WDT;
  if (crashMagic != CRASH_MAGIC || !crashed) {
    crashMagic = CRASH_MAGIC;
    crashCount = 0;
  }
  if (crashed) crashCount++;
  safeMode = crashCount >= CRASHES_FOR_SAFE_MODE;
  Serial.printf("Reset reason %d, crash count %u%s\n", (int)why, (unsigned)crashCount,
                safeMode ? " -> SAFE MODE" : "");
}

static void runSafeMode() {
  // Nothing but WiFi + OTA: no display, settings, fetching or web pages.
  otaserver.setHostname("kublet-safe");
  while (!otaserver.connectWiFi(30000)) {
    Serial.println("Safe mode: WiFi failed, retrying");
  }
  otaserver.run();
  Serial.printf("Safe mode: deploy a fixed build to %s\n", WiFi.localIP().toString().c_str());

  // Last, a plain status screen with the built-in font
  ui.init();
  ui.tft.fillScreen(TFT_BLACK);
  ui.tft.setTextColor(TFT_YELLOW, TFT_BLACK);
  ui.tft.drawString("SAFE MODE", 20, 60, 4);
  ui.tft.setTextColor(TFT_WHITE, TFT_BLACK);
  ui.tft.drawString("app crashed 3x", 20, 110, 2);
  ui.tft.drawString(WiFi.localIP().toString(), 20, 140, 4);
}

void setup() {
  Serial.begin(460800);
  Serial.println("\nkubelt v" KUBELT_VERSION);
  checkCrashLoop();
  if (safeMode) {
    runSafeMode();
    return;
  }
  pinMode(BUTTON_PIN, INPUT_PULLUP);

  ui.init();
  ui.clear();
  render::begin(ui);

  settings::load(cfg);
  render::setBrightness(cfg.brightness);

  String host = settings::hostnameFor(cfg.name);
  otaserver.setHostname(host.c_str());

  String lines[] = {"Connecting to WiFi..."};
  render::message(cfg.name, lines, 1, 0x07FF);

  // Our routes go in before otaserver.run() so "/" is the settings page.
  web::registerRoutes();

  if (otaserver.connectWiFi(WIFI_TIMEOUT_MS)) {
    mode = Mode::Station;
    WiFi.setAutoReconnect(true);
  } else {
    mode = Mode::Portal;
    web::startPortal();
    portalSince = millis();
  }
  otaserver.run();  // /update keeps working in setup mode too, for recovery

  if (mode == Mode::Station) {
    Serial.printf("Settings page: http://%s.local/ (%s)\n", otaserver.hostname(),
                  WiFi.localIP().toString().c_str());
  }
  lastRotate = millis();
  redrawNeeded = true;
}

void loop() {
  otaserver.handle();
  if (safeMode) {
    delay(2);
    return;
  }
  handleButton();
  unsigned long now = millis();

  // A minute without crashing: the next crash starts a fresh count.
  if (!markedStable && now > STABLE_AFTER_MS) {
    crashCount = 0;
    markedStable = true;
  }

  if (restartAt && (long)(now - restartAt) >= 0) {
    Serial.println("Restarting");
    delay(100);
    ESP.restart();
  }

  if (mode == Mode::Portal) {
    web::portalLoop();
    // Router down after a power cut? Without anyone on the hotspot, retry
    // the stored WiFi every few minutes by restarting.
    if (WiFi.softAPgetStationNum() > 0) portalSince = now;
    if (now - portalSince > PORTAL_RETRY_MS) requestRestart(0);
  } else {
    refreshDue();
    if (!showInfo && cfg.rotateSec > 0 && cfg.count > 1 &&
        now - lastRotate > cfg.rotateSec * 1000UL) {
      current = (current + 1) % cfg.count;
      lastRotate = now;
      redrawNeeded = true;
    }
  }

  // Redraw on change, and every few seconds for the "updated Xs ago" text.
  if (redrawNeeded || now - lastDraw > 5000) draw();
  delay(2);
}
