"""Matter attribute mapping and the source's client handling, against a fake matter_server client."""

import asyncio
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from conftest import fixture
from kublet_hub.sources.matter import MatterSource, map_node
from kublet_hub.web import make_app


def readings(node: dict, names=None) -> dict[str, Any]:
    return {r.metric_id: (r.value, r.unit, r.text, r.label) for r in map_node(node["node_id"], node["attributes"], names)}


def test_map_sensors():
    weather = fixture("matter_nodes.json")[0]
    assert readings(weather) == {
        "matter.balcony.temperature": (21.53, "°C", None, "Balcony Temperature"),
        "matter.balcony.humidity": (55.2, "%", None, "Balcony Humidity"),
    }


def test_map_eve_energy_uses_product_name_when_label_empty():
    eve = fixture("matter_nodes.json")[1]
    assert readings(eve) == {
        "matter.eve-energy.on": (1.0, "", "on", "Eve Energy On"),
        "matter.eve-energy.power": (54.25, "W", None, "Eve Energy Power"),
        "matter.eve-energy.energy": (12.5, "kWh", None, "Eve Energy Energy"),
        "matter.eve-energy.voltage": (231.0, "V", None, "Eve Energy Voltage"),
        "matter.eve-energy.current": (0.24, "A", None, "Eve Energy Current"),
    }


def test_map_standard_electrical_clusters_win_over_eve():
    plug = fixture("matter_nodes.json")[2]
    r = readings(plug)
    assert r["matter.smart-plug-mini.power"][:2] == (1520.0, "W")  # 1 520 000 mW, not Eve's 999
    assert r["matter.smart-plug-mini.voltage"][:2] == (229.8, "V")
    assert r["matter.smart-plug-mini.current"][:2] == (6.61, "A")
    assert r["matter.smart-plug-mini.energy"][:2] == (3250.0, "kWh")  # 3.25e9 mWh
    assert r["matter.smart-plug-mini.on"][2] == "off"


def test_map_bridged_endpoints_and_renames():
    bridge = fixture("matter_nodes.json")[3]
    assert set(readings(bridge)) == {"matter.hall-lamp.on", "matter.desk-lamp.on"}
    weather = fixture("matter_nodes.json")[0]
    assert set(readings(weather, {1: "Terrace"})) == {"matter.terrace.temperature", "matter.terrace.humidity"}
    assert set(readings(bridge, {"4/4": "Reading light"})) == {"matter.hall-lamp.on", "matter.reading-light.on"}


def test_map_duplicate_keys_get_endpoint_suffix():
    attrs = {"0/40/5": "Strip", "1/6/0": True, "2/6/0": False, "1/1026/0": None}
    assert {r.metric_id for r in map_node(9, attrs)} == {"matter.strip.on-1", "matter.strip.on-2"}


# ---- fake matter_server client ----------------------------------------------------------------

@dataclass
class FakeNode:
    node_id: int
    node_data: Any


@dataclass
class FakeClient:
    nodes: dict[int, FakeNode] = field(default_factory=dict)
    subscribers: list = field(default_factory=list)
    commissioned: list = field(default_factory=list)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    connected: bool = False

    async def connect(self):
        self.connected = True

    async def start_listening(self, init_ready=None):
        for raw in fixture("matter_nodes.json"):
            self.add(raw)
        if init_ready is not None:
            init_ready.set()
        await self.stop.wait()

    async def disconnect(self):
        self.connected = False
        self.stop.set()

    def add(self, raw):
        data = SimpleNamespace(node_id=raw["node_id"], available=raw["available"], attributes=dict(raw["attributes"]))
        self.nodes[raw["node_id"]] = FakeNode(raw["node_id"], data)

    def get_nodes(self):
        return list(self.nodes.values())

    def subscribe_events(self, callback, event_filter=None):
        self.subscribers.append(callback)
        return lambda: self.subscribers.remove(callback)

    def emit(self, event, data):
        for cb in self.subscribers:
            cb(SimpleNamespace(value=event), data)

    async def commission_with_code(self, code, network_only=False):
        self.commissioned.append((code, network_only))
        self.add({"node_id": 7, "available": True, "attributes": {"0/40/5": "Kitchen", "1/1026/0": 1999}})
        return SimpleNamespace(node_id=7)


@pytest.fixture
async def matter(make_hub):
    hub = await make_hub({"sources": {"matter": {"url": "ws://fake/ws", "interval": 0.05}},
                          "groups": {"climate": {"title": "Climate",
                                                 "metrics": ["matter.balcony.temperature", "matter.balcony.humidity"]}},
                          "metrics": {"matter.balcony.temperature": {"label": "Outside", "warn": 30}}})
    src: MatterSource = hub.sources["matter"]
    client = FakeClient()
    urls = []
    src.client_factory = lambda url, session: urls.append(url) or client
    task = asyncio.create_task(src.run())
    for _ in range(100):
        if src.state.status == "ok":
            break
        await asyncio.sleep(0.01)
    yield hub, src, client, urls
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_source_publishes_nodes_and_updates(matter):
    hub, src, client, urls = matter
    assert urls == ["ws://fake/ws"] and src.state.status == "ok"
    s = hub.store
    doc = s.metric_doc("matter.balcony.temperature")
    assert doc == {"label": "Outside", "value": 21.53, "unit": "°C", "status": "ok", "history": [21.53]}
    assert s.metric_doc("matter.eve-energy.on")["text"] == "on"
    assert s.metric_doc("matter.smart-plug-mini.power")["status"] == "warn"  # node unavailable
    assert s.tiles_doc("climate")["tiles"][1]["value"] == 55.2
    assert s.tiles_doc("matter.eve-energy")["title"] == "eve-energy"

    # a pushed attribute update republishes right away
    client.nodes[1].node_data.attributes["1/1026/0"] = 3120
    client.emit("attribute_updated", 3120)
    doc = s.metric_doc("matter.balcony.temperature")
    assert doc["value"] == 31.2 and doc["status"] == "warn"


async def test_source_reconnects_after_disconnect(matter):
    hub, src, client, urls = matter
    client.stop.set()  # server went away
    for _ in range(200):
        if len(urls) >= 2:
            break
        await asyncio.sleep(0.01)
    assert len(urls) >= 2


async def test_commission_endpoint(matter, aiohttp_client):
    hub, src, client, _ = matter
    c = await aiohttp_client(make_app(hub, autostart=False))
    admin = {"X-Kublet-Admin": "1"}  # the hub's CSRF guard
    r = await c.post("/api/matter/commission", json={"code": "3497-011-2332"}, headers=admin)
    assert r.status == 200 and await r.json() == {"node_id": 7}
    assert client.commissioned == [("34970112332", True)]
    assert hub.store.metric_doc("matter.kitchen.temperature")["value"] == 19.99

    form = aiohttp.FormData({"code": "MT:Y.K9042C00KA0648G00"}, default_to_multipart=True)
    r = await c.post("/api/matter/commission", data=form, headers=admin)
    assert r.status == 200 and client.commissioned[-1] == ("MT:Y.K9042C00KA0648G00", True)
    assert (await c.post("/api/matter/commission", json={"code": " "}, headers=admin)).status == 400


async def test_poll_forgets_removed_nodes(matter):
    hub, src, client, _ = matter
    del client.nodes[4]
    await src.poll()
    assert hub.store.metric_doc("matter.hall-lamp.on") is None
    assert hub.store.metric_doc("matter.balcony.temperature") is not None
