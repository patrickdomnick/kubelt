"""/admin (LAN only, home mode): feeds, photos, messages and firmware for family photo cubes.

Every POST passes web.csrf_guard first (X-Kublet-Admin: 1, JSON or multipart, same origin).
Admin responses carry no CORS headers, so other web pages cannot read them.
"""

from __future__ import annotations

import re
import time
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from aiohttp import web

from .family import NAME_RE, FamilyDir, clamp, read_json
from .publisher import PHOTO_EXTS

if TYPE_CHECKING:
    from .hub import Hub

MAX_PHOTO_UPLOAD = 60 * 1024 * 1024
MAX_FIRMWARE = 8 * 1024 * 1024
SAFE_FILE = re.compile(r"[^A-Za-z0-9._ -]+")


def _json(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})


def _err(msg: str, status: int = 400) -> web.Response:
    return _json({"error": msg}, status)


class Admin:
    def __init__(self, hub: "Hub"):
        self.hub = hub
        assert hub.config.family_dir is not None
        self.family = FamilyDir(hub.config.family_dir)

    @property
    def public_url(self) -> str | None:
        return self.hub.config.frame_public_url

    def _kick(self) -> None:
        if self.hub.publisher is not None:
            self.hub.publisher.kick()

    def _cube_url(self, token: str) -> str:
        return f"{self.public_url or 'https://<your public name>'}/f/{token}"

    def _feed(self, request: web.Request) -> str:
        name = request.match_info["name"]
        if not NAME_RE.match(name) or name not in self.family.feeds():
            raise web.HTTPNotFound(text='{"error":"unknown feed"}', content_type="application/json")
        return name

    # ---- pages ------------------------------------------------------------------------------

    async def page(self, request: web.Request) -> web.Response:
        html = resources.files("kublet_hub").joinpath("admin.html").read_text(encoding="utf-8")
        return web.Response(text=html, content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                     "X-Content-Type-Options": "nosniff"})

    async def state(self, request: web.Request) -> web.Response:
        seen = {}
        if self.hub.config.frame_state_dir is not None:
            doc = read_json(self.hub.config.frame_state_dir / "seen.json", {}) or {}
            seen = doc.get("feeds", {}) if isinstance(doc, dict) else {}
        pub = self.hub.publisher
        feeds = []
        for name, f in sorted(self.family.feeds().items()):
            settings = f.get("settings") or {}
            folder = self.family.feed_photos(name)
            photos = sorted(p.name for p in folder.iterdir()
                            if p.is_file() and p.suffix.lower() in PHOTO_EXTS) if folder.is_dir() else []
            index = read_json(self.family.feed_out(name) / "index.json", {}) or {}
            feeds.append({
                "name": name,
                "slide_seconds": f.get("slide_seconds"),
                "channel": f.get("channel", "stable"),
                "settingsRev": f.get("settingsRev"),
                "brightness": settings.get("brightness"),
                "rotate": settings.get("rotate"),
                "photos": photos,
                "slides": len(index.get("slides") or []),
                "published": index.get("generated"),
                "seen": seen.get(name),
            })
        return _json({
            "public_url": self.public_url,
            "now": int(time.time()),
            "feeds": feeds,
            "messages": self.family.messages(),
            "firmware": self.family.firmware(),
            "publisher": {"last_run": pub.last_run if pub else None, "error": pub.last_error if pub else None},
        })

    # ---- feeds ------------------------------------------------------------------------------

    async def create_feed(self, request: web.Request) -> web.Response:
        body = await request.json()
        name = str(body.get("name", "")).strip().lower()
        try:
            token = self.family.create_feed(name, clamp(body.get("slide_seconds", 60), 10, 86400),
                                            str(body.get("channel") or "stable"))
        except ValueError as exc:
            return _err(str(exc))
        self._kick()
        return _json({"name": name, "token": token, "url": self._cube_url(token)})

    async def rotate_token(self, request: web.Request) -> web.Response:
        name = self._feed(request)
        token = self.family.rotate_token(name)
        return _json({"name": name, "token": token, "url": self._cube_url(token)})

    async def update_feed(self, request: web.Request) -> web.Response:
        name = self._feed(request)
        body = await request.json()
        changes = {k: body[k] for k in ("slide_seconds", "brightness", "rotate", "channel") if k in body}
        try:
            feed = self.family.update_feed(name, changes)
        except ValueError as exc:
            return _err(str(exc))
        self._kick()
        return _json({"name": name, "settingsRev": feed["settingsRev"]})

    # ---- photos -----------------------------------------------------------------------------

    async def upload_photos(self, request: web.Request) -> web.Response:
        name = self._feed(request)
        folder = self.family.feed_photos(name)
        folder.mkdir(parents=True, exist_ok=True)
        reader = await request.multipart()
        saved = []
        async for part in reader:
            if part.filename is None:
                continue
            fname = _safe_name(part.filename)
            if Path(fname).suffix.lower() not in PHOTO_EXTS:
                return _err(f"{part.filename}: only JPEG, PNG, WebP or HEIC photos")
            data = await _read_limited(part, MAX_PHOTO_UPLOAD)
            if data is None:
                return _err(f"{part.filename}: larger than 60 MB", 413)
            target = _unique(folder / fname)
            tmp = folder / f".upload-{target.name}"
            tmp.write_bytes(data)
            tmp.replace(target)
            saved.append(target.name)
        self._kick()
        return _json({"saved": saved})

    async def delete_photo(self, request: web.Request) -> web.Response:
        name = self._feed(request)
        body = await request.json()
        fname = str(body.get("file", ""))
        folder = self.family.feed_photos(name)
        names = {p.name: p for p in folder.iterdir()} if folder.is_dir() else {}
        if fname not in names:  # only names we listed ourselves, never a path from the request
            return _err("no such photo", 404)
        names[fname].unlink()
        self._kick()
        return _json({"deleted": fname})

    # ---- messages ---------------------------------------------------------------------------

    async def add_message(self, request: web.Request) -> web.Response:
        body = await request.json()
        feed = str(body.get("feed") or "*")
        if feed != "*" and feed not in self.family.feeds():
            return _err("unknown feed")
        try:
            msg = self.family.add_message({**body, "feed": feed})
        except ValueError as exc:
            return _err(str(exc))
        self._kick()
        return _json(msg)

    async def expire_message(self, request: web.Request) -> web.Response:
        if not self.family.expire_message(request.match_info["id"]):
            return _err("no such message", 404)
        self._kick()
        return _json({"expired": request.match_info["id"]})

    # ---- firmware ---------------------------------------------------------------------------

    async def upload_firmware(self, request: web.Request) -> web.Response:
        reader = await request.multipart()
        fields: dict[str, str] = {}
        data: bytes | None = None
        async for part in reader:
            if part.filename is not None:
                data = await _read_limited(part, MAX_FIRMWARE)
                if data is None:
                    return _err("firmware image larger than 8 MB", 413)
            elif part.name:
                fields[part.name] = (await part.text())[:64]
        if data is None:
            return _err("no .bin file in the upload")
        try:
            manifest = self.family.publish_firmware(fields.get("channel") or "stable", data,
                                                    fields.get("version"))
        except ValueError as exc:
            return _err(str(exc))
        return _json({"channel": fields.get("channel") or "stable", **manifest})


def _safe_name(filename: str) -> str:
    """A plain file name (no folders, no odd characters) from an upload's filename."""
    filename = unquote(filename)  # some clients percent-encode multipart filenames
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    base = SAFE_FILE.sub("_", base).strip(" .")[:80]
    return base or "photo.jpg"


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for i in range(2, 10000):
        cand = path.with_name(f"{stem}-{i}{suffix}")
        if not cand.exists():
            return cand
    raise web.HTTPConflict()


async def _read_limited(part, limit: int) -> bytes | None:
    chunks, total = [], 0
    while True:
        chunk = await part.read_chunk(256 * 1024)
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)


def add_admin_routes(app: web.Application, hub: "Hub") -> None:
    admin = Admin(hub)
    r = app.router
    r.add_get("/admin", admin.page)
    r.add_get("/admin/api/state", admin.state)
    r.add_post("/admin/api/feeds", admin.create_feed)
    r.add_post("/admin/api/feeds/{name}", admin.update_feed)
    r.add_post("/admin/api/feeds/{name}/token", admin.rotate_token)
    r.add_post("/admin/api/feeds/{name}/photos", admin.upload_photos)
    r.add_post("/admin/api/feeds/{name}/photos/delete", admin.delete_photo)
    r.add_post("/admin/api/messages", admin.add_message)
    r.add_post("/admin/api/messages/{id}/expire", admin.expire_message)
    r.add_post("/admin/api/firmware", admin.upload_firmware)
