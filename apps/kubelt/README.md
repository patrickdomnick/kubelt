# kubelt

One firmware for all your cubes. Each cube shows up to 6 **screens**. A screen polls an HTTP endpoint for JSON and shows **one value plus a history chart**. Screens rotate on a timer. You configure everything in a browser, with no phone app.

```
┌────────────────────────────────┐
│ Living room            2/3  ●  │
│                                │
│          21.4 °C               │
│        updated 12s ago         │
│ max 23.1              min 19.0 │
│ ▁▂▃▅▆▇▆▅▃▂▁▂▃▅▆▇█▇▆▅▃▂▁▂▃▅▆▇▆●  │
└────────────────────────────────┘
```

## Setup

From the repo root (see [WINDOWS.md](../../WINDOWS.md) on Windows):

```
uv run --script tools/dev backup --name office   # once per cube, over USB
uv run --script tools/dev init --name office     # USB: dev firmware + WiFi
uv run --script tools/dev deploy kubelt office   # WiFi: this app
```

Then open **http://kublet-office.local/** (or the IP shown on the cube) and add screens.

`init` also stores your PC's address. If you run the PC server (`uv run --script server/run`), a fresh cube starts with a **Demo metric** screen. It reads `/api/metric/demo`, so you can see a working chart right away.

**Several cubes, same screens:** configure one cube, then run `uv run --script tools/dev sync <that-cube>`. That copies its settings to every other registered cube; names are kept. Add `--save cubes.json` to keep a backup you can sync from later.

## The cube

| Action | Result |
|---|---|
| Short press | Next screen (or leave the info screen) |
| Long press (1.5 s) | Info: hostname, IP, WiFi signal, free memory, version |
| Status dot | green = fresh, gray = waiting/stale, red = last fetch failed |

If the cube can't join WiFi within 20 s, it opens a setup hotspot named **`Kublet-XXXX`**. Join it with a phone, open `http://192.168.4.1/` (most phones pop it up on their own), pick your network and save. After 5 minutes with nobody connected, the cube restarts and tries the stored WiFi again, so a router outage doesn't leave it stuck in setup mode.

## Data format

Any JSON works. You tell each screen where the number is.

| Field | Example | Meaning |
|---|---|---|
| URL | `http://192.168.1.10:8198/api/metric/demo` | `http://` or `https://` (certificate not checked) |
| Value path | `value`, `data.temp`, `items.0.v`, `items.-1.v` | dotted path; numeric strings and `on`/`off` work too |
| History path | `history` | optional array: numbers, `[ts, value]` pairs, or `{"value": …}` objects. The last 60 are used |
| Authorization | `Bearer eyJ…` | optional header |
| Unit | `°C` | empty = take `unit` (or Home Assistant's `attributes.unit_of_measurement`) from the response |

Without a history path, the cube keeps the last 60 readings in memory. The chart starts empty after a restart.

The easiest shape to serve yourself:

```json
{ "value": 21.4, "unit": "°C", "history": [20.9, 21.0, 21.4] }
```

**PC server (`server/`):** `GET /api/metric/push?name=power&value=3.2&unit=kW` records a value from any script. `GET /api/metric?name=power` returns it in the shape above (value path `value`, history path `history`).

**Home Assistant:** use the URL `http://homeassistant.local:8123/api/states/sensor.living_room_temperature` with the value path `state`. Set Authorization to `Bearer <long-lived access token>` (create one in HA under Profile → Security).

## HTTP API

The settings page uses this API. It's also handy with `curl`.

| Route | |
|---|---|
| `GET /` | settings page |
| `GET /api/status` | name, IP, RSSI, uptime, and each screen's last value/error |
| `GET` / `POST /api/settings` | the whole config as JSON (applied without restart unless the name changes) |
| `POST /api/test` | fetch one screen config once and report what the value path resolves to |
| `GET /api/scan`, `POST /api/wifi` | list networks, store `{ssid, pw}` and restart |
| `POST /api/restart` | |
| `POST /update` | OTA firmware upload (from `OTAServer`, used by `tools/dev deploy`) |

There's **no authentication**, the same as `/update` in every community app. Anyone on your LAN can reconfigure or reflash a cube. Keep the cubes on a network you trust, and remember that Authorization tokens you enter are readable through `/api/settings`.

Settings live in NVS (`app`/`cfg`), and WiFi lives in `core`/`ssid` + `pw`. Both survive OTA updates.
