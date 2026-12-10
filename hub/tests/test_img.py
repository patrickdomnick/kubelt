import io
import random

from aiohttp import web
from PIL import Image

from kublet_hub.images import MAX_BYTES, ImageService, render_jpeg
from kublet_hub.web import make_app


def png(w: int, h: int, color=(200, 30, 30, 255), noise: bool = False) -> bytes:
    img = Image.new("RGBA", (w, h), color)
    if noise:  # worst case for JPEG size
        rnd = random.Random(7)
        img = Image.frombytes("RGBA", (w, h), bytes(rnd.getrandbits(8) for _ in range(w * h * 4)))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def assert_cube_jpeg(data: bytes) -> Image.Image:
    assert data[:2] == b"\xff\xd8", "not a JPEG"
    assert len(data) <= MAX_BYTES
    assert b"\xff\xc0" in data, "missing baseline SOF0 marker"
    assert b"\xff\xc2" not in data, "progressive JPEG"
    img = Image.open(io.BytesIO(data))
    assert img.format == "JPEG" and img.size == (240, 240) and img.mode == "RGB"
    assert not img.info.get("progressive") and not img.info.get("progression")
    return img


def test_png_to_baseline_jpeg_cover_and_contain():
    wide = png(800, 400)
    cover = assert_cube_jpeg(render_jpeg(wide, "cover"))
    contain = assert_cube_jpeg(render_jpeg(wide, "contain"))
    # cover fills the square; contain letterboxes with black bars top and bottom
    assert cover.getpixel((120, 5))[0] > 150
    assert max(contain.getpixel((120, 5))) < 20 and contain.getpixel((120, 120))[0] > 150


def test_noisy_image_stays_under_cap():
    assert_cube_jpeg(render_jpeg(png(600, 600, noise=True)))


class Clock:
    def __init__(self, t: float = 0.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


async def test_album_advances_every_n_seconds():
    red, green, blue = png(64, 64, (255, 0, 0, 255)), png(64, 64, (0, 255, 0, 255)), png(64, 64, (0, 0, 255, 255))
    files = {
        "http://pics/album.json": (b'{"images": ["red.png", "http://pics/green.png", "blue.png"], "every": 30}',
                                   "application/json"),
        "http://pics/red.png": (red, "image/png"),
        "http://pics/green.png": (green, "image/png"),
        "http://pics/blue.png": (blue, "image/png"),
    }
    fetched = []

    async def fetch(url):
        fetched.append(url)
        return files[url]

    clock = Clock(0)
    svc = ImageService(fetch, cache_seconds=600, clock=clock)

    def dominant(r):
        px = Image.open(io.BytesIO(r.jpeg)).getpixel((120, 120))
        return "rgb"[px.index(max(px))]

    seen = []
    for t in (0, 29, 30, 61, 90, 125):
        clock.t = t
        seen.append(dominant(await svc.render("http://pics/album.json")))
    assert seen == ["r", "r", "g", "b", "r", "g"]
    # sources are cached: each URL fetched once inside cache_seconds
    assert sorted(set(fetched)) == sorted(fetched)


async def test_img_endpoint_etag_and_304(aiohttp_client, aiohttp_server, make_hub):
    image = png(320, 200)
    hits = []

    async def serve(request):
        hits.append(request.path)
        return web.Response(body=image, content_type="image/png")

    up = web.Application()
    up.router.add_get("/cat.png", serve)
    upstream = await aiohttp_server(up)
    src = str(upstream.make_url("/cat.png"))

    hub = await make_hub()
    c = await aiohttp_client(make_app(hub, autostart=False))
    r = await c.get("/img", params={"src": src})
    assert r.status == 200 and r.content_type == "image/jpeg"
    etag = r.headers["ETag"]
    assert etag.startswith('"') and not etag.startswith("W/")
    assert r.headers["Access-Control-Allow-Origin"] == "*"
    assert_cube_jpeg(await r.read())

    r2 = await c.get("/img", params={"src": src}, headers={"If-None-Match": etag})
    assert r2.status == 304 and r2.headers["ETag"] == etag and await r2.read() == b""

    r3 = await c.get("/img", params={"src": src, "fit": "contain"}, headers={"If-None-Match": etag})
    assert r3.status == 200 and r3.headers["ETag"] != etag
    assert hits == ["/cat.png"]  # upstream fetched once, then served from cache


async def test_img_errors(aiohttp_client, make_hub):
    c = await aiohttp_client(make_app(await make_hub(), autostart=False))
    assert (await c.get("/img")).status == 400
    assert (await c.get("/img", params={"src": "http://x/y.png", "fit": "stretch"})).status == 400
    assert (await c.get("/img", params={"src": "file:///etc/passwd"})).status == 502
