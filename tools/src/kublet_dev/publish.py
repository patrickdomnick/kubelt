"""Publish a firmware build to a managed-cube feed channel.

Managed cubes (kubelt 0.3.0+, setting "managed") read
<feed>/manifest.json from the hub's frame instance and install the firmware
named there. The frame serves what this module writes into the shared folder:

    <kube-family>/published/firmware/<channel>/manifest.json
    <kube-family>/published/firmware/<channel>/kubelt-<version>.bin

manifest.json: {"version", "size", "sha256", "file"}. The .bin is written
before the manifest, and both are replaced atomically, so the frame never
points a cube at a missing or half-copied file.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from pathlib import Path

CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


def firmware_dir(root: Path, channel: str) -> Path:
    if not CHANNEL_RE.match(channel):
        raise ValueError(f"bad channel name '{channel}': use a-z, 0-9 and -")
    return root / "published" / "firmware" / channel


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def publish(firmware: Path, root: Path, channel: str, app: str, version: str) -> dict:
    """Copy firmware into the channel and point its manifest at it.

    Returns the manifest. Older builds in the channel are
    removed once the manifest no longer names them (one build per channel).
    """
    if not re.match(r"^[0-9A-Za-z.+-]{1,32}$", version):
        raise ValueError(f"bad version '{version}'")
    data = firmware.read_bytes()
    if not data or data[0] != 0xE9:
        raise ValueError(f"{firmware} is not an ESP32 app image")
    out = firmware_dir(root, channel)
    out.mkdir(parents=True, exist_ok=True)

    name = f"{app}-{version}.bin"
    _atomic_write(out / name, data)
    manifest = {
        "version": version,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "file": name,
    }
    _atomic_write(out / "manifest.json", (json.dumps(manifest, indent=2) + "\n").encode())

    for old in out.glob("*.bin"):
        if old.name != name:
            old.unlink(missing_ok=True)
    return manifest


def read_manifest(root: Path, channel: str) -> dict | None:
    path = firmware_dir(root, channel) / "manifest.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def copy_channel(root: Path, src: str, dst: str) -> dict:
    """Promote: make channel dst serve exactly what src serves."""
    manifest = read_manifest(root, src)
    if not manifest:
        raise ValueError(f"channel '{src}' has nothing published")
    src_dir = firmware_dir(root, src)
    out = firmware_dir(root, dst)
    out.mkdir(parents=True, exist_ok=True)
    name = manifest["file"]
    tmp = out / f".{name}.tmp"
    shutil.copyfile(src_dir / name, tmp)
    os.replace(tmp, out / name)
    _atomic_write(out / "manifest.json", (json.dumps(manifest, indent=2) + "\n").encode())
    for old in out.glob("*.bin"):
        if old.name != name:
            old.unlink(missing_ok=True)
    return manifest
