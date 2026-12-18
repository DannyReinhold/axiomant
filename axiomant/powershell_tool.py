"""The built-in PowerShell tool: schema + execution."""

from __future__ import annotations

import os
import subprocess
import time
from typing import Any

TOOL_NAME = "powershell"

TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": (
            "Execute a PowerShell command on the host machine and return its output. "
            "Use this for anything involving the local system: files, processes, services, "
            "git, builds, installed software, environment variables, network config, etc. "
            "Commands run non-interactively (no profile, no prompts). Keep commands short; "
            "avoid anything that waits for user input."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "The PowerShell command line to execute.",
                },
                "timeout": {
                    "type": "number",
                    "description": "Optional override of the execution timeout, in seconds.",
                },
            },
            "required": ["command"],
        },
    },
}


def _decode(data: bytes | None) -> str:
    if not data:
        return ""
    return data.decode("utf-8", errors="replace")


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if limit and len(text) > limit:
        return text[:limit] + f"\n… [truncated, {len(text) - limit} more chars]", True
    return text, False


def run_powershell(
    command: str,
    *,
    shell: str = "powershell",
    timeout: float = 120.0,
    max_output_chars: int = 8000,
    cwd: str | None = None,
) -> dict[str, Any]:
    """Run a PowerShell command and return a result dict.

    Keys: ok, error, command, returncode, duration, timed_out, stdout, stderr, truncated
    """
    argv = [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command]
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    start = time.time()
    try:
        proc = subprocess.run(
            argv, capture_output=True, timeout=timeout, cwd=cwd or None, **kwargs
        )
        stdout, stderr = _decode(proc.stdout), _decode(proc.stderr)
        code, timed_out = proc.returncode, False
    except subprocess.TimeoutExpired as exc:
        stdout, stderr = _decode(exc.stdout), _decode(exc.stderr)
        code, timed_out = -1, True
    except FileNotFoundError:
        return {
            "ok": False,
            "error": f"shell not found: {shell!r} — install PowerShell or set [powershell].shell to 'pwsh'",
            "command": command,
            "returncode": None,
            "duration": 0.0,
            "timed_out": False,
            "stdout": "",
            "stderr": "",
            "truncated": False,
        }
    duration = time.time() - start
    stdout, truncated_out = _truncate(stdout, max_output_chars)
    stderr, truncated_err = _truncate(stderr, max_output_chars)
    ok = code == 0 and not timed_out and not stderr.strip()
    return {
        "ok": ok,
        "error": None,
        "command": command,
        "returncode": code,
        "duration": round(duration, 2),
        "timed_out": timed_out,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": truncated_out or truncated_err,
    }


def format_for_model(res: dict[str, Any]) -> str:
    """Compact textual result sent back to the model as the tool message."""
    if res.get("error"):
        return f"ERROR: {res['error']}"
    parts = [
        f"Command: {res['command']}",
        f"Exit code: {res['returncode']}",
        f"Duration: {res['duration']}s",
    ]
    if res.get("timed_out"):
        parts.append("The command TIMED OUT and was killed.")
    if res.get("stdout"):
        parts.append("Stdout:\n" + res["stdout"])
    if res.get("stderr"):
        parts.append("Stderr:\n" + res["stderr"])
    if not res.get("stdout") and not res.get("stderr"):
        parts.append("(no output)")
    return "\n\n".join(parts)