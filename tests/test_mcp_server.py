import json
import os
import subprocess

import pytest
from mcp import Client

from misc_mcp.config import parse_config
from misc_mcp.mcp_server import build_server


def _payload(result):
    assert not result.is_error, result.content
    if result.structured_content is not None:
        sc = result.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) else sc
    return json.loads(result.content[0].text)


async def test_tools_registered():
    server = build_server(parse_config({}))
    async with Client(server) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    assert {"ssh_exec", "ssh_board_info", "ssh_upload", "ssh_download", "ssh_list_targets",
            "adb_devices", "adb_shell", "adb_push", "adb_pull", "adb_logcat", "adb_device_info"} <= names


# Point the live test at any SSH target (e.g. your Pi) with:
#   MISC_MCP_TEST_SSH_HOST=[user@]host[:port]  MISC_MCP_TEST_SSH_KEY=~/.ssh/id_ed25519
TEST_HOST = os.environ.get("MISC_MCP_TEST_SSH_HOST")
TEST_KEY = os.environ.get("MISC_MCP_TEST_SSH_KEY")


def _local_ssh_works() -> bool:
    if TEST_HOST:
        return True
    try:
        return subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=3",
             "-o", "UserKnownHostsFile=/dev/null", "localhost", "true"],
            capture_output=True, timeout=10).returncode == 0
    except Exception:
        return False


@pytest.mark.skipif(not _local_ssh_works(), reason="no SSH test target (set MISC_MCP_TEST_SSH_HOST)")
async def test_ssh_against_localhost(tmp_path):
    dev = {"host": TEST_HOST or "localhost", "verify_host_key": False}
    if TEST_KEY:
        dev["key"] = TEST_KEY
    cfg = parse_config({"ssh": {"devices": {"local": dev}}})
    server = build_server(cfg)
    src = tmp_path / "hello.txt"
    src.write_text("hello board\n")
    async with Client(server) as client:
        r = _payload(await client.call_tool("ssh_exec", {"target": "local", "command": "echo hi; echo err >&2; exit 3"}))
        assert (r["exit_code"], r["stdout"], r["stderr"]) == (3, "hi\n", "err\n")

        r = _payload(await client.call_tool("ssh_exec", {"target": "local", "command": "sleep 5", "timeout": 1}))
        assert r["timed_out"] is True

        remote = f"/tmp/misc_mcp_test_{os.getpid()}.txt"
        await client.call_tool("ssh_upload", {"target": "local", "local_path": str(src), "remote_path": remote})
        back = tmp_path / "back.txt"
        await client.call_tool("ssh_download", {"target": "local", "remote_path": remote, "local_path": str(back)})
        assert back.read_text() == "hello board\n"
        await client.call_tool("ssh_exec", {"target": "local", "command": f"rm -f {remote}"})

        info = _payload(await client.call_tool("ssh_board_info", {"target": "local"}))
        assert "kernel" in info["info"] and info["board_type"]

        targets = _payload(await client.call_tool("ssh_list_targets", {}))
        assert targets["open_connections"][0]["name"] == "local"


async def test_errors_are_readable():
    cfg = parse_config({"adb": {"adb_path": "/nonexistent/adb"}})
    async with Client(build_server(cfg)) as client:
        r = await client.call_tool("adb_devices", {})
        assert r.is_error and "adb executable not found" in r.content[0].text
        r = await client.call_tool("ssh_exec", {"target": "nobody@127.0.0.1:1", "command": "true"})
        assert r.is_error and "Could not connect" in r.content[0].text
