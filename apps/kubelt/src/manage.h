#pragma once

// Managed cubes: settings and firmware pulled from a feed.
//
// A cube with a "managed" URL (e.g. https://kube.example.org/f/<token>) reads
// <managed>/manifest.json at boot and then every 6 hours:
//
//   {"settingsRev": 3, "settings": {...same shape as /api/settings...},
//    "firmware": {"version": "0.3.1", "size": 1224112, "sha256": "<hex>"}}
//
// New settings (a settingsRev it has not applied yet) are applied, keeping the
// cube's name, managed URL and WiFi, so a feed can never lock a cube out. A
// firmware version different from the running one is downloaded from
// <managed>/fw.bin, checked against size and sha256, and installed. This is
// how a cube in another house stays updatable; it also runs in safe mode.

#include <Arduino.h>

#include "settings.h"

namespace manage {

// Call once from setup(), before the tasks start.
void begin();

// Checks the feed when due. Call often from a background task: it returns at
// once when nothing is due. safeMode: firmware only, checked every 10 min.
void poll(bool safeMode);

// Download progress 0..100 while a firmware update runs, else -1.
int progress();

// Last result, for /api/status and the settings page.
String status();

// Settings that arrived from the feed, to be applied by loop().
bool takeSettings(Settings& out);

}  // namespace manage
