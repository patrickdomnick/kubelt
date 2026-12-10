"""Outlook.com unread count via Microsoft Graph ``/me/mailFolders/inbox`` (``unreadItemCount``).

Sign-in uses the MSAL device-code flow, started from the hub page. The token cache lives in
``<data>/outlook_token_cache.json`` so the refresh token survives restarts. Needs an Entra app
registration (``OUTLOOK_CLIENT_ID``) with "Allow public client flows" on and the delegated
Graph permission ``Mail.ReadBasic``.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path
from typing import Any, Callable

import msal

from .base import LoginNeeded, NotConfigured, Source, SourceError

log = logging.getLogger("kublet_hub.sources.outlook")


def default_app_factory(client_id: str, authority: str, cache: msal.SerializableTokenCache) -> Any:
    return msal.PublicClientApplication(client_id, authority=authority, token_cache=cache)


class OutlookSource(Source):
    name = "outlook"
    default_interval = 120.0
    app_factory: Callable[..., Any] = staticmethod(default_app_factory)

    def __init__(self, hub, cfg):
        super().__init__(hub, cfg)
        self.scopes = list(cfg.get("scopes") or ["Mail.ReadBasic"])
        self._app: Any = None
        self._cache = msal.SerializableTokenCache()
        self._lock = threading.Lock()
        self.login: dict[str, Any] = {"state": "idle"}

    @property
    def cache_path(self) -> Path:
        return Path(self.hub.config.data_dir) / "outlook_token_cache.json"

    @property
    def graph(self) -> str:
        return str(self.cfg.get("graph_url", "https://graph.microsoft.com/v1.0")).rstrip("/")

    def app(self) -> Any:
        if self._app is None:
            client_id = self.cfg.get("client_id") or self.secret("client_id", "OUTLOOK_CLIENT_ID")
            if not client_id:
                raise NotConfigured("set OUTLOOK_CLIENT_ID in .env")
            tenant = str(self.cfg.get("tenant", "consumers"))
            if self.cache_path.exists():
                self._cache.deserialize(self.cache_path.read_text(encoding="utf-8"))
            self._app = self.app_factory(client_id, f"https://login.microsoftonline.com/{tenant}", self._cache)
        return self._app

    def _save_cache(self) -> None:
        if self._cache.has_state_changed:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(self._cache.serialize(), encoding="utf-8")
            self._cache.has_state_changed = False

    def _token(self) -> str:
        with self._lock:
            app = self.app()
            accounts = app.get_accounts()
            if not accounts:
                raise LoginNeeded("sign in to Outlook from the hub page")
            result = app.acquire_token_silent(self.scopes, account=accounts[0])
            self._save_cache()
        if not result or "access_token" not in result:
            raise LoginNeeded("Outlook sign-in expired: sign in again from the hub page")
        return result["access_token"]

    async def poll(self) -> None:
        token = await asyncio.to_thread(self._token)
        data = await self.get_json(
            f"{self.graph}/me/mailFolders/inbox?$select=unreadItemCount,displayName",
            headers={"Authorization": f"Bearer {token}"},
        )
        if "unreadItemCount" not in data:
            raise SourceError("Graph reply has no unreadItemCount")
        self.publish("outlook.unread", data["unreadItemCount"], label="Outlook")

    # device-code login -------------------------------------------------------------------------

    async def start_login(self) -> dict[str, Any]:
        """Begin a device-code sign-in. Returns the code to show; completes in the background."""
        app = self.app()
        flow = await asyncio.to_thread(app.initiate_device_flow, scopes=self.scopes)
        if "user_code" not in flow:
            raise SourceError(f"device flow failed: {flow.get('error_description') or flow}")
        pending = {"state": "pending", "user_code": flow["user_code"],
                   "verification_uri": flow.get("verification_uri"), "message": flow.get("message", "")}
        self.login = dict(pending)
        loop = asyncio.get_running_loop()

        def wait() -> None:
            result = app.acquire_token_by_device_flow(flow)  # blocks until done or expired
            with self._lock:
                self._save_cache()
            if "access_token" in result:
                self.login = {"state": "ok", "message": "signed in"}
                asyncio.run_coroutine_threadsafe(self.poll_once(), loop)
            else:
                self.login = {"state": "error", "message": str(result.get("error_description") or result)}

        threading.Thread(target=wait, name="outlook-device-flow", daemon=True).start()
        return pending
