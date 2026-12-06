from misc_mcp.config import parse_config
from misc_mcp.connectors._board_info import detect_board, parse_sections
from misc_mcp.connectors.adb import parse_devices_output
from misc_mcp.connectors.ssh import SSHManager, parse_target_string, ssh_config_hosts
from misc_mcp.utils import truncate


def test_truncate_keeps_head_and_tail():
    text = "a" * 100 + "b" * 100
    out = truncate(text, 30)
    assert out.startswith("a" * 20) and out.endswith("b" * 10) and "truncated" in out
    assert truncate("short", 30) == "short"


def test_parse_target_string():
    assert parse_target_string("pi@10.0.0.5:2222") == ("pi", "10.0.0.5", 2222)
    assert parse_target_string("jetson.local") == (None, "jetson.local", None)
    assert parse_target_string("root@[fe80::1]:22") == ("root", "fe80::1", 22)
    assert parse_target_string("fe80::1") == (None, "fe80::1", None)


def test_resolve_configured_device(monkeypatch):
    monkeypatch.setenv("PI_PW", "secret")
    cfg = parse_config({
        "ssh": {
            "defaults": {"user": "admin"},
            "devices": {
                "pi": {"host": "10.0.0.5", "password_env": "PI_PW", "verify_host_key": False},
                "jet": {"host": "nvidia@jet.local:2200"},
            },
        }
    })
    mgr = SSHManager(cfg.section("ssh"), cfg.limits)
    pi = mgr.resolve("pi")
    assert (pi.host, pi.user, pi.password, pi.verify_host_key) == ("10.0.0.5", "admin", "secret", False)
    jet = mgr.resolve("jet")
    assert (jet.host, jet.user, jet.port) == ("jet.local", "admin", 2200)  # defaults.user wins over inline
    adhoc = mgr.resolve("bob@1.2.3.4")
    assert (adhoc.user, adhoc.host, adhoc.port) == ("bob", "1.2.3.4", None)


def test_ssh_config_hosts(tmp_path):
    p = tmp_path / "config"
    p.write_text("Host pi jetson\n  User x\nHost *\n  ServerAliveInterval 5\nHost !bad ok\n")
    assert ssh_config_hosts(p) == ["pi", "jetson", "ok"]


def test_parse_adb_devices():
    out = """List of devices attached
* daemon started successfully
emulator-5554          device product:sdk model:Pixel transport_id:1
192.168.1.70:5555      unauthorized
"""
    devs = parse_devices_output(out)
    assert devs[0] == {"serial": "emulator-5554", "state": "device", "product": "sdk", "model": "Pixel", "transport_id": "1"}
    assert devs[1] == {"serial": "192.168.1.70:5555", "state": "unauthorized"}


def test_board_detection():
    s = parse_sections("== model\nRaspberry Pi 4 Model B Rev 1.4\n== kernel\nLinux\n== jetson\n")
    assert "jetson" not in s  # empty sections dropped
    assert detect_board(s) == "raspberry_pi"
    assert detect_board(parse_sections("== model\nNVIDIA Jetson Nano Developer Kit\n")) == "nvidia_jetson"
    assert detect_board({"kernel": "Linux"}) == "generic_linux"
