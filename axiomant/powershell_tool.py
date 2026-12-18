"""Backwards-compatible wrapper around the platform-aware shell tool.

The built-in tool now lives in :mod:`axiomant.shell_tool` and adapts to the
host platform (PowerShell on Windows, bash on macOS/Linux). This module keeps
the old PowerShell-only names working for existing scripts and tests.
"""

from __future__ import annotations

from typing import Any

from .shell_tool import build_tool_schema, format_for_model, run_shell

TOOL_NAME = "powershell"
TOOL_SCHEMA: dict[str, Any] = build_tool_schema("powershell")


def run_powershell(
    command: str,
    *,
    shell: str = "powershell",
    timeout: float = 120.0,
    max_output_chars: int = 8000,
    cwd: str | None = None,
) -> dict[str, Any]:
    """Run a PowerShell command (kept for backwards compatibility)."""
    return run_shell(
        command,
        shell=shell,
        timeout=timeout,
        max_output_chars=max_output_chars,
        cwd=cwd,
    )


__all__ = ["TOOL_NAME", "TOOL_SCHEMA", "run_powershell", "format_for_model"]