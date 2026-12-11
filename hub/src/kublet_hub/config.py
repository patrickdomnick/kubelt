"""config.yml loading, per-metric overrides and warn/alert thresholds."""

from __future__ import annotations

import fnmatch
import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

STATUS_RANK = {"ok": 0, "warn": 1, "alert": 2}


def worst(*statuses: str | None) -> str:
    """The most severe of the given statuses ("ok" when none)."""
    best = "ok"
    for s in statuses:
        if s in STATUS_RANK and STATUS_RANK[s] > STATUS_RANK[best]:
            best = s
    return best


@dataclass
class MetricRule:
    """Overrides for one metric id (or a glob such as ``synology.*.free_pct``)."""

    label: str | None = None
    unit: str | None = None
    warn: float | None = None
    alert: float | None = None
    below: bool = False  # True: low values are bad (free space), default: high values are bad
    hidden: bool = False

    def status_for(self, value: float | None) -> str:
        if value is None:
            return "ok"
        if self.below:
            if self.alert is not None and value <= self.alert:
                return "alert"
            if self.warn is not None and value <= self.warn:
                return "warn"
        else:
            if self.alert is not None and value >= self.alert:
                return "alert"
            if self.warn is not None and value >= self.warn:
                return "warn"
        return "ok"


@dataclass
class GroupConfig:
    title: str
    metrics: list[str]


@dataclass
class Config:
    port: int = 8199
    data_dir: Path = Path("/data")
    public_url: str | None = None
    image_cache_seconds: int = 600
    sources: dict[str, dict[str, Any]] = field(default_factory=dict)
    rules: dict[str, MetricRule] = field(default_factory=dict)
    groups: dict[str, GroupConfig] = field(default_factory=dict)
    list_titles: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    # family photo cube (optional): the shared folder, the frame's state folder (read-only here,
    # for "last seen") and the frame's public https:// address (for the cube URL shown once)
    family_dir: Path | None = None
    frame_state_dir: Path | None = None
    frame_public_url: str | None = None
    # requests from these networks get 403 (default: Docker's bridge networks, so a container on
    # the NAS, e.g. the internet-facing frame, can't use the hub or its admin API)
    deny_from: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = field(default_factory=list)

    def rule(self, metric_id: str) -> MetricRule:
        """Exact match first, then the first glob that matches, else defaults."""
        if metric_id in self.rules:
            return self.rules[metric_id]
        for pattern, rule in self.rules.items():
            if any(c in pattern for c in "*?[") and fnmatch.fnmatchcase(metric_id, pattern):
                return rule
        return MetricRule()

    def secret(self, name: str) -> str | None:
        """A value from the environment (``.env`` via compose). Empty counts as unset."""
        value = self.env.get(name)
        return value if value else None


def _rule(raw: dict[str, Any]) -> MetricRule:
    def num(key: str) -> float | None:
        v = raw.get(key)
        return None if v is None else float(v)

    return MetricRule(
        label=raw.get("label"),
        unit=raw.get("unit"),
        warn=num("warn"),
        alert=num("alert"),
        below=bool(raw.get("below", False)),
        hidden=bool(raw.get("hidden", False)),
    )


DEFAULT_DENY_FROM = "172.16.0.0/12"  # Docker's default bridge address pool


def _networks(value: Any) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """"a, b" or a YAML list of CIDRs; "none" (or an empty list) means none. A bad entry is an
    error, not ignored."""
    if str(value).strip().lower() == "none":
        return []
    items = value if isinstance(value, list) else str(value or "").split(",")
    return [ipaddress.ip_network(str(i).strip(), strict=False) for i in items if str(i).strip()]


def parse(raw: dict[str, Any] | None, env: dict[str, str] | None = None) -> Config:
    raw = raw or {}
    hub = raw.get("hub") or {}
    cfg = Config(
        port=int(hub.get("port", 8199)),
        data_dir=Path(hub.get("data_dir", "/data")),
        public_url=(hub.get("public_url") or None),
        image_cache_seconds=int(hub.get("image_cache_seconds", 600)),
        sources={k: (v or {}) for k, v in (raw.get("sources") or {}).items()},
        env=dict(os.environ if env is None else env),
    )
    family = raw.get("family") or {}
    env_map = cfg.env
    family_dir = env_map.get("KUBE_FAMILY_DIR") or family.get("dir")
    state_dir = env_map.get("KUBLET_FRAME_STATE_DIR") or family.get("frame_state_dir")
    cfg.family_dir = Path(family_dir) if family_dir else None
    cfg.frame_state_dir = Path(state_dir) if state_dir else None
    cfg.frame_public_url = (env_map.get("KUBLET_PUBLIC_URL") or family.get("public_url") or "").rstrip("/") or None
    # empty counts as unset (as everywhere in .env); "none" turns the refusal off
    cfg.deny_from = _networks(env_map.get("KUBLET_DENY_FROM") or hub.get("deny_from", DEFAULT_DENY_FROM))
    for metric_id, rule in (raw.get("metrics") or {}).items():
        cfg.rules[str(metric_id)] = _rule(rule or {})
    for name, group in (raw.get("groups") or {}).items():
        group = group or {}
        cfg.groups[str(name)] = GroupConfig(
            title=str(group.get("title", name)),
            metrics=[str(m) for m in (group.get("metrics") or [])][:4],
        )
    for name, lst in (raw.get("lists") or {}).items():
        if lst and lst.get("title"):
            cfg.list_titles[str(name)] = str(lst["title"])
    return cfg


def load(path: str | Path | None = None, env: dict[str, str] | None = None) -> Config:
    """Read config.yml (path, $KUBLET_HUB_CONFIG, or ./config.yml). A missing file gives defaults."""
    env_map = dict(os.environ if env is None else env)
    p = Path(path or env_map.get("KUBLET_HUB_CONFIG") or "config.yml")
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) if p.exists() else {}
    cfg = parse(raw, env_map)
    if env_map.get("KUBLET_HUB_DATA"):
        cfg.data_dir = Path(env_map["KUBLET_HUB_DATA"])
    return cfg
