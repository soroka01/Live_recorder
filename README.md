# 🔴 Live Recorder

> Records public live streams from bigo.tv and tango.me to MP4 and delivers them to a Telegram forum, with a console, a local web dashboard and a control bot.

🌐 **Language / Язык:** [English](README.md) · [Русский](README_RU.md)

![Python](https://img.shields.io/badge/Python-3.12%20%7C%203.13%20%7C%203.14-3776AB?logo=python&logoColor=white)
![Telethon](https://img.shields.io/badge/Telethon-1.45-26A5E4?logo=telegram&logoColor=white)
![Textual](https://img.shields.io/badge/Textual-8.x-5A4FCF)
![streamlink](https://img.shields.io/badge/streamlink-8.6-2C5BB4)
![FFmpeg](https://img.shields.io/badge/FFmpeg-bundled-007808?logo=ffmpeg&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-journal-003B57?logo=sqlite&logoColor=white)
![Windows](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D4?logo=windows&logoColor=white)
[![CI](https://github.com/soroka01/Live_recorder/actions/workflows/ci.yml/badge.svg)](https://github.com/soroka01/Live_recorder/actions/workflows/ci.yml)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)

## 📌 Overview

Live Recorder watches a list of rooms on **bigo.tv** and **tango.me**, records every public live broadcast to MP4 files
(split into 15-minute parts, no re-encoding), and can deliver the finished parts to a **Telegram forum** (one topic per
room) from your own Telegram account. It is controlled from a full-screen console, a local web dashboard or a Telegram bot.

> [!WARNING]
> Live Recorder is meant for free, public broadcasts; paid and private shows are not recorded. Please read the [Disclaimer](#️-disclaimer)
> before you use it.

## 🧭 Contents

- [Features](#-features)
- [Screenshots](#-screenshots)
- [How it works](#️-how-it-works)
- [Quick start](#-quick-start)
- [Configuration](#️-configuration)
- [Setting up Telegram delivery](#-setting-up-telegram-delivery)
- [Setting up the control bot](#-setting-up-the-control-bot)
- [Rooms and rooms.json](#-rooms-and-roomsjson)
- [Using the program](#️-using-the-program): [console](#the-console) · [dashboard](#the-web-dashboard) · [bot](#the-telegram-bot) · [settings window](#the-settings-window) · [language](#interface-language) · [stopping and restarting](#stopping-and-restarting)
- [Disk guard and pausing](#-disk-guard-and-pausing)
- [Statuses, throttling and health indicators](#-statuses-throttling-and-health-indicators)
- [Tango notes](#-tango-notes)
- [Chrome cookies (Bigo, optional)](#-chrome-cookies-bigo-optional)
- [Where files live](#-where-files-live)
- [Project layout and development](#️-project-layout-and-development)
- [Tests](#-tests)
- [Troubleshooting](#-troubleshooting)
- [Disclaimer](#️-disclaimer)
- [Dependencies and acknowledgements](#-dependencies-and-acknowledgements)
- [License](#-license)

## ✨ Features

- **Two sites:** Bigo (by room ID or link) and Tango (by profile link or name). Rooms are checked every 30 seconds;
  a room that goes on air starts recording by itself.
- **Safe MP4 recording:** the stream is copied without re-encoding into numbered 15-minute MP4 parts. On shutdown the
  current part is closed properly, so every file is playable.
- **Delivery to Telegram:** a userbot ([Telethon](https://github.com/LonamiWebs/Telethon)) uploads finished parts to a
  forum supergroup, one topic per room, with a caption, a thumbnail and parallel chunk upload. Files are verified before
  they are sent, uploads are retried, lost answers are reconciled against the topic instead of re-sent, and a local file is
  deleted (if you ask for it) only after Telegram has confirmed the delivery.
- **Three ways to control it:** a [Textual](https://github.com/Textualize/textual) console, a local web dashboard
  (tiles or list, filters, favorites, previews, an "All broadcasts" wall, a settings window), and a Telegram bot for your phone.
- **Disk protection in two stages:** recordings are closed cleanly and held before the disk fills up; an optional earlier
  stage records favorite rooms only. Recording can also be paused by hand without touching the room list.
- **Favorites, ordering and bulk actions:** the longest broadcast first, then recently seen rooms; act on all visible rooms at once.
- **Resilient:** a site that pushes back (HTTP 429/403, a challenge page) slows the affected rooms down instead of being hammered;
  failing rooms back off; parts that took longer than their length to fill are flagged; the process reports its own thread lag.
- **English and Russian interface** for the console, the dashboard and the bot.
- **Safe by default:** the dashboard listens on `127.0.0.1` only and every action needs a per-run secret; secrets stay in
  `config.json` and are never written to the log; Chrome cookies are off unless you enable them.

## 📸 Screenshots

![The web dashboard (dark theme): room tiles, Telegram panel, process panel, events](docs/images/dashboard.png)
*The web dashboard, dark theme: room tiles with live previews, the Telegram upload panel, process figures and the event feed.*

| The same dashboard in the light theme (the ◐ button switches it). | The console: the table of rooms, the Telegram upload bar and the key hints in the footer. |
| --- | --- |
| ![The web dashboard (light theme)](docs/images/dashboard-light.png) | ![The console: table of rooms, Telegram bar, key hints](docs/images/console.svg) |

| The settings window of the dashboard (⚙ Settings). | The Telegram bot: one panel message with buttons, refreshed by itself. |
| --- | --- |
| ![The settings window of the dashboard](docs/images/settings.png) | ![The Telegram control bot: the panel message with buttons](docs/images/bot.png) |

## 🏗️ How it works

```mermaid
flowchart LR
    RJ[("rooms.json")] --> MON["Monitor<br/>one thread per room"]
    GUARD["Disk guard / manual pause"] -. holds .-> MON
    MON -- "every 30 s" --> PROBE["Probe<br/>Bigo or Tango"]
    PROBE -- "on air + stream" --> REC["Recorder<br/>streamlink to ffmpeg segment,<br/>15-min MP4 parts"]
    REC --> FILES[("recordings/...<br/>part001.mp4")]
    FILES --> SCAN["Scanner<br/>every 15 s: complete MP4?"]
    SCAN --> J[("Journal<br/>data/uploads.sqlite3")]
    J --> UP["Uploader<br/>Telethon userbot, one topic per room"]
    UP -- "confirmed" --> J
    J --> CLEAN["Cleaner<br/>delete_after_upload"]
    CLEAN --> FILES
```

The **monitor** runs one thread per room. Each check asks the site's *probe* whether the room is on air and, if so, for an HLS
stream. The **recorder** reads the stream through [streamlink](https://streamlink.github.io/) and pipes it into one `ffmpeg`
process per recording, which copies it without re-encoding into numbered MP4 segments (`-f segment -segment_time 900`). The
**scanner** looks at the recordings folder every 15 seconds and registers complete parts in the **journal** (SQLite). The
**uploader** (its own thread with an asyncio loop) takes pending files from the journal, checks them with ffmpeg, finds or
creates the room's topic, uploads the file in 512 KB chunks and records the message ID. The **cleaner** deletes a local file
only when the journal says it was delivered, if you enabled that. Console, dashboard and bot are three front ends over one
`Backend` object that serialises changes to the room list under a single lock. The **disk guard** and the **pause** are
"holds" on the monitor: they close recordings through the same path as a manual stop. Everything is wired together in one place
(`live_recorder/app.py`) without global state.

For a code map and where to change things, see [docs/development.md](docs/development.md).

## 🚀 Quick start

### Requirements

- **Windows 10 or 11.** The launcher scripts are `.bat` files and the program uses Windows APIs.
- **Python 3.12, 3.13 or 3.14**, available as `py` or `python` on `PATH`.
- **For Telegram delivery (optional):** a Telegram account, an `api_id` and `api_hash` from
  [my.telegram.org](https://my.telegram.org), and a forum-enabled supergroup ("topics" switched on).
- **ffmpeg** is not installed by hand: the `imageio-ffmpeg` package brings a bundled `ffmpeg.exe`.
- **Google Chrome** is needed only for the optional [Chrome cookies](#-chrome-cookies-bigo-optional) feature.
- A disk with room for recordings. Streams are copied as they are, so size depends on the broadcasters' bitrate.

### Installation

1. Install Python 3.12 or newer (the `py` launcher or `python` must be on `PATH`).
2. Get the code and start it:

   ```bat
   git clone https://github.com/soroka01/Live_recorder.git Live_recorder
   cd Live_recorder
   start.bat
   ```

   You can also double-click `start.bat` in Explorer.

3. The first start creates a local virtual environment (`.venv`) and installs `requirements.txt` into it. This happens once;
   delete `.venv\.live-tui-v1` to make `start.bat` install the dependencies again. (To install exactly the versions the tests
   run against, use `pip install -r requirements.txt -c constraints.txt` inside `.venv`.)

### Run

**What happens on the very first start, without `config.json`:**

- Recordings go to the `recordings` folder next to `main.py`.
- Telegram delivery is **off**: the console's Telegram bar says "Telegram: upload is off · config.json not found.
  Recordings pile up on disk." Recordings simply stay on disk.
- The control bot is off. The web dashboard is on at `http://127.0.0.1:8765/` (the console shows the address in its
  subtitle; press `W` to open it in the browser). The disk guard is on (20 GB reserve, see [Disk guard](#-disk-guard-and-pausing)), Tango is on.
- An empty `rooms.json` is created, and because the list is empty the console opens the **Add room** dialog.

**Add your first rooms** in the dialog (or press `A` later). Type a Bigo ID or link, or a Tango profile link, and optionally a
folder name. Details: [Rooms and rooms.json](#-rooms-and-roomsjson). The room is monitored at once; when it is on air, the
status changes to `RECORDING`.

To stop the program use `Q` in the console, the **Quit program** button on the dashboard, or `stop.bat` from another window.

### Configuration

To change anything else (Telegram, the bot, the disk guard...), create `config.json` next to `main.py`. Copy
`config.example.json` and edit it ([Configuration](#️-configuration)). The file is read once at start; after editing it, restart
with `restart.bat` or stop with `stop.bat` and start again.

## ⚙️ Configuration

Settings live in `config.json` next to `main.py` (a UTF-8 JSON object; `config.example.json` is a template). Every key is
optional. A mistake in one section affects only that section (the feature is switched off or its default is used; the
program names the key and the reason in the log and in a pop-up) and never stops recording. True/false values must be real `true` / `false` without quotes: `"false"`, `0` and `null`
**turn the feature off** instead of on. A value out of range in the `telegram` section (for example `workers` above 4) switches
delivery off as a whole and names the key. The `web` section is judged key by key: a bad `web.port` (or any other bad number there,
such as `1e999`) falls back to that key's default and the other keys, `web.enabled` included, keep their values.

The program reads `config.json` once at start. The [settings window](#the-settings-window) writes a subset of the keys
for you; everything else is edited in the file.

| Key | Default | What it does | In the settings window |
| --- | --- | --- | --- |
| `language` | `"en"` | Interface language of the console, dashboard and bot: `"en"` or `"ru"`. Anything else gives English and a note in the log. | yes ("Language / Язык") |
| `output_root` | `"recordings"` | Folder for recordings. A relative path is taken from the folder with `main.py`. Must be a non-empty string, otherwise the program refuses to start. | no |
| `auth.chrome_cookies` | `false` | Read the Bigo cookies of your local Chrome profile ([details](#-chrome-cookies-bigo-optional)). | yes |
| `tango.enabled` | `true` | `false` switches Tango off entirely: its rooms stay in the list but are not checked or recorded. | yes (confirmation) |
| `telegram.enabled` | `true` when the section exists | `false` turns delivery off. | no |
| `telegram.chat_id` | none, required | The forum supergroup that receives the recordings (a number such as `-1001234567890`). | no |
| `telegram.api_id`, `telegram.api_hash` | placeholders | Telegram API credentials. May also come from the environment variables `TG_API_ID` / `TG_API_HASH`, or from another JSON file named by `telegram.credentials_config_path`. Values starting with `PUT_` count as "not set". | no (secrets) |
| `telegram.credentials_config_path` | `""` | Path to a JSON file that already contains `api_id` / `api_hash` (a relative path is taken from the folder with `main.py`). | no |
| `telegram.session_path` | `"data/telegram"` | Where the Telegram login session is stored (`data/telegram.session`). | no |
| `telegram.auto_create_topics` | `true` | Create a missing topic for a room. | yes |
| `telegram.upload_limit_bytes` | `2000000000` | Largest file to send (maximum `4194304000`). Telegram's own limit for the account is applied on top: about 2 GB, about 4 GB with Telegram Premium. Larger files are skipped and stay on disk. | no |
| `telegram.min_file_mb` | `2` | Files smaller than this are not uploaded (stay on disk). | yes |
| `telegram.min_duration_seconds` | `60` | Recordings shorter than this are not uploaded (stay on disk). | yes |
| `telegram.workers` | `1` | Files uploaded at the same time (1-4). | yes |
| `telegram.parallel_parts` | `8` | Chunks of one file in flight at once (1-32). | yes |
| `telegram.max_attempts` | `5` | Attempts per file before it counts as failed. | yes |
| `telegram.reconcile_max_checks` | `3` | How many times the check "did Telegram receive it?" may find nothing before the file is marked not sent. | no |
| `telegram.reconcile_window_hours` | `24` | How far around the send time the check looks in the topic. | no |
| `telegram.delete_after_upload` | `false` | Delete the local file after Telegram confirmed the delivery ([read this first](#what-delete_after_upload-guarantees)). | yes (confirmation) |
| `web.enabled` | `true` | The local dashboard (also needed for previews). | no |
| `web.host` | `"127.0.0.1"` | Only `127.0.0.1` or `localhost`; anything else is ignored. | no |
| `web.port` | `8765` | Port (1024-65535). | no |
| `web.port_tries` | `10` | If the port is busy, the next ones are tried (1-50). | no |
| `web.open_browser` | `false` | Open the dashboard in the browser at start. | yes |
| `web.max_previews` | `8` | Live views at once in the "All broadcasts" wall (1-10). | yes |
| `web.preview_clip_seconds` | `8` | Length of the looping clip in a tile; `0` keeps pictures only (0-30). | yes |
| `web.preview_refresh_minutes` | `3` | How often clips and pictures of rooms on air are renewed (1-30). | yes |
| `bot.enabled` | `true` when the section exists | Switch the control bot. Without a `bot` section the bot is off. | no |
| `bot.token` | none | Bot token from @BotFather (a secret). | no (secret) |
| `bot.owner_id` | none | Your numeric Telegram user ID: the only person the bot answers. | no |
| `bot.notify` | `true` | Initial state of notifications. If you switched them in the bot (`/mute`, `/unmute`, button), the bot's own choice (kept in `data/bot.json`) wins. | yes |
| `disk.min_free_gb` | `20` | Reserve of free space on the recordings' drive; below it recordings are closed and held. `0` switches the guard off. | yes |
| `disk.resume_margin_gb` | `10` | Recording resumes at reserve + margin. Must be above 0. | yes |
| `disk.favorites_only_free_gb` | `0` | Early stage: below this level only favorite rooms are recorded. `0` is off; otherwise it must be above `disk.min_free_gb`. | yes |

Sizes in gigabytes are decimal (1 GB = 10^9 bytes), as everywhere in the program.

A minimal file that only fixes the language and the recordings folder (with no file at all you get the same defaults):

```json
{
  "language": "en",
  "output_root": "recordings"
}
```

Example with Telegram delivery and the bot (use your own values; `-1001234567890`, `123456789` and the token shape below are placeholders):

```json
{
  "language": "en",
  "telegram": {
    "chat_id": -1001234567890,
    "api_id": 1234567,
    "api_hash": "0123456789abcdef0123456789abcdef",
    "delete_after_upload": false
  },
  "bot": {
    "token": "123456789:AAExampleExampleExampleExampleExample",
    "owner_id": 123456789
  }
}
```

> [!WARNING]
> `config.json`, `rooms.json`, `data/` and `*.session` hold your secrets and personal data and are excluded by `.gitignore`.
> Never publish them.

## 📤 Setting up Telegram delivery

Delivery is optional. Without it, recordings stay in the recordings folder. The uploader signs in to **your own Telegram
account** (a "userbot", not a bot) and posts the files into a supergroup with topics.

1. **Get API credentials.** Sign in at [my.telegram.org](https://my.telegram.org) and open *API development tools* to create an
   application. You get an `api_id` (a number) and an `api_hash` (a hex string).
2. **Create the forum supergroup.** Create a group, convert it to a supergroup if needed, and switch on *Topics* in its settings.
3. **Add the uploading account.** The account that will sign in must be a member of the group. If you let the program create
   topics (`telegram.auto_create_topics`, on by default), that account must be an **administrator with the right to manage
   topics**. Without that right the program cannot create or rename topics; the files of that room wait, no attempts are
   spent, and the dashboard shows the reason.
4. **Find the group's numeric ID.** For a supergroup it is a negative number starting with `-100`. Any method you trust works.
5. **Edit `config.json`:**

   ```json
   {
     "telegram": {
       "chat_id": -1001234567890,
       "api_id": 1234567,
       "api_hash": "0123456789abcdef0123456789abcdef"
     }
   }
   ```

   Setting `"enabled": false` in the section, or leaving the section out, switches delivery off. `api_id` / `api_hash` can be
   placed in the environment (`TG_API_ID`, `TG_API_HASH`) or in a separate JSON file instead (`credentials_config_path`).
6. **Sign in on the first start.** Before the console opens, a QR code is printed. In Telegram open *Settings, Devices, Link
   Desktop Device* and scan it. If the account has two-step verification, the cloud password is asked for (input is hidden).
   `Ctrl+C` skips the sign-in: recording works and delivery waits. The session is stored in `data/telegram.session`; it gives
   full access to the account, so protect it like a password. The session cannot be used by two processes at once.
   Without a console (a scheduled task) no QR code is requested.

### Topics and captions

Each room gets its own topic. The title is:

| Site | Topic title | Example |
| --- | --- | --- |
| Bigo | the room's folder name, `<Name> <ID>` | `Alpha demo01` |
| Tango | `<handle> tango` (the streamer's name on tango.me, no `@`) | `demostreamer01 tango` |

Before creating a topic the program looks for an existing one with that title (case-insensitive), and for a Bigo room also
`<Name> bigo` (a topic you may have made by hand). The topics of the group are read in pages of 100. Two rooms that would share
a title are never merged: the second room's files wait with a message. Titles are limited to 128 characters (Telegram's limit).
The caption shows the name, the link to the broadcast, the time and the duration of the part, and a service marker used to
recognise the message later.

### Which files are sent

A part is picked up for upload only when it is a **complete MP4** (it has its index and the file ends exactly where it should),
it is not the part being written right now, and it did not change between two scans (every 15 seconds). A file without an index
that has not changed for 10 minutes is counted as "cut off" and skipped. Parts shorter than `min_duration_seconds`, smaller than
`min_file_mb`, or larger than the limit are skipped for good and stay on disk. Pending files go in this order: favorites
first, then rooms recording right now, then the rest; the oldest first inside each group.

**Backlog.** Only what is recorded after delivery was first switched on (plus the last hour before the first start) is sent
automatically. Older files in the recordings folder, and files whose upload failed after all attempts, are the *backlog*:
the console shows `backlog N (U)`. Press `U` (the **Backlog** button), the dashboard's backlog counter, or the bot's
**Backlog** button, confirm, and they are queued after the fresh recordings.

### What `delete_after_upload` guarantees

> [!WARNING]
> With `"delete_after_upload": true`, a recording is **permanently deleted from the disk** (it does not go to the Recycle Bin) after Telegram has confirmed the delivery.

A deletion is attempted only when all of these are true:

- the journal says the file is *uploaded* and holds the message ID, either from the answer to the send request or from a
  check against the topic after a lost answer;
- the file on disk still has the size that was registered;
- it is inside the recordings folder, and it is not the open part of a running recording;
- it was delivered to the group that is currently configured as `chat_id`.

Not confirmed (error, "unconfirmed", waiting), skipped (too small, too short, over the limit, cut off) and still-open files
are never deleted. A file held open by another program is retried every 10 minutes. Files already delivered before you
switched the setting on are cleaned up at the next start. The empty session folder is removed, the room folder stays.
Files delivered to a *different* group (you changed `chat_id`) are kept. There is no undo: if you delete the message in
Telegram, the recording no longer exists anywhere. Switching the option on in the settings window asks for confirmation.

### Reliability

When there is no connection, files wait and no attempts are spent. A failure before the final request is safe: the upload
starts over. If the answer to the final request is lost, the file becomes *unconfirmed* and is checked against the topic by
file name, size and marker, so there are no duplicates. Telegram flood waits are honoured, a frozen connection is rebuilt, and
an interrupted upload continues after a restart. State is kept in `data/uploads.sqlite3`.

## 🤖 Setting up the control bot

The bot lets you watch and control the program from your phone. It answers **only its owner**, only in a private chat; groups
and everyone else are ignored without a word.

1. In Telegram open [@BotFather](https://t.me/BotFather), send `/newbot` and follow the steps. You get a **token**.
2. Find your own numeric Telegram user ID (a positive number).
3. Add the section to `config.json`:

   ```json
   {
     "bot": {
       "enabled": true,
       "token": "123456789:AAExampleExampleExampleExampleExample",
       "owner_id": 123456789,
       "notify": true
     }
   }
   ```

4. Start the program, open the chat with your bot and send `/start`. Telegram does not let a bot write first, so this step is
   required for notifications to reach you.

The token is a secret: it lives only in `config.json`, and the program never writes it to the log or to messages. If it leaks,
send `/revoke` to @BotFather and put the new token into the file. One token must not be polled by two programs at once
(Telegram answers with error 409, and the program waits). A refused token (401) switches the bot off. What the bot does is
described in [The Telegram bot](#the-telegram-bot).

## 📋 Rooms and rooms.json

A *room* is one broadcaster you want to follow. The list is stored in `rooms.json`, which the program creates and rewrites
itself whenever you add, remove, enable or star a room. Edit it by hand only while the program is stopped, otherwise your
edits are overwritten.

```json
[
  {
    "id": "demo01",
    "name": "Alpha"
  },
  {
    "id": "demo02",
    "name": "Bravo",
    "favorite": true
  },
  {
    "id": "tango-DemoAccount01XXXXXXXXX",
    "name": "DemoStreamer01",
    "site": "tango",
    "handle": "demostreamer01"
  }
]
```

| Field | Meaning |
| --- | --- |
| `id` | Bigo room ID, or `tango-<22-character account ID>` for Tango. Required. Letters, digits, `.`, `_`, `-`; at least one letter or digit. The ID decides the room's identity (case-insensitive). |
| `name` | Folder name and the name used in captions. Optional. |
| `enabled` | Written only as `false` when monitoring is switched off for the room. |
| `favorite` | Written only as `true` for starred rooms. |
| `site` | `"tango"` for Tango rooms (implied by a `tango-...` ID). |
| `handle` | The streamer's current name on tango.me, used for the link. It can change; it is never the key. |

The room's **folder** is `<name> <id>` (just the ID when the name is empty; the ID is not repeated if the name already ends
with it). Tango names are cleaned of emoji and symbols and cut to 30 characters so that paths stay short.

### Adding rooms

Use whichever interface you prefer; they all use the same code.

- **Console:** press `A`. The dialog takes one link or ID and an optional folder name.
- **Dashboard:** **Add room**. You can paste several links or IDs (up to 100) separated by spaces, commas, semicolons or new
  lines (the folder name is used only when there is one room), and tick *Add to favorites at once* (applies to the newly
  added rooms only).
- **Bot:** `/add <link or ID> [name]`. Several rooms at once work when every word is a link, a Tango reference or a purely numeric
  ID; otherwise the second word is read as the folder name (`/add demo01 Alpha` is one room named Alpha).
- **Import folders** (console `I`, dashboard **Import folders**): adds a room for every folder in the recordings folder named
  `Name ID`, `ID` or `Name tango-<account ID>`.

**Bigo:** an ID such as `demo01`, or a link `https://www.bigo.tv/demo01` (the last part of the path is the ID).

**Tango:** any of

- a profile link, `https://www.tango.me/demostreamer01` or `tango.me/demostreamer01` (an `@` before the name is fine);
- the short form `tango:demostreamer01`;
- a link to a broadcast, `https://www.tango.me/stream/...`.

**Prefer the profile.** A broadcast link belongs to *one* broadcast and stops working when it ends. While the broadcast is
on air the program uses it only to find the streamer and adds the streamer's room, not the broadcast. A link to a broadcast
that has already ended cannot be resolved, and the program asks for a profile link or `tango:name` instead. A room is bound
to the streamer's account, so if the streamer renames themselves, the room, its folder and its Telegram topic stay the same.
Looking a streamer up takes a few seconds; up to ten Tango links are handled per request, within about 40 seconds.

## 🕹️ Using the program

### The console

The console is a full-screen Textual application. The mouse works, and so do the keys below, also with Caps Lock on and on the
Russian keyboard layout (the same physical keys).

| Key | Button | Action |
| --- | --- | --- |
| `A` | Add | Add a room. |
| `S` | Start | Switch monitoring of the selected room on (remembered across restarts). |
| `X` | Stop | Switch monitoring off. A running recording is closed properly first (asks to confirm). |
| `B` | Browser | Open the room's page (bigo.tv or tango.me) in the browser. |
| `W` | (footer: Dashboard) | Open the web dashboard. |
| `R` | Check | Check the selected room right now. |
| `Delete` | Remove | Remove the room from the list (recordings stay on disk). |
| `I` | Import | Import rooms from the folders in the recordings folder. |
| `O` | Recordings | Open the selected room's recordings folder (or the main one). |
| `U` | Backlog | Queue the accumulated recordings for Telegram. |
| `P` | (footer: Pause rec.) | Pause recording / resume it. |
| `Q`, `Ctrl+C`, `Ctrl+Q` | (footer: Quit) | Quit, after confirmation. |

Arrow keys move through the table (columns: STATUS, ROOM, ID, UPDATED; a Tango room's name starts with `T`). The bar
under the table shows the Telegram state. Stopping monitoring of one room does not affect the others; the choice is stored
in `rooms.json`.

### The web dashboard

The dashboard is a local web page with everything the console has and more. Its address is shown in the console (default
`http://127.0.0.1:8765/`). It is reachable **only from this PC**, and the page refreshes by itself every 1.5 seconds; the
tab title shows how many rooms are recording.

- **Rooms:** tiles (with a looping clip for rooms on air and a still frame or a small collage of past frames for the rest) or a
  list. Filters: All, Recording, Online, Offline, Switched off, Errors, **★ Favorites**; when you follow rooms from both
  sites, a second filter shows **All sites / Bigo / Tango** with counts. Search by name or ID (the `/` key jumps to the search box).
- **Actions:** per room Start/Stop, Check, Watch, open the broadcast page, open the folder, Remove; for everything
  **Start all**, **Stop all**, **⏸ Pause recording**, **Add room**, **Import folders**. **★ Actions** keeps only the favorites on, switches off
  the non-favorites, marks or unmarks the currently visible rooms, and switches monitoring of the visible rooms on or off.
  The `F` key (or the star in the tile's corner) toggles a favorite.
- **Room details** (click a tile, or `Enter` on a selected tile): a larger clip or picture, the buttons above, status, time on
  air or when it was last seen, broadcast title, nickname, the current part, the **latest recordings with their fate in
  Telegram**, and the frame gallery. `#open=<room id>&filter=recording&site=tango&view=list&q=text` in the address opens the
  page in a given state.
- **Watching live:** **Watch** (**Watch live** in the details panel) opens the stream that is being recorded, in the browser (video is passed through, audio is
  converted to AAC; the recording is not affected). **All broadcasts** shows every room on air at once, with sound on one tile at
  a time. If the video does not play, **Compatibility mode** re-encodes it. At most `web.max_previews` live views run at once.
- **Summary and panels:** recording, online, rooms, switched-off, free space on the disk; the **Telegram** panel (account,
  group, queue, per-file progress with an estimate, the backlog button); the **Process** panel (CPU load, memory, thread lag,
  uptime); **Events** and **Log** tabs (the log can be filtered by level and text). Banners appear for low disk space, a manual
  pause, a site that is throttling, a lost connection, and for settings that need a restart.
- **Program:** **⚙ Settings**, **Restart**, **Quit program**, the EN/RU switch and the ◐ theme switch.

The page is protected: every command needs a secret token that is given only to the page itself and changes at each start; the
`Host` and `Origin` of requests are checked, so other websites cannot drive the recorder. There is no password because nothing is
reachable from outside the PC. Double clicks are ignored while an action is in flight, dangerous actions ask for confirmation.

### The Telegram bot

With the bot configured ([setup](#-setting-up-the-control-bot)), send it:

| Command | What it does |
| --- | --- |
| `/start`, `/panel`, `/menu` | Open the **control panel**: one message with buttons that updates itself every 8 seconds. |
| `/rooms`, `/list` | List of rooms (filters: All, Recording, Online, Off, Errors; 8 per page). |
| `/add <link or ID> [name]` | Add a Bigo or Tango room (several links or numeric IDs may follow one another). |
| `/mute`, `/unmute` | Notifications off / on. |
| `/help` (anything else) | Short help. |

The panel shows recording/online/room counts, the Telegram state, free disk space, who is recording and for how long, and
errors. Its buttons: **Rooms**, **Refresh**, **Backlog**, **Notifications**, **Start all**, **Stop all**, **Pause recording**
(**Resume recording**), **Restart**, **Quit program**. A room card has **Start/Stop**, **Check**, **Thumbnail** (sent as a photo),
**Broadcast** (link), **Delete** and **Rooms**. Stopping a recording, pausing, deleting, the backlog, Stop all/Start all,
restart and quit ask for confirmation; the *yes* button is valid for 10 minutes.

Notifications to the owner: a recording started, a broadcast ended, a room or upload error (at most once per half hour per
room), low disk space and its recovery, and the program starting, stopping or restarting. Events that happen in the same
moment arrive in one message. While the program is off, the bot is silent and buttons pressed meanwhile are dropped.

### The settings window

**⚙ Settings** in the dashboard header edits a safe subset of `config.json` (see the table above, last column). It shows the
values the program would use if it started now, with the default beside each field.

- **Changes take effect after a restart.** After saving, a yellow banner offers **Restart now**.
- **What cannot be changed here:** `output_root`, `telegram.session_path`, `telegram.credentials_config_path` (file locations:
  a mistake would send recordings or the login to the wrong place), `telegram.enabled`, `telegram.chat_id`,
  `telegram.upload_limit_bytes`, `web.enabled`, `bot.enabled` (switches that could cut off delivery, the bot or the dashboard
  you are working in), `web.host`, `web.port`, `web.port_tries` (the dashboard's own address), and all secrets
  (`telegram.api_id`, `telegram.api_hash`, `bot.token`, `bot.owner_id`). The server refuses every key that is not in its
  table, and secrets are never shown or put into responses and logs. Edit those in the file.
- **Safety:** the window sends only changed values together with the file's version; the server validates types and limits
  with the same rules as the loader, refuses if `config.json` was changed elsewhere meanwhile, runs the result through the real
  loader before writing, and replaces the file atomically (the old file stays intact on any failure). Unknown keys, other
  sections and the order of keys are preserved; the file is rewritten in standard JSON formatting. No backup is made on purpose:
  the file holds secrets, and a copy would be another place for them. "Careful" options (`telegram.delete_after_upload`,
  `tango.enabled`) ask for confirmation. One log line records the changed keys with old and new values.
- Without a `config.json` the window shows the defaults, and the first save creates the file with only the changed keys.

### Interface language

`"language": "en"` (default) or `"ru"` in `config.json` (or in the settings window) sets the language of the console, the
dashboard and the bot after a restart. The dashboard also has an **EN / RU** switch: the choice is remembered in your browser
and also applies to texts the program builds for that page (statuses, events, refusals). Without a choice, the page uses the
program's language. Anything that is not translated is shown in English.

### Stopping and restarting

- Press `Q` in the console and confirm: the program shows a progress screen while ffmpeg finishes every MP4 (usually a few
  seconds, at most 45 s) and waits up to 2 minutes for uploads that are in progress; both waits run at the same time. *Stop
  waiting for uploads* (or `Q` / `Ctrl+C` again) leaves the file for the next start.
- `stop.bat` does the same from a separate window, shows what the program is waiting for, and both windows close by
  themselves. If the program does not stop in 160 seconds it is ended forcibly. A program that is still starting (for example
  waiting for the QR code) and records nothing is ended after 12 seconds.
- `restart.bat` restarts the program in the same window where it runs (or just starts it if it is not running).
- A second copy cannot be started: `start.bat` says that the program is already running.

## 💾 Disk guard and pausing

**Reserve (stage 2).** When free space on the drive with the recordings drops below `disk.min_free_gb` (20 GB), running
recordings are **closed cleanly** and new ones are not started; rooms keep being checked, and a room that is on air shows
`paused: low disk space`. Recording resumes by itself when free space is back above reserve + `disk.resume_margin_gb`
(20 + 10 = 30 GB by default); the gap keeps a disk that hovers around the limit from switching recordings on and off.
Why: ffmpeg that runs out of space in the middle of a part leaves an MP4 without an index that can never be uploaded.
The guard measures every 5 seconds in its own thread, deletes nothing and does not depend on Telegram. If delivery works and
`delete_after_upload` is on, finished parts free the space and recording returns by itself; otherwise the dashboard says to
free some space. Choose a reserve larger than what all open parts can grow by while they are being closed. `0` switches the
guard off. A bad value (a string, a negative number, a margin of 0 or less) is replaced by the default and reported; it never
switches the guard off.

**Early stage: favorites only.** Set `disk.favorites_only_free_gb` (for example `60`). While less than that is free, only
**favorite** rooms (★) are recorded; the others are closed and show `paused: favorites only`. The stage ends at the level +
margin (70 GB in the example). The stages are independent: the reserve stops everything, favorites included. The level must be
above the reserve and the reserve must be on, otherwise the stage is off and the program tells you why. The star is read at the moment of decision, so un-starring a
room closes its recording and starring wakes a waiting one. With no favorites at all the stage does not begin (it would mean
"nobody"); a note appears once and the stage starts by itself when a star appears.

**Pause recording.** `P` in the console, **⏸ Pause recording** on the dashboard, or the bot's button: running recordings are
closed, new ones do not start, rooms are still checked and uploads continue. Resuming starts the rooms that are on air one
by one (0.3 s apart). Pause is not "Stop all": it does not write `enabled: false` into `rooms.json`, so rooms you had switched
off stay off and you need not remember which to re-enable. A pause survives a restart (`data/recording_pause.json`); to keep a
forgotten pause from costing you broadcasts, the log, a banner, a console line and a bot message mention it at start. If
several reasons apply at once the status lists them, for example `paused: low disk space, manually`.

## 🚦 Statuses, throttling and health indicators

| Status (console / dashboard) | Meaning |
| --- | --- |
| `RECORDING` | On air and being recorded. |
| `closing recording` / `CLOSING` | A stop was requested; ffmpeg is finishing the MP4. |
| `ONLINE · NO HLS` | The site says the room is on air but gives no public stream (some mobile or multi-guest broadcasts at Bigo). Checked every 30 s; recording starts if a stream appears. |
| `PRIVATE` | A paid Tango "Premium" show. Not recorded. |
| `offline`, `checking…`, `BROADCAST ENDED`, `STOPPED` | Plain states. |
| `SWITCHED OFF` | Monitoring is off for the room. |
| `paused: ...` | On air but not recorded because of low disk space, "favorites only" or a manual pause. |
| `error: ...` | The check failed; see the reason. |

**Polling.** Every room is checked every 30 seconds with a random ±15 % variation, and at start the first checks are spread over
about 8 seconds, so the rooms do not hit a site in step. If a recording ends while the broadcast may still be on, the room is
checked again after 5 seconds. If recordings keep ending within a minute, each further check waits longer (30, 60, 90 ... up to
300 seconds). A failing check backs off 30, 60, then 120 seconds.

**Throttling.** An HTTP 429 or 403 from Bigo, or any answer with a `cf-mitigated: challenge` header, is treated as the site
limiting requests: the room shows `error: the site is limiting requests (HTTP 429)` and waits at least its normal error pause and
as long as `Retry-After` asks (at most 600 seconds). The dashboard counts refusals per site over the last hour and shows a
banner ("... limited requests N times in the last hour"); the log gets one line at the first refusal and then at most one per
10 minutes per site. For Tango a 403 means something else (see [Tango notes](#-tango-notes)) and is not treated this way.

**Slow parts.** When the scanner sees a finished part it works out how long it took to fill (its closing time minus the closing
time of the previous part, or the session start for the first one). A part that took longer than 110 % of its length plus
15 seconds (about 16 min 45 s for a 15-minute part) is "slow": the source gave less video than the clock ran, so there may be
gaps or a delayed source. The log gets a warning, the room gets a `⚠ N` badge (parts in the last 24 hours), and the summary
shows the total. The counter lives in memory and restarts with the program.

**Thread lag.** A separate thread sleeps for 0.1 s and measures how late it wakes up. The dashboard's **Process** panel shows the
95th percentile of the last minute and, in brackets, the worst case. Up to 50 ms is normal, 50-200 ms means the machine is
busy, more than 200 ms is an overload in which recordings may get gaps (look for `⚠` badges).

## 📡 Tango notes

- Public broadcasts are recorded **anonymously**: the program acts like an ordinary visitor of tango.me and never signs in.
- A **paid private ("Premium") show** appears as `PRIVATE` and is **not recorded**; the program does not try to get around it.
  The program tells it from other refusals by the broadcast's page title. A broadcast that Tango shows only to signed-in users
  is reported as "broadcast only for signed-in Tango users (cannot be recorded anonymously)" and is not recorded either. When
  such a broadcast ends, the room returns to normal states.
- The video servers need a short-lived **CDN token** (valid for about ten seconds). One background thread renews it every
  4.5 seconds for all running recordings (about 13 requests a minute in total, however many rooms are recorded), and a reader
  starts only with a fresh token.
- Tango's gateway can start refusing token requests for a long-lived visitor session while polling still works. Tokens are
  therefore taken by a *separate* visitor session than polling, and on an HTTP 401 or 403 the program renews the visitor
  session by itself and repeats the request once (log: "Tango: the visitor session was renewed (code 403)"). A 403 renews at most every
  30 seconds, in case the real cause is a regional block that no new session fixes.
- Tango can be switched off with `"tango": {"enabled": false}`. Its rooms stay in the list and on disk, show "Tango is off in
  config.json (tango.enabled)", and are not checked.

## 🍪 Chrome cookies (Bigo, optional)

**What this is for.** In its API answer Bigo marks some rooms `needLogin`: they are shown only to signed-in viewers. Public
rooms do not need this. If you want to record such rooms, the program can use the cookies of **your own signed-in Chrome**.

- **It is off by default:** `auth.chrome_cookies` is `false`. With it off the program never touches your browser profile and the
  console says "Chrome cookies are off (auth.chrome_cookies) · public broadcasts are recorded".
- **How to enable it:** sign in to bigo.tv in Chrome, then set `"auth": {"chrome_cookies": true}` in `config.json` (or tick
  **Bigo sign-in from Chrome** in the settings window) and restart.
- **What is read:** only cookies of the domains `bigo.tv`, `bigolive.tv` and `bigo.sg`, read from the local Chrome profile by
  the [rookie-cookies](https://pypi.org/project/rookie-cookies/) library, **into memory only**. The values are never written to a
  file or to the log (the log records only how many cookies were loaded). They are refreshed every 5 minutes, and used
  only for the program's own requests to Bigo. They are never used for Tango.
- **Chrome must be closed while they are read.** While Chrome runs it locks its cookie database. The program then logs a
  warning (it says the Cookies file is locked by Chrome), keeps recording public broadcasts, and tries again after a minute. Close
  Chrome completely, start (or wait for the retry), and you can open Chrome again afterwards.
- **Risks:** enabling it means a program reads data from your browser profile. Do it deliberately, only on a PC you control,
  and only with an account you are willing to use for this. Using a signed-in account with an automated tool may be against
  Bigo's terms (see the [Disclaimer](#️-disclaimer)). A room that needs a login and is checked without cookies cannot be
  recorded; it may appear as `ONLINE · NO HLS`.

## 📁 Where files live

Everything sits next to `main.py` unless you moved `output_root`.

| Path | Contents |
| --- | --- |
| `recordings/<Name ID>/<Name ID-YYYY.MM.DD-HH.MM.SS>/<Name ID-YYYY.MM.DD-HH.MM.SS>-part001.mp4` | Recordings. One folder per room, one subfolder per recording session (start time), numbered 15-minute parts. |
| `config.json` | Your settings and secrets (created by you; ignored by git). |
| `rooms.json` | The list of rooms (created and rewritten by the program). |
| `data/uploads.sqlite3` | The delivery journal: every finished file and what happened to it. |
| `data/telegram.session` | The Telegram login session. A secret. |
| `data/activity.json` | When each room was last on air (used for ordering). |
| `data/bot.json`, `data/recording_pause.json` | The bot's notification choice; the manual pause. |
| `data/previews/` | Clips and pictures cut for the dashboard. |
| `data/tmp/` | Thumbnails cut while a file is being sent to Telegram; leftovers are deleted at the next start. |
| `data/live.pid`, `control.request`, `exit.intent`, `shutdown.json` | Files the `.bat` scripts and the program use to talk to each other. |
| `logs/live_recorder.log` | The log (10 MB, five older copies kept), plus `logs/faulthandler.log` for native crashes. |

The log has every check, HTTP codes and safe response fields, status changes, ffmpeg output, Telegram events and full
tracebacks. Each room's thread is named `room-<room id>`. Secret tokens, cookie values and signed stream URLs are not logged.

## 🗂️ Project layout and development

```text
main.py                  process entry point: single-instance lock, log, settings, Telegram sign-in, console
start.bat stop.bat restart.bat
config.example.json  rooms.example.json  requirements.txt  constraints.txt
live_recorder/
  app.py                 Application: builds and starts/stops all parts
  backend.py state.py    the core shared by console, dashboard and bot; the state they show
  rooms.py sites.py resolver.py   rooms, sites, turning input into rooms
  core/                  paths, settings, settings window schema/editor, process helpers
  streaming/             monitor, probes (Bigo), recorder, disk guard, pause, Chrome cookies
  streaming/tango/       Tango: API client, probe, resolver, stream, CDN tokens
  delivery/              scanner, journal, uploader, Telegram userbot, topics, cleaner
  tui/  web/  bot/       the three front ends (web/static holds the page: no build step, no external libraries)
  i18n/                  translations (ru_*.py) and the completeness check
tests/                   automated tests and their harness
```

Everything the program needs to know about a place is in `core/paths.py`; every setting is in `core/settings.py`. The detailed
"what to change where" table, the module map and notes on the Tango protocol and the delivery pipeline are in
[docs/development.md](docs/development.md).

## 🧪 Tests

```bat
.venv\Scripts\python.exe tests\run_all.py
```

The full run takes about ten minutes. It runs every suite in turn (`tests\run_all.py uploads web` runs only suites whose file name
contains a given word). The tests build a copy of the package in a sandbox under `%TEMP%\live_tests` and work there: your
recordings, `rooms.json`, `config.json` and a running program are not touched, and Telegram, Bigo and Tango are replaced by
fakes (the fake Tango server serves real HLS made by ffmpeg). Every suite wipes its own sandbox when it starts, so two runs at
the same time would disturb each other; give each run its own folder with the `LIVE_TEST_SANDBOX` environment variable
(`set LIVE_TEST_SANDBOX=%TEMP%\live_tests_2`).

Continuous integration (GitHub Actions, `.github/workflows/ci.yml`) runs the suites on Windows with Python 3.12, 3.13 and 3.14
against the pinned versions in `constraints.txt`, and builds the wheel.

**Translations.** All texts in the code are written in English through `tr("...")`; Russian lives in `live_recorder/i18n/ru_*.py`
(dictionaries `TEXTS` of "English text: Russian text"), and the dashboard has its own dictionary in
`live_recorder/web/static/js/i18n-ru.js`. Check completeness with:

```bat
.venv\Scripts\python.exe -m live_recorder.i18n
```

It reports texts without a translation, translations nobody uses, `{placeholders}` that differ between languages, and Cyrillic
letters left outside the catalogs. To add a string: write it with `tr("...")` (or `t("...")` / `data-i` on the page) and add it to
the matching `ru_*.py`. To add a language, add its code to `LANGUAGES` in `live_recorder/i18n/__init__.py` and create
`<code>_*.py` catalogs next to the Russian ones.

## 🩺 Troubleshooting

**`start.bat` says Python 3.12, 3.13 or 3.14 was not found.** Install one of them and make sure `py` or `python` works in a new terminal. The launcher tries `py -3.14`, `py -3.13` and `py -3.12`, then `python`; it needs them only to create `.venv` on the first start.

**"Live Recorder is already running".** Only one copy can run. Use `stop.bat` (it ends the running one), or look for the other
window. If a crash left a stale `data\live.pid`, the program recognises that the process is gone and starts anyway.

**"The dashboard is not running: the ports are busy".** All of `web.port` ... `web.port + web.port_tries - 1` are taken. Free the
port or change `web.port`. Recording is not affected.

**A page says "out of date" after a restart.** The secret token changes at every start; the page reloads itself.

**ffmpeg not found.** ffmpeg comes with the `imageio-ffmpeg` package. Delete `.venv\.live-tui-v1` and run `start.bat` to reinstall
the dependencies. Antivirus software that quarantines `ffmpeg-win-x86_64-v7.1.exe` inside `.venv` also causes this.

**Nothing is uploaded.** Look at the Telegram bar in the console or the Telegram panel on the dashboard. "Not configured" or "upload is off"
means a missing or invalid `telegram` section (the reason is in the log at start, as "Settings: ..."); "not signed in" means the
QR sign-in was skipped, restart and scan it; "no connection" is retried automatically. Files shorter than `min_duration_seconds` or
smaller than `min_file_mb` are skipped on purpose.

**"No backlogged or failed recordings" / "nothing to upload".** Only files recorded after delivery was switched on are sent
automatically; old ones appear as backlog. If the backlog is empty, every complete file is already handled.

**Telegram topic problems.** "Telegram topic unavailable" means the topic cannot be found or created: the account is not an
administrator with the right to manage topics, topics are switched off in the group, or `auto_create_topics` is false and no topic has the
expected title. "Telegram topic deleted or closed" means someone removed or closed it. In both cases the room's files wait,
no attempts are spent, and uploading continues when the cause is fixed.

**FloodWait.** Telegram asked the account to slow down. The uploader waits as long as Telegram says and goes on; if the final
request was involved, the file is checked against the topic before anything is resent.

**Chrome cookies are locked.** See [Chrome cookies](#-chrome-cookies-bigo-optional): close Chrome completely. The program retries
after a minute and keeps recording public broadcasts in the meantime.

**A room shows `ONLINE · NO HLS`.** The site reports a broadcast but gives no public stream (Bigo: some mobile or multi-guest
broadcasts; Tango: not public). It is checked again every 30 seconds.

**A Tango room shows `PRIVATE` or "only for signed-in users".** The broadcast is paid or requires a Tango account. It is not
recorded and the program does not try to get around it.

**`error: the site is limiting requests (HTTP 429)`.** The site is throttling. The room waits and retries; having fewer rooms or
turning off previews you do not need helps.

**A tango.me/stream/... link cannot be added.** That broadcast has ended. Use the profile link or `tango:name`.

**The disk guard stopped recording at 20 GB.** That is the default reserve. Free space, lower `disk.min_free_gb`, or set it to `0`
to switch the guard off.

**A file has no moov / "cut off".** The recording was interrupted (for example the disk filled up or the process was killed).
Such a part is never uploaded; it stays on disk.

**Recording fails for a room with a very long name.** Windows limits a path to 259 characters unless long paths are enabled (registry value `LongPathsEnabled = 1`). The default recordings folder lies inside the program's folder, which makes the paths longer than a short folder would. If a room name is very long, enable long paths in Windows or point `output_root` in `config.json` at a short folder such as `D:\rec`.

## ⚠️ Disclaimer

> [!IMPORTANT]
> **Please read this carefully.**

- **Public broadcasts only.** The program is meant for free live broadcasts that are open to the public. It does not
  give access to paid or private shows, does not remove DRM, and does not use anyone else's account
  or credentials. A paid or access-restricted broadcast is recognised and **not recorded** (for example,
  when Tango answers an anonymous visitor with "unauthorized", the room shows `PRIVATE` for a paid show or "only for signed-in
  Tango users" otherwise, and nothing is recorded). The only credentials the program can read are the
  cookies of your own Chrome profile, and only when you switch that on yourself.
- **How Bigo streams are read.** The Bigo website may ask visitors to sign in even for a free public broadcast. By default the
  program requests such streams as an anonymous visitor, without an account. Bigo also protects its web video stream: part of the
  data is encrypted. It is decoded by the Bigo plugin of the third-party library
  [streamlink](https://github.com/streamlink/streamlink), which this program depends on; this repository contains no decryption
  code of its own. This may be against Bigo's terms of service or the law of your country: check before you use it.
- **You are responsible.** You alone are responsible for complying with the terms of service of the sites involved
  (Bigo, Tango and Telegram), with copyright, with the performers' rights to their image, with their privacy, and with the
  laws of your country. **Do not publish or distribute recordings without permission** of the people in them and the rights
  holders.
- **Unofficial interfaces.** Bigo and Tango have no documented public API for this. The program relies on undocumented
  behaviour that can change or break at any moment, without notice.
- **Telegram userbot.** Signing in to a regular Telegram account through a client library (Telethon) and posting automatically
  can violate Telegram's rules and may get the account limited or banned. If you use delivery, use a separate account and keep
  the volume small.
- **No warranty.** The software is provided "as is", without warranty of any kind, and the authors are not liable for any
  damage or loss, including lost recordings, banned accounts or legal claims (see the licence for the exact terms).
- **No affiliation.** This is an independent project. It is not affiliated with, endorsed by or sponsored by Bigo, Tango or
  Telegram. All names and trademarks belong to their owners.

## 🙏 Dependencies and acknowledgements

Live Recorder stands on these projects (licences as declared by the installed packages):

| Project | Used for | Licence |
| --- | --- | --- |
| [streamlink](https://github.com/streamlink/streamlink) | Reading HLS streams and the Bigo plugin | BSD-2-Clause |
| [Telethon](https://github.com/LonamiWebs/Telethon) | Telegram userbot (uploads, topics) | MIT |
| [Textual](https://github.com/Textualize/textual) | The console | MIT |
| [imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg) | Bundles an ffmpeg executable (packaging: BSD-2-Clause). The bundled Windows build is a GPL-enabled FFmpeg build; FFmpeg has its own licence, see [ffmpeg.org/legal.html](https://ffmpeg.org/legal.html) | BSD-2-Clause |
| [rookie-cookies](https://pypi.org/project/rookie-cookies/) | Reading Chrome cookies (optional feature) | MIT |
| [qrcode](https://github.com/lincolnloop/python-qrcode) | The sign-in QR code in the console | BSD |
| [cryptg](https://github.com/cher-nov/cryptg) | Faster Telegram encryption (optional speed-up for Telethon) | CC0 (public domain) |

`requirements.txt` has the allowed version ranges and `constraints.txt` the exact versions the tests run against (their
dependencies, for example `requests` and `rich`, come with them under their own licences). Thanks to the authors of all these
projects.

## 📄 License

Live Recorder is free software, licensed under the **GNU General Public License v3.0 or later** (`GPL-3.0-or-later`).
See [LICENSE](LICENSE) for the full text. Release notes are in [CHANGELOG.md](CHANGELOG.md).

## 💬 Support

Feel free to [fork this repository](https://github.com/soroka01/Live_recorder/fork) and adapt it. If it helped you, leave a [Star](https://github.com/soroka01/Live_recorder) so I can see it was useful.

---

with love ❤️
