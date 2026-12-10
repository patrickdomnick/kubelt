"""Build firmware and upload over WiFi OTA."""

import hashlib
import http.client
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from kublet_dev.config import USER_SETUP_H, find_pio
from kublet_dev.network import check_ota_endpoint


def write_user_setup(app_dir: Path) -> None:
    """Write the TFT_eSPI User_Setup.h with correct Kublet pin config."""
    setup_path = app_dir / ".pio/libdeps/esp32dev/TFT_eSPI/User_Setup.h"
    if not setup_path.parent.exists():
        pio = find_pio()
        print("  Dependencies not installed. Running pio lib install...")
        subprocess.run([pio, "lib", "install"], cwd=app_dir, check=True)

    setup_path.write_text(USER_SETUP_H)
    print("  ✓ Wrote User_Setup.h (SPI @ 40 MHz)")


# OTA slot size of the stock partition table (app0/app1, 0x140000 each). The
# cubes cannot be USB-flashed, so an image that does not fit can never be
# installed, and the partition table must never change.
OTA_SLOT_BYTES = 0x140000
_MAX_SIZE_RE = re.compile(r"^\s*;\s*kublet-max-size\s*=\s*(\d+)", re.MULTILINE)
_VERSION_RE = re.compile(r'#define\s+\w+_VERSION\s+"([^"]+)"')


def max_firmware_size(app_dir: Path) -> int:
    """Size limit for an app's firmware.bin.

    An app can set a tighter limit than the OTA slot with a comment in its
    platformio.ini, e.g. `; kublet-max-size = 1240000`, to keep headroom.
    """
    ini = app_dir / "platformio.ini"
    if ini.exists():
        m = _MAX_SIZE_RE.search(ini.read_text(encoding="utf-8"))
        if m:
            return min(int(m.group(1)), OTA_SLOT_BYTES)
    return OTA_SLOT_BYTES


def check_firmware_size(app_dir: Path, firmware: Path) -> None:
    """Print the size and headroom; exit if the image is over the limit."""
    size = firmware.stat().st_size
    limit = max_firmware_size(app_dir)
    headroom = limit - size
    if headroom < 0:
        print(f"  ✗ Firmware is {size:,} bytes, {-headroom:,} over the {limit:,}-byte limit.")
        print("    Make it smaller first: an image that does not fit cannot be sent over WiFi.")
        sys.exit(1)
    print(f"  ✓ Size {size:,} bytes, {headroom // 1024} KB under the {limit:,}-byte limit")


def app_version(app_dir: Path) -> str | None:
    """The version an app declares as `#define <NAME>_VERSION "x.y.z"`."""
    for header in sorted((app_dir / "src").glob("*.h")):
        m = _VERSION_RE.search(header.read_text(encoding="utf-8", errors="replace"))
        if m:
            return m.group(1)
    return None


def device_version(ip: str, timeout: int = 5) -> str | None:
    """Version a kubelt cube reports in /api/status, if any."""
    try:
        with urllib.request.urlopen(f"http://{ip}/api/status", timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
    except (urllib.error.URLError, OSError, ValueError):
        return None
    version = data.get("version") if isinstance(data, dict) else None
    return str(version) if version else None


def wait_for_version(ip: str, expected: str, timeout: float = 45) -> str | None:
    """Poll /api/status until the cube reports `expected`; return the last version seen."""
    deadline = time.monotonic() + timeout
    seen = None
    while time.monotonic() < deadline:
        seen = device_version(ip) or seen
        if seen == expected:
            return seen
        time.sleep(3)
    return seen


def build_firmware(app_dir: Path) -> Path:
    """Compile firmware, check it fits, and return the path to the .bin file."""
    pio = find_pio()
    app_name = app_dir.name
    print(f"Building '{app_name}'...")

    write_user_setup(app_dir)

    print("  Compiling...")
    result = subprocess.run([pio, "run"], cwd=app_dir)
    firmware = app_dir / ".pio/build/esp32dev/firmware.bin"
    if result.returncode != 0 or not firmware.exists():
        print("  ✗ Build failed")
        sys.exit(1)

    print("  ✓ Build succeeded")
    check_firmware_size(app_dir, firmware)
    return firmware


def _verify_reboot(ip: str) -> None:
    """Check that the device rebooted and came back online after OTA."""
    print("  ⏳ Verifying reboot...", end="", flush=True)
    time.sleep(5)
    for _ in range(5):
        if check_ota_endpoint(ip):
            print(f"\r  ✓ Device back online{' ':30}")
            return
        time.sleep(3)
    print(f"\r  ⚠ Device not responding — may need power cycle{' ':10}")


def _print_progress(sent: int, total: int) -> None:
    """Print an inline progress bar."""
    pct = sent * 100 // total
    bar_len = 30
    filled = bar_len * sent // total
    bar = "█" * filled + "░" * (bar_len - filled)
    print(f"\r  {bar} {pct:3d}% ({sent // 1024}/{total // 1024} KB)", end="", flush=True)


def ota_send(ip: str, firmware: Path, app_name: str) -> None:
    """Upload firmware to device over WiFi OTA with progress bar."""
    size_kb = firmware.stat().st_size / 1024
    print(f"📡 Sending '{app_name}' ({size_kb:.0f} KB) to {ip}...")

    boundary = "----KubletOTA"
    firmware_data = firmware.read_bytes()

    # Compute MD5 hash for firmware integrity verification
    md5_hash = hashlib.md5(firmware_data).hexdigest()
    print(f"  🔒 Firmware MD5: {md5_hash}")

    header_part = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="filedata"; filename="firmware.bin"\r\n'
        f"Content-Type: application/octet-stream\r\n"
        f"\r\n"
    ).encode()
    footer_part = f"\r\n--{boundary}--\r\n".encode()

    content_length = len(header_part) + len(firmware_data) + len(footer_part)

    try:
        conn = http.client.HTTPConnection(ip, timeout=60)
        conn.putrequest("POST", "/update")
        conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        conn.putheader("Content-Length", str(content_length))
        conn.putheader("X-Firmware-MD5", md5_hash)
        conn.endheaders()

        # Send multipart header
        conn.send(header_part)

        # Send firmware in chunks with progress
        chunk_size = 8192
        total = len(firmware_data)
        sent = 0
        while sent < total:
            end = min(sent + chunk_size, total)
            conn.send(firmware_data[sent:end])
            sent = end
            _print_progress(sent, total)

        # Send multipart footer
        conn.send(footer_part)
        print()  # newline after progress bar

        # Short timeout for response — device usually reboots before replying
        print("  ⏳ Waiting for device to flash...", end="", flush=True)
        conn.sock.settimeout(10)
        try:
            resp = conn.getresponse()
            resp.read()
            print(f"\r  ✅ '{app_name}' deployed to {ip}{'':30}")
        except (TimeoutError, ConnectionResetError, OSError):
            print(f"\r  ✅ '{app_name}' deployed to {ip} (device rebooting){'':10}")
        finally:
            conn.close()

    except (TimeoutError, ConnectionResetError, OSError) as e:
        print()
        print(f"  ✗ Upload failed: {e}")
        sys.exit(1)

    _verify_reboot(ip)
