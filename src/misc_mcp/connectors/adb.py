"""ADB connector: talk to Android devices and adbd-enabled Linux boards via the `adb` CLI.

``device`` arguments accept a name from the ``adb.devices`` config section, a raw serial
(``emulator-5554``, ``192.168.1.70:5555`` ...), or nothing when exactly one device is attached.
"""

from __future__ import annotations

import shutil
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from misc_mcp.config import Config
from misc_mcp.connectors import tool
from misc_mcp.connectors._board_info import BOARD_INFO_SCRIPT, detect_board, parse_sections
from misc_mcp.utils import CommandResult, expand_local_path, run_local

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
    def __init__(self, section: dict[str, Any], limits) -> None:
        self.adb_path = section.get("adb_path") or shutil.which("adb") or "adb"
        self.devices: dict[str, dict[str, Any]] = section.get("devices") or {}
        self.limits = limits

    def serial(self, device: str | None) -> str | None:
        if device is None:
            return None
        dev = self.devices.get(device)
        if dev:
            return dev.get("serial") or device
        return device

    async def raw(self, args: list[str], timeout: float | None = None) -> CommandResult:
        if not shutil.which(self.adb_path) and not expand_local_path(self.adb_path).is_file():
            raise RuntimeError(
                f"adb executable not found ('{self.adb_path}'). Install it "
                "(e.g. `sudo apt install adb` or Android platform-tools) or set adb.adb_path in the config."
            )
        return await run_local([self.adb_path, *args], timeout or self.limits.default_timeout)

    async def run(self, device: str | None, args: list[str], timeout: float | None = None) -> CommandResult:
        serial = self.serial(device)
        prefix = ["-s", serial] if serial else []
        return await self.raw(prefix + args, timeout)

    def result(self, device: str | None, res: CommandResult) -> dict[str, Any]:
        d = res.to_dict(self.limits.max_output_chars)
        d["device"] = self.serial(device) or "(default)"
        return d

    async def connect_configured(self, device: str | None) -> None:
        """For configured network devices, make sure `adb connect` has been done."""
        dev = self.devices.get(device or "")
        serial = self.serial(device)
        if dev and dev.get("auto_connect", True) and serial and ":" in serial:
            listed = parse_devices_output((await self.raw(["devices", "-l"], 15)).stdout)
            if not any(d["serial"] == serial and d["state"] == "device" for d in listed):
                await self.raw(["connect", serial], 20)


def register(mcp: MCPServer, config: Config):
    adb = ADB(config.section("adb"), config.limits)
    ro = ToolAnnotations(read_only_hint=True, open_world_hint=True)
    rw = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)

    @tool(mcp, annotations=ro)
    async def adb_devices() -> dict[str, Any]:
        """List devices attached to the local adb server (USB and network) and devices named in the config."""
        res = await adb.raw(["devices", "-l"], 15)
        return {
            "attached": parse_devices_output(res.stdout),
            "configured_devices": adb.devices,
            "stderr": res.stderr.strip(),
        }

    @tool(mcp, annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
    async def adb_connect(address: str) -> str:
        """Connect to a device over TCP/IP (`adb connect host[:port]`, default port 5555).
        A configured device name is also accepted."""
        res = await adb.raw(["connect", adb.serial(address) or address], 20)
        return (res.stdout + res.stderr).strip()

    @tool(mcp, annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
    async def adb_disconnect(address: str | None = None) -> str:
        """Disconnect a TCP/IP device, or all TCP/IP devices if `address` is omitted."""
        args = ["disconnect"] + ([adb.serial(address) or address] if address else [])
        res = await adb.raw(args, 15)
        return (res.stdout + res.stderr).strip()

    @tool(mcp, annotations=rw)
    async def adb_shell(command: str, device: str | None = None, timeout: float | None = None) -> dict[str, Any]:
        """Run a shell command on the device (`adb shell <command>`) and return exit code, stdout, stderr.

        Args:
            command: shell command line, interpreted by the device's shell.
            device: configured name or serial; may be omitted when only one device is attached.
            timeout: seconds before the command is killed (default from config, 60s).
        """
        await adb.connect_configured(device)
        return adb.result(device, await adb.run(device, ["shell", command], timeout))

    @tool(mcp, annotations=ro)
    async def adb_device_info(device: str | None = None) -> dict[str, Any]:
        """Overview of the device: Android build properties (if Android) plus model, kernel, CPU, memory,
        disk, temperatures and network (works on adbd-enabled Linux boards too)."""
        await adb.connect_configured(device)
        props_cmd = "; ".join(f"echo {p}=$(getprop {p} 2>/dev/null)" for p in ANDROID_PROPS)
        props_res = await adb.run(device, ["shell", props_cmd], 20)
        props = {}
        for line in props_res.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                if v.strip():
                    props[k] = v.strip()
        info_res = await adb.run(device, ["shell", BOARD_INFO_SCRIPT], 30)
        sections = parse_sections(info_res.stdout)
        board = "android" if "ro.build.version.release" in props else detect_board(sections)
        out: dict[str, Any] = {"device": adb.serial(device) or "(default)", "board_type": board, "info": sections}
        if props:
            out["android_properties"] = props
        if info_res.exit_code not in (0, None) and not sections:
            out["error"] = info_res.stderr.strip()
        return out

    @tool(mcp, annotations=rw)
    async def adb_push(local_path: str, remote_path: str, device: str | None = None) -> dict[str, Any]:
        """Copy a local file or directory to the device (`adb push`)."""
        src = expand_local_path(local_path)
        if not src.exists():
            raise FileNotFoundError(f"Local path not found: {src}")
        await adb.connect_configured(device)
        return adb.result(device, await adb.run(device, ["push", str(src), remote_path], 600))

    @tool(mcp, annotations=rw)
    async def adb_pull(remote_path: str, local_path: str, device: str | None = None) -> dict[str, Any]:
        """Copy a file or directory from the device to a local path (`adb pull`)."""
        dst = expand_local_path(local_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        await adb.connect_configured(device)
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
        await adb.connect_configured(device)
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
        await adb.connect_configured(device)
        args = ["install"] + (["-r"] if replace else []) + [str(apk)]
        return adb.result(device, await adb.run(device, args, 600))

    @tool(mcp, annotations=rw)
    async def adb_reboot(device: str | None = None, mode: str | None = None) -> dict[str, Any]:
        """Reboot the device. `mode` may be None (normal), "bootloader", "recovery", "sideload" or "fastboot"."""
        if mode not in (None, "bootloader", "recovery", "sideload", "fastboot"):
            raise ValueError(f"Unsupported reboot mode: {mode}")
        await adb.connect_configured(device)
        return adb.result(device, await adb.run(device, ["reboot"] + ([mode] if mode else []), 30))

    return None
