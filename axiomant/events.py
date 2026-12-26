"""Presentation-independent events emitted by a single agent turn."""
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ToolResult:
    name: str
    output: str
    detail: str = ""
    stderr: str = ""
    kind: str = "tool"
    # Structured display payload for the web UI (e.g. a download card).
    # Never sent to the model; only rendered by presentation layers.
    extra: dict | None = None


class TurnSink(Protocol):
    def content(self, delta: str) -> None: ...
    def thinking(self, text: str) -> None: ...
    def notice(self, text: str) -> None: ...
    def set_stats(self, stats: dict) -> None: ...
    def checkpoint(self) -> None: ...
    def tool_start(self, label: str) -> None: ...
    def tool_done(self, result: ToolResult, /, ok: bool = True) -> None: ...
