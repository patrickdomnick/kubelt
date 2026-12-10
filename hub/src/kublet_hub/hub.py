"""Hub runtime: config + store + shared HTTP session + the running sources."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Callable

import aiohttp

from . import __version__
from .config import Config
from .images import ImageError, ImageService, MAX_SOURCE_BYTES
from .publisher import Publisher
from .sources import REGISTRY, Source
from .store import Store

log = logging.getLogger("kublet_hub")


class Hub:
    def __init__(self, config: Config, store: Store | None = None, clock: Callable[[], float] = time.time):
        self.config = config
        self.clock = clock
        self.store = store or Store(Path(config.data_dir) / "hub.sqlite3", config, clock=clock)
        self.http: aiohttp.ClientSession = None  # type: ignore[assignment]  # created in open()
        self.images = ImageService(self.fetch, config.image_cache_seconds, clock=clock)
        self.publisher = Publisher(config.family_dir, clock=clock) if config.family_dir else None
        self.sources: dict[str, Source] = {}
        for name, cfg in config.sources.items():
            if cfg.get("enabled", True) is False:
                continue
            cls = REGISTRY.get(name)
            if cls is None:
                log.warning("unknown source %r in config.yml (known: %s)", name, ", ".join(REGISTRY))
                continue
            self.sources[name] = cls(self, cfg)

    async def open(self) -> None:
        if self.http is None or self.http.closed:
            self.http = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30),
                headers={"User-Agent": f"kublet-hub/{__version__}"},
            )

    async def start(self) -> None:
        await self.open()
        for source in self.sources.values():
            source.start()
        if self.publisher is not None:
            self.publisher.start()

    async def stop(self) -> None:
        if self.publisher is not None:
            await self.publisher.stop()
        for source in self.sources.values():
            await source.stop()
        if self.http is not None:
            await self.http.close()
        self.store.close()

    async def fetch(self, url: str) -> tuple[bytes, str]:
        """Download an image or album manifest for /img."""
        if not url.lower().startswith(("http://", "https://")):
            raise ImageError("src must be an http(s) URL")
        await self.open()
        try:
            async with self.http.get(url, allow_redirects=True) as r:
                if r.status >= 400:
                    raise ImageError(f"HTTP {r.status} from {url}")
                if (r.content_length or 0) > MAX_SOURCE_BYTES:
                    raise ImageError("source image is larger than 20 MB")
                data = await r.content.read(MAX_SOURCE_BYTES + 1)
                return data, r.headers.get("Content-Type", "")
        except aiohttp.ClientError as exc:
            raise ImageError(f"fetch failed: {exc}") from exc
