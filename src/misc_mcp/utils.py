"""Small helpers shared by connectors."""

from __future__ import annotations

import asyncio
import os
from dataclasses import asdict, dataclass
from pathlib import Path


def truncate(text: str, limit: int) -> str:
    """Keep the head and tail of ``text`` if it exceeds ``limit`` characters."""
    if limit <= 0 or len(text) <= limit:
        return text
    head = limit * 2 // 3
    tail = limit - head
    dropped = len(text) - head - tail
    return f"{text[:head]}\n\n... [{dropped} characters truncated] ...\n\n{text[-tail:]}"


def expand_local_path(path: str) -> Path:
    """Expand ``~`` and env vars in a local path and make it absolute."""
    return Path(os.path.expandvars(os.path.expanduser(path))).resolve()


@dataclass
class CommandResult:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False

    def to_dict(self, limit: int) -> dict:
        d = asdict(self)
        d["stdout"] = truncate(self.stdout, limit)
        d["stderr"] = truncate(self.stderr, limit)
        return d


async def run_local(args: list[str], timeout: float, stdin: bytes | None = None) -> CommandResult:
    """Run a local executable (no shell) with a timeout. Kills it on timeout."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as e:
        raise RuntimeError(f"Executable not found: {args[0]}") from e
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        out, err = await proc.communicate()
        return CommandResult(None, out.decode(errors="replace"), err.decode(errors="replace"), timed_out=True)
    return CommandResult(proc.returncode, out.decode(errors="replace"), err.decode(errors="replace"))
