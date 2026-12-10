"""Generic metrics for the kubelt app: one value plus a history per name.

GET /api/metric/demo                      random walk, new point every 10 s
GET /api/metric?name=power                a pushed metric
GET /api/metric/push?name=power&value=3.2[&unit=kW]
                                          record a value (from any script, cron
                                          job or curl on your network)

Every response uses the shape the kubelt firmware expects by default:
    {"name": ..., "value": 21.4, "unit": "°C", "history": [...], "updated_at": ...}
"""

import math
import random
import threading
import time
from collections import deque

HISTORY = 60
DEMO_TICK = 10  # seconds per demo point

_lock = threading.Lock()
_metrics: dict[str, dict] = {}
_demo = {"points": deque(maxlen=HISTORY), "last_tick": 0.0, "value": 21.0}


def _first(query_params: dict, key: str) -> str | None:
    values = query_params.get(key) or []
    return values[0] if values else None


def _shape(name: str, m: dict) -> dict:
    hist = list(m["history"])
    return {
        "name": name,
        "value": hist[-1] if hist else None,
        "unit": m.get("unit", ""),
        "history": hist,
        "updated_at": m.get("updated_at"),
    }


def get_demo(**_kwargs) -> dict:
    """A slow sine wave with noise, so the chart has something to draw."""
    now = time.time()
    with _lock:
        pts = _demo["points"]
        if not pts:
            # Backfill a full chart on first request
            for i in range(HISTORY):
                t = now - (HISTORY - i) * DEMO_TICK
                pts.append(round(21 + 2 * math.sin(t / 300) + random.uniform(-0.3, 0.3), 2))
            _demo["last_tick"] = now
        while now - _demo["last_tick"] >= DEMO_TICK:
            _demo["last_tick"] += DEMO_TICK
            t = _demo["last_tick"]
            pts.append(round(21 + 2 * math.sin(t / 300) + random.uniform(-0.3, 0.3), 2))
        return _shape("demo", {"history": pts, "unit": "°C", "updated_at": int(_demo["last_tick"])})


def get_metric(query_params: dict, **_kwargs) -> dict | None:
    name = _first(query_params, "name")
    if not name:
        return {"error": "pass ?name=<metric>", "known": sorted(_metrics)}
    with _lock:
        m = _metrics.get(name)
        if m is None:
            return None  # 503: nothing pushed yet
        return _shape(name, m)


def push_metric(query_params: dict, log=None, **_kwargs) -> dict:
    name = _first(query_params, "name")
    raw = _first(query_params, "value")
    if not name or raw is None:
        return {"ok": False, "error": "pass ?name=<metric>&value=<number>"}
    try:
        value = float(raw)
    except ValueError:
        return {"ok": False, "error": f"value {raw!r} is not a number"}
    unit = _first(query_params, "unit")
    with _lock:
        m = _metrics.setdefault(name, {"history": deque(maxlen=HISTORY), "unit": ""})
        m["history"].append(value)
        if unit is not None:
            m["unit"] = unit
        m["updated_at"] = int(time.time())
    if log:
        log(f"metric {name} = {value}")
    return {"ok": True, "name": name, "value": value}


ROUTES = {
    "/api/metric/demo": get_demo,
    "/api/metric": get_metric,
    "/api/metric/push": push_metric,
}
