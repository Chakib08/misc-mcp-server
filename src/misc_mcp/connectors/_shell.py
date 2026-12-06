"""Shared remote-shell layer used by the SSH and ADB connectors.

It gives an LLM agent what it needs to work unattended on a device:

* ``exec``: one-shot commands with a timeout. Each command records its PID in a temp
  file so that on timeout the whole remote process group is killed (no orphans).
* background **jobs**: start a long-running command (build, server, training, flashing ...)
  detached with ``nohup``/``setsid``, then poll its status/output, list jobs and stop them.
  Job state lives on the device in ``<jobs_dir>/<job_id>/{cmd,pid,out,exit,started}``, so
  jobs survive MCP server restarts and dropped connections.

Everything is plain POSIX sh so it works on Raspberry Pi OS, Jetson L4T, busybox and Android toybox.
A connector only has to provide a :class:`Backend` that can run a script on the device.
"""

from __future__ import annotations

import secrets
import shlex
import time
from dataclasses import dataclass
from typing import Any, Protocol

from misc_mcp.utils import CommandResult, truncate

q = shlex.quote

# First writable temp dir on the device (Linux /tmp, Android /data/local/tmp, or $TMPDIR).
TMP_EXPR = (
    'for _t in "$TMPDIR" /tmp /data/local/tmp; do '
    'if [ -n "$_t" ] && [ -d "$_t" ] && [ -w "$_t" ]; then echo "$_t"; break; fi; done'
)
USER_SHELL = '"${SHELL:-/bin/sh}"'
EXIT_MARKER = "__MISC_MCP_EXIT__="


def new_id() -> str:
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"


def _pidfile(run_id: str) -> str:
    return f'"$({TMP_EXPR})/misc-mcp-{run_id}.pid"'


def jobs_dir_expr(configured: str | None) -> str:
    """Shell expression (already quoted) for the jobs directory."""
    if not configured:
        return f'"$({TMP_EXPR})/misc-mcp-jobs"'
    if configured.startswith("~/"):
        return f'"$HOME"/{q(configured[2:])}'
    return q(configured)


def wrap_exec(command: str, run_id: str, cwd: str | None = None, exit_marker: bool = False) -> str:
    """Run ``command`` in the user's shell, recording the wrapper PID (a process-group
    leader under sshd/adbd) so a timed-out command can be killed with its children."""
    body = f"cd {q(cwd)} && {command}" if cwd else command
    script = (
        f'_pf={_pidfile(run_id)}; echo $$ > "$_pf" 2>/dev/null; '
        f"{USER_SHELL} -c {q(body)}; _rc=$?; rm -f \"$_pf\""
    )
    if exit_marker:
        script += f'; echo; echo "{EXIT_MARKER}$_rc"'
    return script + "; exit $_rc"


def kill_exec_script(run_id: str) -> str:
    return (
        f'_pf={_pidfile(run_id)}; [ -f "$_pf" ] || exit 0; _p=$(cat "$_pf"); '
        "kill -TERM -- -$_p 2>/dev/null || { pkill -TERM -P $_p 2>/dev/null; kill -TERM $_p 2>/dev/null; }; "
        "sleep 1; kill -KILL -- -$_p 2>/dev/null; pkill -KILL -P $_p 2>/dev/null; "
        'kill -KILL $_p 2>/dev/null; rm -f "$_pf"; echo killed'
    )


def split_exit_marker(stdout: str) -> tuple[str, int | None]:
    idx = stdout.rfind(EXIT_MARKER)
    if idx < 0:
        return stdout, None
    code = stdout[idx + len(EXIT_MARKER):].strip()
    out = stdout[:idx]
    if out.endswith("\n\n"):
        out = out[:-1]
    elif out.endswith("\n"):
        out = out[:-1]
    try:
        return out, int(code)
    except ValueError:
        return stdout, None


# ---- background jobs --------------------------------------------------------------------

def job_start_script(jobs_dir: str, job_id: str, command: str, cwd: str | None) -> str:
    """Launch ``command`` detached (setsid + nohup), logging to ``<jobs_dir>/<job_id>/out``.
    To run a job as root, the connector wraps this whole script in its sudo/su mechanism."""
    cd = f"cd {q(cwd)} && " if cwd else ""
    # $1 = job dir. The exit code is written by the same shell that ran the command.
    inner = f'{cd}{USER_SHELL} -c {q(command)}; echo $? > "$1/exit"'
    return (
        f'_d={jobs_dir}/{q(job_id)}; mkdir -p "$_d" || exit 1; '
        f'printf "%s\\n" {q(command)} > "$_d/cmd"; date +%s > "$_d/started"; '
        + (f'printf "%s\\n" {q(cwd)} > "$_d/cwd"; ' if cwd else "")
        + "_S=; command -v setsid >/dev/null 2>&1 && _S=setsid; "
        + f'$_S nohup sh -c {q(inner)} _ "$_d" > "$_d/out" 2>&1 < /dev/null & '
        + 'echo $! > "$_d/pid"; echo "__JOB_PID__=$!"'
    )


_STATE = (
    'if [ -f "$_d/exit" ]; then _s=exited; '
    'elif [ -n "$_p" ] && [ -d /proc/$_p ]; then _s=running; '
    'elif [ -f "$_d/exit" ]; then _s=exited; else _s=dead; fi'
)


def job_status_script(jobs_dir: str, job_id: str, wait: int, lines: int) -> str:
    return (
        f'_d={jobs_dir}/{q(job_id)}; [ -d "$_d" ] || {{ echo __NOJOB__; exit 0; }}; '
        '_p=$(cat "$_d/pid" 2>/dev/null); _i=0; '
        f'while [ $_i -lt {int(wait)} ] && [ ! -f "$_d/exit" ] && [ -n "$_p" ] && [ -d /proc/$_p ]; '
        "do sleep 1; _i=$((_i+1)); done; "
        f"{_STATE}; "
        'echo "state=$_s"; [ -f "$_d/exit" ] && echo "exit_code=$(cat "$_d/exit")"; '
        'echo "pid=$_p"; echo "started=$(cat "$_d/started" 2>/dev/null)"; echo "now=$(date +%s)"; '
        'echo "output_bytes=$(wc -c < "$_d/out" 2>/dev/null)"; '
        '[ -f "$_d/sudo" ] && echo "sudo=1"; '
        'echo __CMD__; cat "$_d/cmd"; '
        f'echo __OUTPUT__; tail -n {int(lines)} "$_d/out" 2>/dev/null'
    )


def job_list_script(jobs_dir: str) -> str:
    return (
        f"_jd={jobs_dir}; [ -d \"$_jd\" ] || exit 0; "
        'for _d in "$_jd"/*; do [ -d "$_d" ] || continue; '
        '_p=$(cat "$_d/pid" 2>/dev/null); '
        f"{_STATE}; "
        '_e=; [ -f "$_d/exit" ] && _e=$(cat "$_d/exit"); '
        "printf '%s\\t%s\\t%s\\t%s\\t%s\\n' \"${_d##*/}\" \"$_s\" \"$_e\" "
        '"$(cat "$_d/started" 2>/dev/null)" "$(head -n 1 "$_d/cmd" 2>/dev/null | cut -c1-200)"; done'
    )


def job_stop_script(jobs_dir: str, job_id: str, remove: bool) -> str:
    return (
        f'_d={jobs_dir}/{q(job_id)}; [ -d "$_d" ] || {{ echo __NOJOB__; exit 0; }}; '
        '_p=$(cat "$_d/pid" 2>/dev/null); '
        'if [ -n "$_p" ] && [ -d /proc/$_p ] && [ ! -f "$_d/exit" ]; then '
        "kill -TERM -- -$_p 2>/dev/null || { pkill -TERM -P $_p 2>/dev/null; kill -TERM $_p 2>/dev/null; }; "
        "_i=0; while [ $_i -lt 5 ] && [ -d /proc/$_p ]; do sleep 1; _i=$((_i+1)); done; "
        "if [ -d /proc/$_p ]; then kill -KILL -- -$_p 2>/dev/null || "
        "{ pkill -KILL -P $_p 2>/dev/null; kill -KILL $_p 2>/dev/null; }; fi; "
        "echo stopped; else echo not_running; fi"
        + ('; rm -rf "$_d" && echo removed' if remove else "")
    )


def parse_status(text: str) -> dict[str, Any]:
    if "__NOJOB__" in text:
        raise ValueError("No such job (check the id with *_job_list)")
    head, _, rest = text.partition("__CMD__\n")
    cmd, _, output = rest.partition("__OUTPUT__\n")
    info: dict[str, Any] = {}
    for line in head.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            info[k] = v
    out: dict[str, Any] = {"state": info.get("state", "unknown")}
    if info.get("exit_code", "").strip().lstrip("-").isdigit():
        out["exit_code"] = int(info["exit_code"])
    for k in ("pid", "output_bytes"):
        if info.get(k, "").strip().isdigit():
            out[k] = int(info[k])
    if info.get("started", "").isdigit() and info.get("now", "").isdigit():
        out["elapsed_seconds"] = int(info["now"]) - int(info["started"])
    if info.get("sudo"):
        out["sudo"] = True
    out["command"] = cmd.strip()
    out["output_tail"] = output
    return out


def parse_list(text: str) -> list[dict[str, Any]]:
    jobs = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) != 5:
            continue
        job_id, state, exit_code, started, cmd = parts
        job: dict[str, Any] = {"job_id": job_id, "state": state, "command": cmd}
        if exit_code.strip().lstrip("-").isdigit():
            job["exit_code"] = int(exit_code)
        if started.isdigit():
            job["started"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(started)))
        jobs.append(job)
    return sorted(jobs, key=lambda j: j["job_id"])


# ---- runner -----------------------------------------------------------------------------

class Backend(Protocol):
    limits: Any

    async def raw(self, target: str | None, script: str, timeout: float, stdin: str | None = None) -> CommandResult:
        """Run ``script`` with the device's shell. Must close stdin when ``stdin`` is None."""

    async def exit_marker_needed(self, target: str | None) -> bool:
        """True when the transport cannot report exit codes (e.g. adb without shell_v2)."""

    def sudo(self, target: str | None, command: str) -> tuple[str, str | None]:
        """Return (command wrapped in sudo, stdin prefix holding the password or None)."""

    def jobs_dir(self, target: str | None) -> str:
        """Shell expression for the jobs directory."""


@dataclass
class ShellRunner:
    backend: Backend

    @property
    def limit(self) -> int:
        return self.backend.limits.max_output_chars

    async def exec(
        self,
        target: str | None,
        command: str,
        timeout: float | None = None,
        cwd: str | None = None,
        stdin: str | None = None,
        sudo: bool = False,
    ) -> dict[str, Any]:
        timeout = timeout or self.backend.limits.default_timeout
        run_id = new_id()
        feed = stdin
        if sudo:
            command, pw = self.backend.sudo(target, command)
            if pw is not None:
                feed = pw + (stdin or "")
        marker = await self.backend.exit_marker_needed(target)
        res = await self.backend.raw(target, wrap_exec(command, run_id, cwd, marker), timeout, feed)
        out, code = res.stdout, res.exit_code
        if marker:
            out, code = split_exit_marker(out)
        result: dict[str, Any] = {
            "exit_code": None if res.timed_out else code,
            "timed_out": res.timed_out,
            "stdout": truncate(out, self.limit),
            "stderr": truncate(res.stderr, self.limit),
        }
        if res.timed_out:
            try:
                await self.backend.raw(target, kill_exec_script(run_id), 15)
                result["note"] = (
                    f"Command exceeded {timeout:g}s and was killed. For long-running work use the "
                    "*_job_start tool and poll it with *_job_status."
                )
            except Exception as e:  # best effort
                result["note"] = f"Command exceeded {timeout:g}s; killing it failed: {e}"
        return result

    async def _resolved_jobs_dir(self, target: str | None) -> str:
        """Jobs dir resolved as the normal user (so root jobs land in the same place)."""
        res = await self.backend.raw(target, f"echo {self.backend.jobs_dir(target)}", 15)
        path = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else ""
        if not path.startswith("/"):
            raise RuntimeError(f"Could not resolve jobs directory: {res.stderr.strip() or res.stdout!r}")
        return q(path)

    async def job_start(
        self, target: str | None, command: str, cwd: str | None = None, sudo: bool = False
    ) -> dict[str, Any]:
        job_id = new_id()
        feed = None
        if sudo:
            jobs_dir = await self._resolved_jobs_dir(target)
            # Create the job dir as the normal user so later non-root jobs can still use jobs_dir.
            prep = await self.backend.raw(
                target, f'mkdir -p {jobs_dir}/{q(job_id)} && touch {jobs_dir}/{q(job_id)}/sudo', 15
            )
            if prep.exit_code not in (0, None):
                raise RuntimeError(f"Could not create job directory: {prep.stderr.strip()}")
            script, feed = self.backend.sudo(target, job_start_script(jobs_dir, job_id, command, cwd))
        else:
            script = job_start_script(self.backend.jobs_dir(target), job_id, command, cwd)
        res = await self.backend.raw(target, script, 30, feed)
        pid = None
        for line in res.stdout.splitlines():
            if line.startswith("__JOB_PID__="):
                pid = int(line.split("=", 1)[1])
        if pid is None:
            raise RuntimeError(f"Failed to start job: {res.stderr.strip() or res.stdout.strip()}")
        return {
            "job_id": job_id,
            "pid": pid,
            "hint": "Poll with *_job_status(job_id, wait_seconds=...) and stop with *_job_stop.",
        }

    async def job_status(self, target: str | None, job_id: str, wait_seconds: int = 0, tail_lines: int = 50):
        wait_seconds = max(0, min(int(wait_seconds), 600))
        script = job_status_script(self.backend.jobs_dir(target), job_id, wait_seconds, max(1, tail_lines))
        res = await self.backend.raw(target, script, wait_seconds + 30)
        status = parse_status(res.stdout)
        status["job_id"] = job_id
        status["output_tail"] = truncate(status["output_tail"], self.limit)
        return status

    async def job_list(self, target: str | None) -> list[dict[str, Any]]:
        res = await self.backend.raw(target, job_list_script(self.backend.jobs_dir(target)), 30)
        return parse_list(res.stdout)

    async def job_stop(self, target: str | None, job_id: str, remove: bool = False) -> str:
        jobs_dir = await self._resolved_jobs_dir(target)
        script = job_stop_script(jobs_dir, job_id, remove)
        status = await self.backend.raw(target, f"[ -f {jobs_dir}/{q(job_id)}/sudo ] && echo yes", 15)
        if status.stdout.strip() == "yes":  # job runs as root: stop it as root too
            script, feed = self.backend.sudo(target, script)
            res = await self.backend.raw(target, script, 30, feed)
        else:
            res = await self.backend.raw(target, script, 30)
        if "__NOJOB__" in res.stdout:
            raise ValueError("No such job (check the id with *_job_list)")
        return (res.stdout + res.stderr).strip()
