# Kublet on Windows: reviving your cubes

This fork of [markusos/kublet-apps](https://github.com/markusos/kublet-apps) runs the dev tool on Windows and adds the [`kubelt`](apps/kubelt/README.md) app. `kubelt` is one firmware for all your cubes: a value and a chart from any JSON endpoint on your network, set up in the browser.

The upstream docs ([tools/KUBLET.md](tools/KUBLET.md), [tools/README.md](tools/README.md)) still apply. Only the commands differ: Windows ignores the `#!` line, so write `uv run --script tools/dev …` where they say `./tools/dev …`.

## One-time setup

1. **uv** (it also manages Python):
   ```powershell
   winget install astral-sh.uv
   ```
2. **PlatformIO Core**:
   ```powershell
   uv tool install platformio
   ```
   Open a new terminal afterwards so `pio` is on your PATH. The first build downloads the ESP32 toolchain, about 1 GB.
3. **A Mini-USB data cable.** The Kublet's port is the old trapezoid Mini-B connector. Many old Mini-B cables only carry power.
4. Plug in a cube. **Device Manager → Ports (COM & LPT)** should list *Silicon Labs CP210x USB to UART Bridge (COMx)*. If it doesn't, install the CP210x VCP driver from silabs.com.

## Per cube (USB once, WiFi after that)

Run these from the repo folder. The tool finds the COM port by itself; add `-p COM5` to pick one.

```powershell
uv run --script tools/dev backup --name office
```
Dumps the whole 4 MB flash to `backups\office-<time>.bin` in about 2 minutes. **Do this first.** The chip is encrypted, so the dump only restores onto this same cube, but it is a full return-to-factory point.

```powershell
uv run --script tools/dev init --name office
```
Asks for your WiFi once (saved in `tools\.env`, gitignored), then flashes the community dev firmware and the WiFi settings. It also stores the device name and your PC's IP. At the end it shows the cube's IP and registers it as `office`.

```powershell
uv run --script tools/dev deploy kubelt office
```
Builds the app and sends it over WiFi. From now on the USB cable is optional.

Repeat with other names (`kitchen`, `desk`, …) for each cube. Run `uv run --script tools/dev devices` to list them.

Then open `http://kublet-office.local/`. If `.local` names don't resolve, use the IP: a long press on the cube's button shows it.

## Test data from this PC

```powershell
uv run --script server/run
```
This starts the community server on port 8198. Windows Firewall asks once; allow it for *private* networks. A freshly flashed cube already has a **Demo metric** screen that points at it. Push your own values from any script:

```powershell
curl.exe "http://localhost:8198/api/metric/push?name=power&value=3.2&unit=kW"
```

Then add a screen with the URL `http://<pc-ip>:8198/api/metric?name=power`, value path `value` and history path `history`.

## Live data from your NAS: kublet-hub

For real values (GitHub, UniFi, Synology, Gmail, Outlook.com, Apple Home devices over Matter, and photos as 240×240 JPEGs), run the always-on hub in Docker on your NAS. Setup steps and the endpoint list are in [hub/README.md](hub/README.md). Open `http://<nas-ip>:8199/api/catalog` for ready-to-paste cube URLs: for example, a value screen with the URL `http://<nas-ip>:8199/m/gmail.unread`, value path `value` and history path `history`.

## Same screens on every cube

Set up the screens on one cube's page, then copy them to the others. Each cube keeps its own name and hostname:

```powershell
uv run --script tools/dev sync office
```
This updates every other registered cube. Name specific targets after the source (`sync office kitchen`), preview with `--dry-run`, or keep a copy with `--save backups\cubes.json`. The saved file can be the source later: `sync backups\cubes.json desk`. Offline cubes are skipped and reported.

## Updating later

Edit the code and run `deploy` again. No cable is needed, as long as the running firmware includes OTAServer (all apps here do).

## Recovery

| Problem | Fix |
|---|---|
| App crashes or boot-loops | `uv run --script tools/dev init --name <name>` over USB re-flashes the dev firmware, then deploy again |
| Back to the original Kublet firmware | `uvx esptool -p COM5 -b 460800 write-flash 0x0 backups\<that-cube>.bin` (that cube's own dump), or `tools/dev init --factory` (the shared factory image) |
| Cube shows "WiFi setup" | Join the `Kublet-XXXX` hotspot with a phone and enter your WiFi, or run `init` again over USB |
| `No USB serial port detected` | Use a data cable, check Device Manager for the COM port, pass `-p COMx` |
| Build fails with odd display output, or a black screen | Always build through `tools/dev` (it writes the TFT pin setup). `apps/kubelt` also has the pins in `build_flags` |

## Other community apps

`apps/kubelt` pins `platform = espressif32@6.9.0` (Arduino core 2.0.17). The other apps say just `espressif32`, so building one of them pulls the newest platform: 9.x with Arduino core 3.x, which also downloads a ~3 GB RISC-V toolchain the Kublet doesn't use. TFT_eSPI is less reliable there. If one misbehaves, pin it the same way in its `platformio.ini`.

## Not on Windows

The SDL2 desktop emulator (`tools/emulate`) is macOS/Linux only, and the `music` and `notice` server apps read macOS-only data. Everything else works.
