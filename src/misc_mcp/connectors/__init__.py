"""Connectors (groups of tools).

Each connector is a Python file in this package exposing::

    def register(mcp: MCPServer, config: Config) -> Cleanup | None

where ``Cleanup`` is an optional ``async () -> None`` called on server shutdown.
To add a new capability (web scraping, serial ports, ...), drop a file here,
add it to ``AVAILABLE`` and enable it under ``connectors:`` in the config.
"""

from __future__ import annotations

import importlib
from collections.abc import Awaitable, Callable

Cleanup = Callable[[], Awaitable[None]]

# connector name in config -> import path
AVAILABLE: dict[str, str] = {
    "ssh": "misc_mcp.connectors.ssh",
    "adb": "misc_mcp.connectors.adb",
}


def load(name: str):
    try:
        path = AVAILABLE[name]
    except KeyError:
        raise ValueError(f"Unknown connector '{name}'. Available: {', '.join(sorted(AVAILABLE))}") from None
    return importlib.import_module(path)


def _friendly_errors(fn):
    """Re-raise exceptions as ToolError so their message reaches the model.

    MCP SDK 2.x hides the text of unexpected exceptions ("Error executing tool x"); for a
    personal toolbox the real reason (host unreachable, file missing, adb not installed...)
    is exactly what the model needs to recover.
    """
    import functools
    import inspect

    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.shared.exceptions import MCPError

    def convert(exc: Exception) -> Exception:
        if isinstance(exc, (ToolError, MCPError)):
            return exc
        return ToolError(f"{type(exc).__name__}: {exc}")

    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except Exception as exc:
                new = convert(exc)
                if new is exc:
                    raise
                raise new from exc
    else:
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                new = convert(exc)
                if new is exc:
                    raise
                raise new from exc
    wrapper.__signature__ = inspect.signature(fn, eval_str=True)
    return wrapper


def tool(mcp, **kwargs):
    """Like ``@mcp.tool(...)`` but with readable error messages. Use this in every connector."""

    def decorator(fn):
        return mcp.tool(**kwargs)(_friendly_errors(fn))

    return decorator
