#include "net.h"

#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>
#include <time.h>

#include "app.h"
#include "roots.h"

namespace {

SemaphoreHandle_t mu = nullptr;
String userAgent = "kubelt/" KUBELT_VERSION;
String managedUrl;
String managedHost;

struct Lock {
  Lock() { xSemaphoreTake(mu, portMAX_DELAY); }
  ~Lock() { xSemaphoreGive(mu); }
};

const time_t CLOCK_VALID_AFTER = 1735689600;  // 2025-01-01: earlier means "not set yet"

}  // namespace

namespace net {

void begin() {
  if (!mu) mu = xSemaphoreCreateMutex();
}

void configure(const String& name, const String& managed) {
  Lock l;
  userAgent = "kubelt/" KUBELT_VERSION " " + name;
  managedUrl = managed;
  managedHost = hostOf(managed);
}

String managed() {
  Lock l;
  return managedUrl;
}

void startClock() { configTime(0, 0, "pool.ntp.org", "time.google.com", "time.cloudflare.com"); }

bool clockReady() { return time(nullptr) > CLOCK_VALID_AFTER; }

String hostOf(const String& url) {
  int start = url.indexOf("://");
  start = start < 0 ? 0 : start + 3;
  int end = start;
  while (end < (int)url.length() && url[end] != '/' && url[end] != ':' && url[end] != '?') end++;
  String h = url.substring(start, end);
  int at = h.lastIndexOf('@');  // user:pass@host
  if (at >= 0) h = h.substring(at + 1);
  h.toLowerCase();
  return h;
}

bool open(HTTPClient& http, WiFiClient& plain, WiFiClientSecure& secure, const String& url,
          String& err) {
  bool https = url.startsWith("https://");
  String ua, trusted;
  {
    Lock l;
    ua = userAgent;
    trusted = managedHost;
  }
  if (https) {
    if (trusted.length() && hostOf(url) == trusted) {
      if (!clockReady()) {
        err = "waiting for clock";
        return false;
      }
      secure.setCACert(TRUSTED_ROOTS);
    } else {
      secure.setInsecure();  // LAN servers rarely have a trusted cert
    }
  }
  bool ok = https ? http.begin(secure, url) : http.begin(plain, url);
  if (!ok) {
    err = "bad URL";
    return false;
  }
  http.setUserAgent(ua);
  return true;
}

String connectError(WiFiClientSecure& secure) {
  char buf[48] = {0};
  int e = secure.lastError(buf, sizeof(buf));
  if (!e) return "connect failed";
  return "connect failed (" + String(buf) + ")";
}

}  // namespace net
