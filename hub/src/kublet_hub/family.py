"""The family photo cube's shared folder (``KUBE_FAMILY_DIR``), used by the home side only.

Layout (the contract with the frame and with ``tools/dev publish``)::

    photos/<feed>/                 originals you drop in (JPEG/PNG/WebP/HEIC)
    messages.json                  {"messages": [...]}, written by the admin page
    published/feeds.json           {"feeds": {"<name>": {"token_sha256", "slide_seconds", "channel",
                                                         "settingsRev", "settings"}}}
    published/<feed>/index.json    the slide rotation, written by the publisher
    published/<feed>/slides/<sha>.jpg
    published/firmware/<channel>/manifest.json + kubelt-<version>.bin

Only ``published/`` is visible to the frame (read-only). The raw feed token is never stored:
feeds.json holds its SHA-256. Every file here is written atomically (temp file + rename) so the
frame never reads half a file. Stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import struct
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
CHANNEL_RE = NAME_RE
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+-]{0,31}$")
MESSAGE_STYLES = ("overlay", "page")

DEFAULT_SLIDE_SECONDS = 60
DEFAULT_BRIGHTNESS = 160
DEFAULT_CHANNEL = "stable"


# ---- files ------------------------------------------------------------------------------------

def atomic_write(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` via a temp file in the same folder and an atomic rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)  # the frame runs as another uid and only needs to read
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def dump_json(doc: Any) -> bytes:
    return json.dumps(doc, ensure_ascii=False, indent=1, sort_keys=False).encode("utf-8")


def write_json(path: Path, doc: Any) -> None:
    atomic_write(path, dump_json(doc))


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        return default


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def new_token() -> str:
    """128 random bits, URL-safe (22 characters)."""
    return secrets.token_urlsafe(16)


def parse_time(value: Any) -> float | None:
    """Epoch seconds from a number, an ISO-8601 string (naive = UTC) or ``None``/``""``."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def is_active(item: dict, now: float) -> bool:
    start = parse_time(item.get("from"))
    end = parse_time(item.get("until"))
    return (start is None or start <= now) and (end is None or now < end)


# ---- the folder -------------------------------------------------------------------------------

class FamilyDir:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    @property
    def photos(self) -> Path:
        return self.root / "photos"

    @property
    def published(self) -> Path:
        return self.root / "published"

    @property
    def feeds_path(self) -> Path:
        return self.published / "feeds.json"

    @property
    def messages_path(self) -> Path:
        return self.root / "messages.json"

    def feed_photos(self, name: str) -> Path:
        return self.photos / name

    def feed_out(self, name: str) -> Path:
        return self.published / name

    def firmware_dir(self, channel: str) -> Path:
        return self.published / "firmware" / channel

    # feeds.json

    def feeds(self) -> dict[str, dict]:
        doc = read_json(self.feeds_path, {}) or {}
        feeds = doc.get("feeds") if isinstance(doc, dict) else None
        return {k: v for k, v in (feeds or {}).items() if NAME_RE.match(k) and isinstance(v, dict)}

    def save_feeds(self, feeds: dict[str, dict]) -> None:
        write_json(self.feeds_path, {"feeds": feeds})

    def upgrade_feeds(self) -> list[str]:
        """Feeds made before the cube could page through photos show {feed}/frame.jpg: switch
        their image screens to the slideshow URL (and bump settingsRev so cubes take it)."""
        feeds = self.feeds()
        upgraded = []
        for name, feed in feeds.items():
            screens = (feed.get("settings") or {}).get("screens")
            hits = [s for s in screens or [] if isinstance(s, dict) and s.get("url") == OLD_FRAME_URL]
            if not hits:
                continue
            for s in hits:
                s["url"] = SLIDESHOW_URL
            feed["settingsRev"] = int(feed.get("settingsRev", 0)) + 1
            upgraded.append(name)
        if upgraded:
            self.save_feeds(feeds)
        return upgraded

    def create_feed(self, name: str, slide_seconds: int = DEFAULT_SLIDE_SECONDS,
                    channel: str = DEFAULT_CHANNEL) -> str:
        """Add a feed and return its raw token (shown once, never stored)."""
        if not NAME_RE.match(name):
            raise ValueError("feed name: 1-32 of a-z, 0-9 and '-', starting with a letter or digit")
        if not CHANNEL_RE.match(channel):
            raise ValueError("bad channel name")
        feeds = self.feeds()
        if name in feeds:
            raise ValueError(f"feed {name!r} already exists")
        token = new_token()
        slide_seconds = clamp(slide_seconds, 10, 86400)
        feeds[name] = {
            "token_sha256": sha256_hex(token),
            "slide_seconds": slide_seconds,
            "channel": channel,
            "settingsRev": 1,
            "settings": default_settings(slide_seconds),
        }
        self.save_feeds(feeds)
        self.feed_photos(name).mkdir(parents=True, exist_ok=True)
        return token

    def rotate_token(self, name: str) -> str:
        feeds = self.feeds()
        if name not in feeds:
            raise KeyError(name)
        token = new_token()
        feeds[name]["token_sha256"] = sha256_hex(token)
        self.save_feeds(feeds)
        return token

    def update_feed(self, name: str, changes: dict[str, Any]) -> dict:
        """Apply admin changes; any change to the cube's settings bumps settingsRev."""
        feeds = self.feeds()
        if name not in feeds:
            raise KeyError(name)
        feed = feeds[name]
        settings = dict(feed.get("settings") or default_settings(feed.get("slide_seconds", 60)))
        before = json.dumps(settings, sort_keys=True)
        if "slide_seconds" in changes:
            feed["slide_seconds"] = clamp(changes["slide_seconds"], 10, 86400)
            screens = settings.get("screens") or []
            for screen in screens:
                if isinstance(screen, dict) and screen.get("type") == "image":
                    screen["every"] = feed["slide_seconds"]
            settings["screens"] = screens
        if "brightness" in changes:
            settings["brightness"] = clamp(changes["brightness"], 10, 255)
        if "rotate" in changes:
            settings["rotate"] = clamp(changes["rotate"], 0, 3600)
        if "channel" in changes:
            channel = str(changes["channel"])
            if not CHANNEL_RE.match(channel):
                raise ValueError("bad channel name")
            feed["channel"] = channel
        if json.dumps(settings, sort_keys=True) != before:
            feed["settings"] = settings
            feed["settingsRev"] = int(feed.get("settingsRev", 0)) + 1
        self.save_feeds(feeds)
        return feed

    # messages.json

    def messages(self) -> list[dict]:
        doc = read_json(self.messages_path, {}) or {}
        msgs = doc.get("messages") if isinstance(doc, dict) else None
        return [m for m in (msgs or []) if isinstance(m, dict) and m.get("text")]

    def save_messages(self, messages: list[dict]) -> None:
        write_json(self.messages_path, {"messages": messages})

    def add_message(self, fields: dict[str, Any], now: float | None = None) -> dict:
        now = time.time() if now is None else now
        text = str(fields.get("text", "")).strip()
        if not text:
            raise ValueError("message text is empty")
        if len(text) > 280:
            raise ValueError("message is longer than 280 characters")
        style = str(fields.get("style", "overlay"))
        if style not in MESSAGE_STYLES:
            raise ValueError("style must be overlay or page")
        feed = str(fields.get("feed") or "*")
        if feed != "*" and not NAME_RE.match(feed):
            raise ValueError("bad feed name")
        msg = {
            "id": secrets.token_hex(6),
            "feed": feed,
            "text": text,
            "author": str(fields.get("author") or "").strip()[:40],
            "style": style,
            "every": clamp(fields.get("every", 5), 1, 100),
            "show_now": bool(fields.get("show_now", False)),
            "from": parse_time(fields.get("from")),
            "until": parse_time(fields.get("until")),
            "created": now,
        }
        msgs = self.messages()
        msgs.append(msg)
        self.save_messages(msgs)
        return msg

    def expire_message(self, msg_id: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        msgs = self.messages()
        hit = False
        for m in msgs:
            if m.get("id") == msg_id:
                m["until"] = now
                hit = True
        if hit:
            self.save_messages(msgs)
        return hit

    # firmware

    def publish_firmware(self, channel: str, data: bytes, version: str | None = None) -> dict:
        """Write ``kubelt-<version>.bin`` and then its manifest.json into the channel."""
        if not CHANNEL_RE.match(channel):
            raise ValueError("bad channel name")
        if len(data) < 1024 or data[0] != 0xE9:
            raise ValueError("not an ESP32 app image (.bin built by PlatformIO)")
        version = (version or "").strip() or esp_app_version(data)
        if not version or not VERSION_RE.match(version):
            raise ValueError("give the firmware version (e.g. 0.3.0)")
        folder = self.firmware_dir(channel)
        file = f"kubelt-{version}.bin"
        atomic_write(folder / file, data)
        manifest = {"version": version, "size": len(data), "sha256": sha256_hex(data), "file": file}
        write_json(folder / "manifest.json", manifest)
        for old in folder.glob("*.bin"):  # keep only the published image
            if old.name != file:
                old.unlink(missing_ok=True)
        return manifest

    def firmware(self) -> dict[str, dict]:
        base = self.published / "firmware"
        out: dict[str, dict] = {}
        if base.is_dir():
            for d in sorted(base.iterdir()):
                if d.is_dir() and CHANNEL_RE.match(d.name):
                    m = read_json(d / "manifest.json")
                    if isinstance(m, dict):
                        out[d.name] = m
        return out


def clamp(value: Any, lo: int, hi: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        v = lo
    return max(lo, min(hi, v))


# {n} is filled in by the cube (firmware >= 0.3.2): it pages through the slides itself, so the
# button steps to the next photo and the header shows "3/5". The frame's own clock picks the
# slide for older firmware, which sends {n} as it is.
SLIDESHOW_URL = "{feed}/slide/{n}.jpg"
OLD_FRAME_URL = "{feed}/frame.jpg"


def default_settings(slide_seconds: int) -> dict:
    """The cube settings a feed starts with: one image screen showing the feed's frame."""
    return {
        "rotate": 0,
        "brightness": DEFAULT_BRIGHTNESS,
        "alertJump": False,
        "screens": [{
            "type": "image",
            "label": "Photos",
            "title": "Photos",  # the firmware's own name for a screen's label
            "url": SLIDESHOW_URL,
            "every": slide_seconds,
        }],
    }


def esp_app_version(data: bytes) -> str | None:
    """The version string from an ESP-IDF app image's esp_app_desc_t (first segment)."""
    # image header (24 bytes) + first segment header (8) -> esp_app_desc_t:
    # magic u32, secure_version u32, reserv1[2] u32, version[32]
    if len(data) < 32 + 48:
        return None
    (magic,) = struct.unpack_from("<I", data, 32)
    if magic != 0xABCD5432:
        return None
    raw = data[48:80].split(b"\0", 1)[0]
    try:
        return raw.decode("ascii") or None
    except UnicodeDecodeError:
        return None
