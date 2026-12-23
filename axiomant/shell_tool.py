"""The built-in shell tool: platform-aware schema + execution.

Windows users get PowerShell (``powershell`` / ``pwsh``); macOS and Linux
users get a POSIX shell (``bash`` by default, ``zsh`` / ``sh`` if configured).
The tool name and description the model sees adapt to the platform, and the
config section is ``[shell]`` (the old ``[powershell]`` section is still
accepted as an alias).
"""

from __future__ import annotations

from . import cancellation

import ctypes
import os
import subprocess
import threading
import time
from typing import Any

_POWERSHELL_SHELLS = {"powershell", "pwsh"}


def is_windows() -> bool:
    return os.name == "nt"


def _basename(shell: str) -> str:
    s = (shell or "").strip().lower()
    if not s:
        return ""
    base = s.replace("\\", "/").rsplit("/", 1)[-1]
    return base[:-4] if base.endswith(".exe") else base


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
    if base in ("powershell", "pwsh"):
        return "powershell"
    return base or default_shell()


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
                        "description": "Optional timeout in seconds; capped by the configured maximum.",
                        "maximum": 31536000,
                    },
                },
                "required": ["command"],
            },
        },
    }


TOOL_NAME = tool_name()
TOOL_SCHEMA = build_tool_schema()


def _decode(data: bytes | None) -> str:
    return data.decode("utf-8", errors="replace") if data else ""


class _BoundedBuffer:
    """Keep only a bounded amount of output while draining the pipe."""

    def __init__(self, limit: int):
        self.limit = max(1, limit)
        self.data = bytearray()
        self.dropped = 0
        self.lock = threading.Lock()

    def add(self, chunk: bytes) -> None:
        with self.lock:
            self.data.extend(chunk)
            if len(self.data) > self.limit:
                self.dropped += len(self.data) - self.limit
                del self.data[:-self.limit]

    def result(self) -> tuple[str, bool]:
        with self.lock:
            return _decode(bytes(self.data)), self.dropped > 0


class _WindowsJob:
    """Kill-on-close job object; child processes cannot escape the timeout."""

    def __init__(self):
        self.handle = None
        if os.name != "nt":
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.SetInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong
        ]
        kernel32.SetInformationJobObject.restype = ctypes.c_int
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.AssignProcessToJobObject.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        self.handle = kernel32.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_ulong),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_ulong),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_ulong),
                ("SchedulingClass", ctypes.c_ulong),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)
        )
        if not ok:
            self.close()
            raise ctypes.WinError(ctypes.get_last_error())
        self.kernel32 = kernel32

    def assign(self, process_handle: int) -> None:
        if self.handle and not self.kernel32.AssignProcessToJobObject(self.handle, process_handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        if self.handle:
            self.kernel32.CloseHandle(self.handle)
            self.handle = None


def _terminate_process(proc: subprocess.Popen, windows: bool, job=None) -> None:
    """Terminate the shell and its child process tree where supported."""
    try:
        if windows:
            if job is not None:
                job.close()  # KILL_ON_JOB_CLOSE terminates all assigned processes
            else:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                               capture_output=True, timeout=3, check=False)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass


def _spawn(argv: list[str], *, timeout: float, cwd: str | None, max_output_chars: int):
    """Run argv while continuously draining and bounding stdout/stderr."""
    cancellation.check()
    windows = os.name == "nt"
    kwargs: dict[str, Any] = {"cwd": cwd or None,
                              "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    if windows:
        kwargs["creationflags"] = (getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                                   | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
    else:
        kwargs["start_new_session"] = True
    start = time.monotonic()
    job = None
    try:
        if windows:
            job = _WindowsJob()
        proc = subprocess.Popen(argv, **kwargs)
        if job is not None:
            try:
                job.assign(proc._handle)
            except Exception:
                # Never leave an untracked process running after isolation fails.
                proc.kill()
                proc.wait()
                raise
    except FileNotFoundError:
        if job is not None:
            job.close()
        return None
    except OSError as exc:
        if job is not None:
            job.close()
        return "", f"{type(exc).__name__}: {exc}", None, False, time.monotonic() - start, False

    stdout, stderr = _BoundedBuffer(max_output_chars), _BoundedBuffer(max_output_chars)
    def drain(pipe, buffer: _BoundedBuffer) -> None:
        try:
            while True:
                chunk = pipe.read(65536)
                if not chunk:
                    break
                buffer.add(chunk)
        except (OSError, ValueError):
            pass
        finally:
            pipe.close()

    threads = [threading.Thread(target=drain, args=(pipe, buf), daemon=True)
               for pipe, buf in ((proc.stdout, stdout), (proc.stderr, stderr))]
    for thread in threads:
        thread.start()
    timed_out = False
    try:
        deadline = time.monotonic() + max(0.001, timeout)
        while True:
            cancellation.check()
            remaining = max(0.001, deadline - time.monotonic())
            try:
                code = proc.wait(timeout=min(0.2, remaining) if cancellation.current.get() else remaining)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    raise
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate_process(proc, windows, job)
        code = -1
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    except KeyboardInterrupt:
        _terminate_process(proc, windows, job)
        proc.wait()
        raise
    finally:
        if job is not None:
            job.close()
        for thread in threads:
            thread.join(timeout=2)
    out, out_truncated = stdout.result()
    err, err_truncated = stderr.result()
    result = (out, err, code, timed_out, time.monotonic() - start)
    # Attach truncation without changing the long-standing tuple unpack API.
    return result + (out_truncated or err_truncated,)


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

    spawned = _spawn(argv, timeout=timeout, cwd=cwd, max_output_chars=max_output_chars)
    if spawned is None and fallback is not None:
        spawned = _spawn(fallback, timeout=timeout, cwd=cwd, max_output_chars=max_output_chars)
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
    stdout, stderr, code, timed_out, duration, truncated = spawned
    spawn_error = stderr if code is None else None
    ok = code == 0 and not timed_out
    return {
        "ok": ok,
        "error": spawn_error,
        "command": command,
        "returncode": code,
        "duration": round(duration, 2),
        "timed_out": timed_out,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": truncated,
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
    if res.get("truncated"):
        parts.append("Output was truncated; only the bounded tail of each stream is shown.")
    if res.get("stdout"):
        parts.append("Stdout:\n" + res["stdout"])
    if res.get("stderr"):
        parts.append("Stderr:\n" + res["stderr"])
    if not res.get("stdout") and not res.get("stderr"):
        parts.append("(no output)")
    return "\n\n".join(parts)