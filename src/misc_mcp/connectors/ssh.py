"""SSH connector: lets an agent run commands, background jobs and file operations on Linux boards.

Targets can be:
  * a device name from the ``ssh.devices`` config section,
  * a ``Host`` alias from ``~/.ssh/config`` (HostName/User/Port/IdentityFile/ProxyJump are honoured),
  * a plain ``[user@]host[:port]`` string.

Connections are pooled and reused between tool calls.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import shutil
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
from misc_mcp.connectors._shell import USER_SHELL, ShellRunner, jobs_dir_expr
from misc_mcp.utils import CommandResult, expand_local_path, run_local

logging.getLogger("asyncssh").setLevel(logging.WARNING)  # per-channel INFO logs are noise

SSH_CONFIG_PATH = Path.home() / ".ssh" / "config"
KNOWN_HOSTS_PATH = Path.home() / ".ssh" / "known_hosts"
HOST_KEY_POLICIES = ("accept-new", "strict", "off")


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
    host_key_policy: str = "accept-new"
    connect_timeout: float = 10.0
    jobs_dir: str | None = None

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


def _host_key_policy(dev: dict[str, Any]) -> str:
    if dev.get("verify_host_key") is False:  # backwards-compatible shorthand
        return "off"
    policy = str(dev.get("host_key_policy", "accept-new"))
    if policy not in HOST_KEY_POLICIES:
        raise ValueError(f"host_key_policy must be one of {HOST_KEY_POLICIES}, got {policy!r}")
    return policy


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


def known_hosts_pattern(host: str, port: int) -> str:
    return host if port == 22 else f"[{host}]:{port}"


async def resolve_with_ssh_config(host: str, port: int | None) -> tuple[str, int]:
    """Resolve an alias to its real HostName/Port using ``ssh -G`` (falls back to the input)."""
    if shutil.which("ssh"):
        args = ["ssh", "-G"] + (["-p", str(port)] if port else []) + [host]
        res = await run_local(args, 10)
        if res.exit_code == 0:
            cfg = dict(line.split(" ", 1) for line in res.stdout.splitlines() if " " in line)
            return cfg.get("hostname", host), int(cfg.get("port", port or 22))
    return host, port or 22


async def host_is_known(pattern: str, path: Path = KNOWN_HOSTS_PATH) -> bool:
    """True if known_hosts has any key for ``pattern`` (handles hashed entries via ssh-keygen)."""
    if not path.is_file():
        return False
    if shutil.which("ssh-keygen"):
        return (await run_local(["ssh-keygen", "-F", pattern, "-f", str(path)], 10)).exit_code == 0
    return any(line.split(" ", 1)[0].split(",").count(pattern) for line in path.read_text().splitlines())


class SSHManager:
    """Connection pool + :class:`misc_mcp.connectors._shell.Backend` implementation."""

    def __init__(self, section: dict[str, Any], limits) -> None:
        self.devices: dict[str, dict[str, Any]] = section.get("devices") or {}
        self.defaults: dict[str, Any] = section.get("defaults") or {}
        self.limits = limits
        self.known_hosts_path = Path(
            section.get("known_hosts") or os.environ.get("MISC_MCP_KNOWN_HOSTS") or KNOWN_HOSTS_PATH
        ).expanduser()
        self._seed_known_hosts()
        self._conns: dict[tuple, asyncssh.SSHClientConnection] = {}
        self._names: dict[tuple, str] = {}
        self._locks: dict[tuple, asyncio.Lock] = {}

    def _seed_known_hosts(self) -> None:
        """When known_hosts lives elsewhere (e.g. a writable Docker volume while ~/.ssh is mounted
        read-only), start it from a copy of ~/.ssh/known_hosts so already-trusted hosts stay trusted."""
        if self.known_hosts_path != KNOWN_HOSTS_PATH and not self.known_hosts_path.exists():
            if KNOWN_HOSTS_PATH.is_file():
                try:
                    self.known_hosts_path.parent.mkdir(parents=True, exist_ok=True)
                    self.known_hosts_path.write_bytes(KNOWN_HOSTS_PATH.read_bytes())
                except OSError:
                    pass

    # ---- target resolution -------------------------------------------------
    def resolve(self, target: str) -> Target:
        if target in self.devices:
            dev = {**self.defaults, **(self.devices[target] or {})}
            user, host, port = parse_target_string(dev.get("host") or target)
            return Target(
                name=target,
                host=host,
                port=int(dev["port"]) if dev.get("port") else port,
                user=dev.get("user") or user,
                key=str(expand_local_path(dev["key"])) if dev.get("key") else None,
                password=_secret(dev, "password"),
                sudo_password=_secret(dev, "sudo_password"),
                host_key_policy=_host_key_policy(dev),
                connect_timeout=float(dev.get("connect_timeout", 10)),
                jobs_dir=dev.get("jobs_dir"),
            )
        user, host, port = parse_target_string(target)
        d = self.defaults
        return Target(
            name=target,
            host=host,
            port=port,
            user=user or d.get("user"),
            key=str(expand_local_path(d["key"])) if d.get("key") else None,
            host_key_policy=_host_key_policy(d),
            connect_timeout=float(d.get("connect_timeout", 10)),
            jobs_dir=d.get("jobs_dir"),
        )

    # ---- connection pool ---------------------------------------------------
    async def _accept_new_host_key(self, t: Target, kwargs: dict[str, Any], err: Exception):
        """OpenSSH ``StrictHostKeyChecking=accept-new``: trust a host seen for the first time,
        but refuse a host whose key changed."""
        real_host, real_port = await resolve_with_ssh_config(t.host, t.port)
        pattern = known_hosts_pattern(real_host, real_port)
        if await host_is_known(pattern, self.known_hosts_path):
            raise RuntimeError(
                f"HOST KEY MISMATCH for {pattern}: the key differs from the one in "
                f"{self.known_hosts_path}. This can mean a re-flashed board or a MITM attack. If the board "
                f"was re-installed, remove the old key with `ssh-keygen -R '{pattern}'` and retry."
            ) from err
        conn = await asyncssh.connect(t.host, **{**kwargs, "known_hosts": None})
        key = conn.get_server_host_key()
        if key is not None:
            self.known_hosts_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            line = f"{pattern} {key.export_public_key('openssh').decode().strip()}\n"
            with self.known_hosts_path.open("a") as f:
                f.write(line)
        return conn

    async def connect(self, target: str) -> tuple[Target, asyncssh.SSHClientConnection]:
        t = self.resolve(target)
        lock = self._locks.setdefault(t.pool_key, asyncio.Lock())
        async with lock:
            conn = self._conns.get(t.pool_key)
            if conn is not None and not conn.is_closed():
                return t, conn
            kwargs: dict[str, Any] = {"connect_timeout": t.connect_timeout, "keepalive_interval": 30}
            if t.port:
                kwargs["port"] = t.port
            if t.user:
                kwargs["username"] = t.user
            if t.key:
                kwargs["client_keys"] = [t.key]
            if t.password:
                kwargs["password"] = t.password
            if t.host_key_policy == "off":
                kwargs["known_hosts"] = None
            else:
                kwargs["known_hosts"] = str(self.known_hosts_path)
            try:
                try:
                    if kwargs["known_hosts"] and not self.known_hosts_path.is_file():
                        raise asyncssh.HostKeyNotVerifiable(f"{self.known_hosts_path} does not exist")
                    conn = await asyncssh.connect(t.host, **kwargs)
                except asyncssh.HostKeyNotVerifiable as e:
                    if t.host_key_policy != "accept-new":
                        raise RuntimeError(
                            f"Host key for {t.host} is not trusted ({e}). Connect once with `ssh {target}`, or "
                            "set host_key_policy: accept-new for this device."
                        ) from e
                    conn = await self._accept_new_host_key(t, kwargs, e)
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
        for key, conn in self._conns.items():
            if not conn.is_closed():
                host, port, user, _ = key
                out.append({"name": self._names[key], "host": host, "port": port, "user": user})
        return out

    async def close_all(self) -> None:
        await self.disconnect(None)

    # ---- Backend protocol (see _shell.py) ----------------------------------
    async def raw(self, target: str | None, script: str, timeout: float, stdin: str | None = None) -> CommandResult:
        if not target:
            raise ValueError("target is required")
        _, conn = await self.connect(target)
        io: dict[str, Any] = {"input": stdin} if stdin is not None else {"stdin": asyncssh.DEVNULL}
        try:
            # errors="replace": binary/garbled output must not kill the connection
            res = await conn.run(script, check=False, timeout=timeout, errors="replace", **io)
            return CommandResult(res.exit_status, str(res.stdout or ""), str(res.stderr or ""))
        except asyncssh.TimeoutError as e:
            return CommandResult(None, str(e.stdout or ""), str(e.stderr or ""), timed_out=True)

    async def exit_marker_needed(self, target: str | None) -> bool:
        return False

    def sudo(self, target: str | None, command: str) -> tuple[str, str | None]:
        t = self.resolve(target or "")
        if t.sudo_password:
            return f"sudo -S -p '' {USER_SHELL} -c {shlex.quote(command)}", t.sudo_password + "\n"
        return f"sudo -n {USER_SHELL} -c {shlex.quote(command)}", None

    def jobs_dir(self, target: str | None) -> str:
        return jobs_dir_expr(self.resolve(target or "").jobs_dir)


def register(mcp: MCPServer, config: Config):
    mgr = SSHManager(config.section("ssh"), config.limits)
    shell = ShellRunner(mgr)
    ro = ToolAnnotations(read_only_hint=True, open_world_hint=True)
    rw = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)
    safe = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True)

    @tool(mcp, annotations=ro)
    def ssh_list_targets() -> dict[str, Any]:
        """List SSH targets: devices from the misc-mcp config, Host aliases from ~/.ssh/config,
        and currently open connections. Any of these names can be used as `target` in other ssh_* tools,
        as can a plain `[user@]host[:port]` string."""
        devices = {}
        for name, dev in mgr.devices.items():
            dev = dev or {}
            devices[name] = {k: v for k, v in dev.items() if k in ("host", "port", "user", "description", "board")}
        return {
            "configured_devices": devices,
            "ssh_config_hosts": ssh_config_hosts(),
            "open_connections": mgr.open_connections(),
        }

    @tool(mcp, annotations=rw)
    async def ssh_exec(
        target: str,
        command: str,
        timeout: float | None = None,
        cwd: str | None = None,
        stdin: str | None = None,
        sudo: bool = False,
    ) -> dict[str, Any]:
        """Run a shell command on a remote host and return exit_code, stdout and stderr.

        The command runs non-interactively in the remote user's shell (no TTY; stdin is closed unless
        `stdin` is given), so use non-interactive flags such as `apt-get -y`. Each call is a fresh shell:
        use `cwd` or `cd x && ...` instead of relying on a previous `cd`. On timeout the command
        and its children are killed. For anything slower than a few minutes, or that must keep running
        (servers, builds, training, `tail -f`), use ssh_job_start instead.

        Args:
            target: device name, ~/.ssh/config alias, or [user@]host[:port].
            command: shell command line (multi-line scripts are fine).
            timeout: seconds before the command is killed (default from config, 60s).
            cwd: directory to run the command in.
            stdin: text fed to the command's standard input (e.g. file content for `tee file`).
            sudo: run as root. Uses the device's sudo_password if configured, else `sudo -n`.
        """
        result = await shell.exec(target, command, timeout, cwd, stdin, sudo)
        return {"target": target, **result}

    @tool(mcp, annotations=rw)
    async def ssh_job_start(target: str, command: str, cwd: str | None = None, sudo: bool = False) -> dict[str, Any]:
        """Start a long-running command in the background on the remote host and return immediately
        with a job_id. Output goes to a log on the device; the job keeps running even if the MCP server
        or connection goes away. Use for builds, servers, benchmarks, training, flashing, `tail -f`, etc.
        Then poll with ssh_job_status and stop with ssh_job_stop."""
        return {"target": target, **(await shell.job_start(target, command, cwd, sudo))}

    @tool(mcp, annotations=ro)
    async def ssh_job_status(target: str, job_id: str, wait_seconds: int = 0, tail_lines: int = 50) -> dict[str, Any]:
        """Get a background job's state (running / exited / dead), exit code, elapsed time and the last
        `tail_lines` lines of its output. `wait_seconds` (max 600) waits up to that long for the job to
        finish before answering, which avoids busy polling."""
        return {"target": target, **(await shell.job_status(target, job_id, wait_seconds, tail_lines))}

    @tool(mcp, annotations=ro)
    async def ssh_job_list(target: str) -> dict[str, Any]:
        """List background jobs started on the remote host, with their state and command."""
        return {"target": target, "jobs": await shell.job_list(target)}

    @tool(mcp, annotations=rw)
    async def ssh_job_stop(target: str, job_id: str, remove: bool = False) -> str:
        """Stop a background job (SIGTERM, then SIGKILL after 5s, whole process group).
        With remove=true also delete its log directory (works for finished jobs too)."""
        return await shell.job_stop(target, job_id, remove)

    @tool(mcp, annotations=ro)
    async def ssh_board_info(target: str) -> dict[str, Any]:
        """Collect a hardware/OS overview of a Linux board: model, OS, kernel, CPU, memory, disk,
        temperatures, network, plus Jetson (L4T/JetPack, nvpmodel) and Raspberry Pi (vcgencmd) details."""
        res = await mgr.raw(target, BOARD_INFO_SCRIPT, 30)
        sections = parse_sections(res.stdout)
        return {"target": target, "board_type": detect_board(sections), "info": sections}

    @tool(mcp, annotations=ro)
    async def ssh_read_file(target: str, path: str, max_bytes: int = 200_000, offset: int = 0) -> dict[str, Any]:
        """Read a text file from the remote host (SFTP). Returns at most `max_bytes` starting at `offset`,
        plus the total size so larger files can be read in chunks."""
        _, conn = await mgr.connect(target)
        async with conn.start_sftp_client() as sftp:
            size = (await sftp.stat(path)).size or 0
            async with sftp.open(path, "rb") as f:
                await f.seek(offset)
                data = await f.read(max_bytes)
        return {
            "path": path,
            "size": size,
            "offset": offset,
            "truncated": offset + len(data) < size,
            "content": data.decode("utf-8", errors="replace"),
        }

    @tool(mcp, annotations=rw)
    async def ssh_write_file(
        target: str, path: str, content: str, append: bool = False, mode: str | None = None, make_dirs: bool = True
    ) -> str:
        """Create/overwrite (or append to) a text file on the remote host via SFTP.
        `mode` is an octal string like "755". For root-owned paths use
        ssh_exec(command="tee /path >/dev/null", stdin=content, sudo=true) instead."""
        _, conn = await mgr.connect(target)
        async with conn.start_sftp_client() as sftp:
            parent = path.rsplit("/", 1)[0] if "/" in path.strip("/") else ""
            if make_dirs and parent:
                await sftp.makedirs(parent, exist_ok=True)
            async with sftp.open(path, "ab" if append else "wb") as f:
                await f.write(content.encode())
            if mode:
                await sftp.chmod(path, int(mode, 8))
        return f"Wrote {len(content.encode())} bytes to {target}:{path}"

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

    @tool(mcp, annotations=safe)
    async def ssh_disconnect(target: str | None = None) -> str:
        """Close the pooled SSH connection to `target`, or all connections if omitted."""
        closed = await mgr.disconnect(target)
        return f"Closed: {', '.join(closed)}" if closed else "No matching open connection."

    return mgr.close_all
