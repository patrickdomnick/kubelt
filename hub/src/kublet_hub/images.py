"""/img: any public image (or a JSON album of them) as a 240x240 baseline JPEG under 40 KB.

The cube's JPEG decoder (TJpgDec) only handles baseline JPEGs, and the ESP32 has no PSRAM, so
the hub does all the work: fetch, orient, crop or letterbox, and squeeze under the size cap.
"""

from __future__ import annotations

import hashlib
import io
import json
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional
from urllib.parse import urljoin

from PIL import Image, ImageOps

SIZE = 240
MAX_BYTES = 40 * 1024
MAX_SOURCE_BYTES = 20 * 1024 * 1024
QUALITIES = (85, 78, 70, 62, 55, 48, 40, 32, 25)

Fetcher = Callable[[str], Awaitable[tuple[bytes, str]]]


class ImageError(Exception):
    pass


@dataclass
class Rendered:
    jpeg: bytes
    etag: str  # strong ETag, quoted


def render_jpeg(data: bytes, fit: str = "cover",
                overlay: Optional[Callable[[Image.Image], Image.Image]] = None,
                max_bytes: int = MAX_BYTES) -> bytes:
    """Decode any Pillow-readable image and return a 240x240 baseline JPEG under MAX_BYTES.

    ``overlay`` gets the finished 240x240 RGB picture and returns the one to encode (the photo
    publisher draws message banners with it, before the only JPEG compression)."""
    try:
        img = Image.open(io.BytesIO(data))
        img.seek(0)  # first frame of GIF/WebP animations
        if img.format == "JPEG":
            img.draft("RGB", (SIZE * 2, SIZE * 2))  # decode big photos at 1/2..1/8 scale: fast
        img = ImageOps.exif_transpose(img)
    except Exception as exc:  # noqa: BLE001 - Pillow raises many types
        raise ImageError(f"not an image: {exc}") from exc
    if "A" in img.mode or img.mode == "P" or "transparency" in img.info:
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (0, 0, 0))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        img = bg
    else:
        img = img.convert("RGB")
    if fit == "contain":
        inner = ImageOps.contain(img, (SIZE, SIZE), Image.Resampling.LANCZOS)
        out = Image.new("RGB", (SIZE, SIZE), (0, 0, 0))
        out.paste(inner, ((SIZE - inner.width) // 2, (SIZE - inner.height) // 2))
    else:
        out = ImageOps.fit(img, (SIZE, SIZE), Image.Resampling.LANCZOS)
    if overlay is not None:
        out = overlay(out).convert("RGB")
    return encode_jpeg(out, max_bytes)


def encode_jpeg(out: Image.Image, max_bytes: int = MAX_BYTES) -> bytes:
    """A 240x240 RGB picture as a baseline JPEG (SOF0, optimized, 4:2:0) under max_bytes."""
    for q in QUALITIES:
        buf = io.BytesIO()
        out.save(buf, "JPEG", quality=q, progressive=False, optimize=True, subsampling=2)
        if buf.tell() <= max_bytes:
            return buf.getvalue()
    return buf.getvalue()  # 240x240 at q25 is far below 40 KB in practice


def parse_album(data: bytes, content_type: str) -> dict | None:
    """``{"images":[urls],"every":s}`` or None when the payload is not an album manifest."""
    head = data.lstrip()[:1]
    if "json" not in content_type and head != b"{":
        return None
    try:
        doc = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("images"), list) or not doc["images"]:
        raise ImageError("album manifest needs a non-empty \"images\" list")
    return doc


def album_pick(album: dict, base_url: str, now: float) -> str:
    """The image shown right now: advances every ``every`` seconds (default 60), wraps around."""
    images = [str(u) for u in album["images"]]
    every = max(1, int(album.get("every", 60)))
    index = int(now // every) % len(images)
    return urljoin(base_url, images[index])


class ImageService:
    """Fetch, convert and cache. Cached by source URL + fit for ``cache_seconds``."""

    def __init__(self, fetch: Fetcher, cache_seconds: int = 600, clock: Callable[[], float] = time.time):
        self.fetch = fetch
        self.cache_seconds = cache_seconds
        self.clock = clock
        self._raw: dict[str, tuple[float, bytes, str]] = {}
        self._out: dict[tuple[str, str], Rendered] = {}

    async def _get(self, url: str) -> tuple[bytes, str]:
        now = self.clock()
        hit = self._raw.get(url)
        if hit and now - hit[0] < self.cache_seconds:
            return hit[1], hit[2]
        data, ctype = await self.fetch(url)
        if len(data) > MAX_SOURCE_BYTES:
            raise ImageError("source image is larger than 20 MB")
        self._raw[url] = (now, data, ctype)
        if len(self._raw) > 64:  # tiny LRU-ish bound
            oldest = min(self._raw, key=lambda k: self._raw[k][0])
            self._raw.pop(oldest, None)
        return data, ctype

    async def render(self, src: str, fit: str = "cover") -> Rendered:
        fit = "contain" if fit == "contain" else "cover"
        data, ctype = await self._get(src)
        album = parse_album(data, ctype)
        url = src
        if album is not None:
            url = album_pick(album, src, self.clock())
            data, ctype = await self._get(url)
            if parse_album(data, ctype) is not None:
                raise ImageError("album entries must be images, not albums")
        digest = hashlib.sha256(data).hexdigest()[:16]
        key = (url, fit)
        cached = self._out.get(key)
        if cached is not None and cached.etag.startswith(f'"{digest}'):
            return cached
        jpeg = render_jpeg(data, fit)
        rendered = Rendered(jpeg, f'"{digest}-{fit[:2]}-{hashlib.sha256(jpeg).hexdigest()[:12]}"')
        self._out[key] = rendered
        if len(self._out) > 64:
            self._out.pop(next(iter(self._out)))
        return rendered
