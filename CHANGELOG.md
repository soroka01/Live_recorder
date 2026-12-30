# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## 0.1.0 - 2026-12-30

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
