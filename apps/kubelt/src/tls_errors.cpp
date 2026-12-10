// mbedTLS's error-message table costs ~15 KB of flash, and the only callers
// (WiFiClientSecure's error logging) just print the text. The cubes update
// over WiFi only and the OTA slot is nearly full, so print the code instead.
// Linked in via -Wl,--wrap=mbedtls_strerror (platformio.ini).

#include <stddef.h>
#include <stdio.h>

extern "C" void __wrap_mbedtls_strerror(int ret, char* buf, size_t buflen) {
  if (buf && buflen) snprintf(buf, buflen, "TLS error -0x%04X", ret < 0 ? -ret : ret);
}
