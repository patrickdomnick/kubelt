"""Shared test helpers: a fake upstream API (local aiohttp server answering with recorded
fixtures), and a Hub wired to a temp data dir. No test touches a real service."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import pytest
from aiohttp import web

from kublet_hub.config import parse
from kublet_hub.hub import Hub

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@dataclass
class Seen:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: bytes


@dataclass
class FakeAPI:
    routes: dict[tuple[str, str], Any] = field(default_factory=dict)
    seen: list[Seen] = field(default_factory=list)
    url: str = ""

    def add(self, method: str, path: str, reply: Any) -> None:
        """reply: a fixture file name, a JSON-able object, an int status, or an async handler."""
        self.routes[(method.upper(), path)] = reply

    def calls(self, path: str) -> list[Seen]:
        return [s for s in self.seen if s.path == path]

    async def handle(self, request: web.Request) -> web.StreamResponse:
        body = await request.read()
        self.seen.append(Seen(request.method, request.path, dict(request.query), dict(request.headers), body))
        reply = self.routes.get((request.method, request.path))
        if reply is None:
            return web.json_response({"error": "no fake route"}, status=404)
        if callable(reply):
            return await reply(request)
        if isinstance(reply, int):
            return web.json_response({"error": "fake"}, status=reply)
        if isinstance(reply, str) and reply.endswith(".json"):
            reply = fixture(reply)
        return web.json_response(reply)


@pytest.fixture
async def fake_api(aiohttp_server) -> FakeAPI:
    api = FakeAPI()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", api.handle)
    server = await aiohttp_server(app)
    api.url = str(server.make_url("")).rstrip("/")
    return api


@pytest.fixture
async def make_hub(tmp_path):
    hubs: list[Hub] = []

    async def factory(raw: dict | None = None, env: dict | None = None, clock: Callable[[], float] | None = None) -> Hub:
        raw = dict(raw or {})
        raw.setdefault("hub", {})["data_dir"] = str(tmp_path)
        config = parse(raw, env or {})
        hub = Hub(config, clock=clock) if clock else Hub(config)
        await hub.open()
        hubs.append(hub)
        return hub

    yield factory
    for hub in hubs:
        await hub.stop()


Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
