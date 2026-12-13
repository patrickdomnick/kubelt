"""The sealed frame server: tokens, routes, rate limit, ETags, slide choice, manifest, logs."""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import sys
from pathlib import Path

import pytest

from kublet_hub import frame as frame_mod
from kublet_hub.frame import FrameServer, make_frame_app

TOKEN = "AbCdEfGhIjKlMnOpQrStUv"  # 22 url-safe chars, like secrets.token_urlsafe(16)
OTHER = "ZZZZZZZZZZZZZZZZZZZZZZ"
PUBLIC = "https://family.example.synology.me"
IDS = [hashlib.sha256(str(i).encode()).hexdigest() for i in range(6)]


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def write(path: Path, doc) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(doc if isinstance(doc, bytes) else json.dumps(doc).encode())


@pytest.fixture
def feed_dir(tmp_path: Path) -> Path:
    d = tmp_path / "feed"
    write(d / "feeds.json", {"feeds": {"oma": {
        "token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest(),
        "slide_seconds": 60, "channel": "stable", "settingsRev": 3,
        "settings": {"rotate": 0, "brightness": 120, "alertJump": False, "screens": [
            {"type": "image", "label": "Photos", "url": "{feed}/frame.jpg", "every": 60}]},
    }}})
    write(d / "oma" / "index.json", {"version": 1, "feed": "oma", "slides": [
        {"id": IDS[0], "kind": "photo"}, {"id": IDS[1], "kind": "photo"}, {"id": IDS[2], "kind": "photo"}]})
    for i in IDS:
        write(d / "oma" / "slides" / f"{i}.jpg", b"\xff\xd8 jpeg " + i.encode())
    fw = b"\xe9" + b"\x00" * 2047
    write(d / "firmware" / "stable" / "kubelt-0.3.0.bin", fw)
    write(d / "firmware" / "stable" / "manifest.json", {
        "version": "0.3.0", "size": len(fw), "sha256": hashlib.sha256(fw).hexdigest(), "file": "kubelt-0.3.0.bin"})
    return d


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def client(aiohttp_client, aiohttp_server, feed_dir, tmp_path, clock):
    state = tmp_path / "state"
    state.mkdir()
    server = FrameServer(feed_dir, state, PUBLIC, clock=clock)
    # like production (run_app(access_log=None)): no access log, which would print the token
    c = await aiohttp_client(await aiohttp_server(make_frame_app(server), access_log=None))
    c.server_obj = server
    return c


async def test_token_ok(client):
    r = await client.get(f"/f/{TOKEN}/frame.jpg", headers={"User-Agent": "kubelt/0.3.0 kitchen"})
    assert r.status == 200
    assert r.content_type == "image/jpeg"
    assert (await r.read()).startswith(b"\xff\xd8")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Server"] == "kubelt-frame"  # no Python/aiohttp version banner
    assert "Access-Control-Allow-Origin" not in r.headers
    head = await client.head(f"/f/{TOKEN}/frame.jpg")
    assert head.status == 200 and await head.read() == b""


@pytest.mark.parametrize("path", [
    f"/f/{OTHER}/frame.jpg",            # well-formed but unknown
    "/f/short/frame.jpg",               # malformed
    f"/f/{TOKEN}x/manifest.json",       # one char too many
    "/f//frame.jpg",                    # missing
    "/f/frame.jpg",
    f"/f/{TOKEN.lower()}/fw.bin",
])
async def test_bad_or_missing_token_is_bare_404(client, path):
    r = await client.get(path)
    assert r.status == 404
    assert await r.read() == b""


@pytest.mark.parametrize("path", [
    "/", "/admin", "/m/gmail.unread", "/img?src=x", "/api/catalog", "/feeds.json",
    f"/f/{TOKEN}", f"/f/{TOKEN}/", f"/f/{TOKEN}/index.json", f"/f/{TOKEN}/slides/{IDS[0]}.jpg",
    f"/f/{TOKEN}/../feeds.json", f"/f/{TOKEN}/%2e%2e/feeds.json", "/oma/index.json",
    f"/oma/slides/{IDS[0]}.jpg", "/firmware/stable/manifest.json",
])
async def test_only_the_frame_routes_exist(client, path):
    r = await client.get(path)
    assert r.status == 404
    assert await r.read() == b""


async def test_other_methods_405(client):
    for method in ("POST", "PUT", "DELETE", "PATCH"):
        r = await client.request(method, f"/f/{TOKEN}/frame.jpg")
        assert r.status == 405
        assert await r.read() == b""
    assert (await client.get("/healthz")).status == 200
    assert await (await client.get("/healthz")).json() == {"ok": True}


async def test_rate_limit_429(client, clock):
    hdr = {"X-Forwarded-For": "203.0.113.7"}
    for _ in range(9):
        assert (await client.get(f"/f/{OTHER}/frame.jpg", headers=hdr)).status == 404
    assert (await client.get(f"/f/{TOKEN}/frame.jpg", headers=hdr)).status == 200  # not yet blocked
    assert (await client.get(f"/f/{OTHER}/frame.jpg", headers=hdr)).status == 404  # 10th failure
    r = await client.get(f"/f/{TOKEN}/frame.jpg", headers=hdr)
    assert r.status == 429 and await r.read() == b""  # blocked, even with the right token
    # a client cannot dodge it by prepending its own X-Forwarded-For entries
    spoof = {"X-Forwarded-For": "198.51.100.1, 203.0.113.7"}
    assert (await client.get(f"/f/{TOKEN}/frame.jpg", headers=spoof)).status == 429
    # other clients are unaffected
    assert (await client.get(f"/f/{TOKEN}/frame.jpg", headers={"X-Forwarded-For": "192.0.2.5"})).status == 200
    clock.t += 599
    assert (await client.get(f"/f/{TOKEN}/frame.jpg", headers=hdr)).status == 429
    clock.t += 2
    assert (await client.get(f"/f/{TOKEN}/frame.jpg", headers=hdr)).status == 200


async def test_failures_spread_out_do_not_block(client, clock):
    hdr = {"X-Forwarded-For": "203.0.113.8"}
    for _ in range(30):
        assert (await client.get(f"/f/{OTHER}/frame.jpg", headers=hdr)).status == 404
        clock.t += 7  # < 10 per minute
    assert (await client.get(f"/f/{TOKEN}/frame.jpg", headers=hdr)).status == 200


async def test_frame_etag_304(client):
    r = await client.get(f"/f/{TOKEN}/frame.jpg")
    etag = r.headers["ETag"]
    assert etag.startswith('"') and not etag.startswith('W/')
    assert r.headers["Cache-Control"] == "no-cache"
    r2 = await client.get(f"/f/{TOKEN}/frame.jpg", headers={"If-None-Match": etag})
    assert r2.status == 304 and await r2.read() == b""
    r3 = await client.get(f"/f/{TOKEN}/frame.jpg", headers={"If-None-Match": '"other"'})
    assert r3.status == 200


async def test_slide_by_time(client, clock):
    clock.t = 60 * 1000  # slot 1000 -> 1000 % 3 == 1
    seen = []
    for _ in range(4):
        body = await (await client.get(f"/f/{TOKEN}/frame.jpg")).read()
        seen.append(body.split(b" ")[-1].decode())
        clock.t += 60
    assert seen == [IDS[1], IDS[2], IDS[0], IDS[1]]
    clock.t = 60 * 1000 + 59  # still slot 1000
    assert (await (await client.get(f"/f/{TOKEN}/frame.jpg")).read()).endswith(IDS[1].encode())


def test_show_now_first_and_expiry():
    fs = FrameServer("/nonexistent", None, PUBLIC)
    index = {"slides": [
        {"id": IDS[0], "kind": "photo"},
        {"id": IDS[1], "kind": "page", "show_now": False},
        {"id": IDS[2], "kind": "photo"},
        {"id": IDS[3], "kind": "page", "show_now": True, "start": 1000, "until": 5000},
        {"id": IDS[4], "kind": "page", "show_now": False, "until": 100},   # expired
        {"id": IDS[5], "kind": "page", "show_now": True, "from": 9000, "start": 9000},  # not yet
        {"id": "not-an-id", "kind": "photo"},
    ]}
    # just started: the show-now page is shown at once, whatever the slot
    assert fs.pick_slide(index, 60, 1001) == IDS[3]
    assert fs.pick_slide(index, 60, 1059) == IDS[3]
    # afterwards it leads the rotation: [3, 0, 1, 2]
    order = [fs.pick_slide(index, 60, t) for t in (1200, 1260, 1320, 1380, 1440)]
    assert order == [IDS[3], IDS[0], IDS[1], IDS[2], IDS[3]]
    # expired: gone; IDS[5] appears once its "from" has passed
    assert IDS[3] not in {fs.pick_slide(index, 60, t) for t in range(5000, 5600, 60)}
    assert fs.pick_slide(index, 60, 9001) == IDS[5]
    assert fs.pick_slide({"slides": []}, 60, 0) is None


async def test_manifest_substitutes_feed_and_etag(client):
    r = await client.get(f"/f/{TOKEN}/manifest.json")
    assert r.status == 200 and r.content_type == "application/json"
    assert r.headers["Cache-Control"] == "no-store"
    doc = await r.json()
    assert list(doc) == ["firmware", "settingsRev", "settings"]
    assert doc["settingsRev"] == 3
    assert doc["firmware"]["version"] == "0.3.0" and doc["firmware"]["size"] == 2048
    assert set(doc["firmware"]) == {"version", "size", "sha256"}
    assert doc["settings"]["screens"][0]["url"] == f"{PUBLIC}/f/{TOKEN}/frame.jpg"
    assert doc["settings"]["brightness"] == 120
    r2 = await client.get(f"/f/{TOKEN}/manifest.json", headers={"If-None-Match": r.headers["ETag"]})
    assert r2.status == 304


async def test_manifest_without_firmware(client, feed_dir):
    (feed_dir / "firmware" / "stable" / "manifest.json").unlink()
    doc = await (await client.get(f"/f/{TOKEN}/manifest.json")).json()
    assert doc["firmware"] is None
    assert (await client.get(f"/f/{TOKEN}/fw.bin")).status == 404


async def test_fw_bin(client, feed_dir):
    r = await client.get(f"/f/{TOKEN}/fw.bin")
    assert r.status == 200
    assert await r.read() == (feed_dir / "firmware" / "stable" / "kubelt-0.3.0.bin").read_bytes()
    assert r.headers["Content-Type"] == "application/octet-stream"
    # a manifest that points outside its folder is ignored, not followed
    write(feed_dir / "firmware" / "stable" / "manifest.json", {
        "version": "0.3.0", "size": 2048, "sha256": "0" * 64, "file": "../../feeds.json"})
    assert (await client.get(f"/f/{TOKEN}/fw.bin")).status == 404
    # a size mismatch (half-copied image) is not served
    write(feed_dir / "firmware" / "stable" / "manifest.json", {
        "version": "0.3.0", "size": 999, "sha256": "0" * 64, "file": "kubelt-0.3.0.bin"})
    assert (await client.get(f"/f/{TOKEN}/fw.bin")).status == 404


async def test_token_never_logged(client, caplog):
    caplog.set_level(logging.DEBUG)
    await client.get(f"/f/{TOKEN}/frame.jpg")
    await client.get(f"/f/{TOKEN}/manifest.json")
    await client.get(f"/f/{OTHER}/frame.jpg")
    await client.post(f"/f/{TOKEN}/frame.jpg")
    for _ in range(10):
        await client.get(f"/f/{OTHER}/fw.bin")
    text = caplog.text
    assert TOKEN not in text and OTHER not in text
    assert hashlib.sha256(TOKEN.encode()).hexdigest()[:8] in text  # the hash prefix instead
    assert "frame.jpg" in text


async def test_seen_written_at_most_once_a_minute(client, tmp_path, clock):
    seen_path = tmp_path / "state" / "seen.json"
    hdr = {"User-Agent": "kubelt/0.3.0 kitchen", "X-Forwarded-For": "192.0.2.9"}
    await client.get(f"/f/{TOKEN}/frame.jpg", headers=hdr)
    doc = json.loads(seen_path.read_text())
    assert doc["feeds"]["oma"] == {"time": int(clock.t), "ua": "kubelt/0.3.0 kitchen", "ip": "192.0.2.9"}
    first = seen_path.stat().st_mtime_ns
    clock.t += 30
    await client.get(f"/f/{TOKEN}/frame.jpg", headers=hdr)
    assert json.loads(seen_path.read_text())["feeds"]["oma"]["time"] == int(clock.t) - 30
    assert seen_path.stat().st_mtime_ns == first
    clock.t += 31
    await client.get(f"/f/{TOKEN}/frame.jpg", headers=hdr)
    assert json.loads(seen_path.read_text())["feeds"]["oma"]["time"] == int(clock.t)
    assert TOKEN not in seen_path.read_text()


def test_frame_imports_only_stdlib_and_aiohttp():
    tree = ast.parse(Path(frame_mod.__file__).read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "frame.py must not import other kublet_hub modules"
            roots.add(node.module.split(".")[0])
    assert roots - set(sys.stdlib_module_names) - {"__future__"} == {"aiohttp"}


async def test_numbered_slides_wrap_and_report_count(client):
    seen = []
    for n in (0, 1, 2, 3, 7):
        r = await client.get(f"/f/{TOKEN}/slide/{n}.jpg")
        assert r.status == 200 and r.headers["X-Slides"] == "3"
        assert r.headers["X-Slide"] == str(n % 3)
        seen.append(await r.read())
    assert seen[0] != seen[1] != seen[2] and seen[3] == seen[0] and seen[4] == seen[1]
    etag = (await client.get(f"/f/{TOKEN}/slide/1.jpg")).headers["ETag"]
    r = await client.get(f"/f/{TOKEN}/slide/1.jpg", headers={"If-None-Match": etag})
    assert r.status == 304 and r.headers["X-Slides"] == "3"
    # a cube too old to fill in {n} gets the time-based slide, like frame.jpg
    old = await client.get(f"/f/{TOKEN}/slide/{{n}}.jpg")
    assert old.status == 200 and await old.read() == await (await client.get(f"/f/{TOKEN}/frame.jpg")).read()
    assert (await client.get(f"/f/{OTHER}/slide/0.jpg")).status == 404


def test_numbered_slides_stay_put_and_announce_show_now(tmp_path):
    fs = FrameServer(tmp_path, None, PUBLIC)
    index = {"slides": [{"id": IDS[0], "kind": "photo"}, {"id": IDS[1], "kind": "photo"},
                        {"id": IDS[2], "kind": "page", "show_now": True, "start": 1000}]}
    # a cube keeps slide n as slide n: no override, the message is first in the rotation
    assert [fs.pick_slide(index, 60, 1010, n=k) for k in range(3)] == [IDS[2], IDS[0], IDS[1]]
    assert fs.pick_slide(index, 60, 1010) == IDS[2]            # frame.jpg: shown at once
    seq, _ = fs.sequence(index, 60, 1010)
    assert fs.show_now(seq, 1010) == "0 1000"
    assert fs.show_now(seq, 1000 + 900) is None                # announced for 15 minutes only


def test_upgrade_feeds_switches_old_frame_url(tmp_path):
    from kublet_hub.family import OLD_FRAME_URL, SLIDESHOW_URL, FamilyDir

    fam = FamilyDir(tmp_path)
    fam.save_feeds({"oma": {"settingsRev": 3, "settings": {"screens": [
        {"type": "image", "url": OLD_FRAME_URL, "every": 60}, {"type": "image", "url": "{feed}/other.jpg"}]}},
        "new": {"settingsRev": 1, "settings": {"screens": [{"type": "image", "url": SLIDESHOW_URL}]}}})
    assert fam.upgrade_feeds() == ["oma"]
    feeds = fam.feeds()
    assert feeds["oma"]["settingsRev"] == 4
    assert [s["url"] for s in feeds["oma"]["settings"]["screens"]] == [SLIDESHOW_URL, "{feed}/other.jpg"]
    assert feeds["new"]["settingsRev"] == 1
    assert fam.upgrade_feeds() == []


async def test_slides_json_lists_etags_matching_the_slides(client):
    r = await client.get(f"/f/{TOKEN}/slides.json")
    assert r.status == 200
    doc = await r.json()
    assert doc["n"] == 3 and doc["showNow"] is None
    for n in range(3):
        slide = await client.get(f"/f/{TOKEN}/slide/{n}.jpg")
        assert slide.headers["ETag"] == doc["etags"][n]
    again = await client.get(f"/f/{TOKEN}/slides.json", headers={"If-None-Match": r.headers["ETag"]})
    assert again.status == 304
    assert (await client.get(f"/f/{OTHER}/slides.json")).status == 404


def test_family_slides_fit_the_cube_cache():
    import io
    import random

    from PIL import Image

    from kublet_hub.images import render_jpeg
    from kublet_hub.publisher import SLIDE_MAX_BYTES

    rnd = random.Random(1)
    noisy = Image.new("RGB", (800, 600))
    noisy.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(800 * 600)])
    buf = io.BytesIO()
    noisy.save(buf, "PNG")
    assert len(render_jpeg(buf.getvalue(), "cover", max_bytes=SLIDE_MAX_BYTES)) <= SLIDE_MAX_BYTES
