"""The composition root: builds the parts of the program and hands each one what it needs.

Every part receives its collaborators through its constructor and nothing is global. What several parts must share is
created here once: the registry of the sessions that ffmpeg is writing (the recorder, the uploader and the backend all
read the same one) and the tails of the streams (the recorder feeds them, the snapshots read them).

It also owns the lifecycle of the services that run beside the recordings: `start_services` (called by the dashboard's
`on_mount`, right after it has set the phase "running"), `begin_shutdown`, `stop_services` and `finish_in_console`. What
is purely screen (the table, the notifications, the subtitle, the shutdown screen) stays in the dashboard.
"""
from __future__ import annotations

import shutil
from collections.abc import Callable
from typing import Any

from .activity import Activity
from .backend import Backend
from .bot.bot import TelegramBot
from .control.channel import ControlChannel
from .control.instance import InstanceLock
from .core.exit_protocol import SHUTDOWN_TIMEOUT
from .core.http import USER_AGENT
from .core.logging_setup import LOG
from .core.paths import AppPaths
from .core.registry import RecordingRegistry
from .core.settings import AppSettings, BotSettings
from .core.settings_editor import SettingsEditor
from .covers import CoverCache
from .delivery.media import MediaInspector
from .delivery.telegram_credentials import TelegramUserSettings, UserbotAccess
from .delivery.uploads import UploadService
from .delivery.userbot import Userbot
from .i18n import localize, set_language, tr
from .live_view import LiveViewManager, LiveViewTiming
from .logs import LogReader
from .resolver import DisabledSiteResolver, RoomResolver
from .rooms import Room, RoomStore
from .sites import SITE_BIGO, SITE_TANGO
from .snapshots import SnapshotService
from .streaming.auth import ChromeCookies, TokenCache
from .streaming.disk_guard import DiskGuard, drive_to_measure
from .streaming.monitor import Monitor
from .streaming.pause import PauseMode
from .streaming.probe import TANGO_DISABLED_TEXT, BigoProbe, RoomProbe, SiteProbe
from .streaming.recorder import Recorder, StreamRecorder
from .streaming.tails import TAIL_BYTES, StreamTails
from .streaming.tango.api import TangoApi
from .streaming.tango.probe import TangoProbe
from .streaming.tango.resolve import TangoResolver
from .streaming.tango.tokens import CdnTokenService
from .usage import ResourceMeter
from .web.console import WebConsole

UPLOADER_STOP_SECONDS = 30  # what the uploader gets to disconnect from Telegram once the exit has waited for it
LAST_LOOK_SECONDS = 5  # what finish_in_console still gives the rooms after the shutdown screen has waited for them
TANGO_GATEWAY_URL = "https://gateway.tango.me"
TANGO_WEB_URL = "https://www.tango.me"
TANGO_ROOMS_SHOWN = 5  # how many names of Tango rooms the startup warning of a switched-off Tango lists


class Application:
    """All the parts of one running program, as public attributes."""

    def __init__(
        self,
        paths: AppPaths,
        settings: AppSettings,
        store: RoomStore,
        userbot_access: UserbotAccess = UserbotAccess(None),
        probe: RoomProbe | None = None,
        recorder: Recorder | None = None,
        media: MediaInspector | None = None,
        userbot_factory: Callable[[TelegramUserSettings, int, int], Userbot] = Userbot,
        instance: InstanceLock | None = None,
        web_factory: Callable[..., WebConsole] = WebConsole,
        bot_factory: Callable[..., TelegramBot] = TelegramBot,
        disk_usage: Callable[[Any], Any] = shutil.disk_usage,
        tango_api: TangoApi | None = None,
        tango_token_api: TangoApi | None = None,
    ) -> None:
        set_language(settings.language)  # (main.py has set it from the file already; this is the language of the settings the program runs with)
        self.paths = paths
        self.instance = instance if instance is not None else InstanceLock(paths)  # main.py makes it first: before anything else starts
        self.channel = ControlChannel(paths)
        self.settings = settings
        self.store = store
        for note in settings.notes():  # the one place that tells the log what config.json got wrong
            LOG.warning("Settings: %s", localize(note, "en"))  # (the log is English whatever the language of the program is)
        self.cookies = ChromeCookies(settings.auth.chrome_cookies)
        self.tokens = TokenCache()
        self.registry = RecordingRegistry()
        # Clips and pictures of the rooms exist for the web dashboard, so without the dashboard the end of the streams
        # that they would be cut from is not kept either.
        self.tails = StreamTails(TAIL_BYTES if settings.web.enabled else 0)
        # Tango: its parts exist only when it is switched on (config.json: tango.enabled) and, when a test supplies its own `probe`
        # (which replaces the whole router), only if the test also supplies a `tango_api` (then just for adding rooms).
        self.tango_api: TangoApi | None = None
        self.tango_token_api: TangoApi | None = None  # the visitor of the CDN tokens only (the same object as tango_api if a test gave just that)
        self.tango_tokens: CdnTokenService | None = None
        self.tango_probe: TangoProbe | None = None
        self.resolver = self._make_tango(probe is not None, tango_api, tango_token_api)
        self._warn_if_tango_is_off()
        self.probe: RoomProbe = probe if probe is not None else self._make_probe()
        self.recorder: Recorder = recorder if recorder is not None else StreamRecorder(self.registry, self.tails)
        self.activity = Activity(paths)
        self.monitor = Monitor(store, paths, self.probe, self.recorder, self.activity)
        # (`disk_usage` is how free space is measured; a test passes a fake so that nothing depends on the machine's disk)
        self.pause = PauseMode(paths.pause_file, self.monitor)
        self.disk_guard = DiskGuard(settings.disk, self.monitor, lambda: drive_to_measure(paths.output_root), usage=disk_usage)
        self.uploads = UploadService(
            settings.uploads, store, paths, self.registry, emit=self.monitor.add_event,
            userbot_access=userbot_access, media=media, userbot_factory=userbot_factory, room_tiers=self.room_tiers,
        )
        self.snapshots = self._make_snapshots()
        self.meter = ResourceMeter() if self.snapshots is not None else None
        self.backend = self.make_backend()
        self.settings_editor = SettingsEditor(paths.settings_file)  # the settings window of the site: the whitelisted keys of config.json, nothing else
        self.live_views = self.backend.live_views
        self._web_factory = web_factory
        self._bot_factory = bot_factory
        self.web: WebConsole | None = None  # set by start_services; None while it is off or its ports are all busy
        self.bot: TelegramBot | None = None
        self.shutdown_done = False  # stop_services has run: nothing is left to wait for

    def room_tiers(self) -> tuple[frozenset[str], frozenset[str]]:
        """Whose files the uploader sends first: the keys of the favorite rooms, then of the rooms being recorded right now
        (a favorite counts as a favorite). Asked every time the uploader looks for files, so a star that was just given
        or taken away counts at once."""
        rooms = self.store.snapshot()
        favorites = frozenset(room.key for room in rooms if room.favorite)
        on_air = frozenset(room.key for room in rooms if self.monitor.stream_for(room) is not None)
        return favorites, on_air - favorites

    def _make_tango(self, probe_given: bool, tango_api: TangoApi | None, tango_token_api: TangoApi | None = None) -> RoomResolver:
        """Build the Tango objects that this application needs (see __init__) and the resolver of typed links and names.

        The CDN tokens are fetched by a visitor of their own (`token_api`: its own check-in and cookies): the token endpoint refuses a
        visitor that has been polling for a long time, and a token of another visitor serves the recording just as well. Polling,
        resolving, watch and profile keep the main `api`. A test that gives only `tango_api` gets one visitor for everything."""
        if not self.settings.tango.enabled:
            return RoomResolver({SITE_TANGO: DisabledSiteResolver(TANGO_DISABLED_TEXT)})  # a Tango input answers why it is refused
        if probe_given and tango_api is None:
            return RoomResolver()  # a test's own probe: no Tango at all, as before Tango existed
        api = tango_api if tango_api is not None else TangoApi(TANGO_GATEWAY_URL, TANGO_WEB_URL)
        self.tango_api = api
        self.tango_token_api = tango_token_api  # (with a probe of the test there is no token service; the given api is still closed with the rest)
        if not probe_given:
            if tango_token_api is not None:
                token_api = tango_token_api
            elif tango_api is not None:
                token_api = api
            else:
                token_api = TangoApi(TANGO_GATEWAY_URL, TANGO_WEB_URL)
            self.tango_token_api = token_api
            self.tango_tokens = CdnTokenService(token_api)
            self.tango_probe = TangoProbe(api, self.tango_tokens, on_handle=self._remember_handle)
        return RoomResolver({SITE_TANGO: TangoResolver(api)}, clock=api.clock)

    def _make_probe(self) -> RoomProbe:
        """The router of the program: each room goes to the probe of its site; a switched-off Tango has a status text, no probe."""
        bigo = BigoProbe(self.cookies, self.tokens)
        if self.tango_probe is None:
            return SiteProbe({SITE_BIGO: bigo}, disabled={SITE_TANGO: TANGO_DISABLED_TEXT})
        return SiteProbe({SITE_BIGO: bigo, SITE_TANGO: self.tango_probe})

    def _warn_if_tango_is_off(self) -> None:
        """One line in the log, at the start, when Tango rooms are in the list but Tango is switched off (names only)."""
        if self.settings.tango.enabled:
            return
        names = [room.folder_name for room in self.store.snapshot() if room.site_name == SITE_TANGO]
        if names:
            more = f" and {len(names) - TANGO_ROOMS_SHOWN} more" if len(names) > TANGO_ROOMS_SHOWN else ""
            LOG.warning(
                "Tango is off in config.json (tango.enabled): the Tango rooms (%d) are not checked: %s%s",
                len(names), ", ".join(names[:TANGO_ROOMS_SHOWN]), more,
            )

    def _remember_handle(self, key: str, handle: str) -> None:
        """The probe found the name of a Tango streamer whose room had none (a room imported from a folder): keep it, but never
        replace a name the room already has (a streamer can have several, and their order changes)."""
        room = next((item for item in self.store.snapshot() if item.key == key), None)
        if room is not None and not room.handle:
            self.store.set_handle(key, handle)

    def make_backend(self, **replaced: Any) -> Backend:
        """A Backend over the parts of this application, with its own cover cache, log reader and live views (the live views
        open their streams through the backend that owns them: it knows whether the exit has begun). `replaced` are
        constructor arguments of the Backend to use instead (a test replaces `request_exit` or `snapshots`)."""

        def open_stream(room: Room) -> Any:
            return backend.open_stream(room)

        arguments: dict[str, Any] = {
            "request_exit": self.channel.send_request, "activity": self.activity, "snapshots": self.snapshots, "meter": self.meter,
            "covers": CoverCache(USER_AGENT), "logs": LogReader(self.paths.log_file), "pause": self.pause, "disk_guard": self.disk_guard,
            "live_views": LiveViewManager(open_stream, LiveViewTiming(max_sessions=self.settings.web.max_previews)),
            "resolver": self.resolver,
        }
        arguments.update(replaced)
        backend = Backend(
            self.store, self.monitor, self.uploads, self.paths, self.registry, self.probe, self.cookies, **arguments,
        )
        return backend

    # --- lifecycle -------------------------------------------------------------------------------------
    def start_services(self, report: Callable[[str, str], None]) -> None:
        """Start everything that runs beside the dashboard: the monitor first, then the background services, the uploader,
        the site and the bot. `report(text, level)` is how the bot tells the screen about its state.

        The caller has set the phase "running" before: "starting" means "holds no recordings"."""
        self.pause.restore()  # a pause left on at the last exit holds the rooms from the very first look
        self.disk_guard.start()  # before the rooms: low space is known as early as a thread can know it (no thread when it is off)
        self.monitor.start()
        self.backend.start_background()
        self.uploads.start()
        self.start_web()
        self.start_bot(report)

    def start_web(self) -> str | None:
        """The local site; returns its address, or None when it is off or no port could be bound."""
        settings = self.settings.web
        if not settings.enabled:
            return None
        console = self._web_factory(settings, self.backend, settings_editor=self.settings_editor)
        url = console.start()
        if url is None:
            return None
        self.web = console
        if settings.open_browser:
            console.open_in_browser()
        return url

    def start_bot(self, report: Callable[[str, str], None]) -> None:
        settings: BotSettings = self.settings.bot
        if not settings.enabled:
            return
        self.bot = self._bot_factory(settings, self.backend, report, self.paths.bot_state_file)
        self.bot.start()

    def begin_shutdown(self, restart: bool = False) -> None:
        """The exit has been asked for: the phase says so for stop.bat, the site and the bot stop changing things."""
        self.instance.set_phase("stopping")
        self.disk_guard.stop()  # only sets an event: a measurement stuck on a dead drive holds nothing up
        self.backend.begin_shutdown()  # the site and the bot stop changing things and the live views are closed
        if self.bot is not None:
            self.bot.announce_stopping(restart)

    def stop_services(self) -> None:
        """Stop what runs beside the recordings: the uploader, the site, the bot.

        Called by the shutdown screen, and by finish_in_console when the dashboard ended without it. A second call does
        nothing, and a service that fails to stop never keeps the others running.
        """
        if self.shutdown_done:
            return
        self.shutdown_done = True  # nothing left to wait for: finish_in_console must not wait for the rooms a second time
        self.channel.write_status({"phase": "closing"})
        if self._quietly("Telegram upload", lambda: self.uploads.stop(0, UPLOADER_STOP_SECONDS)) is False:
            LOG.warning("The upload thread did not stop in time; unfinished uploads will resume at the next start")
        if self.web is not None:
            self._quietly("web dashboard", self.web.stop)
        if self.bot is not None:
            self._quietly("bot", self.bot.stop)
        self._quietly("previews and broadcast tracking", self.backend.stop_background)
        self._quietly("Tango", self.stop_tango)

    def stop_tango(self) -> None:
        """No more token refreshing and the HTTP sessions of Tango (both visitors) are closed. All of it only sets events / drops
        connections: nothing is waited for (the refresher and the readers are daemon threads), so the exit is never held up."""
        try:
            if self.tango_tokens is not None:
                self.tango_tokens.close()
        finally:  # the sessions are closed even if the token service could not be
            try:
                if self.tango_api is not None:
                    self.tango_api.close()
            finally:
                if self.tango_token_api is not None and self.tango_token_api is not self.tango_api:
                    self.tango_token_api.close()

    @staticmethod
    def _quietly(name: str, action: Callable[[], object]) -> object:
        try:
            return action()
        except Exception:
            LOG.exception("Could not stop: %s", name)
            return False

    def finish_in_console(self) -> None:
        """After the dashboard: stop what is left. If the shutdown screen already waited, it is not waited for again."""
        if self.monitor.active():
            # The shutdown screen has given the rooms their time already (and the wait is useless to repeat): only a
            # short last look. Without it (a crash of the dashboard) the rooms get the full time.
            limit = LAST_LOOK_SECONDS if self.shutdown_done else SHUTDOWN_TIMEOUT
            print(tr("Closing the recordings in progress so that the files are not damaged…"), flush=True)

            def tick(remaining: int, elapsed: float) -> None:
                if remaining:
                    line = tr("rooms left: {remaining} · {elapsed} s of {limit} s", remaining=remaining, elapsed=f"{elapsed:.0f}", limit=limit)
                    print(f"\r  {line}   ", end="", flush=True)

            self.monitor.stop(limit, tick)
            print()
        self.stop_services()  # does nothing when the shutdown screen has stopped them already

    def _make_snapshots(self) -> SnapshotService | None:
        web = self.settings.web
        if not web.enabled:
            return None
        return SnapshotService(
            self.paths.preview_dir, self.tails, lambda: [room.key for room in self.store.snapshot()],
            clip_seconds=web.preview_clip_seconds, refresh_seconds=web.preview_refresh_minutes * 60,
        )
