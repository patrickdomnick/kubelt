"""Tests for `tools/dev publish`: firmware for managed cubes in the shared folder."""

import argparse
import hashlib
import json
from unittest.mock import patch

import pytest

from kublet_dev import cli
from kublet_dev.publish import copy_channel, firmware_dir, publish, read_manifest


def image(size=4096, fill=b"\x01"):
    return b"\xe9" + fill * (size - 1)


def make_fw(tmp_path, data=None, name="firmware.bin"):
    fw = tmp_path / name
    fw.write_bytes(data or image())
    return fw


def test_publish_writes_bin_and_manifest(tmp_path):
    root = tmp_path / "share"
    data = image(5000)
    m = publish(make_fw(tmp_path, data), root, "test", "kubelt", "0.3.0")
    out = root / "published" / "firmware" / "test"
    assert m == {"version": "0.3.0", "size": 5000, "sha256": hashlib.sha256(data).hexdigest(),
                 "file": "kubelt-0.3.0.bin"}
    assert json.loads((out / "manifest.json").read_text()) == m
    assert (out / "kubelt-0.3.0.bin").read_bytes() == data
    assert not list(out.glob(".*.tmp"))


def test_publish_replaces_the_previous_build(tmp_path):
    root = tmp_path / "share"
    publish(make_fw(tmp_path, image(100, b"\x01")), root, "test", "kubelt", "0.3.0")
    publish(make_fw(tmp_path, image(100, b"\x02")), root, "test", "kubelt", "0.3.1")
    out = firmware_dir(root, "test")
    assert sorted(p.name for p in out.glob("*.bin")) == ["kubelt-0.3.1.bin"]
    assert read_manifest(root, "test")["version"] == "0.3.1"


def test_channels_are_separate(tmp_path):
    root = tmp_path / "share"
    publish(make_fw(tmp_path), root, "test", "kubelt", "0.3.1")
    assert read_manifest(root, "stable") is None


def test_rejects_non_firmware(tmp_path):
    with pytest.raises(ValueError, match="not an ESP32 app image"):
        publish(make_fw(tmp_path, b"\x89PNG...."), tmp_path / "s", "test", "kubelt", "0.3.0")


@pytest.mark.parametrize("channel", ["", "../x", "Stable", "a/b", "x" * 40])
def test_rejects_bad_channel_names(tmp_path, channel):
    with pytest.raises(ValueError, match="bad channel"):
        publish(make_fw(tmp_path), tmp_path / "s", channel, "kubelt", "0.3.0")


def test_rejects_bad_versions(tmp_path):
    with pytest.raises(ValueError, match="bad version"):
        publish(make_fw(tmp_path), tmp_path / "s", "test", "kubelt", "0.3.0/../x")


def test_promote_copies_exactly(tmp_path):
    root = tmp_path / "share"
    publish(make_fw(tmp_path, image(300, b"\x07")), root, "stable", "kubelt", "0.2.9")
    m = publish(make_fw(tmp_path, image(300, b"\x08")), root, "test", "kubelt", "0.3.0")
    assert copy_channel(root, "test", "stable") == m
    out = firmware_dir(root, "stable")
    assert sorted(p.name for p in out.glob("*.bin")) == ["kubelt-0.3.0.bin"]
    assert (out / "kubelt-0.3.0.bin").read_bytes() == image(300, b"\x08")


def test_promote_from_empty_channel_fails(tmp_path):
    with pytest.raises(ValueError, match="nothing published"):
        copy_channel(tmp_path, "test", "stable")


# --- CLI -----------------------------------------------------------------------


def args(**kw):
    base = dict(app="kubelt", channel="test", promote=None, to=None, skip_build=True)
    base.update(kw)
    return argparse.Namespace(**base)


def make_app(tmp_path, version="0.3.0"):
    app = tmp_path / "apps" / "kubelt"
    (app / "src").mkdir(parents=True)
    (app / "platformio.ini").write_text("; kublet-max-size = 1280000\n", encoding="utf-8")
    (app / "src" / "app.h").write_text(f'#define KUBELT_VERSION "{version}"\n', encoding="utf-8")
    fw = app / ".pio" / "build" / "esp32dev" / "firmware.bin"
    fw.parent.mkdir(parents=True)
    fw.write_bytes(image(2048))
    return app


def test_cli_needs_a_folder(tmp_path, capsys):
    with patch.object(cli, "load_env", return_value={}), pytest.raises(SystemExit) as e:
        cli.cmd_publish(args())
    assert e.value.code == 2
    assert "KUBE_FAMILY_DIR" in capsys.readouterr().out


def test_cli_publishes_from_env_folder(tmp_path, capsys):
    app = make_app(tmp_path)
    share = tmp_path / "share"
    share.mkdir()
    with patch.object(cli, "load_env", return_value={"KUBE_FAMILY_DIR": str(share)}), \
         patch.object(cli, "resolve_app_dir", return_value=app):
        cli.cmd_publish(args())
    assert read_manifest(share, "test")["version"] == "0.3.0"
    assert "now serves kubelt v0.3.0" in capsys.readouterr().out


def test_cli_warns_on_same_version_new_bytes(tmp_path, capsys):
    app = make_app(tmp_path)
    share = tmp_path / "share"
    share.mkdir()
    publish(make_fw(tmp_path, image(10)), share, "test", "kubelt", "0.3.0")
    with patch.object(cli, "resolve_app_dir", return_value=app):
        cli.cmd_publish(args(to=str(share)))
    assert "bump the version" in capsys.readouterr().out


def test_cli_promote(tmp_path, capsys):
    share = tmp_path / "share"
    share.mkdir()
    publish(make_fw(tmp_path), share, "test", "kubelt", "0.3.0")
    cli.cmd_publish(args(to=str(share), channel="stable", promote="test"))
    assert read_manifest(share, "stable")["version"] == "0.3.0"
    assert "now serves v0.3.0 (from 'test')" in capsys.readouterr().out


def test_cli_missing_share(tmp_path):
    with pytest.raises(SystemExit) as e:
        cli.cmd_publish(args(to=str(tmp_path / "nope")))
    assert e.value.code == 1
