"""Source plugin base: poll on an interval, publish into the store, record errors."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import aiohttp

if TYPE_CHECKING:
    from ..hub import Hub

log = logging.getLogger("kublet_hub.sources")


class NotConfigured(Exception):
    """The source is enabled but a setting or secret is missing. Shown on the status page."""


class LoginNeeded(NotConfigured):
    """Configured, but someone has to sign in from the hub page first."""


class SourceError(Exception):
    """An expected failure with a readable message (bad credentials, API error...)."""


def slug(text: str) -> str:
    """Lower-case, dash-separated id part: "Living Room Plug" -> "living-room-plug"."""
    s = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return s or "x"


@dataclass
class SourceState:
    status: str = "starting"  # starting | ok | error | not configured | login needed
    message: str = ""
    last_ok: float = 0.0
    last_error: float = 0.0
    polls: int = 0


class Source:
    """Subclasses set ``name`` and ``default_interval`` and implement ``poll()``."""

    name = "source"
    default_interval = 60.0

    def __init__(self, hub: Hub, cfg: dict[str, Any]):
        self.hub = hub
        self.cfg = cfg
        self.interval = float(cfg.get("interval", self.default_interval))
        self.state = SourceState()
        self._task: asyncio.Task | None = None

    # helpers -----------------------------------------------------------------------------------

    @property
    def store(self):
        return self.hub.store

    @property
    def http(self) -> aiohttp.ClientSession:
        return self.hub.http

    def secret(self, key: str, env_name: str) -> str | None:
        """Secrets come from the environment. ``<key>_env`` in config can rename the variable."""
        return self.hub.config.secret(self.cfg.get(f"{key}_env", env_name))

    def require(self, key: str, env_name: str) -> str:
        value = self.secret(key, env_name)
        if not value:
            raise NotConfigured(f"set {self.cfg.get(f'{key}_env', env_name)} in .env")
        return value

    def publish(self, metric_id: str, value: Any = None, **kw: Any) -> None:
        self.store.publish(self.name, metric_id, value, **kw)

    def publish_list(self, name: str, title: str, items: list) -> None:
        self.store.publish_list(self.name, name, title, items)

    def publish_group(self, name: str, title: str, metric_ids: list[str]) -> None:
        self.store.publish_group(self.name, name, title, metric_ids)

    async def get_json(self, url: str, **kw: Any) -> Any:
        async with self.http.get(url, **kw) as r:
            if r.status >= 400:
                body = (await r.text())[:200]
                raise SourceError(f"HTTP {r.status} from {url.split('?')[0]}: {body}")
            return await r.json(content_type=None)

    # lifecycle ---------------------------------------------------------------------------------

    async def setup(self) -> None:
        """Optional one-time setup before the first poll."""

    async def poll(self) -> None:
        raise NotImplementedError

    async def poll_once(self) -> None:
        """One poll with error bookkeeping (used by the loop and by tests)."""
        try:
            await self.poll()
        except NotConfigured as exc:
            self.state.status = "login needed" if isinstance(exc, LoginNeeded) else "not configured"
            self.state.message = str(exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a source must never take the hub down
            self.state.status = "error"
            self.state.message = f"{type(exc).__name__}: {exc}" if not isinstance(exc, SourceError) else str(exc)
            self.state.last_error = time.time()
            log.warning("%s: %s", self.name, self.state.message)
        else:
            self.state.status, self.state.message = "ok", ""
            self.state.last_ok = time.time()
        finally:
            self.state.polls += 1

    async def run(self) -> None:
        try:
            await self.setup()
        except NotConfigured as exc:
            self.state.status, self.state.message = "not configured", str(exc)
        while True:
            await self.poll_once()
            await asyncio.sleep(self.interval)

    def start(self) -> None:
        self._task = asyncio.create_task(self.run(), name=f"source:{self.name}")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        await self.close()

    async def close(self) -> None:
        """Optional cleanup."""
