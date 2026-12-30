# Development guide

This page is for people who want to change Live Recorder. For installation and everyday use see the [README](../README.md).
There is no Russian version of this page; the Russian README links here.

Contents: [Design rules](#design-rules) · [Module map](#module-map) · [Where to change what](#where-to-change-what) ·
[Threads and locks](#threads-and-locks) · [Recording](#recording) · [Delivery to Telegram](#delivery-to-telegram) ·
[The Tango protocol](#the-tango-protocol) · [Start, stop and restart](#start-stop-and-restart) ·
[The web server](#the-web-server) · [Internationalisation](#internationalisation) · [Tests](#tests)

## Design rules

- **One composition root.** `live_recorder/app.py` (`Application`) builds every part and passes what each part needs through
  its constructor. It also starts and stops the services (`start_services`, `begin_shutdown`, `stop_services`,
  `finish_in_console`). Nothing is a mutable singleton.
- **Pauses and limits live in small frozen `*Timing` dataclasses** next to the code that uses them (`MonitorTiming`,
  `UploadTiming`, `TelegramTiming`, `TangoTiming`, `BotTiming`, `WebTiming`, `ControlTiming`, ...) and are read at the moment
  of use, so a test can replace one with `dataclasses.replace`. They are deliberately not settings in `config.json`.
  The exceptions are small modules whose values are few and fixed: `streaming/recorder.py` (`STALL_KILL_SECONDS`,
  `WRITE_STALL_SECONDS`, also arguments of `StreamRecorder`), `streaming/auth.py` (the class constants `TTL`,
  `RETRY_AFTER_ERROR`...), `snapshots.py` and `covers.py` (`JOB_TIMEOUT_SECONDS`, `THUMB_FETCH_TIMEOUT_SECONDS`...) keep
  them as named module or class constants. The reader timeouts of both sites' streamlink sessions are one `HlsTiming`
  (`streaming/probe.py`) applied by `set_hls_options`.
- **One place for paths** (`core/paths.py`, `AppPaths`) and **one for settings** (`core/settings.py`, `AppSettings`). Settings
  are parsed section by section, and a mistake in one section never stops recording. The limits of the numbers are constants
  of the loader (`PORT_RANGE`, `WORKERS_RANGE`... in `core/settings.py`); the settings window's schema imports them. A bad
  key of the `web` section falls back to its own default and leaves the other keys alone; `1e999` or a 400-digit integer is
  a bad value like any other, not a crash.
- **State files are written whole.** Everything small the program writes (the room list, the pause switch, the activity
  record, the pid file, the control requests, `config.json`) goes through `core/atomic.py` (`write_atomic`: a temporary
  file, then one replace, tried again when Windows refuses it for a moment, `FileBusyError` when it keeps refusing; `fsync` is
  opt-in and used for `config.json` only).
- **One `Backend` for three front ends.** The console, the dashboard and the bot all change the room list through the same
  `Backend` methods (`backend.py`), under one lock; `state.py` builds the state they show.
- **The package `__init__` files are empty** (except `i18n` and `control`, which are small public interfaces).
- **Statuses are templates, not strings.** A room status is a `Msg` made from a `STATUS_*` template; compare statuses with
  `status_key(...)`, never with the words on the screen (they depend on the language).

## Module map

```text
main.py                       process boundary: instance lock, log, settings, Telegram sign-in in the plain console, Application, console, exit code
start.bat / stop.bat / restart.bat
config.example.json           template of config.json (PUT_... placeholders instead of secrets)
live_recorder/
  app.py                      Application: builds the parts; lifecycle of the services
  backend.py                  Backend: the actions shared by console, dashboard and bot; room_order()
  state.py                    StateProjection (what the front ends show), classify (status -> kind)
  rooms.py                    Room, RoomStore (rooms.json), parse_input (no network), folder import
  sites.py                    the two sites: ids, links, name cleaning, topic title limits
  resolver.py                 RoomResolver: user input -> room (Bigo offline; Tango through the site resolver, one deadline per add)
  activity.py                 when a room was last on air; the order of the rooms
  covers.py snapshots.py live_view.py   room pictures from the site; clips/frames cut from the recorded stream; live view in the browser
  usage.py                    ResourceMeter (CPU, memory) and LagMeter (thread lag)
  sizes.py                    size_text: the size of a file as the console and the bot say it
  logs.py                     LogReader (tail of the log with filters)
  core/
    paths.py                  AppPaths
    settings.py               AppSettings and its sections; from_document() parses an already-read file; the *_RANGE limits
    settings_schema.py        SETTING_FIELDS: the whitelist of what the settings window may change (+ FORBIDDEN_KEYS)
    settings_editor.py        SettingsEditor: read for the window, validated and atomic write
    atomic.py                 write_atomic, FileBusyError: a file put in place whole (used by every state file)
    vocabulary.py             shared words: room kinds (KIND_*), upload panel states (STATE_*)
    registry.py               RecordingRegistry: sessions ffmpeg is writing now
    exit_protocol.py          SHUTDOWN_TIMEOUT (45 s), UPLOAD_SHUTDOWN_WAIT_SECONDS (120 s)
    process.py http.py logging_setup.py errors.py
  i18n/                       tr/Msg/plural/localize, ru_*.py catalogs, completeness check (python -m live_recorder.i18n)
  control/                    stop.bat / restart.bat side: InstanceLock (pid file with phase), ControlChannel, ControlCommands
  streaming/
    monitor.py                Monitor: one thread per room, statuses, events, holds (disk, pause), throttling counts
    probe.py                  BigoProbe, SiteProbe (routes a room to its site's probe), SiteThrottled, HlsTiming + set_hls_options
    auth.py                   ChromeCookies (optional), TokenCache (short-lived Bigo API token)
    recorder.py               StreamRecorder: stream -> ffmpeg segment muxer; SEGMENT_SECONDS; _Pump (the copy loop and its watchdogs)
    tails.py                  StreamTails: the last MB of every recorded stream, for previews
    disk_guard.py             DiskGuard: two stages with hysteresis
    pause.py                  PauseMode: manual pause (data/recording_pause.json)
    tango/                    api.py (TangoApi), resolve.py, probe.py, stream.py, tokens.py (CdnTokenService)
  delivery/
    scanner.py                FileScanner: finds finished parts, flags slow parts
    journal.py                UploadJournal (SQLite): every file and its delivery state
    uploads.py                UploadService: own thread + asyncio loop; the pipeline of one file (check, prepare, send) and its failures
    reconciler.py             Reconciler: finds unconfirmed deliveries in the topic; confirm_delivery (the one write of a delivery)
    panel.py                  UploadPanel: UploadView snapshot, backlog summary, recent files, requeue, slow-part counts
    ranked_queue.py           the pending queue with ranks (favorites, on air, rest)
    userbot.py                Userbot (Telethon): connection, chunked upload, topics, reconciliation
    topics.py                 TopicResolver: find or create a room's topic; title sync
    cleaner.py                LocalFileCleaner: delete_after_upload
    media.py                  MediaInspector: MP4 completeness, duration, thumbnail (ffmpeg)
    notices.py views.py slow_parts.py timing.py telegram_types.py telegram_credentials.py telegram_login.py
  tui/                        Textual console: app.py, room_table.py, screens.py (also the shutdown screen), backlog.py, formats.py, live_recorder.tcss
  web/                        console.py (server, port search, token), handler.py (one request), routes.py (table), security.py,
                              static/ (index.html, app.css, js/*.js: ES modules, no build step, no external libraries)
  bot/                        bot.py (commands, callbacks), panel.py, screens.py (pure functions), notifications.py, api.py (Bot API over urllib)
tests/                        run_all.py, harness.py (sandbox + fakes), batrun.py (real processes and .bat files), test_*.py,
                              tango_fake.py (fake Tango server with real HLS), manual/tango_smoke.py (against the real site, by hand)
```

## Where to change what

| To change | Look at | Tests |
| --- | --- | --- |
| Poll pause, re-check after a recording, jitter, start spread, growing pause after short recordings | `streaming/monitor.py` (`MonitorTiming`, `Monitor.start_rooms`) | `tests/test_streaming.py`, `tests/test_backend_sites.py` |
| Site throttling (429/403 at Bigo, `cf-mitigated: challenge`): pause, status, hourly count, log line | `streaming/probe.py` (`SiteThrottled`, `throttled_by`), `streaming/monitor.py` (`throttle_*`), `state.py` | `tests/test_streaming.py`, `tests/test_web.py` |
| Slow parts (threshold, window, counter) | `delivery/scanner.py` (`_note_if_slow`), `delivery/slow_parts.py`, `UploadTiming.slow_part_*` | `tests/test_uploads.py` |
| Thread lag figures | `usage.py` (`LagMeter`) | `tests/test_units.py` |
| Disk guard (reserve, margin, early stage, messages) | `core/settings.py` (`DiskSettings`), `streaming/disk_guard.py`, `delivery/notices.py` | `tests/test_disk_guard.py` |
| Why a live room is not recorded (holds), resume order | `streaming/monitor.py` (`set_hold`, `clear_hold`, `refresh_holds`) | `tests/test_streaming.py`, `tests/test_disk_guard.py` |
| Manual pause | `streaming/pause.py`, `Backend.set_recording_paused`, `/api/recording/pause`, `bot/screens.py` (`m:ps`), `tui/app.py` (`p`) | `tests/test_disk_guard.py`, `tests/test_web.py`, `tests/test_bot.py` |
| Part length, the ffmpeg recording command | `streaming/recorder.py` (`SEGMENT_SECONDS`, `recording_command`) | `tests/test_streaming.py`, `tests/test_shutdown.py` |
| An ffmpeg that stops taking data (write watchdog, kill after a stop) | `streaming/recorder.py` (`_Pump`, `WRITE_STALL_SECONDS`, `STALL_KILL_SECONDS`), `streaming/monitor.py` (`_recording_stalled`) | `tests/test_streaming.py`, `tests/test_shutdown.py` |
| One room's loop: what a look decides, failures and their log lines | `streaming/monitor.py` (`_room_loop`, `_poll_once`, `_record_and_after`, `_on_failure`) | `tests/test_streaming.py`, `tests/test_disk_guard.py` |
| Streamlink timeouts and headers of a stream (both sites) | `streaming/probe.py` (`HlsTiming`, `set_hls_options`), `streaming/tango/stream.py` (`StreamTiming`) | `tests/test_streaming.py`, `tests/test_tango_stream.py` |
| The ffmpeg command for live view in the browser | `live_view.py` (`preview_command`) | `tests/test_streaming.py`, `tests/test_web.py` |
| How a Bigo room is checked and its stream obtained | `streaming/probe.py` (`BigoProbe`) | `tests/test_streaming.py` |
| Tango polling, `watch`, profiles, "private" verdict | `streaming/tango/probe.py`, `streaming/probe.py` (`SiteProbe`) | `tests/test_tango_probe.py` |
| Tango video: HLS with CDN token cookies | `streaming/tango/stream.py`, `streaming/tango/tokens.py` | `tests/test_tango_stream.py` |
| Tango HTTP client: check-in, session renewal after 401/403, timeouts | `streaming/tango/api.py` (`TangoApi`, `TangoTiming`), `app.py` | `tests/test_tango_api.py`, `tests/test_tango_app.py` |
| Parsing user input (links, IDs, `tango:name`), adding Tango streamers | `rooms.py` (`parse_input`), `resolver.py`, `streaming/tango/resolve.py` | `tests/test_sites_rooms.py`, `tests/test_tango_resolve.py`, `tests/test_backend_sites.py` |
| `tango.enabled` and what a switched-off Tango looks like | `core/settings.py` (`TangoSettings`), `streaming/probe.py` (`SiteDisabled`) | `tests/test_tango_probe.py`, `tests/test_backend_sites.py` |
| Where recordings, `data/`, `logs/`, `rooms.json` live | `core/paths.py` | `tests/test_main.py` |
| A new key in `config.json` | `core/settings.py` (+ `config.example.json`, the README table; for the settings window also `core/settings_schema.py`) | `tests/test_units.py` (`ConfigExampleTests`), `tests/test_web.py` |
| The settings window: which keys, labels, limits, "careful" flags | `core/settings_schema.py` (limits are the loader's `*_RANGE` constants of `core/settings.py`), `web/static/js/settings.js` | `tests/test_settings_window.py` |
| Writing settings: version check, validation, atomic replace | `core/settings_editor.py`, `AppSettings.from_document` | `tests/test_settings_window.py`, `tests/test_web.py` |
| Putting any small state file in place (retry when busy, fsync) | `core/atomic.py` | `tests/test_units.py` |
| What the state contains (JSON of the dashboard, room kinds) | `state.py` (`StateProjection`, `classify`) | `tests/test_web.py`, `tests/test_disk_guard.py`, `tests/test_tui_backend.py` |
| Room order (console, dashboard, bot) | `activity.py` (`display_key`), `Backend.room_order()` | `tests/test_previews.py`, `tests/test_ui_features.py` |
| Upload rules: what is sent, when | `delivery/uploads.py`, `delivery/timing.py` | `tests/test_uploads.py` |
| What happens to a file when the upload fails (retry, unconfirmed, refused) | `delivery/uploads.py` (`_failed`, `_unconfirmed`, `_send`), `delivery/journal.py` (`retry_write`) | `tests/test_uploads.py` |
| Unconfirmed deliveries (`uncertain`) and their reconciling | `delivery/reconciler.py` (`Reconciler`, `confirm_delivery`) | `tests/test_uploads.py` |
| What the dashboard and the bot see of the uploader (view, backlog, recent files, requeue) | `delivery/panel.py` (`UploadPanel`), `delivery/views.py` | `tests/test_uploads.py`, `tests/test_web.py`, `tests/test_bot.py` |
| Upload order (favorites, on air, rest) | `Application.room_tiers`, `delivery/ranked_queue.py`, `UploadJournal.pending_paths` | `tests/test_uploads.py`, `tests/test_app.py` |
| When a file is deleted after upload | `delivery/cleaner.py` (`delete_local`) | `tests/test_uploads.py` |
| Topic titles, finding and creating topics | `rooms.py` (`Room.topic_title`), `delivery/topics.py` | `tests/test_uploads.py`, `tests/test_userbot.py` |
| Telegram connection, part size, topic paging, the flood-wait cap | `delivery/userbot.py`, `delivery/telegram_types.py` (`TelegramTiming`) | `tests/test_userbot.py` |
| Where `api_id` / `api_hash` come from, QR sign-in | `delivery/telegram_credentials.py`, `delivery/telegram_login.py`, `main.py` | `tests/test_units.py`, `tests/test_main.py` |
| The delivery journal format | `delivery/journal.py` | `tests/test_uploads.py` |
| A new HTTP endpoint | `web/routes.py` (table), an action in `backend.py`, a call in `web/static/js/` | `tests/test_web.py` |
| The look and behaviour of the dashboard | `web/static/js/*.js` (one module per part, shared state in `store.js`), `app.css`, `index.html`. A new module must be added to `STATIC_FILES` in `web/routes.py` and to the `modulepreload` list | `tests/test_web.py`, `node --check` per module |
| Dashboard protection (token, Host, Origin) | `web/security.py`, `web/handler.py`, `web/console.py` | `tests/test_web.py` |
| A new bot screen or button | `bot/screens.py` (screen), `bot/panel.py`, `bot/bot.py` (callback) | `tests/test_bot.py` |
| What the bot notifies about | `delivery/notices.py` (`NOTICE_*`), `bot/notifications.py` | `tests/test_bot.py` |
| A console column / key | `tui/room_table.py`, `tui/formats.py` / `BINDINGS` in `tui/app.py` (Russian layout: `RUSSIAN_KEYS` in `tui/formats.py`) | `tests/test_ui_features.py`, `tests/test_dashboard_keys.py` |
| How a size is written (console and bot) | `sizes.py` | `tests/test_i18n_tui.py`, `tests/test_i18n_bot.py` |
| Exit limits (45 s recordings, 120 s uploads, 160 s for `stop.bat`, 30 s for the uploader to disconnect) | `core/exit_protocol.py`, `control/timing.py`; the 120 s upload wait itself is counted by the shutdown screen (`shutdown_step` in `tui/screens.py`); `UPLOADER_STOP_SECONDS` in `app.py` | `tests/test_shutdown.py`, `tests/test_control.py` |
| `stop.bat` / `restart.bat`, pid file, second instance | `control/`, `start.bat` | `tests/test_control.py`, `tests/test_real_main.py` |
| Log format and rotation | `core/logging_setup.py` | `tests/test_units.py` |
| Chrome cookies, Bigo token cache | `streaming/auth.py` | `tests/test_units.py`, `tests/test_streaming.py` |
| Assembling the parts, start/stop order of the services | `app.py` | `tests/test_app.py` |

## Threads and locks

- **Room threads** `room-<room key>` (one per enabled room): poll the probe, record, back off. A room list change, a hold or a
  start/stop decision is made under `Monitor.lock`; the decision to record is made under the same lock that `set_hold` takes,
  so a hold cannot slip in between "decide to record" and "recording".
- **Recorder helpers** per recording: an ffmpeg stderr reader, a stop watcher (closes the stream reader the moment a stop is
  requested), a stall killer that runs for the whole recording (it kills an ffmpeg that does not take data 10 s after a stop,
  and one whose single write to ffmpeg has been blocked for `write_stall_seconds`, 180 s, with no stop requested), and a
  thread that closes the stream reader away from the one that finishes the MP4 (closing it can wait for download threads for
  ~20 s).
- **Uploader** (`uploads`): one thread with its own asyncio loop for the scanner, queue pump, reconciler, cleaner, title sync and
  the Telethon client. The dashboard talks to it through thread-safe methods and an immutable `UploadView` snapshot.
- **Disk guard** (`disk-guard`): measures free space in its own thread (a hung network drive must not block anything).
- **Web server** (`web`): a `ThreadingHTTPServer`; one thread per request, daemon threads. `Backend.state()` is built by the
  request thread that finds the cached state out of date, outside `Backend._state_lock` (the lock covers only the lookup and the
  store; `invalidate()` counts a generation, and a state built while one happened is not cached); the free space comes from
  the disk guard's last reading, with `shutil.disk_usage` as the fallback.
- **Console workers**: adding and importing rooms, and seeding the activity record, run in Textual thread workers
  (`room-add`, `import-rooms`, `activity-seed`), never on the event loop.
- **Bot**: a long-poll thread and a tick thread (panel refresh, notifications); long Tango lookups run in a `bot-add` thread.
- **Tango**: one `tango-token` thread keeps the CDN cookies of every running reader fresh; lookups for adding rooms run in
  daemon threads so that quitting never waits for them.
- **Lag meter** (`lag-meter`) and the **CPU/memory meter**.
- `Backend` takes one lock around every change of the room list, so the three front ends cannot interleave changes.

## Recording

`StreamRecorder.record` picks a session stamp `YYYY.MM.DD-HH.MM.SS`, creates
`<room folder>/<base>-<stamp>/` and starts

```text
ffmpeg -hide_banner -loglevel warning -y -fflags +genpts -f mpegts -i pipe:0 -map 0:v:0? -map 0:a:0? -c copy
       -f segment -segment_time 900 -reset_timestamps 1 -segment_start_number 1 -segment_format mp4  <base>-<stamp>-part%03d.mp4
```

The stream reader (streamlink's HLS stream) is read in 256 KB chunks and written to ffmpeg's stdin; the same chunks feed the
in-memory tail used for previews. ffmpeg writes the `moov` box only when it closes a part, which is why "complete MP4" is the
test the uploader applies. On a stop the reader is closed first, ffmpeg's stdin is closed, and ffmpeg gets 20 s to finalise
the MP4 before it is terminated and then killed. Empty parts are deleted and a session without parts leaves no folder.

The copy loop and its helpers are `_Pump`. It stamps the moment each write to ffmpeg begins; a write that stays blocked is the
only sign of a stuck ffmpeg (a pause in the stream is a read, not a write). After a stop the stall killer waits
`stall_kill_seconds` (10 s); with no stop requested it waits `write_stall_seconds` (180 s), then kills ffmpeg, logs a warning
and tells the monitor (`on_stall`), which adds an event to its feed. The recording then ends and the room is polled again.
ffmpeg, the stderr reader and the registry entry are made inside one `try`, and the `finally` frees only what exists. An
ffmpeg error after some parts were written (a full disk, a crash) is logged as a warning and the session ends normally with
the parts it has; with no parts at all the error is raised and shows as the room's status.

`Monitor._room_loop` is a loop around three steps: `_poll_once` (probe, status, decision to record), `_record_and_after` (the
recording and the status after it) and `_on_failure` (status, log line and growing pause). Each returns how long to wait
(`_Outcome`); what a room remembers between looks is `_RoomCounters`. A failure is logged with a traceback when it is the
first of a run **or of another kind than the one before**; a repeat is one line.

Bigo: the room page tells whether a broadcast is on (`aliOSUrl` with a non-zero `roomid`); the API (`BigoHLSStream` from
streamlink's Bigo plugin, with a shared short-lived token from `TokenCache`) gives `hls_src`, `needLogin`, `snapshot` (cover),
`roomTopic` and `nick_name`. A room that is on according to the page but has no `hls_src` is `ONLINE · NO HLS`.

## Delivery to Telegram

Journal states (`delivery/journal.py`): `backlog`, `pending`, `uploading`, `uploaded`, `uncertain`, `failed`, and the final
skips `skipped_small`, `skipped_short`, `skipped_large`, `skipped_invalid`, `missing`. The local side has its own column:
`deleted`, `gone`, `kept`. The journal creates its indexes (`IF NOT EXISTS`) every time it is opened. An upload has two stages: `file` (chunks are being uploaded, nothing visible in the chat yet) and
`send` (the message request may have reached Telegram).

1. **Scan** (every 15 s): list `*.mp4` in each room folder and its session subfolders (paths are compared the way Windows
   compares them, ignoring case). Skip the open part of a running recording. A file must be a finished MP4 (top-level boxes include `moov` and end exactly at the end of the file) and have the
   same size/mtime in two consecutive scans. Files older than the "since" mark go to `backlog`, the rest to `pending`.
2. **Check** (`_check`): size against `min_file_bytes`, the configured limit and the account's limit (2,000,000,000 B, or
   4,000,000,000 B for Premium); duration (ffmpeg) against `min_duration_seconds`.
3. **Prepare**: ensure the room's topic (`TopicResolver.ensure_topic`: title lookup, aliases, create) and cut a thumbnail.
4. **Send**: upload in 512 KB chunks (the largest Telegram accepts; `parallel_parts` in flight; a stall watchdog), then
   `SendMedia` with a caption carrying a `bg:<hash>` marker. A confirmed message ID is written to the journal immediately,
   before anything else (`mark_uploaded`, tried up to 3 times); only then may the cleaner act.
5. **Failure handling** (`UploadService._failed`): the rule is that once the send stage has begun, a failure is not a retry.
   An exception at that stage (other than an explicit Telegram refusal or an unavailable client) makes the file `uncertain`
   (`_unconfirmed`; the journal write is tried `journal_write_tries`, 3, times, and if it still fails the file stays at the
   send stage and the next start makes it `uncertain`). An explicit refusal (`RPCError`) puts the file back to the file stage
   (`mark_unsent`), so it stays `failed` and retryable. A flood wait before the final request returns the file to the upload
   stage; one longer than `TelegramTiming.flood_wait_cap_seconds` (120 s) is not slept through (the topic lock would be held):
   the file is deferred for that long. "Topic unavailable" defers the whole room without spending attempts: `TopicResolver`
   remembers the room as blocked for `topic_retry_seconds` and answers the room's next files without listing the topics again
   (it forgets the block when the topic is set or forgotten, or `chat_id` / `auto_create_topics` change). Any other error
   spends an attempt and backs off 5 s, 10 s, 20 s ... up to 300 s; after `max_attempts` the file is `failed` and offered as
   backlog. A network error is one WARNING line, without a traceback. A `stat` error other than "file not found" (a lock, a
   drive that hiccuped) is such a failed attempt, never `missing`. A lost answer or a message sent without a readable ID makes
   the file `uncertain`; the reconciler (`Reconciler.run`, every 5 minutes) looks in the topic for an own message with the
   marker, the file name and the exact size, within `reconcile_window_hours` and at most `reconcile_max_checks` times. A network
   error, a flood wait or a server error is never taken as proof that the message is absent. `Reconciler.confirm_delivery` is
   the one place that writes a confirmed delivery, for the upload and the reconciler alike.
6. **Clean** (`delete_after_upload` only): `LocalFileCleaner.delete_local` is the single exit for every deletion. See the README
   for the conditions.
7. **Topic titles**: `Room.topic_title` gives `<Name> <ID>` for Bigo and `<handle> tango` for Tango. Once per start, when
   Telegram is connected, `TopicResolver.sync_titles` renames a Tango room's topic only if it still carries the room's folder
   name (for example a topic created under that title); a topic with any other title belongs to the owner and is left alone.

On exit the shutdown screen (`tui/screens.py`) waits up to 120 s for the transfers that are running; after that the uploader
gets `UPLOADER_STOP_SECONDS` (30 s, in `app.py`: up to 10 s for a deletion that has started plus up to 10 s to disconnect) to finish.

## The Tango protocol

Tango has no public documentation for this; the following is what the code relies on. It acts as an anonymous visitor of the
site, and every call carries a browser-like `User-Agent` and `Referer`/`Origin` of `www.tango.me`. The gateway is
`https://gateway.tango.me`.

| Call | Path | Purpose |
| --- | --- | --- |
| check-in | `/visitor-lobby/api/public/visitors/v1/check-in` | Gives a visitor session; the session cookie is `Tango-VT`. One per process, renewed on demand. |
| alias to account | `/visitors/profilealias/api/alias/convert` | A profile name to an account ID. |
| is the streamer live? | `/showroom-streams/api/public/stream/v1/id` | The ID of the current broadcast, or 404 when not live. One cheap request per poll. |
| watch | `/visitors/stream/client/v2/stream/{stream_id}/watch` | A brief viewer join: the broadcast's kind (`PUBLIC`...), status (`LIVING`...), account and the master playlist URL. Done **once per broadcast** and shared; renewed when older than 45 s at stream open. |
| profile | `/proxycador/api/profiles/v2/single` | Name, handle (first alias) and pictures. Cached for 6 h; a failure never fails a poll. |
| CDN token | `/stream/token-data/v1/web/visitor` | A token that lives about ten seconds. |

- **Verdict.** `watch` answers `OK` or a failure code. Only `PUBLIC` + `LIVING` + a master URL can be recorded. `FAILED_TERMINATED`
  means the stream is over. `FAILED_UNAUTHORIZED` means anonymous viewers may not watch; whether it is a *paid Premium show*
  is told by the web page of the broadcast (the title contains the word "Premium" after the streamer's handle), read once
  per broadcast. A paid show is `PRIVATE`, anything else needing an account gets a generic reason. Neither is recorded.
  Non-recordable verdicts are re-examined every 60 s (`blocked_recheck`).
- **Resolving a stream link.** The page of a live broadcast has `og:title` "Name (@handle) is Live on Tango"; the handle goes
  through the alias call to the account. Failing that, `watch` names the account. If both fail, the broadcast has ended.
- **CDN cookies.** The video servers (`cinema-*.tango.me`) want three cookies, `ttu` (user name), `tt` (token) and `tte` (expiry),
  built from the token, on the `.tango.me` domain, and refuse a playlist whose token is older than about 10 s. `CdnTokenService`
  runs one thread that fetches a token every 4.5 s while at least one reader is registered and writes it into every
  registered cookie jar. A reader starts with a token no older than 3 s.
- **Two visitor sessions.** Polling and token fetching use *separate* `TangoApi` objects (separate visitors). A long-lived visitor
  can be refused by the token endpoint while polling still works; a fresh visitor is served again. On 401 the session is always
  renewed (one check-in shared by all threads) and the call repeated once; on 403 only if the last renewal is older than 30 s.
- **Timing.** Polls are spaced by a global minimum gap of 0.4 s (about 150 per minute for all rooms together); each call has a
  20 s timeout (8 s while adding rooms) and an optional absolute deadline checked before every request.
- **Manual check against the real site:** `tests/manual/tango_smoke.py <profile link | tango:handle | stream link>` runs the
  production classes against tango.me and prints what the unit tests can only assume. It is not part of `run_all.py`.

## Start, stop and restart

`start.bat` runs `main.py` in a loop. `main.py` takes the instance lock (`data/live.pid`: PID plus the process creation time,
so a recycled PID is not mistaken for the program), then logs, loads settings, signs in to Telegram in the plain console,
builds the `Application` and runs the Textual app. Exit codes: `0` normal, `3` another instance is running, `75`
(`RESTART_EXIT_CODE`) restart requested, `1` configuration or room-list error.

`stop.bat` and `restart.bat` run `python -m live_recorder.control stop|restart`, which writes `data/exit.intent` and
`data/control.request` and then follows `data/shutdown.json` (the program's progress), printing what the program waits for.
The console reads the request on its next tick and shuts down exactly as after `Q`. `start.bat` reads `exit.intent` after the
program exits: `restart` (or exit code 75) starts it again in the same window, `stop` closes the window, anything else ends
with the exit code. `restart.bat` exits with `10` when there was nothing to restart and then opens a new window itself.
The graceful limit of `stop.bat` is `max(45, 120) + 40 = 160` s; a program that has not reached its dashboard yet (phase
"starting") is ended after 12 s.

## The web server

- Binds `127.0.0.1` only (`web.host` accepts only `127.0.0.1` or `localhost`) and tries `web.port_tries` ports from `web.port`.
  `allow_reuse_address` is off so another program cannot share the port.
- **Protection.** The body of a `POST` is read first, whatever the answer will be (an answer sent while the request is still
  coming in is lost when the connection is closed on unread bytes). Then the `Host` header must be `127.0.0.1:<port>` or
  `localhost:<port>` (DNS-rebinding guard). A
  random token is generated at start and put into the page (`<meta name="token">`); `GET` data calls and every `POST` carry it in
  `X-Live-Token`, and a `POST` also needs a same-origin `Origin`/`Sec-Fetch-Site` and a JSON body of limited size: 8 KB, or the
  route's own limit (`max_body` of its row in `web/routes.py`; `/api/rooms/add` takes 256 KB). A `Content-Length` of more than 15
  digits, a chunked body, or any body on a `GET`/`HEAD` is a 400; a declared body over the limit is a 413. The texts of the
  error answers are templates shown in the language of the request (the page has them in its dictionary). Pictures and
  clips (`<img>` cannot send a header) are protected by `Sec-Fetch-Site` being same-origin; the live stream (`<video>`) carries
  the token in the address (`?t=`). The access levels are `Access` in `web/routes.py`.
- **Headers.** A strict `Content-Security-Policy` (`default-src 'none'`, own scripts/styles only, media from both local
  addresses), `X-Content-Type-Options`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`.
- **Language.** The page sends `X-Lang`; texts built while answering that request use it (`set_request_language`).
- **Routes** are one table in `web/routes.py`: page and static files; data (`GET /api/state`, `/api/settings`, `/api/log`,
  `/api/backlog`, `/api/rooms/<key>/files`); actions (`POST /api/rooms/add|import|bulk|favorite|favorites`,
  `/api/rooms/<key>/start|stop|check|remove|folder`, `/api/recording/pause`, `/api/settings`, `/api/backlog/send`,
  `/api/app/stop|restart`); media (`/api/thumb/`, `/api/snap/`, `/api/preview/`).
- `/api/rooms/bulk` takes an optional `keys` list (at most 500): with keys the action applies to those rooms only (unknown keys
  are skipped, an empty list means nobody); without it, to all rooms. `/api/rooms/favorite` takes at most 500 keys too; more is
  answered with "Too many rooms at once". The page sends longer lists in chunks of 500, in order.
- **The page** rebuilds a tile's meta and the drawer's info only when they changed (so a tooltip or a selection survives a
  poll), asks for the file list and the log only while its tab is visible, and gives its tab panels and alerts ARIA roles.
- `POST /api/settings` takes `{"version": "...", "changes": {"disk.min_free_gb": 30}}` (body up to 8 KB); see the
  README for what the server checks.

## Internationalisation

Code texts are English, written with `tr("Added: {name}", name=...)`. `tr` returns a `Msg`: the string in the current language
that also remembers its template and parameters, so a stored status or event can be shown again in another language
(`localize`). Russian catalogs are `live_recorder/i18n/ru_*.py`, each with a `TEXTS` dict of "English text: Russian text";
a missing translation falls back to English. The program language is `language` in `config.json`; inside a web request the
viewer's `X-Lang` wins. A constant that holds a template is written `mark("...")` so the completeness check sees it and shown with
`tr(CONSTANT)`. The page uses `t("...")` and `data-i` attributes (`web/static/js/i18n.js`) and the dictionary
`web/static/js/i18n-ru.js`.

`python -m live_recorder.i18n` checks that every text has a translation with the same `{names}`, that no translation is unused,
that catalogs do not disagree, and that no Cyrillic is left in the code outside the catalogs (a line that must keep it carries
the comment `# i18n: keep`).

## Tests

`python tests/run_all.py [name part ...]` runs the suites one file at a time (about ten minutes in total). It exits 2 when the
words match no test file or when `ORDER` in `run_all.py` and the `tests/test_*.py` files disagree (a new suite has to be added
to `ORDER` by hand), and 1 when a suite failed or ran longer than 20 minutes (reported as `TIMED OUT`, its whole process tree
is ended); `tests/test_run_all.py` checks this with stand-in suites. The suites use
`tests/harness.py` (a sandbox copy of the package under `LIVE_TEST_SANDBOX` or `%TEMP%\live_tests`, fake Telegram, fake probe and
recorder, wait-for-condition helpers) and `tests/batrun.py` (real processes and the real `.bat` files). Tango is tested against
`tests/tango_fake.py`, a fake server on `127.0.0.1` that serves real HLS made by ffmpeg and can imitate the 403 that a long-lived
visitor gets. The suites use fakes instead of Telegram, Bigo and Tango and never touch your `config.json`, `rooms.json` or recordings. CI
(`.github/workflows/ci.yml`) runs everything on Windows for Python 3.12, 3.13 and 3.14 with `constraints.txt`, and builds the wheel
(checking that the page and the console stylesheet are inside). The job installs Node (`actions/setup-node`) and checks
`node --version`: the page's JavaScript modules are tested with it, and `LIVE_TEST_SANDBOX` is set in the environment of the
test step (the `runner` context does not exist at the level of a job). `start.bat` needs Python 3.12, 3.13 or 3.14 only to
create `.venv` (`py -3.14`, `-3.13`, `-3.12` in turn, then `python`).
