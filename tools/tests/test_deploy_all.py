"""Tests for the firmware size guard and `deploy --all`."""

import argparse
from unittest.mock import patch

import pytest

from kublet_dev import cli
from kublet_dev.build import (
    OTA_SLOT_BYTES,
    app_version,
    check_firmware_size,
    max_firmware_size,
)


def make_app(tmp_path, ini_extra="", version="1.2.3", size=1000):
    app = tmp_path / "apps" / "demo"
    (app / "src").mkdir(parents=True)
    (app / "platformio.ini").write_text(f"[env:esp32dev]\n{ini_extra}\n", encoding="utf-8")
    if version:
        (app / "src" / "app.h").write_text(f'#define DEMO_VERSION "{version}"\n', encoding="utf-8")
    fw = app / ".pio" / "build" / "esp32dev" / "firmware.bin"
    fw.parent.mkdir(parents=True)
    fw.write_bytes(b"\0" * size)
    return app, fw


# --- size guard -------------------------------------------------------------


def test_max_size_defaults_to_ota_slot(tmp_path):
    app, _ = make_app(tmp_path)
    assert max_firmware_size(app) == OTA_SLOT_BYTES == 1310720


def test_max_size_from_ini_comment(tmp_path):
    app, _ = make_app(tmp_path, "; kublet-max-size = 1240000")
    assert max_firmware_size(app) == 1240000


def test_max_size_never_above_slot(tmp_path):
    app, _ = make_app(tmp_path, "; kublet-max-size = 9999999")
    assert max_firmware_size(app) == OTA_SLOT_BYTES


def test_size_guard_passes_under_limit(tmp_path, capsys):
    app, fw = make_app(tmp_path, "; kublet-max-size = 2000", size=1500)
    check_firmware_size(app, fw)
    assert "under the 2,000-byte limit" in capsys.readouterr().out


def test_size_guard_fails_over_limit(tmp_path):
    app, fw = make_app(tmp_path, "; kublet-max-size = 2000", size=2001)
    with pytest.raises(SystemExit):
        check_firmware_size(app, fw)


def test_kubelt_declares_a_limit_with_headroom():
    """The real kubelt app keeps a margin below the OTA slot."""
    app = cli.APPS_DIR / "kubelt"
    assert max_firmware_size(app) < OTA_SLOT_BYTES
    assert app_version(app)


def test_app_version(tmp_path):
    app, _ = make_app(tmp_path, version="0.2.0")
    assert app_version(app) == "0.2.0"
    app2, _ = make_app(tmp_path / "x", version=None)
    assert app_version(app2) is None


# --- deploy --all -----------------------------------------------------------


def deploy_args(**kw):
    base = dict(app="demo", device=None, ip=None, skip_build=True, all=True)
    base.update(kw)
    return argparse.Namespace(**base)


DEVICES = {"_default": "b", "a": "10.0.0.1", "b": "10.0.0.2", "c": "10.0.0.3"}


def test_deploy_all_sends_to_every_cube_in_order(tmp_path):
    app, fw = make_app(tmp_path)
    sent = []
    with patch.object(cli, "resolve_app_dir", return_value=app), \
         patch.object(cli, "load_devices", return_value=DEVICES), \
         patch.object(cli, "ota_send", side_effect=lambda ip, f, n: sent.append(ip)), \
         patch.object(cli, "wait_for_version", return_value="1.2.3"):
        cli.cmd_deploy(deploy_args())
    assert sent == ["10.0.0.1", "10.0.0.2", "10.0.0.3"]


def test_deploy_all_stops_at_first_failed_upload(tmp_path, capsys):
    app, fw = make_app(tmp_path)
    sent = []

    def fake_send(ip, f, n):
        sent.append(ip)
        if ip == "10.0.0.2":
            raise SystemExit(1)

    with patch.object(cli, "resolve_app_dir", return_value=app), \
         patch.object(cli, "load_devices", return_value=DEVICES), \
         patch.object(cli, "ota_send", side_effect=fake_send), \
         patch.object(cli, "wait_for_version", return_value="1.2.3"), \
         pytest.raises(SystemExit) as exc:
        cli.cmd_deploy(deploy_args())
    assert exc.value.code == 1
    assert sent == ["10.0.0.1", "10.0.0.2"]  # c never touched
    out = capsys.readouterr().out
    assert "Updated: a" in out and "Not updated: b, c" in out


def test_deploy_all_stops_when_version_did_not_change(tmp_path):
    app, fw = make_app(tmp_path)
    sent = []
    with patch.object(cli, "resolve_app_dir", return_value=app), \
         patch.object(cli, "load_devices", return_value=DEVICES), \
         patch.object(cli, "ota_send", side_effect=lambda ip, f, n: sent.append(ip)), \
         patch.object(cli, "wait_for_version", return_value="1.0.0"), \
         pytest.raises(SystemExit):
        cli.cmd_deploy(deploy_args())
    assert sent == ["10.0.0.1"]


def test_deploy_all_accepts_cube_without_status_endpoint(tmp_path):
    app, fw = make_app(tmp_path)
    with patch.object(cli, "resolve_app_dir", return_value=app), \
         patch.object(cli, "load_devices", return_value={"a": "10.0.0.1"}), \
         patch.object(cli, "ota_send"), \
         patch.object(cli, "wait_for_version", return_value=None):
        cli.cmd_deploy(deploy_args())


def test_deploy_all_refuses_a_device_name(tmp_path):
    app, fw = make_app(tmp_path)
    with patch.object(cli, "resolve_app_dir", return_value=app), \
         pytest.raises(SystemExit) as exc:
        cli.cmd_deploy(deploy_args(device="a"))
    assert exc.value.code == 2


def test_deploy_all_refuses_an_oversized_image(tmp_path):
    app, fw = make_app(tmp_path, "; kublet-max-size = 500", size=600)
    with patch.object(cli, "resolve_app_dir", return_value=app), \
         patch.object(cli, "load_devices", return_value=DEVICES), \
         patch.object(cli, "ota_send") as send, \
         pytest.raises(SystemExit):
        cli.cmd_deploy(deploy_args())
    send.assert_not_called()


def test_single_deploy_uses_registry(tmp_path):
    app, fw = make_app(tmp_path)
    with patch.object(cli, "resolve_app_dir", return_value=app), \
         patch.object(cli, "resolve_device_ip", return_value="10.0.0.9"), \
         patch.object(cli, "ota_send") as send, \
         patch.object(cli, "wait_for_version", return_value="1.2.3"):
        cli.cmd_deploy(deploy_args(all=False, device="x"))
    assert send.call_args[0][0] == "10.0.0.9"
