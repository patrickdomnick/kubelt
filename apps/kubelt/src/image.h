#pragma once

// Image screens: a baseline JPEG fetched from a URL, kept in the (otherwise
// unused) 1.4 MB "spiffs" data partition as LittleFS, so it survives screen
// rotation and reboots without holding heap. The cube re-downloads only when
// the server says the image changed (ETag / Last-Modified, answered by 304).
//
// Anything the cube cannot draw (PNG, progressive JPEG, huge files) is
// rejected with a hint to route it through the hub's /img proxy, which
// converts any public image to a 240x240 baseline JPEG.

#include <Arduino.h>

#include "fetch.h"
#include "settings.h"

#define MAX_IMAGE_BYTES (160 * 1024)

namespace image {

// Mount LittleFS on the "spiffs" partition, formatting it on first use.
bool mount();

// Download the screen's image to a temporary file if it changed. On success
// `changed` says whether a new file waits for commit(). Runs without the data
// lock (network time); st is the caller's private copy.
bool fetch(const ScreenCfg& cfg, int index, ScreenState& st, bool& changed);

// Move a downloaded file into place and remember its validators. Call with
// the data lock held, so the renderer never reads a half-replaced file.
void commit(const ScreenCfg& cfg, int index, ScreenState& st);
void discard(int index);

// A URL containing "{n}" is a slideshow: the cube fills in the slide number,
// steps to the next slide at every refresh (and on a button press), and the
// server's X-Slide / X-Slides headers say which slide it got and how many
// there are, so the display can show "3/5".
bool slideshow(const ScreenCfg& cfg);

// Remove stored images that no screen uses any more.
void prune(const Settings& s);

// Check a URL for the settings page without storing anything.
bool test(const ScreenCfg& cfg, String& summary, String& err);

// Draw screen `index`'s stored image straight to the display, centered and
// scaled down by 1/2/4/8 if needed. Returns false if there is none.
bool draw(int index, const ScreenState& st);

}  // namespace image
