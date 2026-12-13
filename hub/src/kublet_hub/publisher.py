"""The family photo publisher (home side): photos + messages -> pre-rendered slides for the frame.

Every minute (and right after an admin change) it scans ``photos/<feed>/`` by name, mtime and
size, renders each photo once into a 240x240 baseline JPEG under 40 KB (cover crop, EXIF
orientation, HEIC via pillow-heif), draws the active ``overlay`` message as a translucent banner
onto every photo, adds ``page`` messages as full card slides (every N photos, or first with
``show_now``), and writes ``published/<feed>/index.json`` only when the rotation changed. Slides
nobody references any more are deleted. All writes are atomic, slides before the index.

A slide's id is the SHA-256 of what it was made from (file name, mtime, size, message, renderer
version), so an unchanged photo is never rendered twice and the frame can use the id as ETag.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from functools import lru_cache
from pathlib import Path
from typing import Callable

from PIL import Image, ImageDraw, ImageFont

from .family import FamilyDir, atomic_write, is_active, parse_time, read_json, sha256_hex, write_json
from .images import SIZE, ImageError, encode_jpeg, render_jpeg

try:  # HEIC/HEIF photos from iPhones
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF = True
except ImportError:  # pragma: no cover - pillow-heif is part of the [home] extra
    HEIF = False

log = logging.getLogger("kublet_hub.publisher")

RENDER_VERSION = 2  # 2: slides under SLIDE_MAX_BYTES
# Family cubes keep the coming slides in 128 KB of flash (4 KB blocks): 12 KB is
# three blocks, so about eight slides fit. At 240x240 that is quality ~70.
SLIDE_MAX_BYTES = 12 * 1024
PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}
MAX_PHOTO_BYTES = 60 * 1024 * 1024
FONT_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",  # fonts-dejavu-core (Debian image)
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "DejaVuSans-Bold.ttf",
)
PAGE_COLORS = ((24, 40, 72), (60, 28, 64), (22, 64, 52), (72, 44, 20))


# ---- drawing ----------------------------------------------------------------------------------

@lru_cache(maxsize=64)
def font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in (os.environ.get("KUBLET_FONT"), *FONT_PATHS):
        if not path:
            continue
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def wrap(text: str, fnt, width: int) -> list[str]:
    """Greedy word wrap to ``width`` pixels; words wider than a line are split."""
    lines: list[str] = []
    for para in text.splitlines() or [""]:
        line = ""
        for word in para.split():
            while fnt.getlength(word) > width and len(word) > 1:
                cut = len(word)
                while cut > 1 and fnt.getlength(word[:cut]) > width:
                    cut -= 1
                if line:
                    lines.append(line)
                    line = ""
                lines.append(word[:cut])
                word = word[cut:]
            candidate = f"{line} {word}".strip()
            if fnt.getlength(candidate) <= width:
                line = candidate
            else:
                lines.append(line)
                line = word
        lines.append(line)
    return [ln for ln in lines if ln] or [""]


def fit_text(text: str, width: int, height: int, sizes: range, max_lines: int, spacing: float = 1.18):
    """The biggest font size at which ``text`` wraps into the box. Returns (font, lines, line_h)."""
    for size in sizes:
        fnt = font(size)
        lines = wrap(text, fnt, width)
        line_h = int(size * spacing)
        if len(lines) <= max_lines and len(lines) * line_h <= height:
            return fnt, lines, line_h
    fnt = font(sizes[-1])
    line_h = int(sizes[-1] * spacing)
    lines = wrap(text, fnt, width)[: max(1, min(max_lines, height // line_h))]
    if lines:
        lines[-1] = lines[-1].rstrip(" .") + "…"
    return fnt, lines, line_h


def draw_overlay(img: Image.Image, text: str) -> Image.Image:
    """A translucent banner across the bottom of the photo with the message in white."""
    fnt, lines, line_h = fit_text(text, SIZE - 20, 96, range(24, 11, -1), max_lines=3)
    pad = 8
    banner_h = len(lines) * line_h + 2 * pad
    base = img.convert("RGBA")
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    d.rectangle((0, SIZE - banner_h, SIZE, SIZE), fill=(0, 0, 0, 150))
    y = SIZE - banner_h + pad
    for ln in lines:
        w = fnt.getlength(ln)
        d.text(((SIZE - w) / 2, y), ln, font=fnt, fill=(255, 255, 255, 255))
        y += line_h
    return Image.alpha_composite(base, layer).convert("RGB")


def render_page(text: str, author: str = "", color_seed: str = "") -> bytes:
    """A full-screen message card."""
    bg = PAGE_COLORS[int(sha256_hex(color_seed or text)[:2], 16) % len(PAGE_COLORS)]
    img = Image.new("RGB", (SIZE, SIZE), bg)
    d = ImageDraw.Draw(img)
    box_h = 170 if author else 200
    fnt, lines, line_h = fit_text(text, SIZE - 28, box_h, range(40, 13, -2), max_lines=8)
    y = (SIZE - (24 if author else 0) - len(lines) * line_h) / 2
    for ln in lines:
        w = fnt.getlength(ln)
        d.text(((SIZE - w) / 2, y), ln, font=fnt, fill=(255, 255, 255))
        y += line_h
    if author:
        small = font(16)
        sig = f"— {author}"
        d.text(((SIZE - small.getlength(sig)) / 2, SIZE - 34), sig, font=small, fill=(210, 220, 235))
    return encode_jpeg(img, SLIDE_MAX_BYTES)


# ---- publishing -------------------------------------------------------------------------------

class Publisher:
    def __init__(self, family_dir: str | Path, interval: float = 60,
                 clock: Callable[[], float] = time.time):
        self.family = FamilyDir(family_dir)
        self.interval = interval
        self.clock = clock
        self._wake: asyncio.Event | None = None
        self._task: asyncio.Task | None = None
        self._bad: set[str] = set()  # photos we already warned about
        self.last_run: float | None = None
        self.last_error: str | None = None

    # the loop

    def start(self) -> None:
        if self._task is None:
            self._wake = asyncio.Event()
            self._task = asyncio.create_task(self._run(), name="publisher")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def kick(self) -> None:
        """Publish now instead of at the next minute (after an admin change)."""
        if self._wake is not None:
            self._wake.set()

    async def _run(self) -> None:
        assert self._wake is not None
        while True:
            self._wake.clear()
            try:
                await asyncio.to_thread(self.publish_all)
                self.last_error = None
            except Exception as exc:  # noqa: BLE001 - keep publishing next minute
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.exception("publish failed")
            try:
                await asyncio.wait_for(self._wake.wait(), self.interval)
            except asyncio.TimeoutError:
                pass

    # one pass

    def publish_all(self) -> dict[str, bool]:
        """Publish every feed in feeds.json; returns {feed: changed}."""
        now = self.clock()
        for name in self.family.upgrade_feeds():
            log.info("feed %s: image screen now pages through the slides", name)
        messages = self.family.messages()
        changed = {name: self.publish_feed(name, messages, now) for name in self.family.feeds()}
        self.last_run = now
        return changed

    def publish_feed(self, name: str, messages: list[dict], now: float) -> bool:
        out = self.family.feed_out(name)
        slides_dir = out / "slides"
        slides_dir.mkdir(parents=True, exist_ok=True)
        mine = [m for m in messages if m.get("feed", "*") in ("*", name) and is_active(m, now)]
        overlays = sorted((m for m in mine if m.get("style", "overlay") == "overlay"),
                          key=lambda m: float(m.get("created") or 0))
        overlay = overlays[-1]["text"] if overlays else None
        pages = sorted((m for m in mine if m.get("style") == "page"),
                       key=lambda m: float(m.get("created") or 0))

        photos: list[dict] = []
        for path in self._photos(name):
            entry = self._photo_slide(path, overlay, slides_dir)
            if entry is not None:
                photos.append(entry)
        if not photos:
            photos.append(self._page_slide("No photos yet", "", "placeholder", slides_dir, kind="placeholder"))

        page_entries = []
        for m in pages:
            e = self._page_slide(str(m["text"]), str(m.get("author") or ""), str(m.get("id", "")), slides_dir)
            start = max(parse_time(m.get("from")) or 0.0, float(m.get("created") or 0))
            e.update({"show_now": bool(m.get("show_now")), "every": int(m.get("every") or 5),
                      "from": parse_time(m.get("from")), "until": parse_time(m.get("until")),
                      "start": start or None})
            page_entries.append(e)

        slides = [e for e in page_entries if e["show_now"]]
        regular = [e for e in page_entries if not e["show_now"]]
        placed = set()
        for i, photo in enumerate(photos, start=1):
            slides.append(photo)
            for e in regular:
                if i % max(1, e["every"]) == 0:
                    slides.append(e)
                    placed.add(id(e))
        slides.extend(e for e in regular if id(e) not in placed)  # fewer photos than "every"
        for e in slides:
            e.pop("every", None)

        index_path = out / "index.json"
        index = {"version": 1, "feed": name, "slides": slides}
        old = read_json(index_path, {}) or {}
        if isinstance(old, dict) and {k: v for k, v in old.items() if k != "generated"} == index:
            return False
        index["generated"] = int(now)
        write_json(index_path, index)
        self._prune(slides_dir, {e["id"] for e in slides})
        log.info("published %s: %d slides", name, len(slides))
        return True

    def _photos(self, name: str) -> list[Path]:
        folder = self.family.feed_photos(name)
        if not folder.is_dir():
            return []
        return sorted(p for p in folder.iterdir()
                      if p.suffix.lower() in PHOTO_EXTS and not p.name.startswith(".") and p.is_file())

    def _photo_slide(self, path: Path, overlay: str | None, slides_dir: Path) -> dict | None:
        try:
            st = path.stat()
        except OSError:
            return None
        key = f"{RENDER_VERSION}|photo|{path.name}|{st.st_mtime_ns}|{st.st_size}|{overlay or ''}"
        slide_id = sha256_hex(key)
        target = slides_dir / f"{slide_id}.jpg"
        if not target.exists():
            if key in self._bad:
                return None
            try:
                if st.st_size > MAX_PHOTO_BYTES:
                    raise ImageError("larger than 60 MB")
                data = path.read_bytes()
                ov = (lambda img: draw_overlay(img, overlay)) if overlay else None
                atomic_write(target, render_jpeg(data, "cover", overlay=ov, max_bytes=SLIDE_MAX_BYTES))
            except (ImageError, OSError) as exc:
                self._bad.add(key)
                log.warning("skipping %s/%s: %s", path.parent.name, path.name, exc)
                return None
        return {"id": slide_id, "kind": "photo"}

    def _page_slide(self, text: str, author: str, seed: str, slides_dir: Path, kind: str = "page") -> dict:
        slide_id = sha256_hex(f"{RENDER_VERSION}|{kind}|{seed}|{author}|{text}")
        target = slides_dir / f"{slide_id}.jpg"
        if not target.exists():
            atomic_write(target, render_page(text, author, seed))
        return {"id": slide_id, "kind": kind}

    def _prune(self, slides_dir: Path, keep: set[str]) -> None:
        cutoff = self.clock() - 3600
        for f in slides_dir.iterdir():
            try:
                if f.suffix == ".jpg" and f.stem not in keep:
                    f.unlink()
                elif f.name.startswith(".tmp-") and f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                pass
