"""Local web dashboard: watch and control the recorder from a browser on this PC.

It listens on 127.0.0.1 only. A page that is open in the same browser cannot drive it from outside: every call needs a
per-run token (served only to the dashboard page itself), the Host header must be the local address (DNS rebinding),
and a browser's own cross-site hints (Origin / Sec-Fetch-Site) must say "same origin". The standard library is all it
uses, so there is nothing to install.

This module is the lifecycle (port search, start, stop, the secret token); `handler.py` answers one request and
`routes.py` is the table of endpoints. Its pauses and limits are `WebTiming`, defined here next to their only user.
"""
from __future__ import annotations

import contextlib
import secrets
import sys
import threading
import webbrowser
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from typing import Any

from ..backend import Backend
from ..core.logging_setup import LOG
from ..core.settings import WebSettings
from ..core.settings_editor import SettingsEditor
from .handler import RequestHandler


@dataclass(frozen=True)
class WebTiming:
    request_timeout_seconds: float = 30.0  # a client that stalls in the middle of a request does not hold a thread for ever
    preview_send_timeout_seconds: float = 30.0  # a viewer that stops reading for this long (or vanished) ends its live view
    serve_poll_seconds: float = 0.5  # how often the server's loop looks whether it must stop (stopping waits for it); read at start


class WebConsole:
    """The HTTP front end of a `Backend`: serving, the secret token and the protection rules."""

    def __init__(
        self, settings: WebSettings, backend: Backend, timing: WebTiming = WebTiming(), settings_editor: SettingsEditor | None = None,
    ) -> None:
        self.settings = settings
        self.backend = backend
        self.settings_editor = settings_editor  # the settings window; None: the program has none (its routes answer 404)
        self.timing = timing  # read when a connection or a live view needs it: a test may replace it while serving
        self.token = secrets.token_urlsafe(24)
        self.url = ""
        self.port = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # --- lifecycle ---------------------------------------------------------------------------------------
    @property
    def allowed_hosts(self) -> set[str]:
        return {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    def start(self) -> str | None:
        """Start listening; returns the address, or None if no port could be bound."""
        handler = type("BoundHandler", (RequestHandler,), {"console": self})

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = False  # on Windows SO_REUSEADDR would let another program share the port

            def handle_error(self, request: Any, client_address: Any) -> None:
                # The default prints to stderr, which would scribble over the console dashboard.
                error = sys.exc_info()[1]
                if isinstance(error, (ConnectionError, TimeoutError)):
                    LOG.debug("web: connection closed by the browser (%s)", type(error).__name__)
                else:
                    LOG.exception("web: unhandled error while serving a request")

        last_error: OSError | None = None
        tries = max(0, min(self.settings.port_tries, 65536 - self.settings.port))  # a port above 65535 does not exist
        for offset in range(tries):
            port = self.settings.port + offset
            try:
                server = Server((self.settings.host, port), handler)
            except OSError as exc:
                last_error = exc
                continue
            self._server, self.port = server, port
            self.url = f"http://127.0.0.1:{port}/"
            self.backend.set_web_url(self.url)
            self._thread = threading.Thread(
                target=lambda: server.serve_forever(poll_interval=self.timing.serve_poll_seconds), name="web", daemon=True
            )
            self._thread.start()
            LOG.info("Web dashboard started: %s", self.url)
            return self.url
        LOG.warning("Web dashboard not started: ports %d–%d are in use (%s)", self.settings.port,
                    self.settings.port + tries - 1, last_error)
        return None

    def stop(self) -> None:
        server, self._server = self._server, None
        self.backend.close_live_views()  # ends the streaming handlers too
        if server is not None:
            with contextlib.suppress(Exception):
                server.shutdown()
                server.server_close()
            LOG.info("Web dashboard stopped")

    def open_in_browser(self) -> bool:
        if not self.url:
            return False
        try:
            return bool(webbrowser.open(self.url))
        except Exception:
            LOG.exception("Could not open the browser")
            return False
