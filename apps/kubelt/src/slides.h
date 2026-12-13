#pragma once

// Slideshow cache. The first image screen whose URL contains "{n}" keeps every
// slide of its server in flash (LittleFS), as many as fit, and pages through
// them locally: the timer and the button show the next stored slide at once,
// without the network, and the slides stay after a reboot or while offline.
//
// The partition holds 128 KB, so the cube keeps a window: the slide on display
// and as many of the following ones as fit, dropping the ones shown longest
// ago. fetchTask runs sync() every half minute: one request for slides.json
// (N, every slide's ETag, a "show now" message; 304 when unchanged), then the
// missing slides of the window, all on one kept-alive connection.

#include <Arduino.h>

#include "settings.h"

namespace slides {

constexpr int MAX_SLIDES = 64;

// With the data lock: the cached slideshow is screen `screen` with this URL
// template (-1: none). Keeps the stored slides if the URL is unchanged.
void configure(int screen, const String& urlTemplate);

// The cached slideshow screen, or -1.
int screen();

// fetchTask, without the data lock: one pass over the slides. stillValid() is
// called with the data lock held before each change to the cache; false
// (settings changed) ends the pass. Returns false with err set if the server
// could not be reached or answered nonsense.
bool sync(const ScreenCfg& cfg, bool (*stillValid)(), String& err);

// With the data lock:
int total();                              // slides the server has; 0 = not known yet
int cached();                             // how many are stored
int next(int from);                       // the stored slide after `from` (wrapping); -1 none
bool info(int n, uint16_t& w, uint16_t& h);
String path(int n);
int takeShowNow();                        // a newly announced "show now" slide, else -1
void shown(int n);                        // the slide now on display (where the window starts)
String status();                          // what the last or running pass is doing, for /api/status

}  // namespace slides
