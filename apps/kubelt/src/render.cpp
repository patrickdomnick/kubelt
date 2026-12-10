#include "render.h"

#include <math.h>

namespace {

KGFX* g = nullptr;
TFT_eSprite* frame = nullptr;

const char DEG = '\x7f';  // degree-sign marker inside display strings

const uint16_t GRAY = 0x8410;
const uint16_t LIGHT = 0xC618;
const uint16_t DARK = 0x2104;
const uint16_t RED = 0xF800;
const uint16_t OK_GREEN = 0x07E0;

const int CHART_X0 = 8;
const int CHART_X1 = 232;
const int CHART_TOP = 146;
const int CHART_BOTTOM = 232;

uint16_t dim(uint16_t c, float f) {
  uint8_t r = ((c >> 11) & 0x1F) * f;
  uint8_t gg = ((c >> 5) & 0x3F) * f;
  uint8_t b = (c & 0x1F) * f;
  return (r << 11) | (gg << 5) | b;
}

int degWidth(const tftfont_t& f) {
  g->tft.setTTFFont(f);
  int r = constrain((int)f.cap_height / 6, 2, 6);
  return 2 * r + 4;
}

// Width of a display string, including degree markers.
int textWidth(const String& s, const tftfont_t& f) {
  int w = 0;
  int start = 0;
  g->tft.setTTFFont(f);
  for (int i = 0; i <= (int)s.length(); i++) {
    if (i == (int)s.length() || s[i] == DEG) {
      if (i > start) w += g->tft.TTFtextWidth(s.substring(start, i).c_str());
      if (i < (int)s.length()) {
        w += degWidth(f);
        g->tft.setTTFFont(f);
      }
      start = i + 1;
    }
  }
  return w;
}

// Draws a display string with its top-left at (x, y); returns the width.
int drawStr(const String& s, const tftfont_t& f, uint16_t color, int x, int y) {
  int cx = x;
  int start = 0;
  g->tft.TTFdestination(frame);
  for (int i = 0; i <= (int)s.length(); i++) {
    if (i == (int)s.length() || s[i] == DEG) {
      if (i > start) {
        String seg = s.substring(start, i);
        g->tft.setTTFFont(f);
        g->tft.setTextColor(color, color);  // fg == bg: transparent, no background box
        g->tft.setCursor(cx, y);
        g->tft.print(seg);
        cx += g->tft.TTFtextWidth(seg.c_str());
      }
      if (i < (int)s.length()) {
        g->tft.setTTFFont(f);
        int r = constrain((int)f.cap_height / 6, 2, 6);
        frame->drawCircle(cx + r + 1, y + r + 1, r, color);
        if (r > 2) frame->drawCircle(cx + r + 1, y + r + 1, r - 1, color);
        cx += 2 * r + 4;
      }
      start = i + 1;
    }
  }
  return cx - x;
}

void drawCentered(const String& s, const tftfont_t& f, uint16_t color, int y) {
  int w = textWidth(s, f);
  drawStr(s, f, color, (240 - w) / 2, y);
}

String ago(unsigned long ms) {
  unsigned long s = ms / 1000;
  if (s < 60) return String(s) + "s ago";
  if (s < 3600) return String(s / 60) + "m ago";
  return String(s / 3600) + "h ago";
}

String fmt(float v, int decimals) { return formatNumber(v, decimals); }

const uint16_t AMBER = 0xFD20;
const uint16_t TILE_BG = 0x18E3;

uint16_t statusColor(uint8_t status, uint16_t okColor) {
  if (status == ST_ALERT) return RED;
  if (status == ST_WARN) return AMBER;
  return okColor;
}

String clip(String s, const tftfont_t& f, int maxW) {
  while (s.length() > 1 && textWidth(s, f) > maxW) s.remove(s.length() - 1);
  return s;
}

// Title, page counter and a status dot; returns nothing, draws into frame.
void header(const ScreenCfg& cfg, const ScreenState& st, int index, int count) {
  bool stale = st.hasValue && millis() - st.lastSuccess > cfg.everySec * 3000UL;
  String title = cfg.title.length() ? cfg.title : st.title;
  if (!title.length()) title = String("Screen ") + (index + 1);
  title = render::displayText(title);
  int right = 232;
  uint16_t dot = st.error.length() ? RED
                 : (stale || !st.hasValue) ? GRAY
                 : statusColor(st.status, OK_GREEN);
  frame->fillCircle(right - 3, 15, 4, dot);
  right -= 14;
  if (count > 1) {
    String page = String(index + 1) + "/" + count;
    int w = textWidth(page, Arial_12);
    drawStr(page, Arial_12, GRAY, right - w, 9);
    right -= w + 8;
  }
  drawStr(clip(title, Arial_16_Bold, right - 10), Arial_16_Bold, LIGHT, 10, 8);
}

// No data yet: the error or a loading hint in the middle of the screen.
bool waiting(const ScreenState& st) {
  if (st.hasValue) return false;
  String s = st.error.length() ? render::displayText(st.error) : String(st.attempted ? "no data yet" : "loading...");
  uint16_t c = st.error.length() ? RED : GRAY;
  // Errors can be long: wrap them over up to three lines.
  int y = 100;
  while (s.length() && y < 180) {
    int cut = s.length();
    while (cut > 1 && textWidth(s.substring(0, cut), Arial_14) > 220) cut--;
    if (cut < (int)s.length()) {
      int sp = s.lastIndexOf(' ', cut);
      if (sp > 0) cut = sp;
    }
    drawCentered(s.substring(0, cut), Arial_14, c, y);
    s = s.substring(cut);
    s.trim();
    y += 22;
  }
  return true;
}

const tftfont_t* fitFont(const String& s, int maxW, const tftfont_t* const* fonts, int n) {
  for (int i = 0; i < n; i++) {
    if (textWidth(s, *fonts[i]) <= maxW) return fonts[i];
  }
  return fonts[n - 1];
}

void tilesBody(const ScreenCfg& cfg, const ScreenState& st) {
  int n = st.tileCount;
  if (n == 0) {
    drawCentered("no tiles in the data", Arial_14, GRAY, 112);
    return;
  }
  static const tftfont_t* sizes[] = {&Arial_40_Bold, &Arial_32_Bold, &Arial_28_Bold, &Arial_20_Bold};
  int rows = (n + 1) / 2;
  const int top = 34, gap = 6;
  int rowH = (240 - top - 4 - (rows - 1) * gap) / rows;
  for (int k = 0; k < n; k++) {
    const Tile& t = st.tiles[k];
    bool full = (n % 2 == 1) && k == n - 1;
    int x = 6 + (full ? 0 : (k % 2) * 117);
    int w = full ? 228 : 111;
    int y = top + (k / 2) * (rowH + gap);
    frame->fillRoundRect(x, y, w, rowH, 8, TILE_BG);
    String label = render::displayText(t.label);
    if (label.length()) drawStr(clip(label, Arial_12, w - 14), Arial_12, LIGHT, x + 7, y + 6);

    String val = render::displayText(t.value);
    String unit = render::displayText(t.unit);
    int unitW = unit.length() ? textWidth(unit, Arial_12) + 3 : 0;
    const tftfont_t* f = fitFont(val, w - 12 - unitW, sizes, 4);
    val = clip(val, *f, w - 12 - unitW);
    int vw = textWidth(val, *f);
    int capH = f->cap_height;
    int vx = x + (w - vw - unitW) / 2;
    int vy = y + 18 + (rowH - 18 - capH) / 2;
    drawStr(val, *f, statusColor(t.status, cfg.color), vx, vy);
    if (unitW) drawStr(unit, Arial_12, GRAY, vx + vw + 3, vy + capH - 12);
  }
}

void listBody(const ScreenState& st) {
  if (st.lineCount == 0) {
    drawCentered("All clear", Arial_20_Bold, OK_GREEN, 104);
    return;
  }
  int y = 40;
  for (int i = 0; i < st.lineCount; i++) {
    const Line& l = st.lines[i];
    uint16_t c = l.status == ST_NONE ? GRAY : statusColor(l.status, OK_GREEN);
    frame->fillCircle(14, y + 8, l.status == ST_NONE ? 2 : 4, c);
    drawStr(clip(render::displayText(l.text), Arial_14, 204), Arial_14, LIGHT, 26, y);
    y += 30;
  }
  if (st.more) drawStr("+" + String(st.more) + " more", Arial_12, GRAY, 26, y);
}

void chart(const ScreenState& st, uint16_t color, int decimals) {
  float pts[HISTORY_LEN];
  int n = st.copyHistory(pts, HISTORY_LEN);

  frame->drawFastHLine(CHART_X0, CHART_BOTTOM, CHART_X1 - CHART_X0, DARK);
  if (n == 0) {
    drawCentered("waiting for data", Arial_12, GRAY, (CHART_TOP + CHART_BOTTOM) / 2 - 6);
    return;
  }

  float lo = pts[0], hi = pts[0];
  for (int i = 1; i < n; i++) {
    lo = min(lo, pts[i]);
    hi = max(hi, pts[i]);
  }
  float realLo = lo, realHi = hi;
  if (hi - lo < 1e-6f) {
    lo -= 1;
    hi += 1;
  }
  float pad = (hi - lo) * 0.08f;
  lo -= pad;
  hi += pad;

  // min / max labels above the chart
  drawStr("max " + fmt(realHi, decimals), Arial_10, GRAY, CHART_X0, CHART_TOP - 16);
  String minLabel = "min " + fmt(realLo, decimals);
  drawStr(minLabel, Arial_10, GRAY, CHART_X1 - textWidth(minLabel, Arial_10), CHART_TOP - 16);

  auto px = [&](int i) {
    return n == 1 ? (CHART_X0 + CHART_X1) / 2
                  : CHART_X0 + (int)lroundf((float)i * (CHART_X1 - CHART_X0) / (n - 1));
  };
  auto py = [&](float v) {
    return CHART_BOTTOM - (int)lroundf((v - lo) / (hi - lo) * (CHART_BOTTOM - CHART_TOP));
  };

  uint16_t fill = dim(color, 0.3f);
  for (int i = 0; i + 1 < n; i++) {
    int xa = px(i), xb = px(i + 1);
    int ya = py(pts[i]), yb = py(pts[i + 1]);
    for (int x = xa; x <= xb; x++) {
      int y = xb == xa ? ya : ya + (yb - ya) * (x - xa) / (xb - xa);
      frame->drawFastVLine(x, y + 1, CHART_BOTTOM - y - 1, fill);
    }
  }
  for (int i = 0; i + 1 < n; i++) {
    int xa = px(i), xb = px(i + 1);
    int ya = py(pts[i]), yb = py(pts[i + 1]);
    frame->drawLine(xa, ya, xb, yb, color);
    frame->drawLine(xa, ya + 1, xb, yb + 1, color);
  }
  frame->fillCircle(px(n - 1), py(pts[n - 1]), 3, color);
}

}  // namespace

namespace render {

String displayText(const String& in) {
  String out;
  out.reserve(in.length());
  for (size_t i = 0; i < in.length(); i++) {
    uint8_t c = in[i];
    if (c < 0x80) {
      out += (char)c;
      continue;
    }
    uint8_t d = i + 1 < in.length() ? (uint8_t)in[i + 1] : 0;
    if (c == 0xC2 && d == 0xB0) { out += DEG; i++; continue; }        // °
    if (c == 0xC3) {
      const char* rep = nullptr;
      switch (d) {
        case 0xA4: rep = "ae"; break;  case 0xB6: rep = "oe"; break;
        case 0xBC: rep = "ue"; break;  case 0x84: rep = "Ae"; break;
        case 0x96: rep = "Oe"; break;  case 0x9C: rep = "Ue"; break;
        case 0x9F: rep = "ss"; break;  case 0xA9: rep = "e"; break;
        case 0xA8: rep = "e"; break;   case 0xA0: rep = "a"; break;
      }
      if (rep) { out += rep; i++; continue; }
    }
    if (c == 0xE2 && d == 0x82 && i + 2 < in.length() && (uint8_t)in[i + 2] == 0xAC) {
      out += "EUR";  // €
      i += 2;
      continue;
    }
    // Skip the rest of an unsupported UTF-8 sequence
    while (i + 1 < in.length() && ((uint8_t)in[i + 1] & 0xC0) == 0x80) i++;
    out += '?';
  }
  return out;
}

void begin(KGFX& ui) {
  g = &ui;
  frame = new TFT_eSprite(&ui.tft);
  // 240x240 at 8 bits is 57.6 KB, the most that reliably fits next to WiFi
  frame->setColorDepth(8);
  if (!frame->createSprite(240, 240)) {
    Serial.println("Render: sprite allocation failed");
  }
}

void setBrightness(uint8_t level) {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  static bool attached = false;
  if (!attached) attached = ledcAttach(TFT_BL, 5000, 8);
  ledcWrite(TFT_BL, level);
#else
  static bool attached = false;
  if (!attached) {
    ledcSetup(0, 5000, 8);
    ledcAttachPin(TFT_BL, 0);
    attached = true;
  }
  ledcWrite(0, level);
#endif
}

TFT_eSPI& tft() { return g->tft; }

void valueBody(const ScreenCfg& cfg, const ScreenState& st);

void screen(const ScreenCfg& cfg, const ScreenState& st, int index, int count) {
  frame->fillSprite(TFT_BLACK);
  header(cfg, st, index, count);
  if (cfg.type == ScreenType::Tiles) {
    if (!waiting(st)) tilesBody(cfg, st);
  } else if (cfg.type == ScreenType::List) {
    if (!waiting(st)) listBody(st);
  } else if (cfg.type == ScreenType::Image) {
    waiting(st);  // the picture itself is drawn by image::draw()
  } else {
    valueBody(cfg, st);
  }
  frame->pushSprite(0, 0);
}

void valueBody(const ScreenCfg& cfg, const ScreenState& st) {
  unsigned long now = millis();
  bool stale = st.hasValue && now - st.lastSuccess > cfg.everySec * 3000UL;
  uint16_t okColor = st.hasValue && !stale ? statusColor(st.status, cfg.color) : GRAY;
  // No Arial_72_Bold: its 24 KB are worth more as room for WiFi updates.
  static const tftfont_t* sizes[] = {&Arial_60_Bold, &Arial_48_Bold,
                                     &Arial_40_Bold, &Arial_32_Bold, &Arial_28_Bold, &Arial_20_Bold};

  if (st.hasValue && st.text.length()) {
    // A text value ("All OK", "Online") in the largest font that fits.
    String txt = displayText(st.text);
    const tftfont_t* f = fitFont(txt, 224, sizes, 6);
    txt = clip(txt, *f, 224);
    int capH = f->cap_height;
    drawCentered(txt, *f, okColor, 40 + (56 - capH) / 2);
  } else {
    // Value + unit, in the largest font that fits
    String unit = displayText(cfg.unit.length() ? cfg.unit : st.unit);
    String val = st.hasValue ? fmt(st.value, cfg.decimals) : String("--");
    int unitW = unit.length() ? textWidth(unit, Arial_20) + 6 : 0;
    const tftfont_t* vf = fitFont(val, 224 - unitW, sizes, 6);
    int valW = textWidth(val, *vf);
    int x = (240 - valW - unitW) / 2;
    int capH = vf->cap_height;
    int valY = 40 + (56 - capH) / 2;
    drawStr(val, *vf, okColor, x, valY);
    if (unitW) drawStr(unit, Arial_20, LIGHT, x + valW + 6, valY + capH - 16);
  }

  // Status line
  String status;
  uint16_t lineColor = GRAY;
  if (st.error.length()) {
    status = displayText(st.error);
    lineColor = RED;
  } else if (st.hasValue) {
    status = "updated " + ago(now - st.lastSuccess);
  } else {
    status = st.attempted ? "no data yet" : "loading...";
  }
  drawCentered(clip(status, Arial_12, 224), Arial_12, lineColor, 108);

  chart(st, cfg.color, cfg.decimals);
}

void message(const String& title, const String* lines, int n, uint16_t titleColor) {
  frame->fillSprite(TFT_BLACK);
  drawCentered(displayText(title), Arial_20_Bold, titleColor, 36);
  int y = 86;
  for (int i = 0; i < n && i < 6; i++) {
    String l = displayText(lines[i]);
    while (l.length() > 1 && textWidth(l, Arial_14) > 228) l.remove(l.length() - 1);
    drawCentered(l, Arial_14, LIGHT, y);
    y += 24;
  }
  frame->pushSprite(0, 0);
}

}  // namespace render
