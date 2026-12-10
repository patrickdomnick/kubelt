"""CLI entry point — argparse setup and command dispatch."""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from kublet_dev.build import (
    app_version,
    build_firmware,
    check_firmware_size,
    ota_send,
    wait_for_version,
)
from kublet_dev.config import (
    APPS_DIR,
    DEV_FIRMWARE,
    DEV_PARTITIONS,
    FACTORY_BOOTLOADER,
    FACTORY_FIRMWARE,
    FACTORY_PARTITIONS,
    GIF_LIBRARY,
    NVS_BIN,
    REPO_ROOT,
    find_pio,
    get_local_ip,
    load_env,
    resolve_app_dir,
)
from kublet_dev.devices import load_devices, resolve_device_ip, save_device
from kublet_dev.flash import (
    backup_flash,
    blank_region,
    cleanup_generated_files,
    detect_serial_port,
    flash,
    generate_nvs,
    get_wifi_credentials,
)
from kublet_dev.publish import copy_channel, publish, read_manifest
from kublet_dev.network import (
    read_config,
    read_settings,
    send_config,
    send_gif,
    wait_for_device,
    write_settings,
)


# ===========================================================================
# Commands
# ===========================================================================


def cmd_build(args: argparse.Namespace) -> None:
    """Build/compile the firmware."""
    app_dir = resolve_app_dir(getattr(args, "app", None))
    build_firmware(app_dir)


def cmd_init(args: argparse.Namespace) -> None:
    """Flash dev firmware (or factory) with WiFi credentials."""
    print("╔══════════════════════════════════════╗")
    print("║       Kublet Dev Init                ║")
    print("╚══════════════════════════════════════╝")

    # 0. Device name
    device_name = args.name
    if not device_name and not args.factory:
        device_name = input("\n  Device name: ").strip()
        if not device_name:
            print("Error: device name cannot be empty.")
            sys.exit(1)

    # 1. WiFi credentials
    print("\n📶 WiFi Credentials")
    env = load_env()
    ssid, pw = get_wifi_credentials(env)

    # 2. Detect local IP for app server URL
    app_config: dict[str, str] = {}
    local_ip = get_local_ip()
    if local_ip:
        server_url = f"http://{local_ip}:8198"
        print(f"\n🖥  Server URL: {server_url}")
        app_config["server_url"] = server_url
    else:
        print("\n  ⚠ Could not detect local IP — server_url not set in NVS")
    if device_name:
        # The kubelt app uses this as its mDNS name: kublet-<name>.local
        app_config["device_name"] = device_name

    # 3. Generate NVS
    generate_nvs(ssid, pw, app_config=app_config if app_config else None)

    try:
        # 4. Detect serial port
        port = args.port or detect_serial_port()
        print(f"\n🔌 Serial port: {port}")

        # 5. Flash
        if args.factory:
            flash(
                port,
                [
                    ("0x1000", FACTORY_BOOTLOADER),
                    ("0x8000", FACTORY_PARTITIONS),
                    ("0x9000", NVS_BIN),
                    ("0x10000", FACTORY_FIRMWARE),
                ],
                "factory firmware (full restore)",
            )
            print("\n✅ Factory firmware restored.")
            print("  Note: Factory firmware does not have WiFi OTA.")
            print(
                "  Run `./tools/dev init --name <name>` to enable wireless app deployment."
            )
            return

        blank_region(port, "0xE000", 0x2000, "OTA data")
        flash(
            port,
            [
                ("0x8000", DEV_PARTITIONS),
                ("0x9000", NVS_BIN),
                ("0x10000", DEV_FIRMWARE),
            ],
            "dev firmware + WiFi credentials",
        )

        # 6. Verify and register device
        if not args.no_wait:
            ip = wait_for_device(port)
            if ip:
                save_device(device_name, ip)
                print("\n🎉 Ready! Deploy apps with:")
                print(f"    ./tools/dev deploy <app> {device_name}")
    finally:
        cleanup_generated_files()


def cmd_backup(args: argparse.Namespace) -> None:
    """Read the whole flash chip into backups/<name>-<timestamp>.bin."""
    name = args.name or input("  Backup label (e.g. cube1): ").strip() or "kublet"
    port = args.port or detect_serial_port()
    print(f"💾 Backing up {name} from {port}")
    try:
        path = backup_flash(port, name)
    except RuntimeError as e:
        print(f"  ✗ {e}")
        sys.exit(1)
    print(f"\n  ✓ Saved {path.relative_to(REPO_ROOT)} ({path.stat().st_size // 1024} KB)")
    print("  Flash encryption is on, so this dump only restores onto this same cube:")
    print(f"    uvx esptool -p {port} -b 460800 write-flash 0x0 backups/{path.name}")


def _device_ip(ref: str, devices: dict[str, str]) -> str:
    """A registered device name, or a literal IP address / hostname."""
    if ref in devices and ref != "_default":
        return devices[ref]
    if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", ref) or ref.endswith(".local"):
        return ref
    known = ", ".join(n for n in sorted(devices) if n != "_default") or "none"
    print(f"Error: unknown device '{ref}' (registered: {known})")
    sys.exit(1)


def cmd_sync(args: argparse.Namespace) -> None:
    """Copy kubelt settings from one cube (or a JSON file) to others.

    Everything is copied except the name, so every cube keeps its own
    kublet-<name>.local hostname.
    """
    devices = load_devices()

    source_path = Path(args.source)
    if args.source.endswith(".json") and source_path.exists():
        source = json.loads(source_path.read_text(encoding="utf-8"))
        source_ip = None
        print(f"📄 Settings from {source_path}")
    else:
        source_ip = _device_ip(args.source, devices)
        source = read_settings(source_ip)
        if source is None:
            print(f"Error: no kubelt settings at http://{source_ip}/api/settings")
            print("  Is the cube on, and does it run the kubelt app?")
            sys.exit(1)
        print(f"📥 Settings from {args.source} ({source_ip})")

    screens = source.get("screens", [])
    print(f"  {len(screens)} screen(s), rotate {source.get('rotate')} s, "
          f"brightness {source.get('brightness')}")
    for i, sc in enumerate(screens, 1):
        print(f"    {i}. {sc.get('title') or '(untitled)'}  {sc.get('url', '')}")

    if args.save:
        out = Path(args.save)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(source, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"  ✓ Saved to {out}")

    if args.targets:
        targets = list(args.targets)
    else:
        targets = [
            n for n in sorted(devices)
            if n != "_default" and devices[n] != source_ip
        ]
    if not targets:
        if not args.save:
            print("\nNo target cubes. Name them, or register more with init.")
        return

    failed = 0
    print()
    for ref in targets:
        ip = _device_ip(ref, devices)
        if ip == source_ip:
            continue
        current = read_settings(ip)
        if current is None:
            print(f"  ✗ {ref} ({ip}): not reachable or not running kubelt, skipped")
            failed += 1
            continue

        wanted = dict(source)
        wanted["name"] = current.get("name") or ref
        if current == wanted:
            print(f"  = {ref} ({ip}): already in sync")
            continue
        if args.dry_run:
            print(f"  ~ {ref} ({ip}): would update '{wanted['name']}'")
            continue

        ok, detail = write_settings(ip, wanted)
        if ok:
            print(f"  ✓ {ref} ({ip}): {detail}")
        else:
            print(f"  ✗ {ref} ({ip}): {detail}")
            failed += 1

    if failed:
        sys.exit(1)


def cmd_logs(args: argparse.Namespace) -> None:
    """Stream serial logs from the Kublet via USB."""
    port = args.port or detect_serial_port()
    pio = find_pio()

    cwd = None
    if args.app:
        app_dir = APPS_DIR / args.app
        if not app_dir.is_dir() or not (app_dir / "platformio.ini").exists():
            print(
                f"Error: App '{args.app}' not found at {app_dir.relative_to(REPO_ROOT)}/"
            )
            available = sorted(
                p.name
                for p in APPS_DIR.iterdir()
                if p.is_dir() and (p / "platformio.ini").exists()
            )
            if available:
                print(f"  Available apps: {', '.join(available)}")
            sys.exit(1)
        cwd = app_dir

    baud = "460800"
    label = f" (app: {args.app})" if args.app else ""
    print(f"📡 Streaming logs from {port}{label}  — press Ctrl+C to stop\n")

    try:
        subprocess.run(
            [pio, "device", "monitor", "--port", port, "--baud", baud],
            cwd=cwd,
        )
    except KeyboardInterrupt:
        print("\n\n🛑 Log stream stopped.")


def cmd_devices(_args: argparse.Namespace) -> None:
    """List all registered Kublet devices."""
    devices = load_devices()
    default = devices.get("_default", "")
    names = sorted(n for n in devices if n != "_default")

    if not names:
        print("No devices registered.")
        print("  Run './tools/dev init --name <name>' to register a device.")
        return

    for name in names:
        suffix = "  (default)" if name == default else ""
        print(f"  {name:<16} {devices[name]}{suffix}")


def cmd_deploy(args: argparse.Namespace) -> None:
    """Build and send an app to the Kublet over WiFi OTA."""
    app_dir = resolve_app_dir(args.app)
    app_name = app_dir.name

    device = getattr(args, "device", None)
    deploy_all = getattr(args, "all", False)
    if deploy_all and (device or args.ip):
        print("Error: --all deploys to every registered cube; drop the device name / --ip.")
        sys.exit(2)

    if deploy_all:
        devices = load_devices()
        targets = [(n, devices[n]) for n in sorted(devices) if n != "_default"]
        if not targets:
            print("Error: no cubes registered. Run './tools/dev devices' to check.")
            sys.exit(1)
        print(f"🚀 Deploying '{app_name}' to {len(targets)} cube(s): "
              + ", ".join(n for n, _ in targets))
    else:
        ip = resolve_device_ip(device, args.ip)
        targets = [(device or ip, ip)]
        print(f"🚀 Deploying '{app_name}' to {ip}")

    # Run app-specific setup if present (e.g. OAuth flows, code generation)
    setup_script = app_dir / "setup.py"
    if setup_script.exists() and not args.skip_build:
        print(f"\n⚙  Running setup for {app_name}...")
        result = subprocess.run([sys.executable, str(setup_script)], cwd=app_dir)
        if result.returncode != 0:
            print("  ✗ Setup failed.")
            sys.exit(1)

    firmware_bin = app_dir / ".pio" / "build" / "esp32dev" / "firmware.bin"

    if not args.skip_build:
        print()
        firmware_bin = build_firmware(app_dir)
    elif firmware_bin.exists():
        check_firmware_size(app_dir, firmware_bin)

    if not firmware_bin.exists():
        print("  ✗ No firmware found. Run without --skip-build first.")
        sys.exit(1)

    expected = app_version(app_dir)
    done: list[str] = []
    for name, ip in targets:
        print()
        if len(targets) > 1:
            print(f"── {name} ({ip}) ──")
        ok, detail = _deploy_one(ip, firmware_bin, app_name, expected)
        print(f"  {'✓' if ok else '✗'} {detail}")
        if not ok:
            if len(targets) > 1:
                rest = [n for n, _ in targets if n != name and n not in done]
                print(f"\nStopped. Updated: {', '.join(done) or 'none'}. "
                      f"Not updated: {', '.join([name] + rest)}.")
            sys.exit(1)
        done.append(name)
    if len(targets) > 1:
        print(f"\n✅ All {len(done)} cubes run the new '{app_name}' build.")


def cmd_publish(args: argparse.Namespace) -> None:
    """Put a build where managed cubes pull it from (the hub's shared folder)."""
    folder = args.to or load_env().get("KUBE_FAMILY_DIR", "")
    if not folder:
        print("Error: no shared folder. Pass --to <path> or set KUBE_FAMILY_DIR in tools/.env "
              "(the kube-family share: a UNC path or a mapped drive).")
        sys.exit(2)
    root = Path(folder)
    if not root.is_dir():
        print(f"Error: {root} is not a folder (is the share mounted?)")
        sys.exit(1)

    if args.promote:
        try:
            m = copy_channel(root, args.promote, args.channel)
        except (ValueError, OSError) as e:
            print(f"  ✗ {e}")
            sys.exit(1)
        print(f"✅ Channel '{args.channel}' now serves v{m['version']} (from '{args.promote}').")
        return

    app_dir = resolve_app_dir(args.app)
    firmware_bin = app_dir / ".pio" / "build" / "esp32dev" / "firmware.bin"
    if not args.skip_build:
        firmware_bin = build_firmware(app_dir)
    elif firmware_bin.exists():
        check_firmware_size(app_dir, firmware_bin)
    if not firmware_bin.exists():
        print("  ✗ No firmware found. Run without --skip-build first.")
        sys.exit(1)
    version = app_version(app_dir)
    if not version:
        print(f"  ✗ {app_dir.name} declares no #define ..._VERSION; managed cubes need one.")
        sys.exit(1)

    before = read_manifest(root, args.channel)
    try:
        m = publish(firmware_bin, root, args.channel, app_dir.name, version)
    except (ValueError, OSError) as e:
        print(f"  ✗ {e}")
        sys.exit(1)
    was = f" (was v{before['version']})" if before and before.get("version") != version else ""
    print(f"✅ Channel '{args.channel}' now serves {app_dir.name} v{version}{was}: "
          f"{m['size']:,} bytes, sha256 {m['sha256'][:12]}…")
    print("   Cubes on this channel install it at their next feed check (boot, then every 6 h).")
    if before and before.get("version") == version and before.get("sha256") != m["sha256"]:
        print("   Note: same version as before but different bytes. Cubes already on "
              f"v{version} will not install it; bump the version.")


def _deploy_one(ip: str, firmware: Path, app_name: str,
                expected: str | None) -> tuple[bool, str]:
    """Send firmware to one cube, then confirm it came back with the new version.

    Returns (ok, message). A cube without /api/status (not kubelt) only gets
    the reboot check that ota_send does itself.
    """
    try:
        ota_send(ip, firmware, app_name)
    except SystemExit:
        return False, f"upload to {ip} failed"
    if not expected:
        return True, f"{ip} updated"
    seen = wait_for_version(ip, expected)
    if seen == expected:
        return True, f"{ip} runs v{seen}"
    if seen is None:
        return True, f"{ip} updated (it reports no version to check)"
    return False, f"{ip} still reports v{seen}, expected v{expected}"


def list_library() -> list[Path]:
    """Return the GIFs the library holds, sorted by name."""
    if not GIF_LIBRARY.exists():
        return []
    return sorted(GIF_LIBRARY.glob("*.gif"))


def resolve_gif(name: str) -> Path:
    """Find a GIF by library name or by path."""
    direct = Path(name).expanduser()
    if direct.is_file():
        return direct

    stem = name[:-4] if name.lower().endswith(".gif") else name
    candidate = GIF_LIBRARY / f"{stem}.gif"
    if candidate.is_file():
        return candidate

    print(f"Error: no gif named '{name}'.")
    available = list_library()
    if available:
        print(f"  In {GIF_LIBRARY}: {', '.join(p.stem for p in available)}")
    else:
        print(f"  {GIF_LIBRARY} is empty. Fill it with 'gifpack pack <file> <name>'.")
    sys.exit(1)


def cmd_gif(args: argparse.Namespace) -> None:
    """Play a GIF on the device for a few seconds, then let its app return."""
    # 'gif hello' names a gif, not a device — argparse cannot tell them apart
    if args.name is None and args.device is not None:
        if args.device not in load_devices():
            args.name = args.device
            args.device = None

    if not args.name:
        available = list_library()
        if not available:
            print(f"{GIF_LIBRARY} is empty. Fill it with 'gifpack pack <file> <name>'.")
            return
        print(f"{GIF_LIBRARY}:")
        for path in available:
            print(f"  {path.stem:<16} {path.stat().st_size / 1024:>6.0f} KB")
        return

    ip = resolve_device_ip(getattr(args, "device", None), args.ip)
    gif = resolve_gif(args.name)
    size_kb = gif.stat().st_size / 1024

    print(f"🎞  Sending '{gif.stem}' ({size_kb:.0f} KB) to {ip} for {args.seconds}s")
    if not send_gif(ip, gif, args.seconds):
        sys.exit(1)
    print("\n  ✓ Playing. The app returns when the time is up.")


def cmd_config(args: argparse.Namespace) -> None:
    """Read or write the device app config over WiFi."""
    device = getattr(args, "device", None)
    values_args = list(args.values)

    # 'config server_url=x' has no device name, so argparse puts the pair in device
    if device and "=" in device:
        values_args.insert(0, device)
        device = None

    ip = resolve_device_ip(device, args.ip)
    args.values = values_args

    if not args.values:
        current = read_config(ip)
        if current is None:
            print(f"Error: no config endpoint at http://{ip}/config")
            print("  The device runs firmware built before OTAServer 1.2.0.")
            print("  Deploy an app once to update it, then run this command again.")
            sys.exit(1)
        print(f"⚙  Config on {ip}:")
        for key, value in sorted(current.items()):
            print(f"  {key:<16} {value or '(empty)'}")
        return

    values: dict[str, str] = {}
    for item in args.values:
        if "=" not in item:
            print(f"Error: '{item}' is not in key=value form.")
            sys.exit(1)
        key, _, value = item.partition("=")
        key = key.strip()
        if not key:
            print(f"Error: '{item}' has an empty key.")
            sys.exit(1)
        values[key] = value.strip()

    if "server_url" in values and values["server_url"] == "auto":
        local_ip = get_local_ip()
        if not local_ip:
            print("Error: could not detect this machine's IP for 'auto'.")
            sys.exit(1)
        values["server_url"] = f"http://{local_ip}:8198"
        print(f"  Resolved server_url=auto to {values['server_url']}")

    print(f"⚙  Writing config to {ip}...")
    for key, value in values.items():
        print(f"  {key} = {value}")

    if not send_config(ip, values, restart=not args.no_restart):
        sys.exit(1)

    if args.no_restart:
        print("\n  ✓ Saved. The device applies the values after the next restart.")
    else:
        print("\n  ✓ Saved. The device is restarting.")


# ===========================================================================
# Main
# ===========================================================================


def main():
    parser = argparse.ArgumentParser(
        prog="dev",
        description="Kublet development tool — build, deploy, and manage your device.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
commands:
  build    Compile firmware for an app
  deploy   Build and send an app to a device over WiFi
  config   Read or write device app config over WiFi
  devices  List registered Kublet devices
  logs     Stream serial logs from the Kublet via USB
  init     Flash dev firmware + WiFi credentials via USB

examples:
  ./tools/dev init --name kitchen             # flash & register as "kitchen"
  ./tools/dev build stock                     # compile the stock app
  ./tools/dev deploy stock                    # deploy to default device
  ./tools/dev deploy stock kitchen            # deploy to "kitchen"
  ./tools/dev deploy stock --ip 192.168.1.50  # override with explicit IP
  ./tools/dev deploy kubelt --all             # update every registered cube
  ./tools/dev config kitchen                  # show config stored on "kitchen"
  ./tools/dev config kitchen server_url=auto  # point it at this machine
  ./tools/dev sync kitchen                    # copy kitchen's screens to all other cubes
  ./tools/dev sync kitchen --save cubes.json  # ...and keep a backup of them
  ./tools/dev devices                         # list registered devices
  ./tools/dev logs                            # stream logs (auto-detect port)
        """,
    )
    subparsers = parser.add_subparsers(dest="command", title="commands")

    # -- build --
    p_build = subparsers.add_parser(
        "build",
        help="Compile firmware (writes User_Setup.h with 40 MHz SPI)",
    )
    p_build.add_argument(
        "app",
        nargs="?",
        help="App name (default: current directory)",
    )

    # -- init --
    p_init = subparsers.add_parser(
        "init",
        help="Flash dev firmware + WiFi credentials via USB serial",
    )
    p_init.add_argument(
        "--name",
        help="Device name (e.g. kitchen, office). Prompted if omitted.",
    )
    p_init.add_argument(
        "-p",
        "--port",
        help="USB serial port (auto-detected if omitted)",
    )
    p_init.add_argument(
        "--factory",
        action="store_true",
        help="Flash factory firmware instead of dev firmware",
    )
    p_init.add_argument(
        "--no-wait",
        action="store_true",
        help="Skip post-flash connectivity checks",
    )

    # -- backup --
    p_backup = subparsers.add_parser(
        "backup",
        help="Dump the whole 4 MB flash over USB (do this before the first init)",
    )
    p_backup.add_argument(
        "--name",
        help="Label for the backup file (e.g. cube1). Prompted if omitted.",
    )
    p_backup.add_argument(
        "-p",
        "--port",
        help="USB serial port (auto-detected if omitted)",
    )

    # -- logs --
    p_logs = subparsers.add_parser(
        "logs",
        help="Stream serial logs from the Kublet via USB",
    )
    p_logs.add_argument(
        "app",
        nargs="?",
        help="App directory name (uses its platformio.ini settings)",
    )
    p_logs.add_argument(
        "-p",
        "--port",
        help="USB serial port (auto-detected if omitted)",
    )

    # -- devices --
    subparsers.add_parser(
        "devices",
        help="List all registered Kublet devices",
    )

    # -- deploy --
    p_deploy = subparsers.add_parser(
        "deploy",
        help="Build and send an app to the Kublet over WiFi OTA",
    )
    p_deploy.add_argument(
        "app",
        help="App directory name under apps/ (e.g. badgers, hello)",
    )
    p_deploy.add_argument(
        "device",
        nargs="?",
        help="Device name from registry (default: last initialized device)",
    )
    p_deploy.add_argument(
        "--ip",
        help="Override device IP directly (bypasses registry)",
    )
    p_deploy.add_argument(
        "--skip-build",
        action="store_true",
        help="Skip the build step and only send the existing firmware",
    )
    p_deploy.add_argument(
        "--all",
        action="store_true",
        help="Deploy to every registered cube, one after another; stop at the first failure",
    )

    # -- publish --
    p_publish = subparsers.add_parser(
        "publish",
        help="Publish a build for managed cubes to pull (hub shared folder)",
        description="Copy firmware.bin and a manifest into <kube-family>/published/firmware/"
                    "<channel>/. Managed cubes on that channel install it at their next check.",
        epilog="Examples:\n"
               "  tools/dev publish kubelt                               build, publish to 'test'\n"
               "  tools/dev publish kubelt --channel stable --from test  promote test to stable",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_publish.add_argument("app", nargs="?", default="kubelt", help="App to build (default kubelt)")
    p_publish.add_argument("--channel", default="test",
                           help="Channel to publish to (default 'test'; family cubes follow 'stable')")
    p_publish.add_argument("--from", dest="promote", metavar="CHANNEL",
                           help="Copy what another channel serves instead of building")
    p_publish.add_argument("--to", help="Shared folder root (default: KUBE_FAMILY_DIR in tools/.env)")
    p_publish.add_argument("--skip-build", action="store_true",
                           help="Publish the existing firmware.bin without building")

    # -- config --
    p_config = subparsers.add_parser(
        "config",
        help="Read or write device app config over WiFi (no USB needed)",
    )
    p_config.add_argument(
        "device",
        nargs="?",
        help="Device name from registry (default: last initialized device)",
    )
    p_config.add_argument(
        "values",
        nargs="*",
        help="key=value pairs to write. Omit to read the current config. "
        "Use server_url=auto to point the device at this machine.",
    )
    p_config.add_argument(
        "--ip",
        help="Override device IP directly (bypasses registry)",
    )
    p_config.add_argument(
        "--no-restart",
        action="store_true",
        help="Save the values but do not restart the device",
    )

    # -- sync --
    p_sync = subparsers.add_parser(
        "sync",
        help="Copy kubelt screens/settings from one cube to others (names are kept)",
    )
    p_sync.add_argument(
        "source",
        help="Device name, IP, or a .json file saved with --save",
    )
    p_sync.add_argument(
        "targets",
        nargs="*",
        help="Devices to update (default: every other registered device)",
    )
    p_sync.add_argument(
        "--save",
        metavar="FILE",
        help="Also write the source settings to a JSON file (a config backup)",
    )
    p_sync.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would change without writing",
    )

    # -- gif --
    p_gif = subparsers.add_parser(
        "gif",
        help="Play a GIF on the device for a few seconds",
    )
    p_gif.add_argument(
        "device",
        nargs="?",
        help="Device name from registry (default: last initialized device)",
    )
    p_gif.add_argument(
        "name",
        nargs="?",
        help="Library name or path to a .gif. Omit to list the library.",
    )
    p_gif.add_argument(
        "--seconds",
        type=int,
        default=12,
        help="How long to show it (default: 12)",
    )
    p_gif.add_argument(
        "--ip",
        help="Override device IP directly (bypasses registry)",
    )

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(1)

    commands = {
        "build": cmd_build,
        "init": cmd_init,
        "backup": cmd_backup,
        "logs": cmd_logs,
        "devices": cmd_devices,
        "deploy": cmd_deploy,
        "publish": cmd_publish,
        "config": cmd_config,
        "sync": cmd_sync,
        "gif": cmd_gif,
    }
    commands[args.command](args)
