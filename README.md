# misc-mcp-server

A personal, modular [MCP](https://modelcontextprotocol.io) server. The first connectors give an AI
assistant access to **embedded boards** (Raspberry Pi, Jetson Nano, Android/adbd boards) over
**SSH** and **ADB**. More connectors (web scraping, ...) can be added as plain Python files.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp config.example.yaml config.yaml     # optional, then edit your devices
```

For ADB tools, install `adb` (`sudo apt install adb` or Android platform-tools).

### Register with Claude Code

```bash
claude mcp add --scope user misc -- /path/to/misc-mcp-server/.venv/bin/misc-mcp \
    --config /path/to/misc-mcp-server/config.yaml
```

Other MCP clients (Claude Desktop, Cursor, ...) use the same command in their JSON config.
For a network server: `misc-mcp --transport streamable-http --port 8765` (endpoint `/mcp`).

## Tools

### SSH (`ssh` connector)
`target` = device name from config, a `~/.ssh/config` alias, or `[user@]host[:port]`.
Connections are pooled; `~/.ssh/config` (HostName, User, Port, IdentityFile, ProxyJump) and
your ssh-agent are honoured.

| Tool | What it does |
|---|---|
| `ssh_list_targets` | configured devices, `~/.ssh/config` hosts, open connections |
| `ssh_exec` | run a command → exit code / stdout / stderr; `timeout`, `sudo` options |
| `ssh_board_info` | model, OS, kernel, CPU, RAM, disk, temps, network, Jetson L4T/JetPack, Pi `vcgencmd` |
| `ssh_upload` / `ssh_download` | SFTP file or directory transfer |
| `ssh_disconnect` | close one or all pooled connections |

### ADB (`adb` connector)
`device` = configured name, serial, or omitted when only one device is attached.

| Tool | What it does |
|---|---|
| `adb_devices` | attached devices (`adb devices -l`) + configured ones |
| `adb_connect` / `adb_disconnect` | TCP/IP connections |
| `adb_shell` | run a shell command |
| `adb_device_info` | Android properties + the same board overview as SSH |
| `adb_push` / `adb_pull` | file transfer |
| `adb_logcat` | dump recent logcat lines with optional filter |
| `adb_install` | install an APK |
| `adb_reboot` | reboot (normal / bootloader / recovery / ...) |

## Security notes
- These tools run **arbitrary commands** on your devices. Only connect the server to clients you trust,
  and keep per-call approval enabled in your client for `ssh_exec` / `adb_shell` if you want a human in the loop.
- Put passwords in env vars (`password_env`, `sudo_password_env`) — never as tool arguments.
- Host keys are verified against `~/.ssh/known_hosts` by default. For a new board, `ssh` into it once
  manually, or set `verify_host_key: false` for that device on a trusted network.

## Adding a connector
1. Create `src/misc_mcp/connectors/<name>.py` with `register(mcp, config)`; decorate tools with
   `@tool(mcp, ...)` from `misc_mcp.connectors` (gives the model readable error messages).
   Read your settings from `config.section("<name>")`. Return an async cleanup function or `None`.
2. Add it to `AVAILABLE` in `src/misc_mcp/connectors/__init__.py`.
3. Enable it under `connectors:` in `config.yaml`.

## Tests
```bash
.venv/bin/pytest
# live SSH test against a real board:
MISC_MCP_TEST_SSH_HOST=pi@192.168.1.50 MISC_MCP_TEST_SSH_KEY=~/.ssh/id_ed25519 .venv/bin/pytest
```
