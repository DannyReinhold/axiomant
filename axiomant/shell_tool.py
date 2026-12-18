"""The built-in shell tool: platform-aware schema + execution.

Windows users get PowerShell (``powershell`` / ``pwsh``); macOS and Linux
users get a POSIX shell (``bash`` by default, ``zsh`` / ``sh`` if configured).
The tool name and description the model sees adapt to the platform, and the
config section is ``[shell]`` (the old ``[powershell]`` section is still
accepted as an alias).
"""

from __future__ import annotations

import os
import subprocess
import time
from typing import Any

_POWERSHELL_SHELLS = {"powershell", "pwsh"}


def is_windows() -> bool:
    return os.name == "nt"


def _basename(shell: str) -> str:
    s = (shell or "").strip().lower()
    if not s:
        return ""
    return s.replace("\\", "/").rsplit("/", 1)[-1]


def default_shell() -> str:
    """The shell used when the configuration does not name one."""
    return "powershell" if is_windows() else "bash"


def resolve_shell(shell: str = "") -> str:
    """Fill in the platform default for an empty shell setting."""
    s = (shell or "").strip()
    return s or default_shell()


def is_powershell(shell: str = "") -> bool:
    base = _basename(shell)
    if base in _POWERSHELL_SHELLS:
        return True
    return base == "" and is_windows()  # empty = platform default


def tool_name(shell: str = "") -> str:
    """The tool name the model sees for the configured shell."""
    base = _basename(shell)
    if base in ("", "powershell", "pwsh"):
        return "powershell"
    return base


_POWERSHELL_DESCRIPTION = (
    "Execute a PowerShell command on the host machine and return its output. "
    "Use this for anything involving the local system: files, processes, services, "
    "git, builds, installed software, environment variables, network config, etc. "
    "Commands run non-interactively (no profile, no prompts). Keep commands short; "
    "avoid anything that waits for user input."
)

_POSIX_DESCRIPTION = (
    "Execute a shell command on the host machine and return its output. Commands "
    "run in a non-interactive login shell, so the user's PATH and environment are "
    "set up. Use this for anything involving the local system: files, processes, "
    "services, git, builds, installed software, environment variables, network "
    "config, etc. Keep commands short; avoid anything that waits for user input."
)


def build_tool_schema(shell: str = "") -> dict[str, Any]:
    """OpenAI function-calling schema for the shell tool of this platform."""
    name = tool_name(shell)
    description = _POWERSHELL_DESCRIPTION if name == "powershell" else _POSIX_DESCRIPTION
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The command line to execute.",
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


TOOL_NAME = tool_name()
TOOL_SCHEMA = build_tool_schema()


def _decode(data: bytes | None) -> str:
    if not data:
        return ""
    return data.decode("utf-8", errors="replace")


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if limit and len(text) > limit:
        return text[:limit] + f"\n... [truncated, {len(text) - limit} more chars]", True
    return text, False


def _spawn(argv: list[str], *, timeout: float, cwd: str | None):
    """Run argv; return (stdout, stderr, returncode, timed_out, duration).

    Returns None when the shell binary itself was not found.
    """
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    start = time.time()
    try:
        proc = subprocess.run(
            argv, capture_output=True, timeout=timeout, cwd=cwd or None, **kwargs
        )
        return _decode(proc.stdout), _decode(proc.stderr), proc.returncode, False, time.time() - start
    except subprocess.TimeoutExpired as exc:
        return _decode(exc.stdout), _decode(exc.stderr), -1, True, time.time() - start
    except FileNotFoundError:
        return None


def run_shell(
    command: str,
    *,
    shell: str = "",
    timeout: float = 120.0,
    max_output_chars: int = 8000,
    cwd: str | None = None,
) -> dict[str, Any]:
    """Run a command in the platform-appropriate shell.

    ``shell`` empty = platform default (PowerShell on Windows, bash elsewhere).
    Returns a result dict with keys: ok, error, command, returncode, duration,
    timed_out, stdout, stderr, truncated.
    """
    resolved = resolve_shell(shell)
    base = _basename(resolved)
    if base in _POWERSHELL_SHELLS or (base == "" and is_windows()):
        binary = resolved
        if not is_windows() and base == "powershell":
            # Classic powershell.exe is Windows-only; PowerShell 7 (pwsh) is not.
            binary = "pwsh"
        argv = [
            binary, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-Command", command,
        ]
        fallback: list[str] | None = None
    else:
        # Login shell (-l) so the user's profile sets up PATH etc.; dash/sh do
        # not support -l, so those get a plain -c.
        flags = "-lc" if base in ("bash", "zsh", "fish", "") else "-c"
        argv = [resolved, flags, command]
        # Minimal systems (containers, rescue shells) may lack bash: fall back to sh.
        fallback = ["sh", "-c", command] if base == "bash" else None

    spawned = _spawn(argv, timeout=timeout, cwd=cwd)
    if spawned is None and fallback is not None:
        spawned = _spawn(fallback, timeout=timeout, cwd=cwd)
    if spawned is None:
        if is_windows():
            hint = "install PowerShell or set [shell] command to 'pwsh'"
        else:
            hint = "install PowerShell 7 (pwsh) or set [shell] command to an available shell"
        return {
            "ok": False,
            "error": f"shell not found: {resolved!r} -- {hint}",
            "command": command,
            "returncode": None,
            "duration": 0.0,
            "timed_out": False,
            "stdout": "",
            "stderr": "",
            "truncated": False,
        }
    stdout, stderr, code, timed_out, duration = spawned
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