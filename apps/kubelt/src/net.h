#pragma once

// Shared HTTP client setup: TLS mode, clock and User-Agent.
//
// https requests to the managed host (the feed this cube is managed by, usually
// reachable over the internet) are verified against the Let's Encrypt roots in
// roots.h. Other https URLs are LAN servers with self-signed certificates and
// stay unverified. Checking a certificate needs the time, so the clock is set
// over NTP once WiFi is up.

#include <Arduino.h>
#include <HTTPClient.h>
#include <WiFiClient.h>
#include <WiFiClientSecure.h>

namespace net {

// Call once, before any other net function and before tasks start.
void begin();

// Cube name (for the User-Agent) and managed base URL ("" = not managed).
void configure(const String& name, const String& managed);
String managed();

// Starts NTP; call once WiFi is connected.
void startClock();
bool clockReady();

// "https://Kube.Example.org:8443/f/x" -> "kube.example.org"
String hostOf(const String& url);

// Opens url on http with the right client. Returns false with err set when
// the URL is bad or a verified request has to wait for the clock.
bool open(HTTPClient& http, WiFiClient& plain, WiFiClientSecure& secure, const String& url,
          String& err);

// "connect failed", plus the TLS error code when the TLS handshake failed.
String connectError(WiFiClientSecure& secure);

}  // namespace net
