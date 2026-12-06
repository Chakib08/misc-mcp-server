"""Server entrypoint: builds the MCPServer and registers enabled connectors."""

from __future__ import annotations

import argparse
import logging
import sys
from contextlib import asynccontextmanager

from mcp.server.mcpserver import MCPServer

from misc_mcp import __version__, connectors
from misc_mcp.config import Config, load_config

log = logging.getLogger("misc_mcp")

INSTRUCTIONS = """\
Multi-purpose personal toolbox.
- ssh_* tools: Linux boards and servers (Raspberry Pi, Jetson, ...). Start with ssh_list_targets.
- adb_* tools: Android devices and adbd-enabled boards. Start with adb_devices.
Prefer *_board_info / adb_device_info to get an overview before running ad-hoc commands.
"""


def build_server(config: Config, log_level: str = "WARNING") -> MCPServer:
    cleanups: list[connectors.Cleanup] = []

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield {}
        finally:
            for cleanup in cleanups:
                try:
                    await cleanup()
                except Exception:  # never let one connector block shutdown
                    log.exception("cleanup failed")

    mcp = MCPServer(
        name="misc-mcp",
        version=__version__,
        instructions=INSTRUCTIONS,
        lifespan=lifespan,
        log_level=log_level.upper(),
    )
    for name in config.connectors:
        cleanup = connectors.load(name).register(mcp, config)
        if cleanup is not None:
            cleanups.append(cleanup)
        log.info("connector loaded: %s", name)
    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="misc-mcp", description=__doc__)
    parser.add_argument("--config", help="path to config.yaml")
    parser.add_argument("--transport", choices=["stdio", "streamable-http", "sse"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="bind address for HTTP transports")
    parser.add_argument("--port", type=int, default=8765, help="port for HTTP transports")
    parser.add_argument("--log-level", default="WARNING")
    args = parser.parse_args(argv)

    # stdout is the MCP channel in stdio mode, so logs go to stderr.
    logging.basicConfig(level=args.log_level.upper(), stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")

    config = load_config(args.config)
    log.info("config: %s", config.source or "(defaults)")
    mcp = build_server(config, args.log_level)
    if args.transport == "stdio":
        mcp.run("stdio")
    else:
        mcp.run(args.transport, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
