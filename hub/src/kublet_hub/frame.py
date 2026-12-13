"""KUBLET_MODE=frame: the sealed, internet-facing server for family photo cubes.

It holds no secrets, makes no outbound connections and only reads pre-rendered files from the
read-only feed folder (``published/`` of the shared folder, written by the home hub). A cube
reaches it as ``https://<public>/f/<token>/...`` through the NAS reverse proxy.

Routes (GET and HEAD only; anything else is a bare 404, other methods 405):

    /f/{token}/frame.jpg       the slide shown right now (strong ETag, 304)
    /f/{token}/slide/{n}.jpg   slide n of the rotation (n wraps; X-Slide/X-Slides headers), so
                               a cube can keep every slide and page through them itself
                               (firmware >= 0.3.2). X-Show-Now: "<n> <start>" names a "show now"
                               message from the last SHOW_NOW_SECONDS, for the cube to jump to.
    /f/{token}/slides.json     {"n": N, "etags": [ETag of slide 0..N-1], "showNow": "<n> <start>"|null}:
                               one small request tells a cube which stored slides are still current
    /f/{token}/manifest.json   {"firmware": {...}|null, "settingsRev": n, "settings": {...}}
    /f/{token}/fw.bin          the feed channel's firmware image
    /healthz                   {"ok": true}

The token is looked up by its SHA-256 (constant-time compare) and never logged; logs show the
first 8 hex digits of its hash. Failed lookups are rate-limited per client address.

Imports: stdlib and aiohttp only (the frame image has no Pillow, no YAML, no API clients).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import sys
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

from aiohttp import web

log = logging.getLogger("kublet_frame")

TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
ID_RE = re.compile(r"^[0-9a-f]{64}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
BIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.bin$")
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+-]{0,31}$")

FAIL_LIMIT = 10          # failed token lookups ...
FAIL_WINDOW = 60.0       # ... per this many seconds ...
BLOCK_SECONDS = 600.0    # ... block the client for this long
SEEN_EVERY = 60.0        # write seen.json at most once a minute
MAX_TRACKED = 10000      # bound the rate limiter's memory
SHOW_NOW_SECONDS = 900    # cubes that page themselves jump to a "show now" message this long

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
}


class Blocked(Exception):
    pass


class FrameServer:
    def __init__(self, feed_dir: str | Path, state_dir: str | Path | None, public_url: str,
                 clock: Callable[[], float] = time.time):
        self.feed_dir = Path(feed_dir)
        self.state_dir = Path(state_dir) if state_dir else None
        self.public_url = public_url.rstrip("/")
        self.clock = clock
        self._json_cache: dict[Path, tuple[tuple[int, int], Any]] = {}
        self._fails: dict[str, deque[float]] = {}
        self._blocked: dict[str, float] = {}
        self.seen: dict[str, dict] = {}
        self._seen_dirty = False
        self._seen_written = float("-inf")
        self._seen_warned = False
        if self.state_dir is not None:
            doc = self._read_json_uncached(self.state_dir / "seen.json")
            if isinstance(doc, dict) and isinstance(doc.get("feeds"), dict):
                self.seen = {k: v for k, v in doc["feeds"].items() if isinstance(v, dict)}

    # ---- files ------------------------------------------------------------------------------

    @staticmethod
    def _read_json_uncached(path: Path) -> Any:
        try:
            return json.loads(path.read_bytes())
        except (OSError, ValueError):
            return None

    def _json(self, path: Path) -> Any:
        """A JSON file, re-read only when its mtime or size changes. None if missing/broken."""
        try:
            st = path.stat()
        except OSError:
            self._json_cache.pop(path, None)
            return None
        key = (st.st_mtime_ns, st.st_size)
        hit = self._json_cache.get(path)
        if hit is not None and hit[0] == key:
            return hit[1]
        doc = self._read_json_uncached(path)
        if len(self._json_cache) > 256:
            self._json_cache.clear()
        self._json_cache[path] = (key, doc)
        return doc

    def feeds(self) -> dict[str, dict]:
        doc = self._json(self.feed_dir / "feeds.json")
        feeds = doc.get("feeds") if isinstance(doc, dict) else None
        if not isinstance(feeds, dict):
            return {}
        return {k: v for k, v in feeds.items()
                if NAME_RE.match(k) and isinstance(v, dict) and SHA_RE.match(str(v.get("token_sha256", "")))}

    # ---- clients and tokens -----------------------------------------------------------------

    @staticmethod
    def client_ip(request: web.Request) -> str:
        """The last X-Forwarded-For entry: the one the NAS reverse proxy appended itself."""
        xff = request.headers.get("X-Forwarded-For", "")
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-1][:64]
        return request.remote or "?"

    def _check_blocked(self, ip: str, now: float) -> None:
        until = self._blocked.get(ip)
        if until is not None:
            if now < until:
                raise Blocked()
            del self._blocked[ip]

    def _record_failure(self, ip: str, now: float) -> None:
        q = self._fails.get(ip)
        if q is None:
            if len(self._fails) >= MAX_TRACKED:
                self._prune(now)
            q = self._fails[ip] = deque()
        q.append(now)
        while q and q[0] <= now - FAIL_WINDOW:
            q.popleft()
        if len(q) >= FAIL_LIMIT:
            self._blocked[ip] = now + BLOCK_SECONDS
            del self._fails[ip]
            log.warning("blocking %s for %ds after %d bad tokens", ip, BLOCK_SECONDS, FAIL_LIMIT)

    def _prune(self, now: float) -> None:
        for ip in [ip for ip, q in self._fails.items() if not q or q[-1] <= now - FAIL_WINDOW]:
            del self._fails[ip]
        for ip in [ip for ip, until in self._blocked.items() if until <= now]:
            del self._blocked[ip]
        if len(self._fails) >= MAX_TRACKED:
            self._fails.clear()

    def lookup(self, token: str) -> tuple[str, dict] | None:
        if not TOKEN_RE.match(token):
            return None
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        found = None
        for name, feed in self.feeds().items():  # compare against every feed, no early exit
            if hmac.compare_digest(digest, str(feed["token_sha256"])):
                found = (name, feed)
        return found

    def resolve(self, request: web.Request) -> tuple[str, dict]:
        now = self.clock()
        ip = self.client_ip(request)
        self._check_blocked(ip, now)
        token = request.match_info.get("token", "")
        request[FEED_TAG] = hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()[:8]
        hit = self.lookup(token)
        if hit is None:
            self._record_failure(ip, now)
            raise web.HTTPNotFound()
        self._mark_seen(hit[0], request, ip, now)
        return hit

    # ---- last seen --------------------------------------------------------------------------

    def _mark_seen(self, name: str, request: web.Request, ip: str, now: float) -> None:
        self.seen[name] = {
            "time": int(now),
            "ua": request.headers.get("User-Agent", "")[:120],
            "ip": ip,
        }
        self._seen_dirty = True
        if now - self._seen_written >= SEEN_EVERY:
            self.flush_seen(now)

    def flush_seen(self, now: float | None = None) -> None:
        if self.state_dir is None or not self._seen_dirty:
            return
        now = self.clock() if now is None else now
        self._seen_written = now
        try:
            body = json.dumps({"feeds": self.seen}, ensure_ascii=False, indent=1).encode("utf-8")
            fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=self.state_dir)
            with os.fdopen(fd, "wb") as f:
                f.write(body)
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.state_dir / "seen.json")
            self._seen_dirty = False
        except OSError as exc:
            if not self._seen_warned:
                log.warning("cannot write seen.json in %s: %s", self.state_dir, exc.strerror)
                self._seen_warned = True

    # ---- slides -----------------------------------------------------------------------------

    def index(self, name: str) -> dict:
        doc = self._json(self.feed_dir / name / "index.json")
        return doc if isinstance(doc, dict) else {}

    def sequence(self, index: dict, slide_seconds: int, now: float) -> tuple[list[dict], str | None]:
        """The slides live at ``now`` (show-now pages first), and the show-now page that just
        started, if any: it is shown for one ``slide_seconds`` whatever is asked for."""
        entries = []
        for e in index.get("slides") or []:
            if not isinstance(e, dict) or not ID_RE.match(str(e.get("id", ""))):
                continue
            start, end = _num(e.get("from")), _num(e.get("until"))
            if (start is not None and now < start) or (end is not None and now >= end):
                continue
            entries.append(e)
        first = [e for e in entries if e.get("show_now")]
        rest = [e for e in entries if not e.get("show_now")]
        for e in first:
            began = _num(e.get("start"))
            if began is not None and 0 <= now - began < slide_seconds:
                return first + rest, e["id"]
        return first + rest, None

    def pick_slide(self, index: dict, slide_seconds: int, now: float, n: int | None = None) -> str | None:
        """Slide ``n`` of the rotation (wrapping) for a cube that pages itself; else (frame.jpg)
        a show-now page that just started, or the slide whose ``slide_seconds`` slot ``now``
        falls in."""
        seq, urgent = self.sequence(index, slide_seconds, now)
        if not seq:
            return None
        if n is not None:
            return seq[n % len(seq)]["id"]
        if urgent:
            return urgent
        return seq[int(now // slide_seconds) % len(seq)]["id"]

    @staticmethod
    def show_now(seq: list[dict], now: float) -> str | None:
        """'<position> <start>' of the newest show-now page that started in the last
        SHOW_NOW_SECONDS, for cubes that keep the slides and page through them themselves."""
        best = None
        for pos, e in enumerate(seq):
            began = _num(e.get("start"))
            if e.get("show_now") and began is not None and 0 <= now - began < SHOW_NOW_SECONDS:
                if best is None or began > best[1]:
                    best = (pos, int(began))
        return f"{best[0]} {best[1]}" if best else None

    def read_slide(self, name: str, slide_id: str) -> bytes | None:
        try:
            return (self.feed_dir / name / "slides" / f"{slide_id}.jpg").read_bytes()
        except OSError:
            return None

    # ---- firmware ---------------------------------------------------------------------------

    def firmware(self, feed: dict) -> tuple[dict, Path] | None:
        channel = str(feed.get("channel", "stable"))
        if not NAME_RE.match(channel):
            return None
        folder = self.feed_dir / "firmware" / channel
        m = self._json(folder / "manifest.json")
        if not isinstance(m, dict):
            return None
        version, size, sha, file = m.get("version"), m.get("size"), m.get("sha256"), m.get("file")
        if not (isinstance(version, str) and VERSION_RE.match(version) and isinstance(size, int)
                and size > 0 and isinstance(sha, str) and SHA_RE.match(sha)
                and isinstance(file, str) and BIN_RE.match(file)):
            return None
        return {"version": version, "size": size, "sha256": sha}, folder / file


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _substitute(value: Any, base: str) -> Any:
    if isinstance(value, str):
        return value.replace("{feed}", base)
    if isinstance(value, list):
        return [_substitute(v, base) for v in value]
    if isinstance(value, dict):
        return {k: _substitute(v, base) for k, v in value.items()}
    return value


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    if header.strip() == "*":
        return True
    return any(tag.strip() == etag for tag in header.split(","))


# ---- HTTP -------------------------------------------------------------------------------------

FRAME_KEY = web.AppKey("frame", FrameServer)
FEED_TAG = web.RequestKey("feed_tag", str) if hasattr(web, "RequestKey") else "feed_tag"


def _bare(status: int, headers: dict | None = None) -> web.Response:
    return web.Response(status=status, headers=headers)


@web.middleware
async def frame_middleware(request: web.Request, handler):
    route = request.match_info.route
    endpoint = getattr(route, "name", None) or "-"
    try:
        try:
            resp = await handler(request)
        except Blocked:
            resp = _bare(429, {"Retry-After": str(int(BLOCK_SECONDS))})
        except web.HTTPException as exc:
            headers = {"Allow": exc.headers["Allow"]} if "Allow" in exc.headers else None
            resp = _bare(exc.status, headers)
    except Exception as exc:  # noqa: BLE001 - never leak details to the internet
        log.error("%s failed: %s", endpoint, type(exc).__name__)
        resp = _bare(500)
    if request.path.startswith("/f/"):
        log.info("%s %s %s feed=%s", request.method, endpoint, resp.status, request.get(FEED_TAG, "-"))
    return resp


async def _on_prepare(request: web.Request, resp: web.StreamResponse) -> None:
    resp.headers["Server"] = "kubelt-frame"  # no version banner
    for k, v in SECURITY_HEADERS.items():
        resp.headers.setdefault(k, v)


def frame_of(request: web.Request) -> FrameServer:
    return request.app[FRAME_KEY]


async def frame_jpg(request: web.Request) -> web.StreamResponse:
    return await _serve_slide(request, None)


async def slide_jpg(request: web.Request) -> web.StreamResponse:
    raw = request.match_info["n"]
    # Anything but a number (a cube too old to fill in {n}) gets the time-based slide.
    n = int(raw) if raw.isdigit() and len(raw) <= 6 else None
    return await _serve_slide(request, n)


async def _serve_slide(request: web.Request, n: int | None) -> web.StreamResponse:
    fs = frame_of(request)
    name, feed = fs.resolve(request)
    slide_seconds = max(5, int(feed.get("slide_seconds") or 60))
    now = fs.clock()
    for _ in range(2):  # the publisher may have pruned the slide we picked: re-read once
        index = fs.index(name)
        seq, _urgent = fs.sequence(index, slide_seconds, now)
        slide_id = fs.pick_slide(index, slide_seconds, now, n)
        if slide_id is None:
            raise web.HTTPNotFound()
        data = fs.read_slide(name, slide_id)
        if data is not None:
            break
        fs._json_cache.pop(fs.feed_dir / name / "index.json", None)
    else:
        raise web.HTTPNotFound()
    etag = _slide_etag(slide_id)
    pos = next((i for i, e in enumerate(seq) if e["id"] == slide_id), 0)
    headers = {"ETag": etag, "Cache-Control": "no-cache", "X-Slide": str(pos), "X-Slides": str(len(seq))}
    urgent_now = fs.show_now(seq, now)
    if urgent_now:
        headers["X-Show-Now"] = urgent_now
    if _etag_matches(request.headers.get("If-None-Match"), etag):
        return web.Response(status=304, headers=headers)
    return web.Response(body=data, content_type="image/jpeg", headers=headers)


def _slide_etag(slide_id: str) -> str:
    return f'"{slide_id[:32]}"'


async def slides_json(request: web.Request) -> web.StreamResponse:
    fs = frame_of(request)
    name, feed = fs.resolve(request)
    slide_seconds = max(5, int(feed.get("slide_seconds") or 60))
    now = fs.clock()
    seq, _urgent = fs.sequence(fs.index(name), slide_seconds, now)
    doc = {"n": len(seq), "etags": [_slide_etag(e["id"]) for e in seq], "showNow": fs.show_now(seq, now)}
    body = json.dumps(doc, separators=(",", ":")).encode()
    etag = f'"{hashlib.sha256(body).hexdigest()[:32]}"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if _etag_matches(request.headers.get("If-None-Match"), etag):
        return web.Response(status=304, headers=headers)
    return web.Response(body=body, content_type="application/json", headers=headers)


async def manifest_json(request: web.Request) -> web.StreamResponse:
    fs = frame_of(request)
    name, feed = fs.resolve(request)
    fw = fs.firmware(feed)
    base = f"{fs.public_url}/f/{request.match_info['token']}"
    settings = feed.get("settings") if isinstance(feed.get("settings"), dict) else {}
    rev = feed.get("settingsRev")
    doc = {
        "firmware": fw[0] if fw else None,
        "settingsRev": rev if isinstance(rev, int) else 0,
        "settings": _substitute(settings, base),
    }
    body = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    etag = f'"{hashlib.sha256(body).hexdigest()[:32]}"'
    headers = {"ETag": etag, "Cache-Control": "no-store"}
    if _etag_matches(request.headers.get("If-None-Match"), etag):
        return web.Response(status=304, headers=headers)
    return web.Response(body=body, content_type="application/json", charset="utf-8", headers=headers)


async def fw_bin(request: web.Request) -> web.StreamResponse:
    fs = frame_of(request)
    name, feed = fs.resolve(request)
    fw = fs.firmware(feed)
    if fw is None:
        raise web.HTTPNotFound()
    meta, path = fw
    try:
        if not path.is_file() or path.stat().st_size != meta["size"]:
            raise web.HTTPNotFound()
    except OSError:
        raise web.HTTPNotFound() from None
    return web.FileResponse(path, headers={"Content-Type": "application/octet-stream",
                                           "Cache-Control": "no-store"})


async def healthz(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


def make_frame_app(server: FrameServer) -> web.Application:
    app = web.Application(middlewares=[frame_middleware], client_max_size=1024)
    app[FRAME_KEY] = server
    app.on_response_prepare.append(_on_prepare)
    app.router.add_get("/f/{token}/frame.jpg", frame_jpg, name="frame.jpg")
    app.router.add_get("/f/{token}/slide/{n:[^/]+}.jpg", slide_jpg, name="slide.jpg")
    app.router.add_get("/f/{token}/slides.json", slides_json, name="slides.json")
    app.router.add_get("/f/{token}/manifest.json", manifest_json, name="manifest.json")
    app.router.add_get("/f/{token}/fw.bin", fw_bin, name="fw.bin")
    app.router.add_get("/healthz", healthz, name="healthz")

    async def on_cleanup(app: web.Application) -> None:
        server.flush_seen()

    app.on_cleanup.append(on_cleanup)
    return app


def main() -> None:
    logging.basicConfig(level=os.environ.get("KUBLET_LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    public = os.environ.get("KUBLET_PUBLIC_URL", "").strip()
    if not public.startswith("https://"):
        sys.exit("KUBLET_PUBLIC_URL must be set to the public https:// address of the frame")
    feed_dir = os.environ.get("KUBLET_FEED_DIR", "/feed")
    state_dir = os.environ.get("KUBLET_STATE_DIR", "/state")
    port = int(os.environ.get("KUBLET_PORT", "8200"))
    logging.getLogger("aiohttp.access").disabled = True  # request lines carry the token
    server = FrameServer(feed_dir, state_dir, public)
    log.info("frame serving %s on port %d as %s", feed_dir, port, public)
    web.run_app(make_frame_app(server), host="0.0.0.0", port=port, access_log=None, print=None)
