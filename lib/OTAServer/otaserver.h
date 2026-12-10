#pragma once

#include <WebServer.h>
#include <ESPmDNS.h>
#include <Update.h>

#include <WiFi.h>
#include <Preferences.h>

inline Preferences pref;

// Largest GIF the device accepts on POST /gif. The whole file sits in heap
// next to WiFi and the display driver while it plays.
//
// Measured on hardware before this allocation: 198 KB free, but only 110 KB in
// one contiguous block, and malloc needs contiguous memory. 96 KB fits with
// room left for the decoder's own buffers.
#define OTA_GIF_MAX_BYTES (96 * 1024)

class OTAServer {
  private:

  public:
    void init();
    void start();
    void run();
    void handle();
    void stop();

    void connectWiFi();

    // Like connectWiFi(), but gives up after timeoutMs and returns false, so
    // an app can fall back to a setup hotspot instead of hanging forever.
    // Also returns false straight away when no SSID is stored.
    bool connectWiFi(uint32_t timeoutMs);

    // mDNS and DHCP name, e.g. "kublet-office" -> http://kublet-office.local.
    // Call before connectWiFi() and run(). Defaults to "esp32".
    void setHostname(const char* hostname);
    const char* hostname();

    // The port-80 server behind /update, /config and /gif. Apps can add their
    // own routes. Routes registered before run() win over the library's,
    // because WebServer uses the first handler that matches (this is how an
    // app replaces the plain-text health check at "/").
    WebServer& web();

    // True while a firmware upload to /update is being received. Apps should
    // pause network and flash work meanwhile, so the update gets the heap,
    // the bandwidth and the flash to itself.
    bool updating();

    // True when the current request carries an Origin header for another
    // host: a page on some other site posting to the device from a browser
    // on the LAN. Browsers always send Origin on cross-site POSTs; tools and
    // the device's own pages do not send a foreign one. Use it to refuse
    // state-changing requests (the library does for /update and /config).
    static bool foreignOrigin();

    // A pushed GIF waits here until the app collects it. The app owns the
    // playback, because only the app knows how to restore its own screen.
    bool gifReady();
    const uint8_t* gifData();
    size_t gifLength();
    uint32_t gifDurationMs();
    void gifRelease();
};
