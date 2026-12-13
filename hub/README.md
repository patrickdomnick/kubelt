# kublet-hub

An always-on hub for your LAN. It turns GitHub, UniFi, Synology, Gmail, Outlook.com and Matter (Apple Home) data into tiny JSON documents and 240×240 JPEGs that Kublet cubes can poll. It runs in Docker on a Synology NAS, next to a `python-matter-server` container.

The cubes never talk to the cloud or hold secrets. They only fetch `http://<nas-ip>:8199/...`.

The same code also runs a second, sealed instance for **family photo cubes** that live in other homes: a slideshow plus messages, reached over the internet through HTTPS. That instance has no API keys, cannot open any connection itself, and only serves pictures the LAN hub rendered for it. See [Family photo cubes](#family-photo-cubes-over-the-internet).

## What the cubes can fetch

| URL | Reply |
|---|---|
| `GET /m/<metric>` | `{"label","value","text"?,"unit","status","history":[numbers]}`. `value` is a number, or `null` for text-only metrics. `text` is only there for non-numeric states such as `"on"` or `"degraded"`. `status` is `ok`, `warn` or `alert`. `history` holds up to 60 points, one per minute. |
| `GET /tiles/<group>` | `{"title","tiles":[{"label","value","unit","status"}]}`, max 4 tiles. A tile's `value` is the number, or the text for text-only metrics. |
| `GET /list/<name>` | `{"title","items":[{"text","status"}],"more":n}`, max 6 items. `more` counts the items left out. |
| `GET /img?src=<url>[&fit=cover\|contain]` | A 240×240 baseline JPEG under 40 KB, with a strong `ETag`. It answers `304` to a matching `If-None-Match`. If `src` is a JSON album `{"images":[urls],"every":seconds}`, you get the current image, and it advances every `every` seconds. |
| `GET /api/catalog` | Every metric, group and list, with ready-to-paste cube URLs. |
| `GET /` | Status page: live values, source errors, Outlook sign-in, Matter pairing. |

All GET endpoints send `Access-Control-Allow-Origin: *` and need no auth. Keep port 8199 on your LAN.

POST requests (Outlook sign-in, Matter pairing, everything under `/admin`) must carry the header `X-Kublet-Admin: 1` and a JSON or multipart body, and their `Origin` must be absent or equal to the hub's own address. Anything else gets `403`. This stops other web pages in your browser from triggering them.

The upstream metric screens (value path `value`, history path `history`) work with `/m/<metric>` unchanged.

### Metric ids

| Source | Metrics | Lists / groups |
|---|---|---|
| GitHub | `github.notifications`, `github.failed_runs`, `github.<repo>.failed`, `github.<project>.<column>` | lists `github.notifications`, `github.failed_runs`; group `github.<project>` |
| UniFi | `unifi.clients`, `unifi.clients.wifi`, `unifi.clients.wired`, `unifi.devices`, `unifi.devices.offline`, `unifi.wan` (text), `unifi.wan.down`, `unifi.wan.up` (Mbit/s), `unifi.wan.latency`, `unifi.alarms`, `unifi.ips` | lists `unifi.devices`, `unifi.alarms`, `unifi.ips` |
| Synology | `synology.<volume>.free_pct`, `synology.<volume>.free_tb`, `synology.<volume>.health` (text), `synology.cpu`, `synology.ram`, `synology.disks`, `synology.notifications` | lists `synology.health`, `synology.notifications`; group `synology` |
| Gmail | `gmail.unread` | |
| Outlook.com | `outlook.unread` | |
| Matter | `matter.<node-label>.temperature` (°C), `.humidity` (%), `.power` (W), `.voltage` (V), `.current` (A), `.energy` (kWh), `.on` (1/0 with text on/off) | group `matter.<node-label>` |

Set thresholds, labels and your own tile groups in `config.yml` (see [config.example.yml](config.example.yml)). Values and history are stored in SQLite under `/data`, so they survive restarts.

## Setup on a Synology NAS (Container Manager)

You need DSM 7.2 or later with **Container Manager** installed from Package Center. The hub and matter-server use host networking, so both listen on the NAS's own IP.

### 1. Copy the files

1. In **File Station**, open the `docker` shared folder. Container Manager creates it. Make a folder `kublet-hub` inside it, so the path is `/volume1/docker/kublet-hub`.
2. From this repo's `hub/` folder, copy `compose.yml`, `config.example.yml`, `.env.example` and the `nas/` folder into it. The images themselves come from GitHub's registry (`ghcr.io/patrickdomnick/kubelt-hub` and `kubelt-frame`, built by GitHub Actions for both Intel and ARM NAS models).
3. Inside `kublet-hub`, create two empty folders: `data` and `matter`.

### 2. Create `config.yml` and `.env`

1. Copy `config.example.yml` to `config.yml`. Set `hub.public_url` to `http://<nas-ip>:8199`. Remove the sources you don't use and fill in your repos, UniFi console address and so on.
2. Copy `.env.example` to `.env` and fill in the secrets you created (see step 5). Leave a line empty to skip that source.
   - The **site settings** at the end of `.env` (folders, ports, subnet, image names, time zone) are optional. Empty means the defaults listed at the top of `compose.yml`. If your volume, folders or ports differ, set them here, not in `compose.yml`, so updates never overwrite them.
   - File Station hides files that start with a dot. To edit `.env`, use the **Text Editor** package, or create it on your PC and upload it.
   - Lock it down: right-click `.env` → **Properties** → **Permission**, and only give your admin account access.

### 3. Create the project

1. Open **Container Manager → Project → Create**.
2. **Project name:** `kublet-hub`. **Path:** `/volume1/docker/kublet-hub`. Choose **Use existing docker-compose.yml**.
3. Click **Next**. Skip the Web Station portal. Click **Done**. Container Manager pulls the images and starts the containers. The Matter controller only starts with `COMPOSE_PROFILES=matter` in `.env`.
4. Open `http://<nas-ip>:8199/`. The status page lists each source as `ok`, `not configured` (a secret is missing) or `error`, with the error message.

If DSM's firewall is on, allow TCP 8199 from your LAN: **Control Panel → Security → Firewall → Edit Rules**.

### 4. Updating

Every push to `main` publishes new `:latest` images. In **Container Manager → Project → kublet-hub**, choose **Action → Stop**, then **Image → kublet-hub/kubelt-frame → Update** (or `docker compose pull && docker compose up -d` over SSH), then **Action → Start**. To stay on a known build, set `KUBLET_HUB_IMAGE` / `KUBLET_FRAME_IMAGE` in `.env` to a `:sha-<commit>` tag. Changes to `config.yml` or `.env` only need **Action → Restart**.

To build on the NAS instead of pulling, copy the whole `hub/` folder and run `docker compose -f compose.yml -f compose.build.yml up -d --build`.

### 5. Credentials (you create these, the hub only reads `.env`)

| Variable | Where to get it |
|---|---|
| `GITHUB_TOKEN` | github.com → Settings → Developer settings → Personal access tokens → **Tokens (classic)**. Scopes: `notifications`, `repo` (private repos' Actions), `read:project`. |
| `UNIFI_API_KEY` | UniFi Network → Settings → Control Plane → Integrations → **Create API Key**. |
| `UNIFI_USERNAME`, `UNIFI_PASSWORD` | Optional. Only needed if your Network version refuses the API key on the classic endpoints (WAN rate, alarms, IPS). Use a **local-only** admin without 2FA. |
| `SYNOLOGY_USERNAME`, `SYNOLOGY_PASSWORD` | DSM → Control Panel → User & Group → Create a normal user (**not** an administrator) with 2-step verification off. Under Applications allow only **DSM**, ideally "by IP" for your LAN; deny every shared folder. Then select the user → **Delegate** → tick **System monitoring**: that covers CPU/RAM, volumes and disks (Info Center) and notifications. The hub signs in with the session name `webui`, the only one DSM accepts for a non-admin. |
| `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD` | myaccount.google.com → Security → 2-Step Verification (must be on) → **App passwords**. |
| `OUTLOOK_CLIENT_ID` | entra.microsoft.com → App registrations → New registration. Supported account types: **Personal Microsoft accounts only** (or "any … and personal"). Under Authentication, set **Allow public client flows** to Yes. Under API permissions, add Microsoft Graph → Delegated → `Mail.ReadBasic`. Copy the Application (client) ID. |

After editing `.env`, restart the project.

### 6. Outlook sign-in (once)

On the hub page, click **Sign in to Outlook**. Open the link shown, enter the code and sign in. The token cache is kept in `data/outlook_token_cache.json`, and the hub renews it by itself. If the status page later says `login needed`, sign in again.

### 7. Matter devices from Apple Home

The hub is a second Matter controller next to Apple Home (multi-admin), so your devices stay in the Home app.

1. **Turn on IPv6 on the NAS.** Matter runs over IPv6: **Control Panel → Network → Network Interface → LAN → Edit → IPv6 → Auto**. Thread devices also need a Thread border router (HomePod or Apple TV). You already have one if they work in Home.
2. In the **Home** app, open the accessory → Settings → **Turn On Pairing Mode**. Copy the setup code it shows.
3. Within 15 minutes, paste the code into **Add a Matter device** on the hub page and click **Pair**. Pairing can take a minute.
4. The device's values show up as `matter.<name>.<attr>`. The name is the device's Matter node label or product name. To rename it, map the node id under `sources.matter.nodes` in `config.yml`. To show values on one cube, put them in a group under `groups:`.

The matter-server websocket only listens on `127.0.0.1` (see `compose.yml`), so nothing else on the LAN can control your devices through it.

## Family photo cubes over the internet

Give a cube to family: it shows a photo slideshow and your messages, and updates its own firmware, wherever it is. Two containers make this safe:

| | `kublet-hub` (home) | `kublet-frame` (frame) |
|---|---|---|
| Reachable from | your LAN, port 8199 | the internet, via the DSM reverse proxy only |
| Secrets | all API keys (`.env`) | none (no `env_file`) |
| Network | host | own bridge `kube-frame`; the hub refuses it (`KUBLET_DENY_FROM`), outgoing connections dropped where the firewall allows (see 6) |
| Files | reads `photos/`, writes `published/` | reads `published/` (read-only), writes only `seen.json` |
| Image | Debian + Pillow + API clients | Chainguard Python + aiohttp, no shell, non-root, read-only |

The home hub renders every photo into a 240×240 JPEG once a minute and writes it to the shared folder. The frame only hands out those files. A cube asks for `https://<name>.synology.me/f/<token>/slide/<n>.jpg` (slide n, with `X-Slide`/`X-Slides` headers so it can show "3/5" and step on with its button; firmware 0.3.2 or later), `/frame.jpg` (the slide of the moment, for older firmware), `/manifest.json` (settings and firmware version) and `/fw.bin`. Every other path is a bare `404`. The token is 128 random bits; the hub stores only its SHA-256, and the frame never logs it. After 10 wrong tokens in a minute an address is blocked for 10 minutes.

### 1. The shared folder

1. **Control Panel → Shared Folder → Create:** name `kube-family` (path `/volume1/kube-family`). No recycle bin needed.
2. In File Station, create `photos` and `published` inside it, and `/volume1/docker/kublet-frame/state` for the frame. (Other paths work too: set `FAMILY_DIR` and `FRAME_STATE_DIR` in `.env`.)
3. The frame runs as user id 65532 and must be able to write its state folder. Over SSH (or a one-off root task in **Task Scheduler**):

   ```sh
   chown 65532:65532 /volume1/docker/kublet-frame/state
   ```

   It only needs to read `published/`; the hub writes it world-readable.

Layout (the hub and `tools/dev publish` manage everything but `photos/`):

```
/volume1/kube-family/
  photos/<feed>/           your originals: JPEG, PNG, WebP, HEIC (upload in /admin or drop them here)
  messages.json            written by /admin
  published/feeds.json     feeds: token hash, seconds per photo, firmware channel, cube settings
  published/<feed>/        index.json + slides/<sha>.jpg, written by the hub
  published/firmware/<channel>/manifest.json + kubelt-<version>.bin
```

### 2. A name and a certificate

1. **Control Panel → External Access → DDNS → Add:** provider **Synology**, pick a hostname such as `ourfamily.synology.me`, tick **Get a certificate from Let's Encrypt**. DSM renews it on its own.
2. Put the full address into `.env` (next to `compose.yml`) as `KUBLET_PUBLIC_URL=https://ourfamily.synology.me`. It is not a secret; compose passes this one value to the frame and the hub's admin page.

### 3. Reverse proxy, on its own port

DSM's own login stays off the internet: the proxy listens on **8443**, not 443 or 5001.

1. **Control Panel → Login Portal → Advanced → Reverse Proxy → Create.**
   - **Source:** protocol HTTPS, hostname `ourfamily.synology.me`, port `8443`, tick **Enable HSTS**.
   - **Destination:** protocol HTTP, hostname `127.0.0.1`, port `8200` (or your `FRAME_PORT`).
   - Under **Custom Header**, leave the defaults; DSM adds `X-Forwarded-For`, which the frame's rate limit reads (it uses the last entry, the one the proxy added).
2. **Control Panel → Security → Certificate → Settings:** assign the `ourfamily.synology.me` certificate to that reverse proxy entry.

Port 8200 is published on `127.0.0.1` only, so nothing but this proxy reaches the frame.

### 4. UniFi port forward

**UniFi Network → Settings → Routing → Port Forwarding → Create:** WAN port `443` → forward IP `<nas-ip>`, port `8443`, protocol TCP. Forward nothing else. Give the NAS a fixed IP (DHCP reservation) first.

If you'd rather not touch 443, forward e.g. 8443 → 8443 and use `https://ourfamily.synology.me:8443` everywhere instead.

### 5. DSM firewall

**Control Panel → Security → Firewall → Edit Rules**, above any deny rule:
- allow TCP `8443` from **All** (the internet, through the port forward);
- allow TCP `8199` and DSM's ports from your LAN subnet only;
- deny everything else.

### 6. Block the frame's outgoing connections (boot task, best effort on DSM)

`nas/frame-egress.sh` puts `-s 172.30.99.0/24 -m conntrack --ctstate NEW -j DROP` at the top of every chain the real `INPUT` and `FORWARD` jump to (on DSM: `MAILSERVER_PLUS`, `INPUT_FIREWALL`, `FORWARD_FIREWALL`) and into `DOCKER-USER`. Replies to the proxy still pass. Running it twice changes nothing.

**On DSM this is best effort, not a guarantee.** DSM's iptables library can't address `INPUT`/`FORWARD` by name, DSM's `FORWARD` never reaches `DOCKER-USER`, and DSM rebuilds its firewall chains whenever a container starts, which removes the rules until the next run. Between runs the frame can reach your LAN like any other container (Vaultwarden, for example). What protects the hub regardless: it answers `403` to every request from Docker's networks (`KUBLET_DENY_FROM`, default `172.16.0.0/12`).

1. **Control Panel → Task Scheduler → Create → Triggered Task → User-defined script.** User `root`, event **Boot-up**. Script:

   ```sh
   sh /volume1/docker/kublet-hub/nas/frame-egress.sh
   ```

   If you set `FRAME_SUBNET` in `.env`, pass the same value: `FRAME_SUBNET=172.31.5.0/24 sh .../frame-egress.sh`.

2. Create the same script once more as a **Scheduled Task**, every hour: DSM rebuilds its firewall chains when you change firewall rules.
3. Run it once now (**Run** in Task Scheduler). Its output ends with `NEW connections from ... are dropped`; over SSH, `sudo iptables -t filter -S | grep 172.30.99` shows the DROP lines.

### 7. Start both containers

Recreate the project (**Container Manager → Project → kublet-hub → Action → Stop**, then **Start**). `compose.yml` now has three services: `kublet-hub` (with the shared folder mounted), `matter-server` and `kublet-frame`. Check `https://ourfamily.synology.me/healthz` from your phone on mobile data: it answers `{"ok": true}`. Any other path answers `404`.

### 8. Create a feed and set it on a cube

1. Open `http://<nas-ip>:8199/admin` on your LAN.
2. **New feed:** a name like `grandma`. The page shows the cube URL `https://ourfamily.synology.me/f/<token>` **once**. Copy it now; the hub keeps only a hash. If it gets lost, **New link** makes another (the old one stops working).
3. Upload photos into the feed (or copy them into `photos/grandma/`). Within a minute the slides are published.
4. On the cube, while it is still on your LAN: open its settings page, put the URL into **Managed by**, save. The cube reads its settings from the feed (one image screen showing the slideshow) and from then on updates itself. A short press on the button shows the next photo; the top right shows which photo of how many.
5. Give it away. At the new place it only needs WiFi, set through its setup hotspot.

In `/admin` you can also:
- **Messages:** a *banner* runs across the bottom of every photo while it is active; a *card* is its own slide every N photos, or first with **Show now**. Both take optional from/until times. **Expire** ends one at once.
- Change seconds per photo, brightness and screen rotation. Each change bumps the feed's `settingsRev`, and the cube applies it at its next check (every 6 hours, or when it restarts).
- **Firmware:** upload a `.bin` to a channel (the version is read from the image), or use `tools/dev publish`. Each feed follows one channel; keep family feeds on `stable` and your own test cube on `test`.
- **Last seen** per feed: time, firmware version and cube name from its User-Agent, and its address.

### Security notes

- The frame container has no API keys, runs as uid 65532 with a read-only root filesystem, no capabilities, no shell and 128 MB of memory, and the hub refuses requests from its network. Its own outgoing connections are blocked only on a best-effort basis on DSM (see step 6). The worst a bug in it can expose is the published slides.
- Treat a cube URL like a password: whoever has it sees that feed's photos. Use **New link** if one leaks.
- `/admin` exists only on the LAN hub (port 8199). Never forward 8199.

## Images

Point an image screen at `http://<nas-ip>:8199/img?src=<url-encoded image URL>`. Add `&fit=contain` to letterbox instead of crop. For a slideshow, host a JSON file like this anywhere:

```json
{"images": ["https://example.com/a.jpg", "b.jpg"], "every": 300}
```

Relative URLs are resolved against the album's own URL. Images are fetched at most once per `image_cache_seconds`. Cubes can poll as often as they like: an unchanged image costs a `304`.

## Development (Windows or anywhere)

```powershell
uv run --project hub pytest
```

```powershell
uv run --project hub kublet-hub --config hub/config.yml --port 8199
```

Locally the data directory defaults to `/data`; set `KUBLET_HUB_DATA=hub/data` (gitignored) to keep it in the repo folder. `hub/config.yml`, `hub/.env` and `hub/data/` are gitignored. The tests run every source against recorded API replies (`tests/fixtures/`) and a fake Matter client. They make no real network calls and need no secrets.

Layout: `src/kublet_hub/store.py` (values, history, SQLite), `web.py` (endpoints, CSRF guard), `images.py` (`/img`), `sources/` (one module per source, each with a `poll()` that publishes metrics, lists and groups), `family.py` (the shared folder), `publisher.py` (photos and messages into slides), `admin.py` + `admin.html` (`/admin`), `frame.py` (`KUBLET_MODE=frame`, stdlib + aiohttp only).

The base package depends on aiohttp only; everything the LAN hub needs is in the `home` extra (the dev group includes it). Build the images with:

```powershell
docker build --target home -t kublet-hub:latest hub
```

```powershell
docker build --target frame -t kublet-frame:latest hub
```

Run the frame locally against a folder with `feeds.json`: `KUBLET_MODE=frame KUBLET_PUBLIC_URL=https://example.test KUBLET_FEED_DIR=<published> KUBLET_STATE_DIR=<state> uv run --project hub kublet-hub`. For the home side, set `KUBE_FAMILY_DIR` (and optionally `KUBLET_FRAME_STATE_DIR`, `KUBLET_PUBLIC_URL`), or a `family:` block in `config.yml` with `dir`, `frame_state_dir` and `public_url`.
