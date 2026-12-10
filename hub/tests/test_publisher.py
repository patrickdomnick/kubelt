"""The photo publisher: photos + messages -> 240x240 baseline slides and index.json."""

from __future__ import annotations

import io
import json
import os
import random
from pathlib import Path

import pytest
from PIL import Image

from kublet_hub import family as family_mod
from kublet_hub.family import FamilyDir
from kublet_hub.images import MAX_BYTES
from kublet_hub.publisher import Publisher, render_page

NOW = 1_800_000_000.0


class Clock:
    def __init__(self, t: float = NOW):
        self.t = t

    def __call__(self) -> float:
        return self.t


def noise(w: int, h: int, mode: str = "RGB", seed: int = 1) -> Image.Image:
    """Photo-like worst case for JPEG size: random pixels."""
    rnd = random.Random(seed)
    return Image.frombytes(mode, (w, h), rnd.randbytes(w * h * len(mode)))


def two_tone(w: int, h: int, first, second, vertical: bool) -> Image.Image:
    img = Image.new("RGB", (w, h), second)
    img.paste(first, (0, 0, w // 2, h) if vertical else (0, 0, w, h // 2))
    return img


def save(img: Image.Image, fmt: str, **kw) -> bytes:
    buf = io.BytesIO()
    img.save(buf, fmt, **kw)
    return buf.getvalue()


def assert_cube_jpeg(data: bytes) -> Image.Image:
    assert len(data) <= MAX_BYTES
    assert b"\xff\xc0" in data and b"\xff\xc2" not in data  # SOF0 baseline, not progressive
    img = Image.open(io.BytesIO(data))
    assert img.format == "JPEG" and img.size == (240, 240) and img.mode == "RGB"
    assert not img.info.get("progressive")
    return img


@pytest.fixture
def fam(tmp_path: Path) -> FamilyDir:
    f = FamilyDir(tmp_path / "kube-family")
    f.create_feed("oma", slide_seconds=60)
    return f


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def pub(fam, clock) -> Publisher:
    return Publisher(fam.root, clock=clock)


def index(fam: FamilyDir, name: str = "oma") -> dict:
    return json.loads((fam.feed_out(name) / "index.json").read_text(encoding="utf-8"))


def slide(fam: FamilyDir, slide_id: str, name: str = "oma") -> bytes:
    return (fam.feed_out(name) / "slides" / f"{slide_id}.jpg").read_bytes()


def add_photo(fam: FamilyDir, fname: str, data: bytes, name: str = "oma") -> Path:
    p = fam.feed_photos(name) / fname
    p.write_bytes(data)
    return p


def test_png_portrait_heic_become_cube_jpegs(fam, pub):
    add_photo(fam, "a-alpha.png", save(noise(1600, 1200, "RGBA", 2), "PNG"))
    add_photo(fam, "b-big.jpg", save(noise(1200, 900, "RGB", 3), "JPEG", quality=95))
    add_photo(fam, "c-plain.webp", save(two_tone(800, 600, (200, 0, 0), (0, 0, 200), True), "WEBP"))
    import pillow_heif  # noqa: F401 - registered by the publisher
    add_photo(fam, "d-phone.heic", save(two_tone(640, 480, (0, 160, 0), (240, 240, 240), False), "HEIF"))
    assert pub.publish_all() == {"oma": True}
    slides = index(fam)["slides"]
    assert [s["kind"] for s in slides] == ["photo"] * 4
    for s in slides:
        assert_cube_jpeg(slide(fam, s["id"]))


def test_exif_orientation(fam, pub):
    # stored landscape: left half red, right half blue; EXIF 6 = shown rotated 90 deg clockwise,
    # so on screen it is portrait with red on top
    img = two_tone(600, 300, (255, 0, 0), (0, 0, 255), vertical=True)
    exif = Image.Exif()
    exif[0x0112] = 6
    add_photo(fam, "portrait.jpg", save(img, "JPEG", quality=95, exif=exif.tobytes()))
    pub.publish_all()
    out = assert_cube_jpeg(slide(fam, index(fam)["slides"][0]["id"]))
    top_right, bottom_left = out.getpixel((230, 10)), out.getpixel((10, 230))
    assert top_right[0] > 200 and top_right[2] < 60      # red on top across the full width
    assert bottom_left[2] > 200 and bottom_left[0] < 60  # blue at the bottom


def test_overlay_banner_on_every_photo(fam, pub, clock):
    for i in range(3):
        add_photo(fam, f"p{i}.png", save(Image.new("RGB", (400, 300), (250, 250, 250)), "PNG"))
    pub.publish_all()
    plain = [s["id"] for s in index(fam)["slides"]]
    fam.add_message({"text": "Happy birthday, Oma! We love you and miss you very much", "style": "overlay"},
                    now=clock.t)
    assert pub.publish_all() == {"oma": True}
    slides = index(fam)["slides"]
    assert len(slides) == 3 and all(s["kind"] == "photo" for s in slides)
    assert not set(plain) & {s["id"] for s in slides}
    for s in slides:
        img = assert_cube_jpeg(slide(fam, s["id"]))
        assert sum(img.getpixel((120, 4))) > 700           # top: the photo, untouched
        assert sum(img.getpixel((3, 236))) < 450            # bottom: dark translucent banner
    # old plain slides were pruned
    for sid in plain:
        assert not (fam.feed_out("oma") / "slides" / f"{sid}.jpg").exists()


def test_page_messages_every_n_and_show_now_first(fam, pub, clock):
    for i in range(5):
        add_photo(fam, f"p{i}.png", save(Image.new("RGB", (300, 300), (i * 40, 90, 90)), "PNG"))
    fam.add_message({"text": "Card every two", "style": "page", "every": 2}, now=clock.t)
    fam.add_message({"text": "Look at this now", "style": "page", "show_now": True, "author": "Pat"},
                    now=clock.t + 1)
    pub.publish_all()
    slides = index(fam)["slides"]
    kinds = [(s["kind"], s.get("show_now", False)) for s in slides]
    assert kinds == [("page", True), ("photo", False), ("photo", False), ("page", False),
                     ("photo", False), ("photo", False), ("page", False), ("photo", False)]
    assert slides[0]["start"] == clock.t + 1
    assert slides[3]["id"] == slides[6]["id"]
    for s in slides:
        assert_cube_jpeg(slide(fam, s["id"]))


def test_expiry_and_prune(fam, pub, clock):
    add_photo(fam, "p.png", save(Image.new("RGB", (300, 300), (10, 10, 10)), "PNG"))
    fam.add_message({"text": "banner", "style": "overlay", "until": clock.t + 120}, now=clock.t)
    fam.add_message({"text": "card", "style": "page", "until": clock.t + 120, "every": 1}, now=clock.t)
    fam.add_message({"text": "later", "style": "page", "from": clock.t + 3600}, now=clock.t)
    pub.publish_all()
    first = index(fam)["slides"]
    assert [s["kind"] for s in first] == ["photo", "page"]
    assert first[1]["until"] == clock.t + 120  # the frame enforces it to the second
    clock.t += 121
    assert pub.publish_all() == {"oma": True}
    after = index(fam)["slides"]
    assert [s["kind"] for s in after] == ["photo"] and after[0]["id"] != first[0]["id"]
    files = {p.stem for p in (fam.feed_out("oma") / "slides").glob("*.jpg")}
    assert files == {after[0]["id"]}
    clock.t += 3600
    pub.publish_all()
    assert [s["kind"] for s in index(fam)["slides"]] == ["photo", "page"]


def test_expire_message_now(fam, pub, clock):
    msg = fam.add_message({"text": "oops", "style": "page", "every": 1}, now=clock.t)
    pub.publish_all()
    assert len(index(fam)["slides"]) == 2  # placeholder + page
    assert fam.expire_message(msg["id"], now=clock.t)
    pub.publish_all()
    assert [s["kind"] for s in index(fam)["slides"]] == ["placeholder"]


def test_republish_only_on_change_and_atomically(fam, pub, clock, monkeypatch):
    p = add_photo(fam, "p.png", save(Image.new("RGB", (300, 300), (10, 200, 10)), "PNG"))
    replaced: list[str] = []
    real_replace = os.replace

    def spy(src, dst):
        replaced.append(Path(dst).name)
        assert Path(src).name.startswith(".tmp-") and Path(src).parent == Path(dst).parent
        return real_replace(src, dst)

    monkeypatch.setattr(family_mod.os, "replace", spy)
    assert pub.publish_all() == {"oma": True}
    assert replaced[-1] == "index.json" and replaced[0].endswith(".jpg")  # slides before the index
    stamp = (fam.feed_out("oma") / "index.json").stat().st_mtime_ns
    replaced.clear()
    clock.t += 60
    assert pub.publish_all() == {"oma": False}  # nothing changed: nothing written
    assert replaced == []
    assert (fam.feed_out("oma") / "index.json").stat().st_mtime_ns == stamp
    old_id = index(fam)["slides"][0]["id"]
    p.write_bytes(save(Image.new("RGB", (300, 300), (200, 10, 10)), "PNG"))
    os.utime(p, ns=(p.stat().st_atime_ns, p.stat().st_mtime_ns + 10**9))
    assert pub.publish_all() == {"oma": True}
    assert index(fam)["slides"][0]["id"] != old_id
    leftovers = [f.name for f in fam.feed_out("oma").rglob(".tmp-*")]
    assert leftovers == []


def test_deleted_photo_is_pruned_and_bad_photo_skipped(fam, pub):
    a = add_photo(fam, "a.png", save(Image.new("RGB", (300, 300), (1, 2, 3)), "PNG"))
    add_photo(fam, "b.png", save(Image.new("RGB", (300, 300), (3, 2, 1)), "PNG"))
    add_photo(fam, "broken.jpg", b"not a jpeg at all")
    add_photo(fam, "notes.txt", b"ignored")
    pub.publish_all()
    ids = [s["id"] for s in index(fam)["slides"]]
    assert len(ids) == 2
    a.unlink()
    pub.publish_all()
    assert [s["id"] for s in index(fam)["slides"]] == ids[1:]
    assert not (fam.feed_out("oma") / "slides" / f"{ids[0]}.jpg").exists()


def test_message_for_other_feed_not_shown(fam, pub, clock):
    fam.create_feed("opa")
    fam.add_message({"text": "only for opa", "style": "page", "feed": "opa"}, now=clock.t)
    pub.publish_all()
    assert [s["kind"] for s in index(fam, "oma")["slides"]] == ["placeholder"]
    assert [s["kind"] for s in index(fam, "opa")["slides"]] == ["placeholder", "page"]


def test_long_text_page_fits():
    text = "A very long message " * 14
    assert_cube_jpeg(render_page(text.strip(), "Somebody"))
    assert_cube_jpeg(render_page("Supercalifragilisticexpialidociousandthensome"))
