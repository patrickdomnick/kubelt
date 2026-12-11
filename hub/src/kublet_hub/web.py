"""HTTP endpoints. The cube-facing JSON contract:

GET /m/<metric>      {"label","value","text"?,"unit","status","history":[numbers]}
GET /tiles/<group>   {"title","tiles":[{"label","value","unit","status"}]}       (max 4)
GET /list/<name>     {"title","items":[{"text","status"}],"more":n}             (max 6)
GET /img?src=<url>[&fit=cover|contain]   240x240 baseline JPEG < 40 KB, strong ETag, 304
GET /api/catalog     every metric, group and list with ready-to-paste cube URLs
GET /                status page
GET /admin           family photo cube admin (when a family folder is configured)

Every POST must pass csrf_guard: header ``X-Kublet-Admin: 1``, a JSON or multipart body, and an
Origin that is absent or equal to Host. Read-only GETs keep open CORS (except /admin).
"""

from __future__ import annotations

import ipaddress
import json
import time
from importlib import resources
from typing import Any
from urllib.parse import quote, urlsplit

from aiohttp import web

from .hub import Hub
from .images import ImageError
from .sources import SourceError

HUB_KEY = web.AppKey("hub", Hub)

CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "*",
    "Access-Control-Expose-Headers": "ETag",
    "Access-Control-Max-Age": "86400",
}


def _json(data: Any, status: int = 200) -> web.Response:
    return web.Response(
        body=json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        status=status,
        content_type="application/json",
        charset="utf-8",
        headers={"Cache-Control": "no-store"},
    )


def _not_found(kind: str, name: str) -> web.Response:
    return _json({"error": f"unknown {kind} {name!r}", "catalog": "/api/catalog"}, status=404)


@web.middleware
async def deny_middleware(request: web.Request, handler):
    """403 for clients in config.deny_from (Docker bridges by default), before anything else."""
    nets = request.app[HUB_KEY].config.deny_from
    if nets and request.remote:
        try:
            ip = ipaddress.ip_address(request.remote)
        except ValueError:
            ip = None
        if ip is not None and not ip.is_loopback and any(ip in n for n in nets):
            return _json({"error": "forbidden from this network"}, status=403)
    return await handler(request)


def _open_cors(request: web.Request) -> bool:
    return not request.path.startswith("/admin")


@web.middleware
async def cors_middleware(request: web.Request, handler):
    """Open CORS for the read-only cube documents; nothing for POSTs or /admin."""
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=CORS if _open_cors(request) else None)
    add = request.method in ("GET", "HEAD") and _open_cors(request)
    try:
        resp = await handler(request)
    except web.HTTPException as exc:
        if add:
            exc.headers.update(CORS)
        raise
    if add:
        resp.headers.update(CORS)
    return resp


def csrf_ok(request: web.Request) -> bool:
    if request.headers.get("X-Kublet-Admin") != "1":
        return False
    if request.content_type not in ("application/json", "multipart/form-data"):
        return False
    origin = request.headers.get("Origin")
    if origin is not None:
        netloc = urlsplit(origin).netloc.lower() if origin != "null" else ""
        if not netloc or netloc != (request.host or "").lower():
            return False
    return True


@web.middleware
async def csrf_guard(request: web.Request, handler):
    """Browsers cannot send a custom header cross-site without a CORS preflight (which we never
    grant for POST), and a same-site page has a matching Origin."""
    if request.method not in ("GET", "HEAD", "OPTIONS") and not csrf_ok(request):
        return _json({"error": "forbidden: send X-Kublet-Admin: 1 with a JSON or multipart body "
                               "from this page"}, status=403)
    return await handler(request)


def hub_of(request: web.Request) -> Hub:
    return request.app[HUB_KEY]


# ---- cube documents ---------------------------------------------------------------------------

async def metric(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    doc = hub_of(request).store.metric_doc(name)
    return _json(doc) if doc is not None else _not_found("metric", name)


async def tiles(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    doc = hub_of(request).store.tiles_doc(name)
    return _json(doc) if doc is not None else _not_found("group", name)


async def list_(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    doc = hub_of(request).store.list_doc(name)
    return _json(doc) if doc is not None else _not_found("list", name)


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    if header.strip() == "*":
        return True
    return any(tag.strip() == etag for tag in header.split(","))  # strong comparison


async def img(request: web.Request) -> web.Response:
    src = request.query.get("src")
    if not src:
        return _json({"error": "missing ?src=<image or album URL>"}, status=400)
    fit = request.query.get("fit", "cover")
    if fit not in ("cover", "contain"):
        return _json({"error": "fit must be cover or contain"}, status=400)
    try:
        rendered = await hub_of(request).images.render(src, fit)
    except ImageError as exc:
        return _json({"error": str(exc)}, status=502)
    headers = {"ETag": rendered.etag, "Cache-Control": "no-cache"}
    if _etag_matches(request.headers.get("If-None-Match"), rendered.etag):
        return web.Response(status=304, headers=headers)
    return web.Response(body=rendered.jpeg, content_type="image/jpeg", headers=headers)


# ---- catalog and status -----------------------------------------------------------------------

def base_url(request: web.Request) -> str:
    configured = hub_of(request).config.public_url
    return (configured or f"{request.scheme}://{request.host}").rstrip("/")


async def catalog(request: web.Request) -> web.Response:
    hub = hub_of(request)
    store = hub.store
    base = base_url(request)
    metrics = []
    for m in store.visible_metrics():
        doc = store.metric_doc(m.id) or {}
        metrics.append({
            "id": m.id, "source": m.source, "label": doc.get("label"), "value": doc.get("value"),
            "text": doc.get("text"), "unit": doc.get("unit"), "status": doc.get("status"),
            "url": f"{base}/m/{quote(m.id)}", "value_path": "value", "history_path": "history",
        })
    groups = [
        {"name": name, "title": g.title, "metrics": g.metrics[:4], "url": f"{base}/tiles/{quote(name)}"}
        for name, g in sorted(store.all_groups().items())
    ]
    lists = [
        {"name": name, "title": (store.list_doc(name) or {}).get("title"), "count": len(lst.items),
         "url": f"{base}/list/{quote(name)}"}
        for name, lst in sorted(store.lists.items())
    ]
    return _json({
        "base": base,
        "metrics": metrics,
        "groups": groups,
        "lists": lists,
        "image": {"url": f"{base}/img?src=", "example": f"{base}/img?src={quote('https://example.com/photo.jpg', safe='')}&fit=cover"},
    })


async def status(request: web.Request) -> web.Response:
    hub = hub_of(request)
    now = time.time()
    sources = []
    for name, src in hub.sources.items():
        st = src.state
        entry: dict[str, Any] = {
            "name": name, "status": st.status, "message": st.message, "interval": src.interval,
            "last_ok_ago": round(now - st.last_ok) if st.last_ok else None, "polls": st.polls,
        }
        if name == "outlook":
            entry["login"] = getattr(src, "login", None)
        if name == "matter":
            entry["connected"] = getattr(src, "client", None) is not None
        sources.append(entry)
    metrics = []
    for m in hub.store.visible_metrics():
        doc = hub.store.metric_doc(m.id) or {}
        metrics.append({"id": m.id, "source": m.source, **doc, "age": round(now - m.updated_at)})
    return _json({"sources": sources, "metrics": metrics,
                  "groups": sorted(hub.store.all_groups()), "lists": sorted(hub.store.lists)})


async def outlook_login(request: web.Request) -> web.Response:
    src = hub_of(request).sources.get("outlook")
    if src is None:
        return _json({"error": "outlook source is not enabled in config.yml"}, status=404)
    try:
        return _json(await src.start_login())  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001
        return _json({"error": str(exc)}, status=502)


async def matter_commission(request: web.Request) -> web.Response:
    src = hub_of(request).sources.get("matter")
    if src is None:
        return _json({"error": "matter source is not enabled in config.yml"}, status=404)
    if request.content_type == "application/json":
        body = await request.json()
    else:
        body = dict(await request.post())  # multipart form
    code = str(body.get("code", "")).strip()
    if not code:
        return _json({"error": "missing code"}, status=400)
    try:
        return _json(await src.commission(code))  # type: ignore[attr-defined]
    except SourceError as exc:
        return _json({"error": str(exc)}, status=502)
    except Exception as exc:  # noqa: BLE001 - matter-server errors (timeouts, failed commissioning)
        return _json({"error": f"{type(exc).__name__}: {exc}"}, status=502)


async def index(request: web.Request) -> web.Response:
    html = resources.files("kublet_hub").joinpath("status.html").read_text(encoding="utf-8")
    return web.Response(text=html, content_type="text/html", charset="utf-8")


async def health(request: web.Request) -> web.Response:
    return _json({"ok": True})


# ---- app --------------------------------------------------------------------------------------

def make_app(hub: Hub, autostart: bool = True) -> web.Application:
    app = web.Application(middlewares=[deny_middleware, cors_middleware, csrf_guard])
    app[HUB_KEY] = hub
    app.router.add_get("/", index)
    app.router.add_get("/healthz", health)
    app.router.add_get("/m/{name}", metric)
    app.router.add_get("/tiles/{name}", tiles)
    app.router.add_get("/list/{name}", list_)
    app.router.add_get("/img", img)
    app.router.add_get("/api/catalog", catalog)
    app.router.add_get("/api/status", status)
    app.router.add_post("/api/outlook/login", outlook_login)
    app.router.add_post("/api/matter/commission", matter_commission)
    if hub.config.family_dir is not None:
        from .admin import add_admin_routes

        add_admin_routes(app, hub)
    # OPTIONS preflights are answered by cors_middleware before routing matters

    async def on_startup(app: web.Application) -> None:
        if autostart:
            await hub.start()
        else:
            await hub.open()

    async def on_cleanup(app: web.Application) -> None:
        await hub.stop()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app
