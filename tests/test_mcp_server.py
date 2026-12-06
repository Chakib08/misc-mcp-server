"""MCP-level tests. The live SSH tests need a reachable SSH target:

    MISC_MCP_TEST_SSH_HOST=[user@]host[:port]  MISC_MCP_TEST_SSH_KEY=~/.ssh/id_ed25519  pytest

They exercise what an autonomous agent relies on: exit codes, stdin, timeouts that really kill,
binary output, background jobs, file read/write and first-time host keys.
"""

import json
import os
import uuid

import pytest
from mcp import Client

from misc_mcp.config import parse_config
from misc_mcp.mcp_server import build_server

TEST_HOST = os.environ.get("MISC_MCP_TEST_SSH_HOST")
TEST_KEY = os.environ.get("MISC_MCP_TEST_SSH_KEY")
live = pytest.mark.skipif(not TEST_HOST, reason="set MISC_MCP_TEST_SSH_HOST to run live SSH tests")


def payload(result):
    assert not result.is_error, result.content
    sc = result.structured_content
    if sc is not None:
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    text = result.content[0].text
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


async def test_tools_registered():
    async with Client(build_server(parse_config({}))) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    for prefix in ("ssh", "adb"):
        for suffix in ("job_start", "job_status", "job_list", "job_stop", "read_file", "write_file"):
            assert f"{prefix}_{suffix}" in names
    assert {"ssh_exec", "ssh_board_info", "adb_shell", "adb_devices", "adb_device_info"} <= names


async def test_errors_are_readable():
    cfg = parse_config({"adb": {"adb_path": "/nonexistent/adb"}})
    async with Client(build_server(cfg)) as client:
        r = await client.call_tool("adb_devices", {})
        assert r.is_error and "adb executable not found" in r.content[0].text
        r = await client.call_tool("ssh_exec", {"target": "nobody@127.0.0.1:1", "command": "true"})
        assert r.is_error and "Could not connect" in r.content[0].text


@pytest.fixture
def known_hosts(tmp_path):
    return tmp_path / "known_hosts"


def live_client(known_hosts):
    dev = {"host": TEST_HOST}
    if TEST_KEY:
        dev["key"] = TEST_KEY
    cfg = parse_config({"ssh": {"known_hosts": str(known_hosts), "devices": {"b": dev}}})
    return Client(build_server(cfg))


async def call(client, tool, **args):
    return payload(await client.call_tool(tool, args))


@live
async def test_exec_basics(known_hosts):
    async with live_client(known_hosts) as client:
        r = await call(client, "ssh_exec", target="b", command="echo hi; echo err >&2; exit 3")
        assert (r["exit_code"], r["stdout"], r["stderr"]) == (3, "hi\n", "err\n")
        assert known_hosts.read_text().strip(), "accept-new should have recorded the host key"
        # stdin is closed by default: commands reading stdin must not hang
        r = await call(client, "ssh_exec", target="b", command="cat; echo done", timeout=10)
        assert r["stdout"] == "done\n" and not r["timed_out"]
        r = await call(client, "ssh_exec", target="b", command="tr a-z A-Z", stdin="hello\n")
        assert r["stdout"] == "HELLO\n"
        r = await call(client, "ssh_exec", target="b", command="pwd", cwd="/")
        assert r["stdout"] == "/\n"
        # bash-isms work (user's login shell, not plain sh), when bash is the user's shell
        r = await call(client, "ssh_exec", target="b", command='[[ $SHELL == *bash ]] && a=(1 2) && echo ${#a[@]} || echo skip')
        assert r["stdout"].strip() in ("2", "skip")


@live
async def test_binary_output_keeps_connection(known_hosts):
    async with live_client(known_hosts) as client:
        r = await call(client, "ssh_exec", target="b", command=r"printf '\377\376bin\n'")
        assert "bin" in r["stdout"]
        r = await call(client, "ssh_exec", target="b", command="echo still-alive")
        assert r["stdout"] == "still-alive\n"


@live
async def test_timeout_kills_remote_process(known_hosts):
    async with live_client(known_hosts) as client:
        marker = f"sleep {3000 + os.getpid() % 900}"
        r = await call(client, "ssh_exec", target="b", command=f"{marker}; echo never", timeout=2)
        assert r["timed_out"] and r["exit_code"] is None and "killed" in r["note"]
        r = await call(client, "ssh_exec", target="b", command=f"pgrep -x -f '{marker}' || echo none")
        assert r["stdout"].strip() == "none"


@live
async def test_background_jobs(known_hosts):
    async with live_client(known_hosts) as client:
        j = await call(client, "ssh_job_start", target="b",
                       command="for i in 1 2 3; do echo line$i; sleep 1; done; exit 7", cwd="/tmp")
        s = await call(client, "ssh_job_status", target="b", job_id=j["job_id"], wait_seconds=20)
        assert s["state"] == "exited" and s["exit_code"] == 7 and "line3" in s["output_tail"]

        marker = f"sleep {4000 + os.getpid() % 900}"
        j2 = await call(client, "ssh_job_start", target="b", command=marker)
        s = await call(client, "ssh_job_status", target="b", job_id=j2["job_id"])
        assert s["state"] == "running"
        ids = {x["job_id"]: x["state"] for x in (await call(client, "ssh_job_list", target="b"))["jobs"]}
        assert ids[j["job_id"]] == "exited" and ids[j2["job_id"]] == "running"
        out = await call(client, "ssh_job_stop", target="b", job_id=j2["job_id"], remove=True)
        assert "stopped" in out and "removed" in out
        r = await call(client, "ssh_exec", target="b", command=f"pgrep -x -f '{marker}' || echo none")
        assert r["stdout"].strip() == "none"
        await call(client, "ssh_job_stop", target="b", job_id=j["job_id"], remove=True)
        r = await client.call_tool("ssh_job_status", {"target": "b", "job_id": j["job_id"]})
        assert r.is_error and "No such job" in r.content[0].text


@live
async def test_files(known_hosts, tmp_path):
    async with live_client(known_hosts) as client:
        remote = f"/tmp/misc_mcp_test_{uuid.uuid4().hex}/sub/f.sh"
        await call(client, "ssh_write_file", target="b", path=remote, content="#!/bin/sh\necho ran\n", mode="755")
        r = await call(client, "ssh_exec", target="b", command=remote)
        assert r["stdout"] == "ran\n"
        f = await call(client, "ssh_read_file", target="b", path=remote)
        assert f["content"].endswith("echo ran\n") and not f["truncated"]
        local = tmp_path / "x.txt"
        local.write_text("payload\n")
        await call(client, "ssh_upload", target="b", local_path=str(local), remote_path=remote + ".up")
        await call(client, "ssh_download", target="b", remote_path=remote + ".up", local_path=str(tmp_path / "back"))
        assert (tmp_path / "back").read_text() == "payload\n"
        await call(client, "ssh_exec", target="b", command=f"rm -rf {remote.split('/sub/')[0]}")
        info = await call(client, "ssh_board_info", target="b")
        assert "kernel" in info["info"]


@live
async def test_host_key_mismatch_is_refused(known_hosts, tmp_path):
    from misc_mcp.connectors.ssh import SSHManager, parse_target_string, resolve_with_ssh_config, known_hosts_pattern
    from misc_mcp.config import Limits
    _, host, port = parse_target_string(TEST_HOST)
    real_host, real_port = await resolve_with_ssh_config(host, port)
    fake = "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
    known_hosts.write_text(f"{known_hosts_pattern(real_host, real_port)} ssh-ed25519 {fake}\n")
    dev = {"host": TEST_HOST, **({"key": TEST_KEY} if TEST_KEY else {})}
    mgr = SSHManager({"known_hosts": str(known_hosts), "devices": {"b": dev}}, Limits())
    with pytest.raises(RuntimeError, match="MISMATCH"):
        await mgr.connect("b")
