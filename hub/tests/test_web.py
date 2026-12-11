"""The JSON contract the firmware codes against."""

import json

from aiohttp import web
from kublet_hub.web import make_app


async def client_for(aiohttp_client, hub):
    return await aiohttp_client(make_app(hub, autostart=False))


async def test_metric_shape(aiohttp_client, make_hub):
    hub = await make_hub({"metrics": {"gmail.unread": {"warn": 10}}})
    hub.store.publish("gmail", "gmail.unread", 3, label="Gmail")
    hub.store.publish("gmail", "gmail.unread", 12, label="Gmail")
    c = await client_for(aiohttp_client, hub)
    r = await c.get("/m/gmail.unread")
    assert r.status == 200
    assert r.headers["Access-Control-Allow-Origin"] == "*"
    assert r.content_type == "application/json"
    doc = await r.json()
    assert list(doc) == ["label", "value", "unit", "status", "history"]
    assert doc == {"label": "Gmail", "value": 12, "unit": "", "status": "warn", "history": [12]}


async def test_metric_text_shape_and_utf8(aiohttp_client, make_hub):
    hub = await make_hub()
    hub.store.publish("matter", "matter.plug.on", 1, text="on", unit="", label="Plug On")
    hub.store.publish("matter", "matter.balcony.temperature", 21.53, unit="°C", label="Balcony")
    c = await client_for(aiohttp_client, hub)
    doc = await (await c.get("/m/matter.plug.on")).json()
    assert list(doc) == ["label", "value", "text", "unit", "status", "history"]
    assert doc["text"] == "on" and doc["value"] == 1
    raw = await (await c.get("/m/matter.balcony.temperature")).read()
    assert "°C".encode() in raw  # UTF-8, not \u escapes


async def test_tiles_shape(aiohttp_client, make_hub):
    hub = await make_hub({"groups": {"desk": {"title": "Desk", "metrics": ["a", "b", "c", "d", "e"]}}})
    for i, m in enumerate("abcde"):
        hub.store.publish("t", m, i, unit="W", label=m.upper())
    c = await client_for(aiohttp_client, hub)
    doc = await (await c.get("/tiles/desk")).json()
    assert doc == {"title": "Desk", "tiles": [
        {"label": "A", "value": 0, "unit": "W", "status": "ok"},
        {"label": "B", "value": 1, "unit": "W", "status": "ok"},
        {"label": "C", "value": 2, "unit": "W", "status": "ok"},
        {"label": "D", "value": 3, "unit": "W", "status": "ok"},
    ]}


async def test_list_shape(aiohttp_client, make_hub):
    hub = await make_hub()
    hub.store.publish_list("t", "todo", "Todo", [{"text": f"item {i}", "status": "warn"} for i in range(8)])
    c = await client_for(aiohttp_client, hub)
    doc = await (await c.get("/list/todo")).json()
    assert list(doc) == ["title", "items", "more"]
    assert doc["title"] == "Todo" and doc["more"] == 2 and len(doc["items"]) == 6
    assert doc["items"][0] == {"text": "item 0", "status": "warn"}


async def test_unknown_is_404_json(aiohttp_client, make_hub):
    c = await client_for(aiohttp_client, await make_hub())
    for path in ("/m/nope", "/tiles/nope", "/list/nope"):
        r = await c.get(path)
        assert r.status == 404 and "error" in await r.json()


async def test_cors_preflight(aiohttp_client, make_hub):
    c = await client_for(aiohttp_client, await make_hub())
    r = await c.options("/m/anything", headers={"Origin": "http://kublet-office.local",
                                                "Access-Control-Request-Method": "GET"})
    assert r.status == 204 and r.headers["Access-Control-Allow-Origin"] == "*"


async def test_catalog(aiohttp_client, make_hub):
    hub = await make_hub({"hub": {"public_url": "http://nas.local:8199"},
                          "metrics": {"hidden.one": {"hidden": True}}})
    hub.store.publish("gmail", "gmail.unread", 4, label="Gmail")
    hub.store.publish("x", "hidden.one", 1)
    hub.store.publish_group("synology", "synology", "NAS", ["gmail.unread"])
    hub.store.publish_list("github", "github.failed_runs", "Failed runs 24h", [])
    c = await client_for(aiohttp_client, hub)
    doc = await (await c.get("/api/catalog")).json()
    assert doc["base"] == "http://nas.local:8199"
    assert [m["id"] for m in doc["metrics"]] == ["gmail.unread"]
    m = doc["metrics"][0]
    assert m["url"] == "http://nas.local:8199/m/gmail.unread"
    assert m["value_path"] == "value" and m["history_path"] == "history"
    assert doc["groups"] == [{"name": "synology", "title": "NAS", "metrics": ["gmail.unread"],
                              "url": "http://nas.local:8199/tiles/synology"}]
    assert doc["lists"][0]["url"] == "http://nas.local:8199/list/github.failed_runs"
    assert doc["image"]["url"] == "http://nas.local:8199/img?src="


async def test_catalog_base_defaults_to_request_host(aiohttp_client, make_hub):
    hub = await make_hub()
    hub.store.publish("t", "a", 1)
    c = await client_for(aiohttp_client, hub)
    doc = await (await c.get("/api/catalog")).json()
    assert doc["metrics"][0]["url"].startswith("http://127.0.0.1:")


async def test_status_page_and_api(aiohttp_client, make_hub):
    hub = await make_hub({"sources": {"gmail": {}, "outlook": {}}})
    await hub.sources["gmail"].poll_once()  # no secrets -> "not configured", not a crash
    c = await client_for(aiohttp_client, hub)
    page = await c.get("/")
    assert page.status == 200 and "Kublet hub" in await page.text()
    st = await (await c.get("/api/status")).json()
    gmail = next(s for s in st["sources"] if s["name"] == "gmail")
    assert gmail["status"] == "not configured" and "GMAIL_ADDRESS" in gmail["message"]
    assert any(s["name"] == "outlook" for s in st["sources"])


async def test_unknown_source_is_ignored(make_hub):
    hub = await make_hub({"sources": {"nonsense": {}, "gmail": {"enabled": False}}})
    assert hub.sources == {}


# ---- deny_from: containers on the NAS (Docker bridges) may not use the hub ---------------------

def test_deny_from_default_env_and_yaml():
    from ipaddress import ip_network

    from kublet_hub.config import parse

    assert parse({}, {}).deny_from == [ip_network("172.16.0.0/12")]
    assert parse({}, {"KUBLET_DENY_FROM": ""}).deny_from == [ip_network("172.16.0.0/12")]  # empty = unset
    assert parse({}, {"KUBLET_DENY_FROM": "none"}).deny_from == []
    assert parse({"hub": {"deny_from": "none"}}, {}).deny_from == []
    assert parse({}, {"KUBLET_DENY_FROM": "10.9.0.0/16, 172.30.99.0/24"}).deny_from == [
        ip_network("10.9.0.0/16"), ip_network("172.30.99.0/24")]
    assert parse({"hub": {"deny_from": ["192.0.2.0/24"]}}, {}).deny_from == [ip_network("192.0.2.0/24")]


async def test_deny_middleware_refuses_docker_bridge_clients(make_hub):
    from unittest import mock

    from aiohttp.test_utils import make_mocked_request
    from kublet_hub.web import deny_middleware

    hub = await make_hub({"hub": {"deny_from": ["172.16.0.0/12", "127.0.0.0/8"]}})
    app = make_app(hub, autostart=False)
    handled = []

    async def handler(request):
        handled.append(request.remote)
        return web.Response(text="ok")

    async def call(peer: str):
        transport = mock.Mock()
        transport.get_extra_info.side_effect = lambda k, d=None: (peer, 40000) if k == "peername" else d
        return await deny_middleware(make_mocked_request("GET", "/api/status", app=app, transport=transport), handler)

    r = await call("172.30.99.2")      # the frame's network
    assert r.status == 403 and json.loads(r.text) == {"error": "forbidden from this network"}
    assert (await call("192.168.1.88")).status == 200   # a LAN client
    assert (await call("127.0.0.1")).status == 200      # loopback (healthcheck) is never refused
    assert handled == ["192.168.1.88", "127.0.0.1"]
