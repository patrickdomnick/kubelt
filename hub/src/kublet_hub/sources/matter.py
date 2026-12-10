"""Matter (Apple Home devices, shared via multi-admin) through python-matter-server.

The hub is a second Matter controller: pair a device from the hub page with a pairing code the
Home app generates (Accessory > Turn On Pairing Mode). Numeric attributes become metrics
``matter.<node-label>.<attr>``:

======================================  ===============  =======================
cluster / attribute                     metric attr      conversion
======================================  ===============  =======================
TemperatureMeasurement.MeasuredValue    temperature      /100 -> °C
RelativeHumidity.MeasuredValue          humidity         /100 -> %
ElectricalPowerMeasurement.ActivePower  power            mW -> W
  .Voltage / .ActiveCurrent             voltage/current  mV -> V, mA -> A
ElectricalEnergyMeasurement.Cumulative  energy           mWh -> kWh
  EnergyImported
OnOff.OnOff                             on               1/0, text on/off
Eve Watt / WattAccumulated / Voltage /  power/energy/    already W, kWh, V, A
  Current (cluster 0x130AFC01)          voltage/current
======================================  ===============  =======================

Node labels come from ``sources.matter.nodes`` (node id -> label) in config, else the device's
NodeLabel, else its ProductName. Bridged endpoints use their own label.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Callable

from .base import Source, SourceError, slug

log = logging.getLogger("kublet_hub.sources.matter")

BASIC_INFO = 0x0028
BRIDGED_INFO = 0x0039
NODE_LABEL, PRODUCT_NAME = 5, 3
EVE = 0x130AFC01


def _div(n: float) -> Callable[[Any], float | None]:
    return lambda v: None if v is None else float(v) / n


def _energy(v: Any) -> float | None:
    """EnergyMeasurementStruct: raw TLV dict {"0": mWh, ...} (or a named dict)."""
    if isinstance(v, dict):
        mwh = v.get("0", v.get("energy"))
        return None if mwh is None else float(mwh) / 1e6
    return None


def _float(v: Any) -> float | None:
    return None if v is None else float(v)


# (cluster, attribute) -> (attr key, unit, converter, label). Order matters: standard clusters
# come first, so an Eve plug that exposes both is read from the standard cluster.
ATTRIBUTES: list[tuple[int, int, str, str, Callable[[Any], float | None], str]] = [
    (0x0402, 0, "temperature", "°C", _div(100), "Temperature"),
    (0x0405, 0, "humidity", "%", _div(100), "Humidity"),
    (0x0090, 8, "power", "W", _div(1000), "Power"),
    (0x0090, 4, "voltage", "V", _div(1000), "Voltage"),
    (0x0090, 5, "current", "A", _div(1000), "Current"),
    (0x0091, 1, "energy", "kWh", _energy, "Energy"),
    (0x0006, 0, "on", "", lambda v: None if v is None else float(bool(v)), "On"),
    (EVE, 0x130A000A, "power", "W", _float, "Power"),
    (EVE, 0x130A000B, "energy", "kWh", _float, "Energy"),
    (EVE, 0x130A0008, "voltage", "V", _float, "Voltage"),
    (EVE, 0x130A0009, "current", "A", _float, "Current"),
]


@dataclass
class Reading:
    metric_id: str
    label: str
    value: float
    unit: str
    text: str | None = None


def node_label(node_id: int, attributes: dict[str, Any], names: dict[Any, str]) -> str:
    for key in (node_id, str(node_id)):
        if key in names:
            return str(names[key])
    for attr in (NODE_LABEL, PRODUCT_NAME):
        v = attributes.get(f"0/{BASIC_INFO}/{attr}")
        if v:
            return str(v)
    return f"node-{node_id}"


def map_node(node_id: int, attributes: dict[str, Any], names: dict[Any, str] | None = None) -> list[Reading]:
    """Turn one node's raw attribute dict (``"endpoint/cluster/attribute": value``) into readings."""
    names = names or {}
    base_label = node_label(node_id, attributes, names)
    found: dict[tuple[int, str], tuple[float, str, str]] = {}
    for cluster, attr, key, unit, conv, nice in ATTRIBUTES:
        suffix = f"/{cluster}/{attr}"
        for path, raw in attributes.items():
            if not path.endswith(suffix):
                continue
            try:
                endpoint = int(path.split("/", 1)[0])
                value = conv(raw)
            except (TypeError, ValueError):
                continue
            if value is None or (endpoint, key) in found:
                continue
            found[(endpoint, key)] = (value, unit, nice)
    if not found:
        return []
    # endpoint label: a bridged device's own label, else the node's
    ep_label: dict[int, str] = {}
    for endpoint, _ in found:
        own = None
        if f"{node_id}/{endpoint}" in names:
            own = names[f"{node_id}/{endpoint}"]
        else:
            for attr in (NODE_LABEL, PRODUCT_NAME):
                v = attributes.get(f"{endpoint}/{BRIDGED_INFO}/{attr}")
                if v:
                    own = v
                    break
        ep_label[endpoint] = str(own) if own else base_label
    key_count: dict[tuple[str, str], int] = {}
    for (endpoint, key) in found:
        k = (ep_label[endpoint], key)
        key_count[k] = key_count.get(k, 0) + 1
    readings = []
    for (endpoint, key), (value, unit, nice) in sorted(found.items()):
        label = ep_label[endpoint]
        attr_id = key if key_count[(label, key)] == 1 else f"{key}-{endpoint}"
        readings.append(Reading(
            metric_id=f"matter.{slug(label)}.{attr_id}",
            label=f"{label} {nice}",
            value=value,
            unit=unit,
            text=("on" if value else "off") if key == "on" else None,
        ))
    return readings


def default_client_factory(url: str, session: Any) -> Any:
    from matter_server.client import MatterClient

    return MatterClient(url, session)


class MatterSource(Source):
    name = "matter"
    default_interval = 15.0  # reconnect delay; values arrive as push events
    client_factory: Callable[[str, Any], Any] = staticmethod(default_client_factory)

    def __init__(self, hub, cfg):
        super().__init__(hub, cfg)
        self.client: Any = None
        self.names: dict[Any, str] = {k: str(v) for k, v in (cfg.get("nodes") or {}).items()}

    @property
    def url(self) -> str:
        return str(self.cfg.get("url", "ws://127.0.0.1:5580/ws"))

    def publish_nodes(self) -> list[str]:
        """Publish every known node's readings; returns the metric ids written."""
        if self.client is None:
            raise SourceError(f"not connected to matter-server at {self.url}")
        ids: list[str] = []
        for node in self.client.get_nodes():
            node_data = getattr(node, "node_data", node)
            readings = map_node(node.node_id, node_data.attributes, self.names)
            available = getattr(node_data, "available", True)
            by_label: dict[str, list[str]] = {}
            for r in readings:
                self.publish(r.metric_id, r.value, text=r.text, unit=r.unit, label=r.label,
                             status="ok" if available else "warn")
                ids.append(r.metric_id)
                by_label.setdefault(r.metric_id.split(".")[1], []).append(r.metric_id)
            for label, mids in by_label.items():
                self.publish_group(f"matter.{label}", label, mids[:4])
        return ids

    async def poll(self) -> None:
        ids = self.publish_nodes()
        self.store.forget_source(self.name, set(ids))

    def _on_event(self, event: Any, data: Any) -> None:
        name = getattr(event, "value", str(event))
        if name in ("attribute_updated", "node_added", "node_updated", "node_removed"):
            try:
                self.publish_nodes()
            except Exception as exc:  # noqa: BLE001
                log.warning("matter: %s", exc)

    async def connect(self) -> asyncio.Task:
        client = self.client_factory(self.url, self.http)
        await client.connect()
        ready = asyncio.Event()
        listen = asyncio.create_task(client.start_listening(ready))
        waiter = asyncio.create_task(ready.wait())
        done, _ = await asyncio.wait({listen, waiter}, timeout=60, return_when=asyncio.FIRST_COMPLETED)
        if waiter not in done:
            waiter.cancel()
            listen.cancel()
            if listen in done and listen.exception():
                raise listen.exception()  # type: ignore[misc]
            raise SourceError("matter-server did not send its node list")
        self.client = client
        client.subscribe_events(self._on_event)
        return listen

    async def run(self) -> None:
        while True:
            listen = None
            try:
                listen = await self.connect()
                await self.poll_once()
                await listen
                raise SourceError("matter-server connection closed")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.state.status = "error"
                self.state.message = str(exc) or type(exc).__name__
                log.warning("matter: %s", self.state.message)
            finally:
                if listen is not None and not listen.done():
                    listen.cancel()
                if self.client is not None:
                    try:
                        await self.client.disconnect()
                    except Exception:  # noqa: BLE001
                        pass
                    self.client = None
            await asyncio.sleep(self.interval)

    async def commission(self, code: str) -> dict[str, Any]:
        """Pair a device with a Matter pairing code (multi-admin: the device is already on the
        network, so discovery is network-only)."""
        if self.client is None:
            raise SourceError(f"not connected to matter-server at {self.url}")
        code = code.strip()
        if not code.upper().startswith("MT:"):  # manual code "1234-567-8901": digits only
            code = "".join(ch for ch in code if ch.isdigit())
        if not code:
            raise SourceError("empty pairing code")
        node = await self.client.commission_with_code(code, network_only=True)
        node_id = getattr(node, "node_id", None)
        self.publish_nodes()
        return {"node_id": node_id}
