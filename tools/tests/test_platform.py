"""Tests for the cross-platform (Windows/Linux/macOS) helpers."""

import subprocess
from types import SimpleNamespace

import pytest

from kublet_dev import config, flash, network


def _port(device, vid=None, pid=None):
    return SimpleNamespace(device=device, vid=vid, pid=pid)


def test_detect_serial_port_finds_cp210x_on_windows(monkeypatch):
    ports = [_port("COM3"), _port("COM7", 0x10C4, 0xEA60), _port("COM4", 0x1234, 0x5678)]
    monkeypatch.setattr("serial.tools.list_ports.comports", lambda: ports)
    assert flash.detect_serial_port() == "COM7"


def test_detect_serial_port_prefers_cu_on_macos(monkeypatch):
    ports = [
        _port("/dev/tty.usbserial-0001", 0x10C4, 0xEA60),
        _port("/dev/cu.usbserial-0001", 0x10C4, 0xEA60),
    ]
    monkeypatch.setattr("serial.tools.list_ports.comports", lambda: ports)
    assert flash.detect_serial_port() == "/dev/cu.usbserial-0001"


def test_detect_serial_port_accepts_ch340(monkeypatch):
    monkeypatch.setattr(
        "serial.tools.list_ports.comports", lambda: [_port("/dev/ttyUSB0", 0x1A86, 0x7523)]
    )
    assert flash.detect_serial_port() == "/dev/ttyUSB0"


def test_detect_serial_port_exits_when_nothing_matches(monkeypatch, tmp_path):
    monkeypatch.setattr("serial.tools.list_ports.comports", lambda: [_port("COM1")])
    monkeypatch.setattr(flash, "Path", lambda p: tmp_path / "no-dev")
    with pytest.raises(SystemExit):
        flash.detect_serial_port()


def test_get_local_ip_returns_ipv4():
    ip = config.get_local_ip()
    # A machine without any network returns None; otherwise a dotted quad
    if ip is not None:
        parts = ip.split(".")
        assert len(parts) == 4 and all(p.isdigit() for p in parts)
        assert not ip.startswith("127.")


@pytest.mark.parametrize(
    "platform, flag",
    [("win32", "-n"), ("darwin", "-c"), ("linux", "-c")],
)
def test_ping_uses_platform_flags(monkeypatch, platform, flag):
    calls = []

    def fake_run(cmd, **_kw):
        calls.append(cmd)
        out = "Reply from 10.0.0.9: bytes=32 time=3ms TTL=64\n" if platform == "win32" else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(network.sys, "platform", platform)
    monkeypatch.setattr(network.subprocess, "run", fake_run)
    assert network.ping_device("10.0.0.9", count=2)
    assert calls[0][:3] == ["ping", flag, "2"]


def test_windows_ping_unreachable_counts_as_failure(monkeypatch):
    # Windows ping exits 0 for "Destination host unreachable"
    def fake_run(cmd, **_kw):
        out = "Reply from 10.0.0.1: Destination host unreachable.\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(network.sys, "platform", "win32")
    monkeypatch.setattr(network.subprocess, "run", fake_run)
    assert not network.ping_device("10.0.0.9")


def test_find_pio_falls_back_to_windows_penv(monkeypatch, tmp_path):
    exe = tmp_path / ".platformio" / "penv" / "Scripts" / "pio.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    monkeypatch.setattr(config.shutil, "which", lambda _name: None)
    monkeypatch.setattr(config.Path, "home", lambda: tmp_path)
    assert config.find_pio() == str(exe)
