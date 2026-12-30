# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Unreleased

### Fixed

- Delivery: a file is no longer sent twice when the program fails right after Telegram accepted it. Once the message request
  has gone out, any failure makes the file "unconfirmed" and it is looked up in the topic instead of being retried; a plain
  refusal by Telegram still counts as a failure that is retried. The confirmation is written to the journal up to three times.
- Delivery: a file that could not be read for a moment (a lock, a drive that hiccuped) is no longer marked "missing" for
  good; it counts as a failed attempt. A path written in another letter case is no longer taken for a new file.
- Delivery: a long Telegram flood wait (over 120 s) no longer holds the upload and the room's topic for that long; the file
  is put off. A room whose topic cannot be used is not looked up again for every file. A network error while uploading is one
  warning line in the log, not a traceback.
- Recording: an ffmpeg that stops taking data is killed after 180 s and the room is checked again (it used to show RECORDING
  until stopped by hand). An ffmpeg error after some parts were written is now in the log.
- `config.json`: a value such as `1e999` or `Infinity` no longer crashes the start; a bad key in the `web` section falls
  back on its own, and a bad `web.port` no longer resets `web.enabled` and the rest of the section.
- Dashboard: a stalled recordings drive no longer freezes the dashboard, the console and the bot (the state is built outside
  the lock); a request with an absurd `Content-Length`, or a GET with a body, gets a clear 400 instead of a 500; the error
  messages follow the page language; adding a long list of rooms and marking more than 500 favorites at once work; a poll
  that fails half way no longer stops the page from polling; tooltips and text selection survive a refresh; the file list and
  the log are not polled in a hidden tab.
- Console: adding rooms and importing folders no longer freeze the console while the disk is read.
- `start.bat` says clearly that Python 3.12, 3.13 or 3.14 is needed when it has to create `.venv`, and picks the newest one.
- The GitHub Actions workflow was rejected by GitHub (the `runner` context at job level); fixed, and Node is installed for the
  tests of the page.

### Changed

- The uploader gets 30 s (was 20 s) to disconnect from Telegram on exit.
- The sizes in the console and the bot are written by one function; small state files are written through one atomic helper
  (retrying when Windows holds the file for a moment).
- `tests/run_all.py` exits non-zero when the filter matches nothing or the list of suites does not match the test files, and
  ends a suite that runs longer than 20 minutes (reported as `TIMED OUT`).
- `requirements.txt` declares `requests` and `rich` and caps `cryptg` and `qrcode`.
- `docs/development.md` follows the new structure (`delivery/panel.py`, `delivery/reconciler.py`, `core/atomic.py`, `sizes.py`).
- README: `data/tmp/`, the `/` search key of the dashboard, the quick start with the repository address.

## 0.1.0 - first public release

The first public release.

### Added

- Recording of public live broadcasts from **bigo.tv** (by room ID or link) and **tango.me** (by profile link, `tango:name`
  or a link to a live broadcast): rooms are checked every 30 seconds, a room that goes on air is recorded without
  re-encoding into numbered 15-minute MP4 parts (streamlink and the bundled ffmpeg). Recordings are closed properly on stop.
- Delivery to a Telegram forum supergroup from your own account (Telethon userbot): one topic per room, caption and
  thumbnail, chunked parallel upload, checks of the file before sending, retries, reconciliation of lost answers
  against the topic (no duplicates), QR sign-in, a backlog for older files, upload order (favorites, rooms on air, the rest).
- Optional `delete_after_upload`: a recording is deleted from the disk only after Telegram has confirmed the delivery.
- Full-screen console (Textual) with key bindings that also work on the Russian layout.
- Local web dashboard (`127.0.0.1` only, per-run token): tiles or list, filters by state, site and favorites, search,
  favorites and bulk actions on visible rooms, looping clips and frame galleries cut from the recorded stream, room details
  with the latest recordings and their Telegram fate, live viewing in the browser and an "All broadcasts" wall, Telegram,
  process and event/log panels, restart and stop buttons, light and dark themes.
- Settings window on the dashboard for a safe subset of `config.json` (validated, written atomically, secrets never shown).
- Telegram control bot (owner only): control panel, room list, add rooms, notifications.
- Disk guard in two stages (reserve; optional early stage that records favorites only) with a resume margin, and a manual
  pause of recording that survives restarts.
- Handling of a site that pushes back (HTTP 429/403, challenge page) with per-site counting, "slow part" detection and a
  thread-lag indicator.
- Tango support for public broadcasts only; paid "Premium" shows are recognised as `PRIVATE` and not recorded; the CDN token
  is renewed by one background thread and the visitor session renews itself after a 401/403.
- Optional reading of your own Chrome cookies for Bigo rooms that need a login (off by default, in memory only).
- English (default) and Russian interface for the console, the dashboard and the bot.
- `start.bat`, `stop.bat` and `restart.bat`; the automatic test suites and GitHub Actions CI on Windows for Python 3.12, 3.13
  and 3.14.
