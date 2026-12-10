"""UniFi Network: clients and devices (Integration API) plus WAN rate, alarms and IPS events
(classic API).

Auth: ``UNIFI_API_KEY`` (Network > Settings > Control Plane > Integrations) is sent as
``X-API-KEY``. If the classic endpoints refuse the key and ``UNIFI_USERNAME``/``UNIFI_PASSWORD``
are set (a local-only admin), the source logs in with them instead. Self-signed TLS is accepted
unless ``verify_tls: true``.
"""

from __future__ import annotations

import time
from typing import Any

import aiohttp

from .base import NotConfigured, Source, SourceError


class UniFiSource(Source):
    name = "unifi"
    default_interval = 30.0

    def __init__(self, hub, cfg):
        super().__init__(hub, cfg)
        self._session: aiohttp.ClientSession | None = None
        self._site_id: str | None = None
        self._csrf: str | None = None
        self._logged_in = False

    @property
    def base(self) -> str:
        url = self.cfg.get("url")
        if not url:
            raise NotConfigured("set sources.unifi.url in config.yml")
        return str(url).rstrip("/")

    @property
    def site(self) -> str:
        return str(self.cfg.get("site", "default"))

    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            verify = bool(self.cfg.get("verify_tls", False))
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=None if verify else False),
                cookie_jar=aiohttp.CookieJar(unsafe=True),  # cookies for bare IP hosts
                timeout=aiohttp.ClientTimeout(total=20),
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()

    def _headers(self) -> dict[str, str]:
        h = {"Accept": "application/json"}
        key = self.secret("api_key", "UNIFI_API_KEY")
        if key:  # the Integration API always needs it, even after a classic-API login
            h["X-API-KEY"] = key
        if self._csrf:
            h["X-CSRF-Token"] = self._csrf
        return h

    async def _request(self, method: str, path: str, *, json_body: Any = None, retry: bool = True) -> Any:
        async with self.session().request(method, self.base + path, headers=self._headers(), json=json_body) as r:
            if r.status in (401, 403) and retry and await self._login():
                return await self._request(method, path, json_body=json_body, retry=False)
            if r.status >= 400:
                raise SourceError(f"HTTP {r.status} from {path.split('?')[0]}")
            return await r.json(content_type=None)

    async def _login(self) -> bool:
        user = self.secret("username", "UNIFI_USERNAME")
        password = self.secret("password", "UNIFI_PASSWORD")
        if not (user and password):
            return False
        async with self.session().post(
            self.base + "/api/auth/login", json={"username": user, "password": password, "remember": True}
        ) as r:
            if r.status >= 400:
                raise SourceError(f"UniFi login failed: HTTP {r.status}")
            self._csrf = r.headers.get("X-CSRF-Token") or r.headers.get("X-Updated-CSRF-Token")
        self._logged_in = True
        return True

    async def poll(self) -> None:
        has_key = bool(self.secret("api_key", "UNIFI_API_KEY"))
        has_login = bool(self.secret("username", "UNIFI_USERNAME") and self.secret("password", "UNIFI_PASSWORD"))
        if not (has_key or has_login):
            raise NotConfigured("set UNIFI_API_KEY (or UNIFI_USERNAME/UNIFI_PASSWORD) in .env")
        errors = []
        if has_key:
            try:
                await self._integration()
            except SourceError as exc:
                errors.append(str(exc))
        try:
            await self._classic(clients_from_health=not has_key)
        except SourceError as exc:
            errors.append(str(exc))
        if errors:
            raise SourceError("; ".join(errors))

    # Integration API -------------------------------------------------------------------------

    async def _paged(self, path: str) -> tuple[list[dict[str, Any]], int]:
        items: list[dict[str, Any]] = []
        total = 0
        offset = 0
        for _ in range(10):
            sep = "&" if "?" in path else "?"
            page = await self._request("GET", f"{path}{sep}offset={offset}&limit=200")
            data = page.get("data") or []
            items.extend(data)
            total = int(page.get("totalCount", len(items)))
            offset += len(data)
            if not data or offset >= total:
                break
        return items, total

    async def _integration(self) -> None:
        root = "/proxy/network/integration/v1"
        if self._site_id is None:
            sites, _ = await self._paged(f"{root}/sites")
            for s in sites:
                if self.site in (s.get("id"), s.get("internalReference"), s.get("name")):
                    self._site_id = s["id"]
                    break
            else:
                if len(sites) == 1:
                    self._site_id = sites[0]["id"]
                else:
                    raise SourceError(f"UniFi site {self.site!r} not found")
        clients, total = await self._paged(f"{root}/sites/{self._site_id}/clients")
        wifi = sum(1 for c in clients if str(c.get("type", "")).upper() == "WIRELESS")
        wired = sum(1 for c in clients if str(c.get("type", "")).upper() == "WIRED")
        self.publish("unifi.clients", total, label="Clients")
        self.publish("unifi.clients.wifi", wifi, label="WiFi")
        self.publish("unifi.clients.wired", wired, label="Wired")

        devices, dev_total = await self._paged(f"{root}/sites/{self._site_id}/devices")
        self._publish_devices(
            [(str(d.get("name") or d.get("model")), str(d.get("state", "?")).lower()) for d in devices], dev_total)

    def _publish_devices(self, devices: list[tuple[str, str]], total: int | None = None) -> None:
        """Publish device counts and the device list from (name, state) pairs."""
        offline = [(n, st) for n, st in devices if st != "online"]
        self.publish("unifi.devices", len(devices) if total is None else total, label="Devices")
        self.publish("unifi.devices.offline", len(offline), label="Offline",
                     status="alert" if offline else "ok")
        self.publish_list(
            "unifi.devices",
            "UniFi devices",
            [{"text": f"{n}: {st}", "status": "alert"} for n, st in offline]
            + [{"text": f"{n}: online", "status": "ok"} for n, st in devices if st == "online"],
        )

    # Classic API -----------------------------------------------------------------------------

    async def _classic(self, clients_from_health: bool) -> None:
        root = f"/proxy/network/api/s/{self.site}"
        health = (await self._request("GET", f"{root}/stat/health")).get("data") or []
        sub = {h.get("subsystem"): h for h in health}
        wan = sub.get("wan") or {}
        www = sub.get("www") or {}
        rx = wan.get("rx_bytes-r", www.get("rx_bytes-r"))
        tx = wan.get("tx_bytes-r", www.get("tx_bytes-r"))
        if rx is not None:
            self.publish("unifi.wan.down", float(rx) * 8 / 1e6, label="Down", unit="Mbit/s")
        if tx is not None:
            self.publish("unifi.wan.up", float(tx) * 8 / 1e6, label="Up", unit="Mbit/s")
        if www.get("latency") is not None:
            self.publish("unifi.wan.latency", www["latency"], label="Latency", unit="ms")
        if wan:
            state = str(wan.get("status", "unknown"))
            self.publish("unifi.wan", None, text=state, label="WAN", status="ok" if state == "ok" else "alert")
        if clients_from_health:
            wifi = int((sub.get("wlan") or {}).get("num_user", 0))
            wired = int((sub.get("lan") or {}).get("num_user", 0))
            self.publish("unifi.clients", wifi + wired, label="Clients")
            self.publish("unifi.clients.wifi", wifi, label="WiFi")
            self.publish("unifi.clients.wired", wired, label="Wired")
            # No API key (a read-only login): the device list comes from the classic API.
            basic = (await self._request("GET", f"{root}/stat/device-basic")).get("data") or []
            self._publish_devices([(str(d.get("name") or d.get("model") or d.get("mac")),
                                    "online" if int(d.get("state") or 0) == 1 else "offline")
                                   for d in basic])

        alarms = (await self._request("GET", f"{root}/stat/alarm?archived=false")).get("data") or []
        alarms = [a for a in alarms if not a.get("archived")]
        self.publish("unifi.alarms", len(alarms), label="Alarms", status="warn" if alarms else "ok")
        self.publish_list("unifi.alarms", "UniFi alarms",
                          [{"text": str(a.get("msg") or a.get("key")), "status": "warn"} for a in alarms])

        now_ms = int(time.time() * 1000)
        ips = (await self._request(
            "POST", f"{root}/stat/ips/event",
            json_body={"start": now_ms - 24 * 3600 * 1000, "end": now_ms, "_limit": 100},
        )).get("data") or []
        self.publish("unifi.ips", len(ips), label="IPS 24h", status="warn" if ips else "ok")
        self.publish_list(
            "unifi.ips",
            "Threats 24h",
            [{"text": str(e.get("inner_alert_signature") or e.get("msg") or e.get("catname")),
              "status": "alert" if int(e.get("inner_alert_severity") or 3) <= 1 else "warn"}
             for e in ips],
        )
