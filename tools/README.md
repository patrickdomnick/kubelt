# Kublet Dev Tools

CLI tools for building, flashing, deploying, and emulating Kublet ESP32 apps.

## Quick Start

```bash
./tools/dev <command> [args]   # Build, deploy, flash
./tools/emulate <app> [options] # Run in desktop emulator
```

## Commands

### `./tools/dev`

| Command | Description |
|---|---|
| `build <app>` | Build/compile firmware for an app; fails if the image is over the `; kublet-max-size = N` limit in its `platformio.ini` (default: the 1280 KB OTA slot; kubelt sets 1,280,000) |
| `deploy <app> [device]` | Build and OTA-deploy to a device; `--all` updates every registered cube in turn and stops at the first failure |
| `publish [app] [--channel C]` | Build and put the firmware on a feed channel in the hub's shared folder (`--to` or `KUBE_FAMILY_DIR` in `tools/.env`); managed cubes on that channel install it. Default channel `test`; `--channel stable --from test` promotes |
| `config <device> [key=value...]` | Read or write device app config over WiFi |
| `sync <source> [targets...]` | Copy kubelt screens/settings to other cubes (names kept; `--save`, `--dry-run`) |
| `backup [--name N]` | Dump the full 4 MB flash over USB |
| `init <app>` | Flash dev firmware with WiFi credentials via USB |
| `logs` | Stream serial logs from the Kublet via USB |
| `devices` | List registered devices |

```bash
./tools/dev build music        # compile the music app
./tools/dev deploy music       # build + OTA deploy to device
./tools/dev init music         # flash via USB with WiFi setup
./tools/dev logs               # stream serial output
```

**Config over WiFi**

`init` writes `server_url` into NVS over USB. When your machine gets a new DHCP
address, that stored value goes stale and server-backed apps (`claude-usage`,
`music`, `notice`) stop reaching the server. Fix it without USB:

```bash
./tools/dev config kitchen                    # show what the device stores
./tools/dev config kitchen server_url=auto    # point it at this machine
./tools/dev config kitchen server_url=http://192.168.1.50:8198
./tools/dev config kitchen a=b --no-restart   # save without restarting
```

`server_url=auto` fills in this machine's current IP on port 8198. The device
restarts after a write, because apps read NVS in `setup()`.

This needs firmware built with OTAServer 1.2.0 or later. Deploy any app once to
update the device, then the command works.

### `./tools/emulate`

Runs an app in a desktop emulator using SDL2. Compiles the app's `main.cpp` against mock Arduino/TFT libraries and renders the display in a native window.

```bash
./tools/emulate <app> [options]
```

**Options:**

| Option | Description |
|---|---|
| `--scale N` | Window scale factor (default: 2) |
| `--screenshot PATH` | Capture a screenshot and exit |
| `--after SECONDS` | App time before the screenshot (default: 2) |
| `--gif PATH` | Capture an animated GIF and exit |
| `--gif-start SECONDS` | Delay before GIF capture starts (default: 1) |
| `--gif-duration SECONDS` | Duration to capture (default: 4) |
| `--gif-fps N` | Capture framerate (default: 10) |
| `--button-at SPEC` | Scripted button presses: `seconds[:duration_ms],...` |
| `--notify-at SPEC` | Scripted notifications: `seconds:source:sender:text,...` |

**Screenshot mode runs on a virtual clock.** `millis()` advances 5 ms after each
pass of `loop()`, plus whatever the app passes to `delay()`. The host never
sleeps, so the run ends as soon as it computes `--after` seconds of app time,
and the captured frame is the same on every machine. Random numbers start from
a fixed seed in this mode, so an app that calls `random()` also draws the same
picture every time. Screenshot regression tests depend on both.

Every other mode keeps the wall clock, including GIF capture, which records how
the app looks over real time.

**Keyboard shortcuts:**

| Key | Action |
|---|---|
| Space | Press button (GPIO 19) |
| S | Save screenshot to `screenshot.png` |
| Q | Quit |

**Examples:**

```bash
# Run the stock app in the emulator
./tools/emulate stock

# Capture a screenshot after 3 seconds
./tools/emulate stock --screenshot preview.png --after 3

# Record a 10-second GIF
./tools/emulate notice --gif preview.gif --gif-duration 10

# Emulate with scripted button presses at 2s and 5s
./tools/emulate notice --button-at "2,5"

# Send test notifications (notice app)
./tools/emulate notice --notify-at "1:imessage:Alice:Hello world"
```

Apps can also provide an `assets/notifications.json` file with timed test notifications that fire automatically in the emulator.

**Prerequisites:** `brew install cmake sdl2 ffmpeg`

## Structure

```
tools/
├── dev                  # uv script entrypoint
├── emulate              # Emulator launcher script
├── src/
│   ├── kublet_dev/
│   │   ├── cli.py       # CLI argument parsing and command dispatch
│   │   ├── build.py     # Firmware compilation and OTA upload
│   │   ├── config.py    # Paths, constants, environment loading
│   │   ├── flash.py     # Serial flashing and NVS generation
│   │   ├── devices.py   # Device registration and IP resolution
│   │   └── network.py   # Network utilities (device discovery)
│   └── emulate/
│       ├── CMakeLists.txt      # Emulator build config
│       ├── main_wrapper.cpp    # SDL loop, screenshots, GIF capture
│       └── mock/               # Arduino/TFT/WiFi mock implementations
└── tests/
    ├── test_build.py
    ├── test_config.py
    └── test_devices.py
```

## Running Tests

```bash
uv run pytest tools/tests                          # all tests
uv run pytest tools/tests/test_emulate.py          # emulator tests only
uv run pytest tools/tests/test_emulate.py -k build # build smoke tests only
```

### Emulator Test Suite

| Test Class | What it checks |
|---|---|
| `TestBuildSmoke` | All 24 apps compile against emulator mocks |
| `TestScreenshot` | Apps produce non-blank visual output |
| `TestHTTPFixtures` | HTTP apps have fixture files |
| `TestNoticeApp` | Notification injection and display |
| `TestAssets` | JSON asset files are well-formed |
