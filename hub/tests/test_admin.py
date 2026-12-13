"""/admin and the CSRF guard on every POST; end to end with the frame reading what home wrote."""

from __future__ import annotations

import hashlib
import json
import struct

import aiohttp
import pytest
from PIL import Image

from kublet_hub.frame import FrameServer, make_frame_app
from kublet_hub.web import make_app

ADMIN = {"X-Kublet-Admin": "1"}
PUBLIC = "https://family.example.synology.me"


@pytest.fixture
async def setup(aiohttp_client, make_hub, tmp_path):
    fam = tmp_path / "kube-family"
    state = tmp_path / "frame-state"
    state.mkdir()
    hub = await make_hub({"family": {"dir": str(fam), "frame_state_dir": str(state), "public_url": PUBLIC},
                          "sources": {"outlook": {}, "matter": {}}})
    c = await aiohttp_client(make_app(hub, autostart=False))
    return c, hub, fam, state


def png(color=(200, 100, 50)) -> bytes:
    import io
    buf = io.BytesIO()
    Image.new("RGB", (400, 300), color).save(buf, "PNG")
    return buf.getvalue()


def esp_image(version: str, size: int = 4096) -> bytes:
    """Enough of an ESP-IDF app image: magic 0xE9 header + esp_app_desc_t with the version."""
    data = bytearray(size)
    data[0] = 0xE9
    struct.pack_into("<I", data, 32, 0xABCD5432)
    data[48:48 + len(version)] = version.encode()
    return bytes(data)


# ---- CSRF -------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/admin/api/feeds", "/api/outlook/login", "/api/matter/commission",
                                  "/admin/api/messages"])
@pytest.mark.parametrize("kind", ["no-header", "wrong-header", "text-plain", "urlencoded", "no-body",
                                  "foreign-origin", "null-origin", "lookalike-origin"])
async def test_csrf_rejects(setup, path, kind):
    c, *_ = setup
    host = f"{c.server.host}:{c.server.port}"
    headers, kwargs = dict(ADMIN), {"json": {"name": "x", "code": "1", "text": "x"}}
    if kind == "no-header":
        headers = {}
    elif kind == "wrong-header":
        headers = {"X-Kublet-Admin": "yes"}
    elif kind == "text-plain":
        kwargs = {"data": b'{"name":"x"}'}
        headers["Content-Type"] = "text/plain"
    elif kind == "urlencoded":
        kwargs = {"data": {"name": "x"}}
    elif kind == "no-body":
        kwargs = {}
    elif kind == "foreign-origin":
        headers["Origin"] = "https://evil.example"
    elif kind == "null-origin":
        headers["Origin"] = "null"
    elif kind == "lookalike-origin":
        headers["Origin"] = f"http://{host}.evil.example"
    r = await c.post(path, headers=headers, **kwargs)
    assert r.status == 403, kind
    assert "forbidden" in (await r.json())["error"]
    assert "Access-Control-Allow-Origin" not in r.headers


async def test_csrf_allows_same_origin_and_no_origin(setup):
    c, *_ = setup
    host = f"{c.server.host}:{c.server.port}"
    r = await c.post("/admin/api/feeds", json={"name": "oma"}, headers=ADMIN)
    assert r.status == 200
    r = await c.post("/admin/api/feeds", json={"name": "opa"}, headers={**ADMIN, "Origin": f"http://{host}"})
    assert r.status == 200
    form = aiohttp.FormData(default_to_multipart=True)
    form.add_field("photo", png(), filename="a.png", content_type="image/png")
    r = await c.post("/admin/api/feeds/oma/photos", data=form, headers={**ADMIN, "Origin": f"http://{host}"})
    assert r.status == 200 and (await r.json())["saved"] == ["a.png"]


async def test_cors_stays_open_for_gets_only(setup):
    c, hub, *_ = setup
    hub.store.publish("t", "a", 1)
    r = await c.get("/m/a")
    assert r.headers["Access-Control-Allow-Origin"] == "*"
    pre = await c.options("/admin/api/feeds", headers={"Origin": "https://evil.example",
                                                       "Access-Control-Request-Method": "POST"})
    assert "Access-Control-Allow-Origin" not in pre.headers
    pre = await c.options("/m/a", headers={"Origin": "https://x", "Access-Control-Request-Method": "POST"})
    assert "POST" not in pre.headers["Access-Control-Allow-Methods"]
    st = await c.get("/admin/api/state")
    assert st.status == 200 and "Access-Control-Allow-Origin" not in st.headers
    page = await c.get("/admin")
    assert page.status == 200 and "Family photo cubes" in await page.text()


# ---- admin flow, then the frame serves it ------------------------------------------------------

async def test_admin_flow_end_to_end(setup, aiohttp_client, aiohttp_server):
    c, hub, fam, state = setup
    r = await c.post("/admin/api/feeds", json={"name": "oma", "slide_seconds": 30}, headers=ADMIN)
    doc = await r.json()
    token = doc["token"]
    assert len(token) == 22 and doc["url"] == f"{PUBLIC}/f/{token}"
    # the raw token is stored nowhere
    for f in fam.rglob("*"):
        if f.is_file():
            assert token.encode() not in f.read_bytes()
    feeds = json.loads((fam / "published" / "feeds.json").read_text())["feeds"]
    assert feeds["oma"]["token_sha256"] == hashlib.sha256(token.encode()).hexdigest()
    assert (await c.post("/admin/api/feeds", json={"name": "oma"}, headers=ADMIN)).status == 400
    assert (await c.post("/admin/api/feeds", json={"name": "../x"}, headers=ADMIN)).status == 400

    form = aiohttp.FormData(default_to_multipart=True)
    form.add_field("photo", png(), filename="../../evil name.png", content_type="image/png")
    form.add_field("photo", png((1, 2, 3)), filename="evil name.png", content_type="image/png")
    saved = (await (await c.post("/admin/api/feeds/oma/photos", data=form, headers=ADMIN)).json())["saved"]
    assert saved == ["evil name.png", "evil name-2.png"]
    assert sorted(p.name for p in (fam / "photos" / "oma").iterdir()) == sorted(saved)
    bad = aiohttp.FormData(default_to_multipart=True)
    bad.add_field("photo", b"MZ", filename="x.exe")
    assert (await c.post("/admin/api/feeds/oma/photos", data=bad, headers=ADMIN)).status == 400
    assert (await c.post("/admin/api/feeds/oma/photos/delete", json={"file": "../feeds.json"},
                         headers=ADMIN)).status == 404
    assert (await c.post("/admin/api/feeds/oma/photos/delete", json={"file": "evil name-2.png"},
                         headers=ADMIN)).status == 200

    r = await c.post("/admin/api/feeds/oma", json={"brightness": 90, "rotate": 0}, headers=ADMIN)
    assert (await r.json())["settingsRev"] == 2
    r = await c.post("/admin/api/feeds/oma", json={"brightness": 90}, headers=ADMIN)
    assert (await r.json())["settingsRev"] == 2  # nothing changed: no bump
    r = await c.post("/admin/api/feeds/oma", json={"slide_seconds": 45, "channel": "beta"}, headers=ADMIN)
    assert (await r.json())["settingsRev"] == 3

    msg = await (await c.post("/admin/api/messages", json={"text": "Hallo Oma", "style": "page",
                                                            "show_now": True, "feed": "oma"},
                              headers=ADMIN)).json()
    assert (await c.post("/admin/api/messages", json={"text": "x", "feed": "nobody"}, headers=ADMIN)).status == 400

    form = aiohttp.FormData(default_to_multipart=True)
    form.add_field("channel", "beta")
    form.add_field("version", "")
    image = esp_image("0.3.0")
    form.add_field("file", image, filename="firmware.bin", content_type="application/octet-stream")
    fw = await (await c.post("/admin/api/firmware", data=form, headers=ADMIN)).json()
    assert fw == {"channel": "beta", "version": "0.3.0", "size": len(image),
                  "sha256": hashlib.sha256(image).hexdigest(), "file": "kubelt-0.3.0.bin"}
    notbin = aiohttp.FormData(default_to_multipart=True)
    notbin.add_field("file", b"hello" * 300, filename="x.bin")
    assert (await c.post("/admin/api/firmware", data=notbin, headers=ADMIN)).status == 400

    hub.publisher.publish_all()

    # the frame, reading only published/, serves what home wrote
    frame = FrameServer(fam / "published", state, PUBLIC)
    fc = await aiohttp_client(await aiohttp_server(make_frame_app(frame), access_log=None))
    ua = {"User-Agent": "kubelt/0.3.0 kitchen"}
    m = await (await fc.get(f"/f/{token}/manifest.json", headers=ua)).json()
    assert m["firmware"] == {"version": "0.3.0", "size": len(image), "sha256": hashlib.sha256(image).hexdigest()}
    assert m["settingsRev"] == 3 and m["settings"]["brightness"] == 90
    assert m["settings"]["screens"][0]["url"] == f"{PUBLIC}/f/{token}/slide/{{n}}.jpg"
    assert m["settings"]["screens"][0]["every"] == 45
    binr = await fc.get(f"/f/{token}/fw.bin", headers=ua)
    assert int(binr.headers["Content-Length"]) == len(image) and await binr.read() == image
    jpg = await fc.get(f"/f/{token}/frame.jpg", headers=ua)
    assert jpg.status == 200 and (await jpg.read())[:2] == b"\xff\xd8"

    st = await (await c.get("/admin/api/state")).json()
    oma = st["feeds"][0]
    assert oma["name"] == "oma" and oma["photos"] == ["evil name.png"] and oma["slides"] == 2
    assert oma["seen"]["ua"] == "kubelt/0.3.0 kitchen"
    assert st["firmware"]["beta"]["version"] == "0.3.0"
    assert "token_sha256" not in json.dumps(st)

    assert (await c.post(f"/admin/api/messages/{msg['id']}/expire", json={}, headers=ADMIN)).status == 200
    r = await c.post("/admin/api/feeds/oma/token", json={}, headers=ADMIN)
    new = (await r.json())["token"]
    assert new != token
    assert (await fc.get(f"/f/{token}/frame.jpg")).status == 404
    assert (await fc.get(f"/f/{new}/frame.jpg")).status == 200


async def test_no_admin_without_family_dir(aiohttp_client, make_hub):
    c = await aiohttp_client(make_app(await make_hub(), autostart=False))
    assert (await c.get("/admin")).status == 404
