"""Configuration loading.

Lookup order for the config file:
  1. path given with ``--config``
  2. ``$MISC_MCP_CONFIG``
  3. ``./config.yaml``
  4. ``~/.config/misc-mcp/config.yaml``

Every setting has a default, so the server also runs with no config file at all.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONNECTORS = ["ssh", "adb"]


@dataclass
class Limits:
    # Command output above this many characters is truncated (head + tail are kept).
    max_output_chars: int = 20_000
    # Default timeout in seconds for remote/shell commands.
    default_timeout: float = 60.0


@dataclass
class Config:
    connectors: list[str] = field(default_factory=lambda: list(DEFAULT_CONNECTORS))
    limits: Limits = field(default_factory=Limits)
    # Raw per-connector sections (e.g. config.sections["ssh"]); each connector parses its own.
    sections: dict[str, dict[str, Any]] = field(default_factory=dict)
    source: Path | None = None

    def section(self, name: str) -> dict[str, Any]:
        return self.sections.get(name) or {}


def _candidate_paths(explicit: str | None) -> list[Path]:
    paths: list[Path] = []
    if explicit:
        paths.append(Path(explicit))
    if env := os.environ.get("MISC_MCP_CONFIG"):
        paths.append(Path(env))
    paths.append(Path.cwd() / "config.yaml")
    paths.append(Path.home() / ".config" / "misc-mcp" / "config.yaml")
    return paths


def load_config(explicit: str | None = None) -> Config:
    for path in _candidate_paths(explicit):
        path = path.expanduser()
        if path.is_file():
            data = yaml.safe_load(path.read_text()) or {}
            return parse_config(data, source=path)
        if explicit and path == Path(explicit).expanduser():
            raise FileNotFoundError(f"Config file not found: {path}")
    return Config()


def parse_config(data: dict[str, Any], source: Path | None = None) -> Config:
    if not isinstance(data, dict):
        raise ValueError("Config root must be a mapping")
    limits_raw = data.get("limits") or {}
    limits = Limits(
        max_output_chars=int(limits_raw.get("max_output_chars", Limits.max_output_chars)),
        default_timeout=float(limits_raw.get("default_timeout", Limits.default_timeout)),
    )
    connectors = data.get("connectors", DEFAULT_CONNECTORS)
    sections = {k: v for k, v in data.items() if k not in ("connectors", "limits") and isinstance(v, dict)}
    return Config(connectors=list(connectors), limits=limits, sections=sections, source=source)
