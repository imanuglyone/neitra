"""Single-request, big-endian length-prefixed JSON stdio sidecar."""

from __future__ import annotations

import json
import struct
import sys
from typing import Any

from .core import handle
from .v2 import handle_v2
from .structured import handle_structured
from .binary import handle_binary

MAX_REQUEST_FRAME = 16 * 1024 * 1024
MAX_RESPONSE_FRAME = 8 * 1024 * 1024


def _read_exact(n: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < n:
        part = sys.stdin.buffer.read(n - len(chunks))
        if not part:
            raise ValueError("truncated")
        chunks.extend(part)
    return bytes(chunks)


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON key")
        obj[key] = value
    return obj


def _error(code: str, version: int = 1) -> dict[str, Any]:
    return {"v": version, "ok": False, "error": {"code": code, "message": "Некорректный запрос к ядру."}}


def dispatch(request: Any) -> dict[str, Any]:
    if isinstance(request, dict) and type(request.get("v")) is int and request["v"] == 4:
        return handle_binary(request)
    if isinstance(request, dict) and type(request.get("v")) is int and request["v"] == 3:
        return handle_structured(request)
    if isinstance(request, dict) and type(request.get("v")) is int and request["v"] == 2:
        return handle_v2(request)
    return handle(request)


def run_once() -> None:
    try:
        length = struct.unpack(">I", _read_exact(4))[0]
        if length > MAX_REQUEST_FRAME:
            response = _error("FRAME_TOO_LARGE")
        else:
            request = json.loads(_read_exact(length).decode("utf-8"), object_pairs_hook=_no_duplicates)
            response = dispatch(request)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError, struct.error):
        response = _error("INVALID_FRAME")
    encoded = json.dumps(response, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_RESPONSE_FRAME:
        encoded = json.dumps(_error("RESPONSE_TOO_LARGE", response.get("v", 1)), ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(struct.pack(">I", len(encoded)) + encoded)
    sys.stdout.buffer.flush()


def main() -> None:
    run_once()


if __name__ == "__main__":
    main()
