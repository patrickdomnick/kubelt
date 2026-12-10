"""USB serial flashing, NVS generation, and WiFi credential management."""

import csv
import io
import subprocess
import sys
from pathlib import Path

from kublet_dev.config import (
    BAUD,
    FLASH_FREQ,
    FLASH_MODE,
    NVS_BIN,
    NVS_CSV,
    NVS_PARTITION_SIZE,
    REPO_ROOT,
    load_env,
    save_env,
)


# USB-serial bridges seen on Kublets: Silicon Labs CP210x, with WCH CH340 as
# a fallback for clones and hand-wired boards.
USB_SERIAL_IDS = {(0x10C4, 0xEA60), (0x1A86, 0x7523), (0x1A86, 0x55D4)}


def detect_serial_port() -> str:
    """Auto-detect the Kublet's USB serial port (macOS, Linux and Windows)."""
    try:
        from serial.tools import list_ports

        matches = sorted(
            p.device
            for p in list_ports.comports()
            if (p.vid, p.pid) in USB_SERIAL_IDS
        )
        # macOS lists both tty.* and cu.*; cu.* is the one to open.
        cu = [m for m in matches if "/cu." in m]
        if cu or matches:
            return (cu or matches)[0]
    except ImportError:
        pass

    dev = Path("/dev")
    if dev.exists():
        for pattern in ["cu.usbserial-*", "cu.SLAB_USBtoUART*", "cu.wchusbserial*"]:
            ports = sorted(dev.glob(pattern))
            if ports:
                return str(ports[0])

    example = "COM5" if sys.platform == "win32" else "/dev/cu.usbserial-0001"
    print("Error: No USB serial port detected.")
    print("  Is the Kublet connected with a Mini-USB *data* cable?")
    if sys.platform == "win32":
        print("  Check Device Manager > Ports (COM & LPT) for 'Silicon Labs CP210x'.")
    print(f"  You can specify a port manually with: -p {example}")
    sys.exit(1)


def find_nvs_gen() -> str:
    """Locate nvs_partition_gen.py from the PlatformIO ESP-IDF package."""
    pio = Path.home() / ".platformio"
    direct = (
        pio
        / "packages"
        / "framework-espidf"
        / "components"
        / "nvs_flash"
        / "nvs_partition_generator"
        / "nvs_partition_gen.py"
    )
    if direct.exists():
        return str(direct)

    for path in pio.glob("**/nvs_partition_gen.py"):
        return str(path)

    print("Error: Could not find nvs_partition_gen.py.")
    print("  Make sure PlatformIO + ESP-IDF framework are installed.")
    sys.exit(1)


def get_wifi_credentials(env: dict[str, str] | None = None) -> tuple[str, str]:
    """Return (ssid, password) from env, prompting if missing."""
    if env is None:
        env = load_env()

    ssid = env.get("KUBLET_SSID", "").strip()
    pw = env.get("KUBLET_PW", "").strip()

    if ssid and pw:
        print(f"  WiFi SSID: {ssid}")
        print(f"  WiFi Pass: {'•' * len(pw)}")
        use = input("  Use these credentials? [Y/n] ").strip().lower()
        if use not in ("", "y", "yes"):
            ssid, pw = "", ""

    if not ssid:
        ssid = input("  WiFi SSID: ").strip()
        if not ssid:
            print("Error: SSID cannot be empty.")
            sys.exit(1)

    if not pw:
        pw = input("  WiFi Password: ").strip()
        if not pw:
            print("Error: password cannot be empty.")
            sys.exit(1)

    env["KUBLET_SSID"] = ssid
    env["KUBLET_PW"] = pw
    save_env(env)

    return ssid, pw


def generate_nvs(ssid: str, pw: str, app_config: dict[str, str] | None = None) -> Path:
    """Generate NVS partition binary with WiFi credentials and optional app config."""
    print("\n🔧 Generating NVS partition...")

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["key", "type", "encoding", "value"])
    writer.writerow(["core", "namespace", "", ""])
    writer.writerow(["ssid", "data", "string", ssid])
    writer.writerow(["pw", "data", "string", pw])

    if app_config:
        writer.writerow(["app", "namespace", "", ""])
        for key, value in app_config.items():
            writer.writerow([key, "data", "string", value])

    NVS_CSV.write_text(buf.getvalue())
    print(f"  ✓ Wrote {NVS_CSV.relative_to(REPO_ROOT)}")

    # Prefer the esp-idf-nvs-partition-gen package that tools/dev declares as a
    # dependency. Arduino-only PlatformIO installs have no framework-espidf,
    # so the script search below is just a fallback.
    try:
        import esp_idf_nvs_partition_gen  # noqa: F401

        nvs_cmd = [sys.executable, "-m", "esp_idf_nvs_partition_gen"]
    except ImportError:
        nvs_cmd = ["uv", "run", "python", find_nvs_gen()]

    result = subprocess.run(
        [
            *nvs_cmd,
            "generate",
            str(NVS_CSV),
            str(NVS_BIN),
            NVS_PARTITION_SIZE,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not NVS_BIN.exists():
        print("  ✗ Failed to generate NVS binary.")
        if result.stderr:
            print(f"  {result.stderr.strip()}")
        sys.exit(1)

    size = NVS_BIN.stat().st_size
    print(f"  ✓ Generated {NVS_BIN.relative_to(REPO_ROOT)} ({size} bytes)")
    return NVS_BIN


def cleanup_generated_files() -> None:
    """Remove generated files that contain secrets."""
    for path in (NVS_CSV, NVS_BIN):
        if path.exists():
            path.unlink()


def blank_region(port: str, offset: str, size: int, label: str) -> None:
    """Overwrite a flash region with 0xFF using write_flash (avoids erase_region security restrictions)."""
    import tempfile

    print(f"\n🗑  Clearing {label} ({offset}, {size} bytes)...")
    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as f:
        f.write(b"\xff" * size)
        tmp_path = Path(f.name)

    try:
        flash(port, [(offset, tmp_path)], label)
    finally:
        tmp_path.unlink(missing_ok=True)


FLASH_SIZE = 0x400000  # 4 MB
BACKUP_DIR = REPO_ROOT / "backups"


def backup_flash(port: str, name: str) -> Path:
    """Dump the entire flash chip to backups/<name>-<timestamp>.bin.

    The Kublet has flash encryption enabled, so the dump is ciphertext. It is
    still a complete restore point for the cube it came from: writing it back
    to the same chip (same eFuse key) gives the factory state again.
    """
    import re
    import time

    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-") or "kublet"
    BACKUP_DIR.mkdir(exist_ok=True)
    out = BACKUP_DIR / f"{safe}-{time.strftime('%Y%m%d-%H%M%S')}.bin"

    cmd = [
        sys.executable,
        "-m",
        "esptool",
        "-p",
        port,
        "-b",
        BAUD,
        "--chip",
        "esp32",
        "read_flash",
        "0x0",
        hex(FLASH_SIZE),
        str(out),
    ]
    result = subprocess.run(cmd, cwd=REPO_ROOT)
    if result.returncode != 0 or not out.exists() or out.stat().st_size != FLASH_SIZE:
        out.unlink(missing_ok=True)
        raise RuntimeError(f"read_flash failed (exit code {result.returncode})")
    return out


def flash(port: str, flash_items: list[tuple[str, Path]], label: str) -> None:
    """Flash one or more offset/file pairs using esptool.py."""
    print(f"\n⚡ Flashing {label} to {port}...")

    for offset, path in flash_items:
        if not path.exists():
            print(f"  ✗ Missing: {path}")
            sys.exit(1)
        size_kb = path.stat().st_size / 1024
        print(f"  {offset}: {path.name} ({size_kb:.1f} KB)")

    # Run esptool from the interpreter that runs this tool: tools/dev declares
    # it as a dependency, and `-m esptool` works on every OS (the console
    # script is esptool.py on Unix but esptool.py.exe on Windows).
    cmd = [
        sys.executable,
        "-m",
        "esptool",
        "-p",
        port,
        "-b",
        BAUD,
        "--before",
        "default_reset",
        "--after",
        "hard_reset",
        "--chip",
        "esp32",
        "write_flash",
        "--flash_mode",
        FLASH_MODE,
        "--flash_size",
        "detect",
        "--flash_freq",
        FLASH_FREQ,
    ]
    for offset, path in flash_items:
        cmd.extend([offset, str(path)])

    result = subprocess.run(cmd, cwd=REPO_ROOT)
    if result.returncode != 0:
        print(f"\n  ✗ Flash failed (exit code {result.returncode})")
        sys.exit(1)

    print(f"\n  ✓ {label} flashed successfully!")
