"""Last value + 60-point history per metric, plus lists and tile groups, persisted in SQLite.

Sources publish into the store; the web layer renders the cube documents from it. Everything is
written through to SQLite so values and history survive a container restart.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import Config, worst

HISTORY = 60
MAX_TILES = 4
MAX_ITEMS = 6

SCHEMA = """
CREATE TABLE IF NOT EXISTS metrics (
    id TEXT PRIMARY KEY, source TEXT, label TEXT, value REAL, text TEXT, unit TEXT,
    status TEXT, history TEXT, history_at REAL, updated_at REAL
);
CREATE TABLE IF NOT EXISTS lists (
    name TEXT PRIMARY KEY, source TEXT, title TEXT, items TEXT, updated_at REAL
);
CREATE TABLE IF NOT EXISTS groups (
    name TEXT PRIMARY KEY, source TEXT, title TEXT, metrics TEXT, updated_at REAL
);
"""


@dataclass
class Metric:
    id: str
    source: str
    label: str
    value: float | None = None
    text: str | None = None
    unit: str = ""
    status: str = "ok"  # status the source itself reported (e.g. a degraded disk)
    history: list[float] = field(default_factory=list)
    history_at: float = 0.0  # when the last history point was started
    updated_at: float = 0.0


@dataclass
class ListDoc:
    name: str
    source: str
    title: str
    items: list[dict[str, str]]
    updated_at: float = 0.0


@dataclass
class Group:
    name: str
    source: str
    title: str
    metrics: list[str]
    updated_at: float = 0.0


def _clean_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return float(value) if isinstance(value, bool) else None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return round(f, 2)


def _json_number(f: float | None) -> float | int | None:
    if f is None:
        return None
    return int(f) if f == int(f) and abs(f) < 1e15 else f


class Store:
    def __init__(
        self,
        path: str | Path,
        config: Config,
        history_seconds: float = 60.0,
        clock: Callable[[], float] = time.time,
    ):
        self.config = config
        self.history_seconds = history_seconds
        self.clock = clock
        self.metrics: dict[str, Metric] = {}
        self.lists: dict[str, ListDoc] = {}
        self.groups: dict[str, Group] = {}
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.executescript(SCHEMA)
        self._load()

    # ---- persistence -------------------------------------------------------------------------

    def _load(self) -> None:
        for row in self.db.execute(
            "SELECT id, source, label, value, text, unit, status, history, history_at, updated_at FROM metrics"
        ):
            m = Metric(
                id=row[0], source=row[1], label=row[2], value=row[3], text=row[4], unit=row[5] or "",
                status=row[6] or "ok", history=json.loads(row[7] or "[]"), history_at=row[8] or 0.0,
                updated_at=row[9] or 0.0,
            )
            self.metrics[m.id] = m
        for row in self.db.execute("SELECT name, source, title, items, updated_at FROM lists"):
            self.lists[row[0]] = ListDoc(row[0], row[1], row[2], json.loads(row[3] or "[]"), row[4] or 0.0)
        for row in self.db.execute("SELECT name, source, title, metrics, updated_at FROM groups"):
            self.groups[row[0]] = Group(row[0], row[1], row[2], json.loads(row[3] or "[]"), row[4] or 0.0)

    def _save_metric(self, m: Metric) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO metrics VALUES (?,?,?,?,?,?,?,?,?,?)",
            (m.id, m.source, m.label, m.value, m.text, m.unit, m.status, json.dumps(m.history),
             m.history_at, m.updated_at),
        )
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ---- publishing (called by sources) ------------------------------------------------------

    def publish(
        self,
        source: str,
        metric_id: str,
        value: Any = None,
        *,
        text: str | None = None,
        unit: str | None = None,
        label: str | None = None,
        status: str = "ok",
    ) -> Metric:
        """Set a metric's current value. Numbers also feed the history (one point per
        ``history_seconds``; within that window the newest point is replaced)."""
        now = self.clock()
        num = _clean_number(value)
        m = self.metrics.get(metric_id)
        if m is None:
            m = Metric(id=metric_id, source=source, label=label or metric_id)
            self.metrics[metric_id] = m
        m.source = source
        if label:
            m.label = label
        m.value = num
        m.text = text
        if unit is not None:  # None keeps the previous unit
            m.unit = unit
        m.status = status if status in ("ok", "warn", "alert") else "ok"
        m.updated_at = now
        if num is not None:
            if m.history and now - m.history_at < self.history_seconds:
                m.history[-1] = num
            else:
                m.history.append(num)
                m.history_at = now
            del m.history[:-HISTORY]
        self._save_metric(m)
        return m

    def publish_list(self, source: str, name: str, title: str, items: list[dict[str, str] | str]) -> None:
        """Store a full list. Items are ``{"text", "status"}`` dicts or plain strings."""
        norm = []
        for item in items:
            if isinstance(item, str):
                norm.append({"text": item, "status": "ok"})
            else:
                norm.append({"text": str(item.get("text", "")), "status": item.get("status") or "ok"})
        doc = ListDoc(name, source, title, norm, self.clock())
        self.lists[name] = doc
        self.db.execute(
            "INSERT OR REPLACE INTO lists VALUES (?,?,?,?,?)",
            (name, source, title, json.dumps(norm), doc.updated_at),
        )
        self.db.commit()

    def publish_group(self, source: str, name: str, title: str, metric_ids: list[str]) -> None:
        g = Group(name, source, title, list(metric_ids), self.clock())
        self.groups[name] = g
        self.db.execute(
            "INSERT OR REPLACE INTO groups VALUES (?,?,?,?,?)",
            (name, source, title, json.dumps(g.metrics), g.updated_at),
        )
        self.db.commit()

    def forget_source(self, source: str, keep: set[str]) -> None:
        """Drop metrics of ``source`` that are not in ``keep`` (e.g. a removed Matter node)."""
        gone = [mid for mid, m in self.metrics.items() if m.source == source and mid not in keep]
        for mid in gone:
            del self.metrics[mid]
            self.db.execute("DELETE FROM metrics WHERE id = ?", (mid,))
        if gone:
            self.db.commit()

    # ---- cube documents ----------------------------------------------------------------------

    def status_of(self, m: Metric) -> str:
        return worst(m.status, self.config.rule(m.id).status_for(m.value))

    def label_of(self, m: Metric) -> str:
        return self.config.rule(m.id).label or m.label

    def unit_of(self, m: Metric) -> str:
        rule_unit = self.config.rule(m.id).unit
        return m.unit if rule_unit is None else rule_unit

    def metric_doc(self, metric_id: str) -> dict[str, Any] | None:
        """``{"label","value","text"?,"unit","status","history"}``."""
        m = self.metrics.get(metric_id)
        if m is None:
            return None
        doc: dict[str, Any] = {
            "label": self.label_of(m),
            "value": _json_number(m.value),
        }
        if m.text is not None:
            doc["text"] = m.text
        doc["unit"] = self.unit_of(m)
        doc["status"] = self.status_of(m)
        doc["history"] = [_json_number(v) for v in m.history]
        return doc

    def group(self, name: str) -> Group | None:
        cfg = self.config.groups.get(name)
        if cfg is not None:
            return Group(name, "config", cfg.title, cfg.metrics)
        return self.groups.get(name)

    def all_groups(self) -> dict[str, Group]:
        out = dict(self.groups)
        for name in self.config.groups:
            out[name] = self.group(name)  # type: ignore[assignment]
        return out

    def tiles_doc(self, name: str) -> dict[str, Any] | None:
        """``{"title","tiles":[{"label","value","unit","status"}]}`` with at most 4 tiles.
        A tile's value is the number, or the text for non-numeric metrics."""
        g = self.group(name)
        if g is None:
            return None
        tiles = []
        for mid in g.metrics[:MAX_TILES]:
            m = self.metrics.get(mid)
            if m is None:
                tiles.append({"label": self.config.rule(mid).label or mid.rsplit(".", 1)[-1],
                              "value": None, "unit": "", "status": "ok"})
                continue
            value: Any = _json_number(m.value) if m.value is not None else m.text
            tiles.append({"label": self.label_of(m), "value": value, "unit": self.unit_of(m),
                          "status": self.status_of(m)})
        return {"title": g.title, "tiles": tiles}

    def list_doc(self, name: str) -> dict[str, Any] | None:
        """``{"title","items":[{"text","status"}],"more":n}`` with at most 6 items."""
        lst = self.lists.get(name)
        if lst is None:
            return None
        return {
            "title": self.config.list_titles.get(name, lst.title),
            "items": [dict(i) for i in lst.items[:MAX_ITEMS]],
            "more": max(0, len(lst.items) - MAX_ITEMS),
        }

    def visible_metrics(self) -> list[Metric]:
        return sorted(
            (m for m in self.metrics.values() if not self.config.rule(m.id).hidden),
            key=lambda m: m.id,
        )
