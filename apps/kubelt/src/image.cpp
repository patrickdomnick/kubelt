#include "image.h"

#include <HTTPClient.h>
#include <LittleFS.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>

#include "net.h"
#include "render.h"
#include "tjpgd/tjpgd.h"

namespace {

bool mounted = false;
bool mountFailed = false;

String finalPath(int i) { return "/s" + String(i) + ".jpg"; }
String tmpPath(int i) { return "/s" + String(i) + ".tmp"; }
String tagPath(int i) { return "/s" + String(i) + ".tag"; }
const char* TEST_PATH = "/test.tmp";

struct JpegInfo {
  uint16_t w = 0, h = 0;
  bool jpeg = false;
  bool baseline = false;  // tjpgd decodes only baseline (SOF0) JPEGs
};

int readByte(File& f) {
  uint8_t b;
  return f.read(&b, 1) == 1 ? b : -1;
}

// Walk the JPEG markers up to the frame header (SOFn) for size and type.
JpegInfo inspect(const char* path) {
  JpegInfo info;
  File f = LittleFS.open(path, "r");
  if (!f) return info;
  if (readByte(f) != 0xFF || readByte(f) != 0xD8) return info;
  info.jpeg = true;
  for (int guard = 0; guard < 64; guard++) {
    int b = readByte(f);
    while (b != -1 && b != 0xFF) b = readByte(f);  // find the next marker
    int m = readByte(f);
    while (m == 0xFF) m = readByte(f);             // fill bytes
    if (m < 0 || m == 0xD9 || m == 0xDA) break;    // end, or scan data: no SOF
    if (m == 0x01 || (m >= 0xD0 && m <= 0xD7)) continue;
    int hi = readByte(f), lo = readByte(f);
    if (hi < 0 || lo < 0) break;
    int len = (hi << 8) | lo;
    bool sof = m >= 0xC0 && m <= 0xCF && m != 0xC4 && m != 0xC8 && m != 0xCC;
    if (sof) {
      readByte(f);  // sample precision
      int h1 = readByte(f), h2 = readByte(f), w1 = readByte(f), w2 = readByte(f);
      info.h = (h1 << 8) | h2;
      info.w = (w1 << 8) | w2;
      info.baseline = m == 0xC0;
      break;
    }
    if (len < 2 || !f.seek(f.position() + len - 2)) break;
  }
  f.close();
  return info;
}

uint8_t scaleFor(uint16_t w, uint16_t h) {
  uint8_t s = 0;  // tjpgd scale: 0..3 = 1/1, 1/2, 1/4, 1/8
  while (s < 3 && ((w >> s) > 240 || (h >> s) > 240)) s++;
  return s;
}

// Explains why a file cannot be shown, or returns "" if it can.
String problem(const JpegInfo& info) {
  if (!info.jpeg) return "not a JPEG: use the hub /img proxy";
  if (!info.baseline) return "progressive JPEG: use the hub /img proxy";
  if (!info.w || !info.h) return "broken JPEG";
  if ((info.w >> 3) > 240 || (info.h >> 3) > 240) return "image too large: use the hub /img proxy";
  return "";
}

// GET url into path, at most MAX_IMAGE_BYTES. Returns the HTTP code (304 =
// unchanged), or -1 with err set.
// slide/slides: the X-Slide / X-Slides headers, -1 when the server sent none.
int download(const ScreenCfg& cfg, const String& url, const char* path, const String& etag,
             const String& lastModified, String& newEtag, String& newLastMod,
             uint32_t& bytes, String& err, int& slide, int& slides) {
  WiFiClient plain;
  WiFiClientSecure secure;
  HTTPClient http;
  slide = slides = -1;
  if (!net::open(http, plain, secure, url, err)) return -1;
  http.setConnectTimeout(4000);
  http.setTimeout(8000);
  http.useHTTP10(true);
  http.setFollowRedirects(HTTPC_STRICT_FOLLOW_REDIRECTS);
  const char* keep[] = {"ETag", "Last-Modified", "X-Slide", "X-Slides"};
  http.collectHeaders(keep, 4);
  http.addHeader("Accept", "image/jpeg");
  if (cfg.auth.length()) http.addHeader("Authorization", cfg.auth);
  if (etag.length()) http.addHeader("If-None-Match", etag);
  if (lastModified.length()) http.addHeader("If-Modified-Since", lastModified);

  int code = http.GET();
  if (code <= 0) {
    err = net::connectError(secure);
    http.end();
    return -1;
  }
  if (http.hasHeader("X-Slides")) {
    slides = http.header("X-Slides").toInt();
    slide = http.header("X-Slide").toInt();
  }
  if (code == HTTP_CODE_NOT_MODIFIED) {
    http.end();
    return code;
  }
  if (code != HTTP_CODE_OK) {
    err = "HTTP " + String(code);
    http.end();
    return -1;
  }
  int len = http.getSize();  // -1 when the server sends no length
  if (len > MAX_IMAGE_BYTES) {
    err = "image too large (" + String(len / 1024) + " KB): use the hub /img proxy";
    http.end();
    return -1;
  }

  File f = LittleFS.open(path, "w");
  if (!f) {
    err = "cannot write file";
    http.end();
    return -1;
  }
  WiFiClient* s = http.getStreamPtr();
  uint8_t buf[1024];
  uint32_t total = 0;
  unsigned long last = millis();
  err = "";
  while ((http.connected() || s->available()) && (len < 0 || total < (uint32_t)len)) {
    size_t avail = s->available();
    if (!avail) {
      if (millis() - last > 8000) {
        err = "download timed out";
        break;
      }
      delay(5);
      continue;
    }
    int r = s->readBytes(buf, avail < sizeof(buf) ? avail : sizeof(buf));
    if (r <= 0) continue;
    last = millis();
    if (total + r > MAX_IMAGE_BYTES) {
      err = "image larger than " + String(MAX_IMAGE_BYTES / 1024) + " KB: use the hub /img proxy";
      break;
    }
    if (f.write(buf, r) != (size_t)r) {
      err = "storage full";
      break;
    }
    total += r;
  }
  f.close();
  if (!err.length() && len > 0 && total < (uint32_t)len) err = "download incomplete";
  if (!err.length() && total == 0) err = "empty response";
  newEtag = http.header("ETag");
  newLastMod = http.header("Last-Modified");
  http.end();
  if (err.length()) {
    LittleFS.remove(path);
    return -1;
  }
  bytes = total;
  return code;
}

// After a reboot: reuse the stored file and its validators if they belong to
// the same URL, so the picture shows at once and a 304 is enough.
void restore(const ScreenCfg& cfg, int index, ScreenState& st) {
  File t = LittleFS.open(tagPath(index), "r");
  if (!t) return;
  String url = t.readStringUntil('\n');
  String etag = t.readStringUntil('\n');
  String lastMod = t.readStringUntil('\n');
  t.close();
  if (url != cfg.url || !LittleFS.exists(finalPath(index))) return;
  JpegInfo info = inspect(finalPath(index).c_str());
  if (problem(info).length()) return;
  st.etag = etag;
  st.lastModified = lastMod;
  st.imageW = info.w;
  st.imageH = info.h;
  st.imageVersion = 1;
  st.hasValue = true;
  st.lastSuccess = millis();
}

// --- drawing ------------------------------------------------------------------

struct DrawCtx {
  File file;
  int16_t x0, y0;
};

size_t jdInput(JDEC* jd, uint8_t* buf, size_t len) {
  DrawCtx* c = (DrawCtx*)jd->device;
  if (!buf) return c->file.seek(c->file.position() + len) ? len : 0;
  return c->file.read(buf, len);
}

int jdOutput(JDEC* jd, void* bitmap, JRECT* r) {
  DrawCtx* c = (DrawCtx*)jd->device;
  int x = c->x0 + r->left, y = c->y0 + r->top;
  if (y >= 240) return 0;  // below the screen: stop decoding
  if (x < 240) {
    render::tft().pushImage(x, y, r->right - r->left + 1, r->bottom - r->top + 1, (uint16_t*)bitmap);
  }
  return 1;
}

}  // namespace

namespace image {

bool mount() {
  if (mounted) return true;
  if (mountFailed) return false;
  // Same partition label the stock table gives the data partition.
  mounted = LittleFS.begin(true, "/littlefs", 4, "spiffs");
  if (!mounted) {
    mountFailed = true;
    Serial.println("Image: cannot mount the data partition");
  } else {
    Serial.printf("Image: storage %u of %u KB used\n", (unsigned)(LittleFS.usedBytes() / 1024),
                  (unsigned)(LittleFS.totalBytes() / 1024));
  }
  return mounted;
}

bool fetch(const ScreenCfg& cfg, int index, ScreenState& st, bool& changed) {
  changed = false;
  if (cfg.url.length() == 0) {
    st.error = "no URL set";
    return false;
  }
  if (WiFi.status() != WL_CONNECTED) {
    st.error = "WiFi offline";
    return false;
  }
  if (!mount()) {
    st.error = "no file storage";
    return false;
  }
  if (st.imageVersion == 0) restore(cfg, index, st);

  String url = cfg.url;
  if (slideshow(cfg)) {
    // Every refresh moves on one slide, once the count is known.
    if (st.slides > 0) st.slide = (st.slide + 1) % st.slides;
    url.replace("{n}", String(st.slide));
  }
  String tmp = tmpPath(index);
  String etag, lastMod;
  uint32_t bytes = 0;
  String err;
  int slide, slides;
  bool have = st.imageVersion > 0;
  int code = download(cfg, url, tmp.c_str(), have ? st.etag : String(), have ? st.lastModified : String(),
                      etag, lastMod, bytes, err, slide, slides);
  if (code < 0) {
    st.error = err;
    return false;
  }
  if (slides > 0 && slides < 10000 && slide >= 0 && slide < slides) {
    st.slides = slides;
    st.slide = slide;  // the server's word: it wraps and puts "show now" messages first
  }
  if (code == HTTP_CODE_NOT_MODIFIED) {
    st.error = "";
    st.lastSuccess = millis();
    return true;
  }

  JpegInfo info = inspect(tmp.c_str());
  String why = problem(info);
  if (why.length()) {
    LittleFS.remove(tmp);
    st.error = why;
    return false;
  }
  st.etag = etag;
  st.lastModified = lastMod;
  st.imageW = info.w;
  st.imageH = info.h;
  st.imageBytes = bytes;
  st.error = "";
  st.lastSuccess = millis();
  changed = true;
  return true;
}

void commit(const ScreenCfg& cfg, int index, ScreenState& st) {
  String fin = finalPath(index);
  LittleFS.remove(fin);
  if (!LittleFS.rename(tmpPath(index), fin)) {
    st.error = "storage error";
    return;
  }
  File t = LittleFS.open(tagPath(index), "w");
  if (t) {
    t.print(cfg.url + "\n" + st.etag + "\n" + st.lastModified + "\n");
    t.close();
  }
  st.imageVersion++;
  st.hasValue = true;
}

void discard(int index) {
  if (!mounted) return;
  LittleFS.remove(tmpPath(index));
}

void prune(const Settings& s) {
  if (!mounted) return;
  for (int i = 0; i < MAX_SCREENS; i++) {
    bool used = i < s.count && s.screens[i].type == ScreenType::Image;
    if (used) continue;
    LittleFS.remove(finalPath(i));
    LittleFS.remove(tagPath(i));
    LittleFS.remove(tmpPath(i));
  }
}

bool test(const ScreenCfg& cfg, String& summary, String& err) {
  if (!mount()) {
    err = "no file storage";
    return false;
  }
  String etag, lastMod;
  uint32_t bytes = 0;
  int slide, slides;
  String url = cfg.url;
  url.replace("{n}", "0");
  int code = download(cfg, url, TEST_PATH, String(), String(), etag, lastMod, bytes, err, slide, slides);
  if (code < 0) return false;
  JpegInfo info = inspect(TEST_PATH);
  LittleFS.remove(TEST_PATH);
  String why = problem(info);
  if (why.length()) {
    err = why;
    return false;
  }
  uint8_t s = scaleFor(info.w, info.h);
  summary = "JPEG " + String(info.w) + "x" + String(info.h) + ", " + String(bytes / 1024) + " KB";
  if (s) summary += ", shown at 1/" + String(1 << s);
  summary += etag.length() || lastMod.length() ? ", updates detected" : ", no ETag: re-downloads every time";
  if (slides > 0) summary += ", slideshow of " + String(slides);
  return true;
}

bool slideshow(const ScreenCfg& cfg) {
  return cfg.type == ScreenType::Image && cfg.url.indexOf("{n}") >= 0;
}

bool draw(int index, const ScreenState& st) {
  if (!mounted || st.imageVersion == 0) return false;
  return drawFile(finalPath(index), st.imageW, st.imageH);
}

String check(const char* path, uint16_t& w, uint16_t& h) {
  JpegInfo info = inspect(path);
  w = info.w;
  h = info.h;
  return problem(info);
}

bool drawFile(const String& path, uint16_t imageW, uint16_t imageH) {
  if (!mounted) return false;
  DrawCtx ctx;
  ctx.file = LittleFS.open(path, "r");
  if (!ctx.file) return false;
  uint8_t s = scaleFor(imageW, imageH);
  int w = imageW >> s, h = imageH >> s;
  ctx.x0 = (240 - w) / 2;
  ctx.y0 = (240 - h) / 2;
  TFT_eSPI& tft = render::tft();
  if (w < 240 || h < 240) tft.fillScreen(TFT_BLACK);

  static uint8_t work[TJPGD_WORKSPACE_SIZE] __attribute__((aligned(4)));
  JDEC jd;
  jd.swap = 1;  // TFT_eSPI wants big-endian RGB565 from pushImage
  JRESULT r = jd_prepare(&jd, jdInput, work, sizeof(work), &ctx);
  if (r == JDR_OK) {
    tft.startWrite();
    r = jd_decomp(&jd, jdOutput, s);
    tft.endWrite();
  }
  ctx.file.close();
  if (r != JDR_OK && r != JDR_INTR) {
    Serial.printf("Image: decode error %d\n", (int)r);
    return false;
  }
  return true;
}

}  // namespace image
