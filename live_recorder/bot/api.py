"""The Telegram Bot API over urllib: one call method, errors that never carry the request address (it holds the token)."""
from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
import uuid
from typing import Any

from ..core.settings import BOT_API_BASE


class BotApiError(Exception):
    def __init__(self, code: int, description: str, retry_after: float = 0.0) -> None:
        super().__init__(f"{code}: {description}")
        self.code = code
        self.description = description
        self.retry_after = retry_after


class BotNetworkError(Exception):
    """No answer from Telegram. Never carries the request address: that contains the token."""


class BotApi:
    def __init__(self, token: str, base: str = BOT_API_BASE) -> None:
        self._prefix = f"{base.rstrip('/')}/bot{token}/"

    def call(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 30.0,
             files: dict[str, tuple[str, bytes, str]] | None = None) -> Any:
        url = self._prefix + method
        if files:
            boundary = uuid.uuid4().hex
            body = self._multipart(boundary, params or {}, files)
            headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        else:
            body = json.dumps({k: v for k, v in (params or {}).items() if v is not None}).encode("utf-8")
            headers = {"Content-Type": "application/json"}
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8"))
            except (http.client.HTTPException, OSError) as read_error:  # the body of the error answer was cut short (IncompleteRead) or the connection dropped: no answer at all
                raise BotNetworkError(type(read_error).__name__) from None
            except ValueError:
                raise BotApiError(exc.code, "HTTP error") from None
            finally:
                exc.close()
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
            raise BotNetworkError(type(exc).__name__) from None
        if not payload.get("ok"):
            retry = (payload.get("parameters") or {}).get("retry_after", 0)
            raise BotApiError(int(payload.get("error_code", 0)), str(payload.get("description", "")), float(retry or 0))
        return payload.get("result")

    @staticmethod
    def _multipart(boundary: str, params: dict[str, Any], files: dict[str, tuple[str, bytes, str]]) -> bytes:
        parts: list[bytes] = []
        for name, value in params.items():
            if value is None:  # as in the JSON body: an absent parameter is left out
                continue
            text = value if isinstance(value, str) else json.dumps(value)
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{text}\r\n'.encode("utf-8"))
        for name, (filename, data, content_type) in files.items():
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n".encode("utf-8") + data + b"\r\n"
            )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        return b"".join(parts)
