// kubelt: one firmware for all cubes.
//
// Each screen polls an HTTP endpoint and shows one value with a history
// chart, up to four tiles, a short list, or a JPEG image. Screens rotate on
// a timer; the button cycles them (short press) or shows device info (long
// press). Everything is configured in the browser at
// http://kublet-<name>.local/. With no working WiFi the cube opens a setup
// hotspot "Kublet-xxxx" instead.
//
// Fetching runs in its own task on core 0, so a slow or dead data source can
// never block the button, the settings page or a WiFi firmware update.
// A cube with a "managed" feed URL also pulls its settings and firmware from
// that feed (manage.cpp), so it stays updatable when it is far away.

#include <Arduino.h>
#include <WiFi.h>
#include <kgfx.h>
#include <otaserver.h>

#include "app.h"
#include "fetch.h"
#include "image.h"
#include "manage.h"
#include "net.h"
#include "render.h"
#include "slides.h"
#include "settings.h"
#include "web.h"

#define BUTTON_PIN 19            // active LOW, internal pull-up
#define LONG_PRESS_MS 1500
#define SLIDE_SYNC_MS 30000UL  // the cached slideshow refills its window this often
#define WIFI_TIMEOUT_MS 20000
#define PORTAL_RETRY_MS (5UL * 60 * 1000)  // retry WiFi when nobody uses the hotspot
#define FETCH_STACK 12288        // TLS handshake + JSON parsing + a 1 KB copy buffer

OTAServer otaserver;
KGFX ui;

Settings cfg;
ScreenState states[MAX_SCREENS];
Mode mode = Mode::Station;
int current = 0;
volatile bool redrawNeeded = true;
String apName;
SemaphoreHandle_t dataLock = nullptr;
uint32_t sketchBytes = 0;
uint32_t otaSlotBytes = 0;

static bool showInfo = false;
static unsigned long lastRotate = 0;
static unsigned long lastDraw = 0;
static unsigned long restartAt = 0;
static unsigned long portalSince = 0;
static int nextFetch = 0;
static uint32_t cfgGen = 0;              // bumped on every settings change
static volatile int pendingJump = -1;    // screen that just turned "alert"
static uint32_t syncGen = 0;             // cfgGen when the running slideshow sync started
static unsigned long slideShownAt = 0;   // when the slideshow last moved on
String buttonLog;                        // last presses and what they did, for /api/status

// With the data lock held.
static void logButton(const String& what) {
  buttonLog = String(millis() / 1000) + "s " + what + (buttonLog.length() ? "; " + buttonLog : "");
  if (buttonLog.length() > 200) buttonLog = buttonLog.substring(0, 200);
  Serial.printf("Button: %s\n", what.c_str());
}
static int drawnImage = -1;              // image screen currently on the display
static uint32_t drawnImageVersion = 0;
static bool drawnImageError = false;

// --- callbacks used by web.cpp ---------------------------------------------

// With the data lock (or before the tasks start): the first slideshow screen
// keeps all its slides in flash (slides.h).
static void configureSlideshow() {
  int show = -1;
  for (int i = 0; i < cfg.count && show < 0; i++) {
    if (image::slideshow(cfg.screens[i])) show = i;
  }
  slides::configure(show, show >= 0 ? cfg.screens[show].url : String());
}

void applySettings(const Settings& next) {
  {
    DataLock lock;
    cfg = next;
    for (auto& st : states) st.reset();
    if (current >= cfg.count) current = 0;
    nextFetch = 0;
    cfgGen++;
    image::prune(cfg);
    configureSlideshow();
  }
  net::configure(cfg.name, cfg.managed);
  render::setBrightness(cfg.brightness);
  lastRotate = millis();
  drawnImage = -1;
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

// Image screens are only redrawn when something changed: decoding a JPEG
// takes a few hundred ms, too slow for the 5 s refresh of the other screens.
static bool drawImageScreen(const ScreenCfg& sc, const ScreenState& st) {
  if (st.imageVersion == 0) return false;  // nothing stored yet: normal screen
  bool err = st.error.length() > 0;
  if (drawnImage == current && drawnImageVersion == st.imageVersion && drawnImageError == err) {
    return true;
  }
  bool ok = current == slides::screen() ? image::drawFile(slides::path(st.slide), st.imageW, st.imageH)
                                         : image::draw(current, st);
  if (!ok) return false;
  TFT_eSPI& tft = render::tft();
  if (image::slideshow(sc) && st.slides > 1) {  // "3/5", like the page counter of other screens
    String page = String(st.slide + 1) + "/" + st.slides;
    tft.setTextFont(2);
    int w = tft.textWidth(page);
    tft.fillRoundRect(214 - w, 3, w + 10, 18, 4, TFT_BLACK);
    tft.setTextColor(TFT_WHITE, TFT_BLACK);
    tft.drawString(page, 219 - w, 4);
  }
  if (err) tft.fillCircle(229, 11, 5, TFT_RED);  // last fetch failed
  drawnImage = current;
  drawnImageVersion = st.imageVersion;
  drawnImageError = err;
  return true;
}

static void draw() {
  lastDraw = millis();
  redrawNeeded = false;
  int progress = manage::progress();
  if (progress >= 0) {
    drawnImage = -1;
    String lines[] = {"Installing new firmware", String(progress) + "%", "Please keep the cube plugged in"};
    render::message("Updating", lines, 3, 0xFFE0);
    return;
  }
  if (!showInfo && mode == Mode::Station && cfg.count > 0) {
    DataLock lock;
    const ScreenCfg& sc = cfg.screens[current];
    if (sc.type == ScreenType::Image && drawImageScreen(sc, states[current])) return;
    drawnImage = -1;
    render::screen(sc, states[current], current, cfg.count);
    return;
  }
  drawnImage = -1;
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
  String lines[] = {"No screens yet.", "Open in a browser:", "http://" + String(otaserver.hostname()) + ".local",
                    WiFi.localIP().toString()};
  render::message(cfg.name, lines, 4, 0x07FF);
}

// --- fetching (core 0) ------------------------------------------------------
//
// Refreshes one due screen at a time, the visible one or not, so charts keep
// filling in the background. The network part runs on a private copy of the
// screen's state without the lock; the result is copied back only if the
// settings did not change meanwhile.

// With the data lock held: show stored slide n of the cached slideshow.
static bool showSlide(int n) {
  int i = slides::screen();
  uint16_t w, h;
  if (i < 0 || !slides::info(n, w, h)) return false;
  ScreenState& st = states[i];
  st.slide = n;
  st.slides = slides::total();
  st.imageW = w;
  st.imageH = h;
  st.imageVersion++;
  st.hasValue = true;
  slides::shown(n);
  slideShownAt = millis();
  if (i == current) redrawNeeded = true;
  return true;
}

static bool syncStillValid() { return syncGen == cfgGen; }  // called with the data lock

static void fetchTask(void*) {
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(250));
    // A firmware upload gets the heap, the network and the flash to itself.
    if (otaserver.updating() || WiFi.status() != WL_CONNECTED) continue;
    manage::poll(false);  // returns at once unless a feed check is due

    int i = -1;
    ScreenCfg sc;
    ScreenState* work = nullptr;
    uint32_t gen;
    bool sync = false;
    {
      DataLock lock;
      unsigned long now = millis();
      for (int k = 0; k < cfg.count; k++) {
        int idx = (nextFetch + k) % cfg.count;
        const ScreenState& st = states[idx];
        bool cachedShow = idx == slides::screen();
        // The cached slideshow checks its server every SLIDE_SYNC_MS; paging
        // through the stored slides needs no network.
        uint32_t every = cachedShow ? SLIDE_SYNC_MS : cfg.screens[idx].everySec * 1000UL;
        if (st.attempted && now - st.lastAttempt < every) continue;
        i = idx;
        sync = cachedShow;
        break;
      }
      if (i < 0) continue;
      sc = cfg.screens[i];
      gen = cfgGen;
      nextFetch = (i + 1) % cfg.count;
      states[i].lastAttempt = now;
      states[i].attempted = true;
      if (sync) syncGen = gen;
      else work = new ScreenState(states[i]);
    }

    if (sync) {
      String err;
      unsigned long t0 = millis();
      bool ok = slides::sync(sc, syncStillValid, err);
      DataLock lock;
      if (gen == cfgGen) {
        ScreenState& st = states[i];
        st.error = ok ? "" : err;
        if (ok) st.lastSuccess = millis();
        st.slides = slides::total();
        if (i == current) redrawNeeded = true;
      }
      Serial.printf("Slides: %s, %d of %d stored (%lu ms)\n", ok ? "synced" : err.c_str(), slides::cached(),
                    slides::total(), millis() - t0);
      continue;
    }

    bool changed = false;
    bool ok = sc.type == ScreenType::Image ? image::fetch(sc, i, *work, changed) : fetchScreen(sc, *work);
    work->lastAttempt = millis();
    work->attempted = true;
    {
      DataLock lock;
      if (gen == cfgGen) {
        if (changed) image::commit(sc, i, *work);
        uint8_t before = states[i].status;
        states[i] = *work;
        if (cfg.alertJump && work->status == ST_ALERT && before != ST_ALERT) pendingJump = i;
        if (i == current) redrawNeeded = true;
      } else if (changed) {
        image::discard(i);
      }
    }
    if (ok) {
      Serial.printf("Fetch %d '%s' (%s): ok%s\n", i, sc.title.c_str(), settings::typeName(sc.type),
                    changed ? ", new image" : "");
    } else {
      Serial.printf("Fetch %d '%s': %s\n", i, sc.title.c_str(), work->error.c_str());
    }
    delete work;
  }
}

// Main loop, about 5 times a second: the cached slideshow moves on every
// "Refresh" seconds, jumps to a "show now" message, and shows its first slide
// as soon as one is stored.
static void slideshowTick(unsigned long now) {
  DataLock lock;
  int i = slides::screen();
  if (i < 0) return;
  ScreenState& st = states[i];
  st.slides = slides::total();
  int jump = slides::takeShowNow();
  if (jump >= 0 && showSlide(jump)) {
    if (current != i) {
      current = i;
      lastRotate = now;
      redrawNeeded = true;
    }
    showInfo = false;
  } else if (st.imageVersion == 0) {
    showSlide(slides::next(-1));
  } else if (now - slideShownAt >= cfg.screens[i].everySec * 1000UL) {
    int n = slides::next(st.slide);
    if (n < 0 || n == st.slide || !showSlide(n)) slideShownAt = now;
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
    { DataLock lock; logButton("long"); }
    showInfo = !showInfo;
    redrawNeeded = true;
  } else if (!pressed && down) {
    down = false;
    if (!longFired && now - downAt > 40) {
      if (showInfo) {
        showInfo = false;
      } else {
        // The slideshow takes the press itself (next stored photo, at once)
        // until its last slide; after that, or on any other screen, the press
        // goes to the next screen.
        DataLock lock;
        int n = current == slides::screen() ? slides::next(states[current].slide) : -1;
        bool more = n >= 0 && n != states[current].slide && (cfg.count == 1 || n > states[current].slide);
        if (more && showSlide(n)) {
          logButton("short: slide " + String(n + 1));
        } else if (cfg.count > 1) {
          current = (current + 1) % cfg.count;
          logButton("short: next screen");
        } else {
          logButton("short: nothing (" + String(states[current].slides) + " slides)");
        }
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

static void safeManageTask(void*) {
  for (;;) {
    manage::poll(true);
    vTaskDelay(pdMS_TO_TICKS(5000));
  }
}

static void runSafeMode() {
  // Nothing but WiFi + OTA (LAN upload, and the managed feed if one is set):
  // no display content, settings, fetching or web pages.
  otaserver.setHostname("kublet-safe");
  while (!otaserver.connectWiFi(30000)) {
    Serial.println("Safe mode: WiFi failed, retrying");
  }
  otaserver.run();
  Serial.printf("Safe mode: deploy a fixed build to %s\n", WiFi.localIP().toString().c_str());

  String managed = settings::loadManaged();
  if (managed.length()) {
    net::configure("safe-mode", managed);
    net::startClock();
    xTaskCreatePinnedToCore(safeManageTask, "manage", FETCH_STACK, nullptr, 1, nullptr, 0);
    Serial.printf("Safe mode: also pulling fixes from %s\n", managed.c_str());
  }

  // Last, a plain status screen with the built-in font
  ui.init();
  ui.tft.fillScreen(TFT_BLACK);
  ui.tft.setTextColor(TFT_YELLOW, TFT_BLACK);
  ui.tft.drawString("SAFE MODE", 20, 60, 4);
  ui.tft.setTextColor(TFT_WHITE, TFT_BLACK);
  ui.tft.drawString("app crashed 3x", 20, 110, 2);
  ui.tft.drawString(WiFi.localIP().toString(), 20, 140, 4);
  if (managed.length()) ui.tft.drawString("checking feed for a fix", 20, 180, 2);
}

void setup() {
  Serial.begin(460800);
  Serial.println("\nkubelt v" KUBELT_VERSION);
  checkCrashLoop();
  net::begin();
  manage::begin();
  if (safeMode) {
    runSafeMode();
    return;
  }
  pinMode(BUTTON_PIN, INPUT_PULLUP);
  dataLock = xSemaphoreCreateMutex();

  ui.init();
  ui.clear();
  render::begin(ui);

  settings::load(cfg);
  configureSlideshow();  // stored slides show at once, even before WiFi
  net::configure(cfg.name, cfg.managed);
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
    net::startClock();  // certificates of the managed feed are checked against it
  } else {
    mode = Mode::Portal;
    web::startPortal();
    portalSince = millis();
  }
  otaserver.run();  // /update keeps working in setup mode too, for recovery

  // getSketchSize() hashes the whole running image (~0.6 s): measure once.
  sketchBytes = ESP.getSketchSize();
  otaSlotBytes = ESP.getFreeSketchSpace();
  Serial.printf("Firmware %u KB, %u KB room for the next update\n", (unsigned)(sketchBytes / 1024),
                (unsigned)(otaSlotBytes / 1024));

  if (mode == Mode::Station) {
    Serial.printf("Settings page: http://%s.local/ (%s)\n", otaserver.hostname(),
                  WiFi.localIP().toString().c_str());
    xTaskCreatePinnedToCore(fetchTask, "fetch", FETCH_STACK, nullptr, 1, nullptr, 0);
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
  static unsigned long lastTick = 0;
  if (mode == Mode::Station && now - lastTick >= 200) {
    lastTick = now;
    slideshowTick(now);
  }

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
    Settings fromFeed;
    if (manage::takeSettings(fromFeed)) applySettings(fromFeed);
    static int shownProgress = -1;
    if (manage::progress() != shownProgress) {
      shownProgress = manage::progress();
      redrawNeeded = true;
    }
    int jump = pendingJump;
    if (jump >= 0) {
      // A screen just turned "alert": show it now and hold it a full rotation.
      pendingJump = -1;
      if (jump < cfg.count) {
        current = jump;
        showInfo = false;
        lastRotate = now;
        redrawNeeded = true;
      }
    }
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
