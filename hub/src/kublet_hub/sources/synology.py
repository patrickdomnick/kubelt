"""Synology DSM Web API: volume free space, CPU/RAM, disk and volume health, notifications.

Uses a dedicated DSM user (``SYNOLOGY_USERNAME``/``SYNOLOGY_PASSWORD``) in the administrators
group (storage info needs it) with 2-step verification off for that account.
"""

from __future__ import annotations

from typing import Any

import aiohttp

from .base import NotConfigured, Source, SourceError, slug

SESSION_ERRORS = {105, 106, 107, 119}
HEALTHY = {"normal", "ok", "healthy", ""}
WARNING = {"attention", "warning", "initializing", "repairing", "expanding", "data_scrubbing"}


def health_status(state: str) -> str:
    s = str(state or "").lower()
    if s in HEALTHY:
        return "ok"
    if s in WARNING:
        return "warn"
    return "alert"


class SynologySource(Source):
    name = "synology"
    default_interval = 60.0

    def __init__(self, hub, cfg):
        super().__init__(hub, cfg)
        self._sid: str | None = None
        self._session: aiohttp.ClientSession | None = None

    @property
    def base(self) -> str:
        return str(self.cfg.get("url", "http://127.0.0.1:5000")).rstrip("/")

    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            verify = bool(self.cfg.get("verify_tls", False))
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=None if verify else False),
                timeout=aiohttp.ClientTimeout(total=20),
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()

    async def _login(self) -> None:
        user = self.secret("username", "SYNOLOGY_USERNAME")
        password = self.secret("password", "SYNOLOGY_PASSWORD")
        if not (user and password):
            raise NotConfigured("set SYNOLOGY_USERNAME and SYNOLOGY_PASSWORD in .env")
        form = {"api": "SYNO.API.Auth", "version": "6", "method": "login", "account": user,
                # A non-admin may only sign in to a session named after an app it may use:
                # "webui" is DSM itself (any other name gives error 402).
                "passwd": password, "session": "webui", "format": "sid"}
        async with self.session().post(f"{self.base}/webapi/entry.cgi", data=form) as r:
            body = await r.json(content_type=None)
        if not body.get("success"):
            code = (body.get("error") or {}).get("code")
            raise SourceError(f"DSM login failed (code {code})")
        self._sid = body["data"]["sid"]

    async def call(self, api: str, method: str, version: int = 1, retry: bool = True, **params: Any) -> Any:
        if self._sid is None:
            await self._login()
        query = {"api": api, "method": method, "version": str(version), "_sid": self._sid or "",
                 **{k: str(v) for k, v in params.items()}}
        async with self.session().get(f"{self.base}/webapi/entry.cgi", params=query) as r:
            if r.status >= 400:
                raise SourceError(f"{api}: HTTP {r.status}")
            body = await r.json(content_type=None)
        if not body.get("success"):
            code = (body.get("error") or {}).get("code")
            if code in SESSION_ERRORS and retry:
                self._sid = None
                return await self.call(api, method, version, retry=False, **params)
            raise SourceError(f"{api}.{method} failed (code {code})")
        return body.get("data") or {}

    async def poll(self) -> None:
        # Info Center's storage view: readable with the "System monitoring" role, unlike Storage
        # Manager (SYNO.Storage.CGI.Storage), which needs an administrator.
        storage = await self.call("SYNO.Core.System", "info", type="storage")
        health_items: list[dict[str, str]] = []
        first_volume = None
        for vol in storage.get("vol_info") or []:
            name = slug(str(vol.get("volume") or vol.get("name") or "volume").replace("_", ""))
            first_volume = first_volume or name
            total = float(vol.get("total_size") or 0)
            used = float(vol.get("used_size") or 0)
            if total > 0:
                free = total - used
                self.publish(f"synology.{name}.free_pct", 100 * free / total, label=f"{name} free", unit="%")
                self.publish(f"synology.{name}.free_tb", free / 1e12, label=f"{name} free", unit="TB")
            state = str(vol.get("status", "unknown"))
            self.publish(f"synology.{name}.health", None, text=state, label=name, status=health_status(state))
            health_items.append({"text": f"{name}: {state}", "status": health_status(state)})

        bad = 0
        disks = storage.get("hdd_info") or []
        for disk in disks:
            state = str(disk.get("status", "unknown"))
            smart = str(disk.get("summary_status_key") or disk.get("overview_status") or "normal")
            status = max((health_status(state), health_status(smart)), key=["ok", "warn", "alert"].index)
            if status != "ok":
                bad += 1
            label = disk.get("diskno") or disk.get("diskPath")
            detail = state if smart.lower() in HEALTHY else f"{state}, SMART {smart}"
            health_items.append({"text": f"{label}: {detail}", "status": status})
        if disks:
            self.publish("synology.disks", bad, text="ok" if not bad else f"{bad} bad", label="Disks",
                         status="alert" if bad else "ok")
        health_items.sort(key=lambda i: ["alert", "warn", "ok"].index(i["status"]))
        self.publish_list("synology.health", "NAS health", health_items)

        util = await self.call("SYNO.Core.System.Utilization", "get")
        cpu = util.get("cpu") or {}
        if cpu:
            load = sum(float(cpu.get(k) or 0) for k in ("user_load", "system_load", "other_load"))
            self.publish("synology.cpu", load, label="CPU", unit="%")
        mem = util.get("memory") or {}
        if mem.get("real_usage") is not None:
            self.publish("synology.ram", mem["real_usage"], label="RAM", unit="%")

        try:  # notifications are best effort: the API differs between DSM versions
            notify = await self.call("SYNO.Core.DSMNotify", "notify", action="load")
        except SourceError:
            notify = None
        if notify is not None:
            items = notify.get("items") or []
            texts = []
            for item in items:
                msg = item.get("msg")
                if isinstance(msg, list):
                    msg = " ".join(str(m) for m in msg)
                texts.append({"text": str(msg or item.get("title") or "notification"),
                              "status": "warn" if str(item.get("level", "")).lower() in ("warn", "warning", "err", "error") else "ok"})
            self.publish("synology.notifications", int(notify.get("total", len(items))), label="NAS notices")
            self.publish_list("synology.notifications", "NAS notices", texts)

        group = [m for m in (f"synology.{first_volume}.free_pct" if first_volume else None,
                             "synology.cpu", "synology.ram", "synology.disks") if m]
        self.publish_group("synology", "NAS", group)
