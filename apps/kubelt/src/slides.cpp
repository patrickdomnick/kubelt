#include "slides.h"

#include <HTTPClient.h>
#include <LittleFS.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <ArduinoJson.h>

#include "app.h"
#include "image.h"
#include "net.h"

namespace {

struct Meta {
  char etag[40];
  uint16_t w, h;
  bool ok;
};

Meta meta[slides::MAX_SLIDES];
int cachedScreen = -1;
String tmpl;
int totalCount = 0;
long showNowStamp = 0;
int pendingShowNow = -1;
int currentSlide = -1;           // the slide on display (window start)
char want[slides::MAX_SLIDES][40];  // the server's ETag for each slide (slides.json)
int listCount = 0;
String listEtag;
String syncStatus = "not synced yet";

void setStatus(const String& s) {  // with the data lock
  syncStatus = String(millis() / 1000) + "s " + s;
}

const char* INDEX_PATH = "/c.idx";
const char* TMP_PATH = "/c.tmp";
// LittleFS needs a few free blocks of its own (128 KB partition, 4 KB blocks).
const uint32_t KEEP_FREE = 12 * 1024;

String slidePath(int n) { return "/c" + String(n) + ".jpg"; }

void clearMeta() {
  memset(meta, 0, sizeof(meta));
  memset(want, 0, sizeof(want));
  totalCount = 0;
  listCount = 0;
  listEtag = "";
  currentSlide = -1;
}

void wipeFiles() {
  for (int n = 0; n < slides::MAX_SLIDES; n++) {
    String p = slidePath(n);
    if (LittleFS.exists(p)) LittleFS.remove(p);
  }
  LittleFS.remove(INDEX_PATH);
  LittleFS.remove(TMP_PATH);
}

void saveIndex() {
  File f = LittleFS.open(INDEX_PATH, "w");
  if (!f) return;
  f.print(tmpl + "\n" + String(totalCount) + "\n");
  for (int n = 0; n < slides::MAX_SLIDES; n++) {
    if (meta[n].ok) f.printf("%d %u %u %s\n", n, meta[n].w, meta[n].h, meta[n].etag[0] ? meta[n].etag : "-");
  }
  f.close();
}

// The stored slides, if they belong to this URL template; else start over.
void loadIndex() {
  File f = LittleFS.open(INDEX_PATH, "r");
  bool match = f && f.readStringUntil('\n') == tmpl;
  if (!match) {
    if (f) f.close();
    wipeFiles();
    return;
  }
  totalCount = f.readStringUntil('\n').toInt();
  while (f.available()) {
    String line = f.readStringUntil('\n');
    int n;
    unsigned w, h;
    char e[40];
    if (sscanf(line.c_str(), "%d %u %u %39s", &n, &w, &h, e) != 4) continue;
    if (n < 0 || n >= slides::MAX_SLIDES || !LittleFS.exists(slidePath(n))) continue;
    meta[n].w = w;
    meta[n].h = h;
    strlcpy(meta[n].etag, strcmp(e, "-") ? e : "", sizeof(meta[n].etag));
    meta[n].ok = true;
  }
  f.close();
}

void dropFrom(int from) {
  for (int n = from < 0 ? 0 : from; n < slides::MAX_SLIDES; n++) {
    if (!meta[n].ok) continue;
    LittleFS.remove(slidePath(n));
    meta[n].ok = false;
  }
}

uint32_t freeBytes() { return LittleFS.totalBytes() - LittleFS.usedBytes(); }

// With the data lock: drop the stored slide shown longest ago (the farthest
// ahead of the window), if it lies beyond position k; false if there is none.
bool evictBehind(int cur, int k, int count) {
  for (int d = count - 1; d > k; d--) {
    int n = (cur + d) % count;
    if (!meta[n].ok) continue;
    LittleFS.remove(slidePath(n));
    meta[n].ok = false;
    return true;
  }
  return false;
}

}  // namespace

namespace slides {

void configure(int screen, const String& urlTemplate) {
  if (screen == cachedScreen && urlTemplate == tmpl) return;
  cachedScreen = screen;
  tmpl = urlTemplate;
  clearMeta();
  pendingShowNow = -1;
  if (!image::mount()) return;
  if (screen < 0) {
    wipeFiles();
    return;
  }
  // The screen's single-image files (image.cpp) and leftovers of 0.3.2 are not needed.
  for (const char* ext : {".jpg", ".tag", ".tmp", ".nxt", ".ntm"}) LittleFS.remove("/s" + String(screen) + ext);
  loadIndex();
}

int screen() { return cachedScreen; }

bool sync(const ScreenCfg& cfg, bool (*stillValid)(), String& err) {
  String t;
  int cur;
  {
    DataLock lock;
    if (cachedScreen < 0 || !stillValid()) return true;
    t = tmpl;
    cur = currentSlide;
  }
  int at = t.indexOf("/slide/{n}");
  if (at < 0) {
    err = "slideshow URL must end in /slide/{n}.jpg";
    return false;
  }
  if (!image::mount()) {
    err = "no file storage";
    return false;
  }
  WiFiClient plain;
  WiFiClientSecure secure;
  HTTPClient http;
  http.setReuse(true);  // the list and the downloads share one TLS handshake
  const char* keep[] = {"ETag"};

  // 1. Which slides the server has now, and their ETags.
  if (!net::open(http, plain, secure, t.substring(0, at) + "/slides.json", err)) return false;
  http.setConnectTimeout(5000);
  http.setTimeout(8000);
  http.collectHeaders(keep, 1);
  http.addHeader("Accept", "application/json");
  if (cfg.auth.length()) http.addHeader("Authorization", cfg.auth);
  if (listEtag.length() && listCount > 0) http.addHeader("If-None-Match", listEtag);
  int code = http.GET();
  if (code <= 0) {
    err = net::connectError(secure);
    http.end();
    return false;
  }
  if (code == HTTP_CODE_OK) {
    JsonDocument doc;
    DeserializationError e = deserializeJson(doc, http.getStream());
    String newListEtag = http.header("ETag");
    http.end();
    JsonArrayConst etags = doc["etags"];
    if (e || etags.isNull()) {
      err = "bad slides.json";
      return false;
    }
    DataLock lock;
    if (!stillValid()) return true;
    listCount = 0;
    for (JsonVariantConst v : etags) {
      if (listCount >= MAX_SLIDES) break;
      strlcpy(want[listCount++], v | "", sizeof(want[0]));
    }
    listEtag = newListEtag;
    const char* sn = doc["showNow"] | "";
    long stamp = 0;
    int pos = -1;
    if (sscanf(sn, "%d %ld", &pos, &stamp) == 2 && stamp != showNowStamp && pos >= 0 && pos < listCount) {
      showNowStamp = stamp;
      pendingShowNow = pos;
    }
  } else if (code == HTTP_CODE_NOT_MODIFIED) {
    http.end();
  } else {
    err = "slides.json: HTTP " + String(code);
    http.end();
    return false;
  }

  int count;
  {
    // 2. Forget stored slides the server changed or no longer has.
    DataLock lock;
    if (!stillValid()) return true;
    count = listCount;
    totalCount = count;
    for (int n = 0; n < MAX_SLIDES; n++) {
      if (meta[n].ok && (n >= count || strcmp(meta[n].etag, want[n]) != 0)) {
        LittleFS.remove(slidePath(n));
        meta[n].ok = false;
      }
    }
    if (cur < 0 || cur >= count) cur = 0;
    setStatus("syncing, " + String(cached()) + " of " + String(count) + " stored");
  }

  // 3. Fill the window: the shown slide and the ones after it, while flash
  //    allows; make room by dropping the slides that were shown longest ago.
  String skipped;
  bool full = false;
  for (int k = 0; k < count; k++) {
    int n = (cur + k) % count;
    {
      DataLock lock;
      if (!stillValid()) return true;
      if (meta[n].ok) continue;
    }
    String url = t;
    url.replace("{n}", String(n));
    if (!net::open(http, plain, secure, url, err)) return false;
    http.setConnectTimeout(5000);
    http.setTimeout(8000);
    http.collectHeaders(keep, 1);
    http.addHeader("Accept", "image/jpeg");
    if (cfg.auth.length()) http.addHeader("Authorization", cfg.auth);
    code = http.GET();
    if (code <= 0) {
      err = net::connectError(secure);
      http.end();
      return false;
    }
    if (code != HTTP_CODE_OK) {
      err = "slide " + String(n + 1) + ": HTTP " + String(code);
      http.end();
      return false;
    }
    int len = http.getSize();
    if (len <= 0 || len > MAX_IMAGE_BYTES) {
      skipped = "slide " + String(n + 1) + ": size " + String(len);
      http.end();
      continue;
    }
    uint32_t need = ((uint32_t)len + 4095) / 4096 * 4096 + KEEP_FREE;
    {
      DataLock lock;
      while (freeBytes() < need && evictBehind(cur, k, count)) {
      }
    }
    if (freeBytes() < need) {
      full = true;
      http.end();
      break;
    }
    String newEtag = http.header("ETag");
    File f = LittleFS.open(TMP_PATH, "w");
    if (!f) {
      err = "cannot write file";
      http.end();
      return false;
    }
    WiFiClient* s = http.getStreamPtr();
    uint8_t buf[1024];
    uint32_t total = 0;
    unsigned long last = millis();
    String why;
    while (total < (uint32_t)len) {
      size_t avail = s->available();
      if (!avail) {
        if (!http.connected() || millis() - last > 8000) {
          why = "download incomplete";
          break;
        }
        delay(5);
        continue;
      }
      size_t wantBytes = (uint32_t)len - total;  // never read into the next response
      if (wantBytes > sizeof(buf)) wantBytes = sizeof(buf);
      if (wantBytes > avail) wantBytes = avail;
      int r = s->readBytes(buf, wantBytes);
      if (r <= 0) continue;
      last = millis();
      if (f.write(buf, r) != (size_t)r) {
        why = "storage full";
        break;
      }
      total += r;
    }
    f.close();
    http.end();
    uint16_t w = 0, h = 0;
    if (!why.length()) why = image::check(TMP_PATH, w, h);
    if (why.length()) {
      LittleFS.remove(TMP_PATH);
      skipped = "slide " + String(n + 1) + ": " + why;
      continue;
    }
    DataLock lock;
    if (!stillValid()) {
      LittleFS.remove(TMP_PATH);
      return true;
    }
    LittleFS.remove(slidePath(n));
    meta[n].ok = LittleFS.rename(TMP_PATH, slidePath(n));
    meta[n].w = w;
    meta[n].h = h;
    strlcpy(meta[n].etag, newEtag.length() < sizeof(meta[n].etag) ? newEtag.c_str() : "", sizeof(meta[n].etag));
    saveIndex();
  }

  DataLock lock;
  if (!stillValid()) return true;
  saveIndex();
  setStatus(String("synced, ") + cached() + " of " + count + " stored" + (full ? " (storage full)" : "") +
            ", free " + String(freeBytes() / 1024) + " KB" + (skipped.length() ? ", skipped " + skipped : ""));
  return true;
}

void shown(int n) { currentSlide = n; }

int total() { return totalCount; }

int cached() {
  int c = 0;
  for (int n = 0; n < MAX_SLIDES; n++) c += meta[n].ok;
  return c;
}

int next(int from) {
  int total = totalCount < MAX_SLIDES ? totalCount : MAX_SLIDES;
  if (total <= 0) return -1;
  for (int k = 1; k <= total; k++) {
    int n = ((from < 0 ? -1 : from) + k) % total;
    if (meta[n].ok) return n;
  }
  return -1;
}

bool info(int n, uint16_t& w, uint16_t& h) {
  if (n < 0 || n >= MAX_SLIDES || !meta[n].ok) return false;
  w = meta[n].w;
  h = meta[n].h;
  return true;
}

String path(int n) { return slidePath(n); }

String status() { return syncStatus; }

int takeShowNow() {
  int n = pendingShowNow;
  pendingShowNow = -1;
  return n;
}

}  // namespace slides
