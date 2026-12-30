"""The browser-facing protection that does not depend on a request: the response headers and the `Range` header."""
from __future__ import annotations

import re

_RANGE = re.compile(r"bytes=(\d*)-(\d*)")


def security_headers(port: int) -> dict[str, str]:
    # media-src names both local addresses: the "all streams" wall alternates between them, because a browser keeps
    # at most six connections per address and every live tile holds one.
    media = f"'self' http://127.0.0.1:{port} http://localhost:{port}" if port else "'self'"
    return {
        "Content-Security-Policy": (
            f"default-src 'none'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; "
            f"media-src {media}; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
    }


def byte_range(header: str, size: int) -> tuple[int, int] | None:
    """(first, last) of the single `bytes=` range of a request inside a body of `size` bytes. None: there is no usable
    range (none asked for, several, or not in this form) and the whole body is sent. ValueError: not satisfiable."""
    match = _RANGE.fullmatch(header.strip())
    if match is None or match.group(1) == match.group(2) == "":
        return None
    first, last = match.groups()
    if first == "":  # the last N bytes
        count = int(last)
        if count == 0 or size == 0:
            raise ValueError("empty range")
        return max(0, size - count), size - 1
    start, end = int(first), min(int(last), size - 1) if last else size - 1
    if start >= size or end < start:
        raise ValueError("range outside the body")
    return start, end
