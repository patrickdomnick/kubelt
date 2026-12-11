#include "manage.h"

#include <ArduinoJson.h>
#include <Preferences.h>
#include <Update.h>
#include <WiFi.h>
#include <mbedtls/sha256.h>

#include "app.h"
#include "net.h"

namespace {

const uint32_t EVERY_MS = 6UL * 3600 * 1000;      // normal check interval
const uint32_t SAFE_EVERY_MS = 10UL * 60 * 1000;  // safe mode: look for a fix often
const uint32_t RETRY_MS = 15UL * 60 * 1000;       // after a failed check
const int MAX_MANIFEST_BYTES = 8192;
const uint32_t STALL_MS = 20000;                  // firmware download without data

SemaphoreHandle_t mu = nullptr;
String lastStatus = "not checked yet";
unsigned long lastCheckAt = 0;
Settings* pending = nullptr;
volatile int dlProgress = -1;

// poll() runs on one task only, so these need no lock.
String checkedBase;
String etag;
bool checkedOnce = false;
unsigned long nextAt = 0;
uint8_t failures = 0;

struct Lock {
  Lock() { xSemaphoreTake(mu, portMAX_DELAY); }
  ~Lock() { xSemaphoreGive(mu); }
};

void setStatus(const String& s) {
  Serial.printf("Manage: %s\n", s.c_str());
  Lock l;
  lastStatus = s;
  lastCheckAt = millis();
}

String nvsString(const char* key) {
  Preferences p;
  String v;
  if (p.begin("app", true)) {
    if (p.isKey(key)) v = p.getString(key, "");
    p.end();
  }
  return v;
}

long nvsLong(const char* key, long dflt) {
  Preferences p;
  long v = dflt;
  if (p.begin("app", true)) {
    if (p.isKey(key)) v = p.getLong(key, dflt);
    p.end();
  }
  return v;
}

void nvsPut(const char* key, const String& v) {
  Preferences p;
  if (p.begin("app", false)) {
    p.putString(key, v);
    p.end();
  }
}

void nvsPut(const char* key, long v) {
  Preferences p;
  if (p.begin("app", false)) {
    p.putLong(key, v);
    p.end();
  }
}

String hex(const uint8_t* d, size_t n) {
  static const char* digits = "0123456789abcdef";
  String s;
  s.reserve(n * 2);
  for (size_t i = 0; i < n; i++) {
    s += digits[d[i] >> 4];
    s += digits[d[i] & 15];
  }
  return s;
}

// Download <base>/fw.bin into the other OTA slot and restart into it. Only
// returns on failure (with the status set).
bool installFirmware(const String& base, const String& version, uint32_t size, const String& sha) {
  if (otaserver.updating()) {
    setStatus("firmware " + version + " waiting: a WiFi upload is running");
    return false;
  }
  WiFiClient plain;
  WiFiClientSecure secure;
  HTTPClient http;
  String err;
  if (!net::open(http, plain, secure, base + "/fw.bin", err)) {
    setStatus("firmware: " + err);
    return false;
  }
  http.setConnectTimeout(5000);
  http.setTimeout(STALL_MS);
  http.useHTTP10(true);
  int code = http.GET();
  if (code != HTTP_CODE_OK) {
    http.end();
    setStatus(code > 0 ? "firmware: HTTP " + String(code) : "firmware: " + net::connectError(secure));
    return false;
  }
  int len = http.getSize();
  if (len != (int)size) {
    http.end();
    setStatus("firmware: size " + String(len) + " but manifest says " + String(size));
    return false;
  }
  if (!Update.begin(size)) {
    http.end();
    setStatus(String("firmware: ") + Update.errorString());
    return false;
  }

  Serial.printf("Manage: installing v%s (%u bytes)\n", version.c_str(), (unsigned)size);
  dlProgress = 0;
  mbedtls_sha256_context ctx;
  mbedtls_sha256_init(&ctx);
  mbedtls_sha256_starts_ret(&ctx, 0);
  WiFiClient* s = http.getStreamPtr();
  uint8_t buf[1024];
  uint32_t total = 0;
  unsigned long lastData = millis();
  bool ok = true;
  while (total < size) {
    size_t avail = s->available();
    if (!avail) {
      if (!http.connected() || millis() - lastData > STALL_MS) {
        err = "download stopped at " + String(total * 100 / size) + "%";
        ok = false;
        break;
      }
      delay(5);
      continue;
    }
    size_t n = s->readBytes(buf, min(avail, min(sizeof(buf), (size_t)(size - total))));
    if (Update.write(buf, n) != n) {
      err = String("flash write: ") + Update.errorString();
      ok = false;
      break;
    }
    mbedtls_sha256_update_ret(&ctx, buf, n);
    total += n;
    lastData = millis();
    dlProgress = total * 100 / size;
  }
  http.end();
  uint8_t digest[32];
  mbedtls_sha256_finish_ret(&ctx, digest);
  mbedtls_sha256_free(&ctx);

  if (ok && hex(digest, 32) != sha) {
    err = "checksum mismatch, not installed";
    ok = false;
  }
  if (!ok) {
    Update.abort();
    dlProgress = -1;
    setStatus("firmware " + version + ": " + err);
    return false;
  }
  if (!Update.end()) {
    dlProgress = -1;
    setStatus(String("firmware: ") + Update.errorString());
    return false;
  }
  nvsPut("fw_sha", sha);
  setStatus("installed v" + version + ", restarting");
  delay(300);
  ESP.restart();
  return true;  // not reached
}

// Feed settings: name, managed URL (and WiFi, which lives elsewhere) stay.
// srev is the revision applied from the feed at sbase: a revision number only means something
// for the feed that issued it, so a new feed URL always gets its settings applied.
void takeFeedSettings(JsonObject so, long rev, const String& base) {
  String name, managed;
  {
    DataLock lock;
    name = cfg.name;
    managed = cfg.managed;
  }
  so["name"] = name;
  so["managed"] = managed;
  String json;
  serializeJson(so, json);
  Settings* next = new Settings();
  String err;
  if (!settings::fromJson(json, *next, err) || !settings::save(*next, err)) {
    delete next;
    setStatus("feed settings rejected: " + err);
    return;
  }
  nvsPut("srev", rev);
  nvsPut("sbase", base);
  Lock l;
  delete pending;
  pending = next;
}

// One check. Returns true when the feed answered sensibly.
bool check(const String& base, bool safeMode) {
  WiFiClient plain;
  WiFiClientSecure secure;
  HTTPClient http;
  String err;
  if (!net::open(http, plain, secure, base + "/manifest.json", err)) {
    setStatus(err);
    return false;
  }
  http.setConnectTimeout(5000);
  http.setTimeout(8000);
  http.useHTTP10(true);
  const char* keep[] = {"ETag"};
  http.collectHeaders(keep, 1);
  http.addHeader("Accept", "application/json");
  if (etag.length()) http.addHeader("If-None-Match", etag);
  int code = http.GET();
  if (code == HTTP_CODE_NOT_MODIFIED) {
    http.end();
    setStatus("up to date");
    return true;
  }
  if (code != HTTP_CODE_OK) {
    http.end();
    setStatus(code > 0 ? "feed: HTTP " + String(code) : "feed: " + net::connectError(secure));
    return false;
  }
  if (http.getSize() > MAX_MANIFEST_BYTES) {
    http.end();
    setStatus("feed: manifest too large");
    return false;
  }
  JsonDocument doc;
  DeserializationError e = deserializeJson(doc, http.getStream());
  String newEtag = http.header("ETag");
  http.end();
  if (e || !doc.is<JsonObject>()) {
    setStatus(String("feed: bad manifest ") + (e ? e.c_str() : ""));
    return false;
  }

  if (!safeMode && doc["settings"].is<JsonObject>()) {
    long rev = doc["settingsRev"] | 0L;
    if (rev != nvsLong("srev", -1) || nvsString("sbase") != base)
      takeFeedSettings(doc["settings"].as<JsonObject>(), rev, base);
  }

  JsonObjectConst fw = doc["firmware"];
  if (!fw.isNull()) {
    String version = fw["version"] | "";
    uint32_t size = fw["size"] | 0;
    String sha = fw["sha256"] | "";
    sha.toLowerCase();
    // fw_sha: the image installed last. If it still reports another version
    // (the manifest's version string is wrong), do not install it again.
    if (version.length() && version != KUBELT_VERSION && size > 0 && sha.length() == 64 &&
        sha != nvsString("fw_sha")) {
      etag = "";  // look again next time, even if the manifest is unchanged
      return installFirmware(base, version, size, sha);
    }
  }
  etag = newEtag;
  setStatus("ok, v" KUBELT_VERSION " is current");
  return true;
}

}  // namespace

namespace manage {

void begin() {
  if (!mu) mu = xSemaphoreCreateMutex();
}

void poll(bool safeMode) {
  String base = net::managed();
  if (base != checkedBase) {  // new or changed feed: check right away
    checkedBase = base;
    etag = "";
    checkedOnce = false;
    failures = 0;
    if (!base.length()) setStatus("not managed");
  }
  if (!base.length() || WiFi.status() != WL_CONNECTED) return;
  if (checkedOnce && (long)(millis() - nextAt) < 0) return;
  if (base.startsWith("https://") && !net::clockReady()) return;  // NTP not done yet

  checkedOnce = true;
  bool ok = check(base, safeMode);
  uint32_t wait;
  if (safeMode) {
    wait = SAFE_EVERY_MS;
  } else if (ok) {
    failures = 0;
    wait = EVERY_MS;
  } else {
    if (failures < 24) failures++;
    wait = min((uint32_t)(RETRY_MS * failures), EVERY_MS);
  }
  nextAt = millis() + wait;
}

int progress() { return dlProgress; }

String status() {
  Lock l;
  if (!lastCheckAt) return lastStatus;
  return lastStatus + " (" + String((millis() - lastCheckAt) / 60000) + " min ago)";
}

bool takeSettings(Settings& out) {
  Lock l;
  if (!pending) return false;
  out = *pending;
  delete pending;
  pending = nullptr;
  return true;
}

}  // namespace manage
