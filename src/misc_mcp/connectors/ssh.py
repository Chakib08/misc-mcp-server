"""SSH connector: run commands, transfer files and inspect Linux boards over SSH.

Targets can be:
  * a device name from the ``ssh.devices`` config section,
  * a ``Host`` alias from ``~/.ssh/config`` (HostName/User/Port/IdentityFile/ProxyJump are honoured),
  * a plain ``[user@]host[:port]`` string.

Connections are pooled and reused between tool calls.
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

with warnings.catch_warnings():  # asyncssh/cryptography emits DSA deprecation noise on import
    warnings.simplefilter("ignore")
    import asyncssh

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from misc_mcp.config import Config
from misc_mcp.connectors import tool
from misc_mcp.connectors._board_info import BOARD_INFO_SCRIPT, detect_board, parse_sections
from misc_mcp.utils import expand_local_path, truncate

SSH_CONFIG_PATH = Path.home() / ".ssh" / "config"


@dataclass(frozen=True)
class Target:
    """Fully resolved connection parameters. ``None`` means 'let ~/.ssh/config / defaults decide'."""

    name: str
    host: str
    port: int | None = None
    user: str | None = None
    key: str | None = None
    password: str | None = None
    sudo_password: str | None = None
    verify_host_key: bool = True
    connect_timeout: float = 10.0

    @property
    def pool_key(self) -> tuple:
        return (self.host, self.port, self.user, self.key)


def _secret(dev: dict[str, Any], key: str) -> str | None:
    """Read ``key`` or ``key_env`` (name of an environment variable) from a device entry."""
    if env := dev.get(f"{key}_env"):
        val = os.environ.get(env)
        if val is None:
            raise RuntimeError(f"Environment variable {env} (for {key}) is not set")
        return val
    return dev.get(key)


def parse_target_string(spec: str) -> tuple[str | None, str, int | None]:
    """Parse ``[user@]host[:port]``. IPv6 hosts may be written as ``[addr]:port``."""
    user = None
    if "@" in spec:
        user, spec = spec.rsplit("@", 1)
    port = None
    m = re.fullmatch(r"\[(.+)\](?::(\d+))?", spec)
    if m:
        host, port = m.group(1), m.group(2)
    elif spec.count(":") == 1:
        host, port = spec.split(":")
    else:
        host = spec
    return user or None, host, int(port) if port else None


def ssh_config_hosts(path: Path = SSH_CONFIG_PATH) -> list[str]:
    """Concrete (non-wildcard) Host aliases from an OpenSSH config file."""
    if not path.is_file():
        return []
    hosts: list[str] = []
    for line in path.read_text(errors="replace").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0].lower() == "host":
            hosts.extend(h for h in parts[1:] if not any(c in h for c in "*?!"))
    return hosts


class SSHManager:
    def __init__(self, section: dict[str, Any], limits) -> None:
        self.devices: dict[str, dict[str, Any]] = section.get("devices") or {}
        self.defaults: dict[str, Any] = section.get("defaults") or {}
        self.limits = limits
        self._conns: dict[tuple, asyncssh.SSHClientConnection] = {}
        self._names: dict[tuple, str] = {}
        self._locks: dict[tuple, asyncio.Lock] = {}

    # ---- target resolution -------------------------------------------------
    def resolve(self, target: str) -> Target:
        if target in self.devices:
            dev = {**self.defaults, **(self.devices[target] or {})}
            host = dev.get("host") or target
            user, host, port = parse_target_string(host)
            return Target(
                name=target,
                host=host,
                port=int(dev["port"]) if dev.get("port") else port,
                user=dev.get("user") or user,
                key=str(expand_local_path(dev["key"])) if dev.get("key") else None,
                password=_secret(dev, "password"),
                sudo_password=_secret(dev, "sudo_password"),
                verify_host_key=bool(dev.get("verify_host_key", True)),
                connect_timeout=float(dev.get("connect_timeout", 10)),
            )
        user, host, port = parse_target_string(target)
        d = self.defaults
        return Target(
            name=target,
            host=host,
            port=port,
            user=user,
            verify_host_key=bool(d.get("verify_host_key", True)),
            connect_timeout=float(d.get("connect_timeout", 10)),
        )

    # ---- connection pool ---------------------------------------------------
    async def connect(self, target: str) -> tuple[Target, asyncssh.SSHClientConnection]:
        t = self.resolve(target)
        lock = self._locks.setdefault(t.pool_key, asyncio.Lock())
        async with lock:
            conn = self._conns.get(t.pool_key)
            if conn is not None and not conn.is_closed():
                return t, conn
            kwargs: dict[str, Any] = {
                "connect_timeout": t.connect_timeout,
                "keepalive_interval": 30,
            }
            if t.port:
                kwargs["port"] = t.port
            if t.user:
                kwargs["username"] = t.user
            if t.key:
                kwargs["client_keys"] = [t.key]
            if t.password:
                kwargs["password"] = t.password
            if not t.verify_host_key:
                kwargs["known_hosts"] = None
            try:
                conn = await asyncssh.connect(t.host, **kwargs)
            except asyncssh.HostKeyNotVerifiable as e:
                raise RuntimeError(
                    f"Host key for {t.host} is not in known_hosts ({e}). Connect once manually with "
                    f"`ssh {target}` to accept it, or set verify_host_key: false for this device "
                    "(only on a trusted network)."
                ) from e
            except asyncssh.PermissionDenied as e:
                raise RuntimeError(
                    f"Authentication failed for {t.user or '(default user)'}@{t.host}: {e}. "
                    "Check the user/key in the config, or set password_env for the device."
                ) from e
            except (OSError, asyncssh.Error) as e:
                raise RuntimeError(f"Could not connect to {t.host}: {e}") from e
            self._conns[t.pool_key] = conn
            self._names[t.pool_key] = t.name
            return t, conn

    async def disconnect(self, target: str | None = None) -> list[str]:
        keys = list(self._conns) if target is None else [self.resolve(target).pool_key]
        closed = []
        for k in keys:
            conn = self._conns.pop(k, None)
            if conn is not None:
                conn.close()
                await conn.wait_closed()
                closed.append(self._names.pop(k, str(k)))
        return closed

    def open_connections(self) -> list[dict[str, Any]]:
        out = []
        for (host, port, user, _), conn in self._conns.items():
            if not conn.is_closed():
                out.append({"name": self._names[(host, port, user, _)], "host": host, "port": port, "user": user})
        return out

    # ---- operations --------------------------------------------------------
    async def run(self, target: str, command: str, timeout: float | None, sudo: bool = False) -> dict[str, Any]:
        t, conn = await self.connect(target)
        timeout = timeout or self.limits.default_timeout
        stdin = None
        if sudo:
            if t.sudo_password:
                command = f"sudo -S -p '' sh -c {shlex.quote(command)}"
                stdin = t.sudo_password + "\n"
            else:
                command = f"sudo -n sh -c {shlex.quote(command)}"
        limit = self.limits.max_output_chars
        try:
            res = await conn.run(command, check=False, timeout=timeout, input=stdin)
            exit_code, out, err, timed_out = res.exit_status, res.stdout, res.stderr, False
        except asyncssh.TimeoutError as e:
            exit_code, out, err, timed_out = None, e.stdout, e.stderr, True
        return {
            "target": t.name,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "stdout": truncate(str(out or ""), limit),
            "stderr": truncate(str(err or ""), limit),
        }

    async def close_all(self) -> None:
        await self.disconnect(None)


def register(mcp: MCPServer, config: Config):
    mgr = SSHManager(config.section("ssh"), config.limits)
    ro = ToolAnnotations(read_only_hint=True, open_world_hint=True)
    rw = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)

    @tool(mcp, annotations=ro)
    def ssh_list_targets() -> dict[str, Any]:
        """List SSH targets: devices from the misc-mcp config, Host aliases from ~/.ssh/config,
        and currently open connections. Any of these names can be used as `target` in other ssh_* tools,
        as can a plain `[user@]host[:port]` string."""
        devices = {}
        for name, dev in mgr.devices.items():
            dev = dev or {}
            devices[name] = {
                k: v for k, v in dev.items() if k in ("host", "port", "user", "description", "board")
            }
        return {
            "configured_devices": devices,
            "ssh_config_hosts": ssh_config_hosts(),
            "open_connections": mgr.open_connections(),
        }

    @tool(mcp, annotations=rw)
    async def ssh_exec(target: str, command: str, timeout: float | None = None, sudo: bool = False) -> dict[str, Any]:
        """Run a shell command on a remote host over SSH and return exit code, stdout and stderr.

        Args:
            target: device name, ~/.ssh/config alias, or [user@]host[:port].
            command: shell command line, executed by the remote user's login shell.
            timeout: seconds before the command is abandoned (default from config, 60s).
            sudo: run via sudo. Uses the device's sudo_password if configured, otherwise `sudo -n`
                  (requires passwordless sudo).
        """
        return await mgr.run(target, command, timeout, sudo)

    @tool(mcp, annotations=ro)
    async def ssh_board_info(target: str) -> dict[str, Any]:
        """Collect a hardware/OS overview of a Linux board: model, OS, kernel, CPU, memory, disk,
        temperatures, network, plus Jetson (L4T/JetPack, nvpmodel) and Raspberry Pi (vcgencmd) details."""
        res = await mgr.run(target, BOARD_INFO_SCRIPT, timeout=30)
        sections = parse_sections(res["stdout"])
        return {"target": res["target"], "board_type": detect_board(sections), "info": sections}

    @tool(mcp, annotations=rw)
    async def ssh_upload(target: str, local_path: str, remote_path: str, recursive: bool = False) -> str:
        """Copy a local file (or directory with recursive=true) to the remote host via SFTP."""
        _, conn = await mgr.connect(target)
        src = expand_local_path(local_path)
        if not src.exists():
            raise FileNotFoundError(f"Local path not found: {src}")
        async with conn.start_sftp_client() as sftp:
            await sftp.put(str(src), remote_path, recurse=recursive, preserve=True)
        return f"Uploaded {src} -> {target}:{remote_path}"

    @tool(mcp, annotations=rw)
    async def ssh_download(target: str, remote_path: str, local_path: str, recursive: bool = False) -> str:
        """Copy a remote file (or directory with recursive=true) from the remote host to a local path via SFTP."""
        _, conn = await mgr.connect(target)
        dst = expand_local_path(local_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        async with conn.start_sftp_client() as sftp:
            await sftp.get(remote_path, str(dst), recurse=recursive, preserve=True)
        return f"Downloaded {target}:{remote_path} -> {dst}"

    @tool(mcp, annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
    async def ssh_disconnect(target: str | None = None) -> str:
        """Close the pooled SSH connection to `target`, or all connections if omitted."""
        closed = await mgr.disconnect(target)
        return f"Closed: {', '.join(closed)}" if closed else "No matching open connection."

    return mgr.close_all
