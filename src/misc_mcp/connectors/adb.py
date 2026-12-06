"""ADB connector: lets an agent run commands, background jobs and file operations on Android
devices and adbd-enabled Linux boards via the `adb` CLI.

``device`` arguments accept a name from the ``adb.devices`` config section, a raw serial
(``emulator-5554``, ``192.168.1.70:5555`` ...), or nothing when exactly one device is attached.
"""

from __future__ import annotations

import os
import shlex
import shutil
import tempfile
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from misc_mcp.config import Config
from misc_mcp.connectors import tool
from misc_mcp.connectors._board_info import BOARD_INFO_SCRIPT, detect_board, parse_sections
from misc_mcp.connectors._shell import ShellRunner, jobs_dir_expr
from misc_mcp.utils import CommandResult, expand_local_path, run_local

q = shlex.quote

ANDROID_PROPS = [
    "ro.product.manufacturer",
    "ro.product.model",
    "ro.product.board",
    "ro.hardware",
    "ro.build.version.release",
    "ro.build.version.sdk",
    "ro.build.display.id",
    "ro.product.cpu.abi",
]


def parse_devices_output(text: str) -> list[dict[str, str]]:
    """Parse ``adb devices -l`` output."""
    devices = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("List of devices", "*")):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        entry = {"serial": parts[0], "state": parts[1]}
        for extra in parts[2:]:
            if ":" in extra:
                k, v = extra.split(":", 1)
                entry[k] = v
        devices.append(entry)
    return devices


class ADB:
    """Wrapper around the adb CLI + :class:`misc_mcp.connectors._shell.Backend` implementation."""

    def __init__(self, section: dict[str, Any], limits) -> None:
        self.adb_path = section.get("adb_path") or shutil.which("adb") or "adb"
        self.devices: dict[str, dict[str, Any]] = section.get("devices") or {}
        self.jobs_dir_default: str | None = section.get("jobs_dir")
        self.limits = limits
        self._features: dict[str, set[str]] = {}

    def serial(self, device: str | None) -> str | None:
        if device is None:
            return None
        dev = self.devices.get(device)
        if dev:
            return dev.get("serial") or device
        return device

    async def adb(self, args: list[str], timeout: float | None = None, stdin: str | None = None) -> CommandResult:
        if not shutil.which(self.adb_path) and not expand_local_path(self.adb_path).is_file():
            raise RuntimeError(
                f"adb executable not found ('{self.adb_path}'). Install it "
                "(e.g. `sudo apt install adb` or Android platform-tools) or set adb.adb_path in the config."
            )
        data = stdin.encode() if stdin is not None else None
        return await run_local([self.adb_path, *args], timeout or self.limits.default_timeout, data)

    async def run(
        self, device: str | None, args: list[str], timeout: float | None = None, stdin: str | None = None
    ) -> CommandResult:
        serial = self.serial(device)
        await self.ensure_connected(device)
        return await self.adb((["-s", serial] if serial else []) + args, timeout, stdin)

    async def ensure_connected(self, device: str | None) -> None:
        """For configured network devices, make sure `adb connect` has been done."""
        dev = self.devices.get(device or "")
        serial = self.serial(device)
        if dev and dev.get("auto_connect", True) and serial and ":" in serial:
            listed = parse_devices_output((await self.adb(["devices", "-l"], 15)).stdout)
            if not any(d["serial"] == serial and d["state"] == "device" for d in listed):
                await self.adb(["connect", serial], 20)

    def result(self, device: str | None, res: CommandResult) -> dict[str, Any]:
        d = res.to_dict(self.limits.max_output_chars)
        d["device"] = self.serial(device) or "(default)"
        return d

    async def features(self, device: str | None) -> set[str]:
        key = self.serial(device) or ""
        if key not in self._features:
            res = await self.run(device, ["features"], 15)
            if res.exit_code != 0:
                raise RuntimeError((res.stderr or res.stdout).strip() or "adb features failed")
            self._features[key] = {f.strip() for f in res.stdout.replace(",", "\n").splitlines() if f.strip()}
        return self._features[key]

    # ---- Backend protocol (see _shell.py) ----------------------------------
    async def raw(self, target: str | None, script: str, timeout: float, stdin: str | None = None) -> CommandResult:
        if stdin is not None and "shell_v2" not in await self.features(target):
            raise RuntimeError("This device's adbd is too old to pass stdin (no shell_v2); write a file instead.")
        res = await self.run(target, ["shell", script], timeout, stdin)
        if res.exit_code is not None and res.exit_code != 0 and res.stderr.startswith(("error:", "adb: ")):
            raise RuntimeError(res.stderr.strip())  # adb itself failed (no device, unauthorized, offline ...)
        return res

    async def exit_marker_needed(self, target: str | None) -> bool:
        # Without shell_v2, `adb shell` always exits 0 and merges stderr into stdout.
        return "shell_v2" not in await self.features(target)

    def sudo(self, target: str | None, command: str) -> tuple[str, str | None]:
        # Rooted Android / Linux boards running adbd as user: use `su -c` (no password).
        # Magisk/SuperSU understand `su -c`; AOSP userdebug su wants `su 0 sh -c`.
        return (
            f"if su -c true >/dev/null 2>&1; then su -c {q(command)}; else su 0 sh -c {q(command)}; fi",
            None,
        )

    def jobs_dir(self, target: str | None) -> str:
        dev = self.devices.get(target or "") or {}
        return jobs_dir_expr(dev.get("jobs_dir") or self.jobs_dir_default)


def register(mcp: MCPServer, config: Config):
    adb = ADB(config.section("adb"), config.limits)
    shell = ShellRunner(adb)
    ro = ToolAnnotations(read_only_hint=True, open_world_hint=True)
    rw = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)
    conn = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)

    def dev_name(device: str | None) -> str:
        return adb.serial(device) or "(default)"

    @tool(mcp, annotations=ro)
    async def adb_devices() -> dict[str, Any]:
        """List devices attached to the local adb server (USB and network) and devices named in the config."""
        res = await adb.adb(["devices", "-l"], 15)
        return {
            "attached": parse_devices_output(res.stdout),
            "configured_devices": adb.devices,
            "stderr": res.stderr.strip(),
        }

    @tool(mcp, annotations=conn)
    async def adb_connect(address: str) -> str:
        """Connect to a device over TCP/IP (`adb connect host[:port]`, default port 5555).
        A configured device name is also accepted."""
        res = await adb.adb(["connect", adb.serial(address) or address], 20)
        return (res.stdout + res.stderr).strip()

    @tool(mcp, annotations=conn)
    async def adb_disconnect(address: str | None = None) -> str:
        """Disconnect a TCP/IP device, or all TCP/IP devices if `address` is omitted."""
        args = ["disconnect"] + ([adb.serial(address) or address] if address else [])
        res = await adb.adb(args, 15)
        return (res.stdout + res.stderr).strip()

    @tool(mcp, annotations=rw)
    async def adb_shell(
        command: str,
        device: str | None = None,
        timeout: float | None = None,
        cwd: str | None = None,
        stdin: str | None = None,
        root: bool = False,
    ) -> dict[str, Any]:
        """Run a shell command on the device and return exit_code, stdout and stderr.

        Non-interactive (no TTY). Each call is a fresh shell, so use `cwd` instead of relying on a
        previous `cd`. On timeout the command and its children are killed. For long-running work
        (servers, logcat -f, benchmarks) use adb_job_start.

        Args:
            command: shell command line, interpreted by the device's shell.
            device: configured name or serial; may be omitted when only one device is attached.
            timeout: seconds before the command is killed (default from config, 60s).
            cwd: directory to run the command in.
            stdin: text fed to the command's standard input.
            root: run through `su` (rooted devices only).
        """
        result = await shell.exec(device, command, timeout, cwd, stdin, root)
        return {"device": dev_name(device), **result}

    @tool(mcp, annotations=rw)
    async def adb_job_start(command: str, device: str | None = None, cwd: str | None = None, root: bool = False):
        """Start a long-running command in the background on the device and return a job_id immediately.
        Output is logged on the device. Poll with adb_job_status, stop with adb_job_stop."""
        return {"device": dev_name(device), **(await shell.job_start(device, command, cwd, root))}

    @tool(mcp, annotations=ro)
    async def adb_job_status(job_id: str, device: str | None = None, wait_seconds: int = 0, tail_lines: int = 50):
        """Get a background job's state (running / exited / dead), exit code, elapsed time and last output
        lines. `wait_seconds` (max 600) waits for the job to finish before answering."""
        return {"device": dev_name(device), **(await shell.job_status(device, job_id, wait_seconds, tail_lines))}

    @tool(mcp, annotations=ro)
    async def adb_job_list(device: str | None = None) -> dict[str, Any]:
        """List background jobs started on the device."""
        return {"device": dev_name(device), "jobs": await shell.job_list(device)}

    @tool(mcp, annotations=rw)
    async def adb_job_stop(job_id: str, device: str | None = None, remove: bool = False) -> str:
        """Stop a background job (SIGTERM then SIGKILL, whole process group); remove=true deletes its logs."""
        return await shell.job_stop(device, job_id, remove)

    @tool(mcp, annotations=ro)
    async def adb_device_info(device: str | None = None) -> dict[str, Any]:
        """Overview of the device: Android build properties (if Android) plus model, kernel, CPU, memory,
        disk, temperatures and network (works on adbd-enabled Linux boards too)."""
        props_cmd = "; ".join(f"echo {p}=$(getprop {p} 2>/dev/null)" for p in ANDROID_PROPS)
        props_res = await adb.raw(device, props_cmd, 20)
        props = {}
        for line in props_res.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                if v.strip():
                    props[k] = v.strip()
        sections = parse_sections((await adb.raw(device, BOARD_INFO_SCRIPT, 30)).stdout)
        board = "android" if "ro.build.version.release" in props else detect_board(sections)
        out: dict[str, Any] = {"device": dev_name(device), "board_type": board, "info": sections}
        if props:
            out["android_properties"] = props
        return out

    @tool(mcp, annotations=ro)
    async def adb_read_file(path: str, device: str | None = None, max_bytes: int = 200_000) -> dict[str, Any]:
        """Read a text file from the device (first `max_bytes` bytes)."""
        res = await adb.run(device, ["exec-out", f"head -c {int(max_bytes)} {q(path)}"], 60)
        if res.exit_code not in (0, None) or ("No such file" in res.stdout and len(res.stdout) < 300):
            raise FileNotFoundError((res.stderr or res.stdout).strip())
        return {"device": dev_name(device), "path": path, "content": res.stdout}

    @tool(mcp, annotations=rw)
    async def adb_write_file(path: str, content: str, device: str | None = None, mode: str | None = None) -> str:
        """Create/overwrite a text file on the device (pushes a temp file). `mode` is octal, e.g. "755"."""
        fd, tmp = tempfile.mkstemp(prefix="misc-mcp-")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(content)
            res = await adb.run(device, ["push", tmp, path], 120)
            if res.exit_code != 0:
                raise RuntimeError((res.stderr or res.stdout).strip())
        finally:
            os.unlink(tmp)
        if mode:
            await adb.raw(device, f"chmod {q(mode)} {q(path)}", 15)
        return f"Wrote {len(content.encode())} bytes to {dev_name(device)}:{path}"

    @tool(mcp, annotations=rw)
    async def adb_push(local_path: str, remote_path: str, device: str | None = None) -> dict[str, Any]:
        """Copy a local file or directory to the device (`adb push`)."""
        src = expand_local_path(local_path)
        if not src.exists():
            raise FileNotFoundError(f"Local path not found: {src}")
        return adb.result(device, await adb.run(device, ["push", str(src), remote_path], 600))

    @tool(mcp, annotations=rw)
    async def adb_pull(remote_path: str, local_path: str, device: str | None = None) -> dict[str, Any]:
        """Copy a file or directory from the device to a local path (`adb pull`)."""
        dst = expand_local_path(local_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        return adb.result(device, await adb.run(device, ["pull", remote_path, str(dst)], 600))

    @tool(mcp, annotations=ro)
    async def adb_logcat(
        device: str | None = None, lines: int = 200, filter_spec: str | None = None, clear: bool = False
    ) -> dict[str, Any]:
        """Dump recent Android logcat lines (non-blocking).

        Args:
            lines: number of most recent lines to return.
            filter_spec: optional logcat filter, e.g. "ActivityManager:I *:S" or "*:E".
            clear: clear the log buffer after reading.
        """
        args = ["logcat", "-d", "-t", str(lines)] + (filter_spec.split() if filter_spec else [])
        res = adb.result(device, await adb.run(device, args, 30))
        if clear:
            await adb.run(device, ["logcat", "-c"], 15)
        return res

    @tool(mcp, annotations=rw)
    async def adb_install(apk_path: str, device: str | None = None, replace: bool = True) -> dict[str, Any]:
        """Install an APK on an Android device (`adb install [-r]`)."""
        apk = expand_local_path(apk_path)
        if not apk.is_file():
            raise FileNotFoundError(f"APK not found: {apk}")
        args = ["install"] + (["-r"] if replace else []) + [str(apk)]
        return adb.result(device, await adb.run(device, args, 600))

    @tool(mcp, annotations=rw)
    async def adb_reboot(device: str | None = None, mode: str | None = None) -> dict[str, Any]:
        """Reboot the device. `mode` may be None (normal), "bootloader", "recovery", "sideload" or "fastboot"."""
        if mode not in (None, "bootloader", "recovery", "sideload", "fastboot"):
            raise ValueError(f"Unsupported reboot mode: {mode}")
        return adb.result(device, await adb.run(device, ["reboot"] + ([mode] if mode else []), 30))

    return None
