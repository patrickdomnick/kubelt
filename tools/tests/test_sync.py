"""Tests for 'dev sync': copying kubelt settings between cubes."""

import argparse
import json

import pytest

from kublet_dev import cli, network

SOURCE = {
    "name": "office",
    "rotate": 15,
    "brightness": 180,
    "screens": [{"title": "Power", "url": "http://10.0.0.5:8198/api/metric?name=power"}],
}


def _args(source, targets=(), save=None, dry_run=False):
    return argparse.Namespace(source=source, targets=list(targets), save=save, dry_run=dry_run)


@pytest.fixture
def cubes(monkeypatch):
    """Three registered cubes with in-memory settings; returns the store."""
    store = {
        "10.0.0.1": dict(SOURCE),
        "10.0.0.2": {"name": "kitchen", "rotate": 10, "brightness": 200, "screens": []},
        "10.0.0.3": {"name": "desk", "rotate": 10, "brightness": 200, "screens": []},
    }
    monkeypatch.setattr(
        cli, "load_devices",
        lambda: {"office": "10.0.0.1", "kitchen": "10.0.0.2", "desk": "10.0.0.3", "_default": "office"},
    )
    monkeypatch.setattr(cli, "read_settings", lambda ip: json.loads(json.dumps(store[ip])) if ip in store else None)

    def write(ip, settings):
        store[ip] = settings
        return True, "applied"

    monkeypatch.setattr(cli, "write_settings", write)
    return store


def test_sync_copies_to_all_others_and_keeps_names(cubes):
    cli.cmd_sync(_args("office"))
    for ip, name in (("10.0.0.2", "kitchen"), ("10.0.0.3", "desk")):
        assert cubes[ip]["name"] == name
        assert cubes[ip]["screens"] == SOURCE["screens"]
        assert cubes[ip]["rotate"] == 15
    assert cubes["10.0.0.1"] == SOURCE


def test_sync_only_named_targets(cubes):
    cli.cmd_sync(_args("office", ["kitchen"]))
    assert cubes["10.0.0.2"]["screens"] == SOURCE["screens"]
    assert cubes["10.0.0.3"]["screens"] == []


def test_sync_dry_run_writes_nothing(cubes):
    cli.cmd_sync(_args("office", dry_run=True))
    assert cubes["10.0.0.2"]["screens"] == []


def test_sync_unreachable_target_fails_but_updates_the_rest(cubes):
    del cubes["10.0.0.3"]
    with pytest.raises(SystemExit):
        cli.cmd_sync(_args("office"))
    assert cubes["10.0.0.2"]["screens"] == SOURCE["screens"]


def test_sync_save_and_restore_from_file(cubes, tmp_path):
    backup = tmp_path / "new-folder" / "cubes.json"  # folder created on save
    cli.cmd_sync(_args("office", ["kitchen"], save=str(backup)))
    assert json.loads(backup.read_text(encoding="utf-8"))["screens"] == SOURCE["screens"]

    cubes["10.0.0.3"]["screens"] = []
    cli.cmd_sync(_args(str(backup), ["desk"]))
    assert cubes["10.0.0.3"]["screens"] == SOURCE["screens"]
    assert cubes["10.0.0.3"]["name"] == "desk"


def test_sync_unknown_device_exits(cubes):
    with pytest.raises(SystemExit):
        cli.cmd_sync(_args("nope"))


def test_read_settings_rejects_non_kubelt(monkeypatch):
    class Resp:
        def __init__(self, body):
            self.body = body

        def read(self):
            return self.body

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    monkeypatch.setattr(network.urllib.request, "urlopen", lambda *_a, **_k: Resp(b'{"server_url":""}'))
    assert network.read_settings("10.0.0.9") is None
    monkeypatch.setattr(network.urllib.request, "urlopen", lambda *_a, **_k: Resp(json.dumps(SOURCE).encode()))
    assert network.read_settings("10.0.0.9") == SOURCE
