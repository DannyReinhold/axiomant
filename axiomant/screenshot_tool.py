"""Screenshot loading and multimodal content helpers."""
from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

TOOL_NAME = "read_screenshot"
MAX_IMAGE_BYTES = 20 * 1024 * 1024
IMAGE_TOKENS_ESTIMATE = 1000

TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": "Read a local screenshot or image from a path and provide it as image input to a vision-capable model. Use when the user pastes a screenshot path. Supports PNG, JPEG, GIF, WebP and BMP.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Full path to the screenshot"}
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
}


class ScreenshotError(ValueError):
    """A screenshot could not be loaded."""


def media_type(data: bytes) -> str:
    if data.startswith(bytes([137, 80, 78, 71, 13, 10, 26, 10])):
        return "image/png"
    if data.startswith(bytes([255, 216, 255])):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    raise ScreenshotError("Unsupported or invalid image; expected PNG, JPEG, GIF, WebP or BMP")


def test_image(path):
    # Only direct children of this private test folder, never links or arbitrary /tmp files.
    folder = Path.home() / 'axiomant' / 'test-screenshots'
    try:
        candidate = Path(path).expanduser()
        return (candidate.parent == folder and folder.resolve(strict=True) == folder
                and not candidate.is_symlink() and candidate.is_file() and candidate.stat().st_nlink == 1)
    except (OSError, RuntimeError, ValueError):
        return False


def load_screenshot(path: str) -> dict[str, Any]:
    """Load an image into a stored multimodal user message."""
    if not isinstance(path, str) or not path.strip():
        raise ScreenshotError("path must be a non-empty string")
    raw_path = path.strip()
    if len(raw_path) >= 2 and raw_path[0] == raw_path[-1] and raw_path[0] in ('"', "'"):
        raw_path = raw_path[1:-1].strip()
    candidate = Path(raw_path).expanduser()
    if not candidate.is_file():
        raise ScreenshotError(f"Image file not found: {candidate}")
    if candidate.stat().st_size > MAX_IMAGE_BYTES:
        raise ScreenshotError(f"Image exceeds the {MAX_IMAGE_BYTES}-byte limit")
    try:
        data = candidate.read_bytes()
    except OSError as exc:
        raise ScreenshotError(f"Could not read image {candidate}: {exc}") from exc
    kind = media_type(data)
    encoded = base64.b64encode(data).decode("ascii")
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": f"Screenshot loaded from {candidate}. Examine the image and respond to the user's request."},
            {"type": "image_url", "image_url": {"url": f"data:{kind};base64,{encoded}"}},
        ],
        "image_path": str(candidate),
        "image_media_type": kind,
    }


def is_image_message(message: dict) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(part, dict) and part.get("type") == "image_url" for part in content
    )


def content_to_text(content: Any) -> str:
    """Flatten content for display without exposing base64 data."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return "" if content is None else str(content)
    parts: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            parts.append(str(part.get("text") or ""))
        elif part.get("type") == "image_url":
            parts.append("[image]")
    return "\n".join(parts)