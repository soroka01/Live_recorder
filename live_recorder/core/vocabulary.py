"""The words that several parts of the program share: the kinds of a room and the states of the upload panel.

The kinds are what `classify` (live_recorder/state.py) says about a room; they reach the site, the bot and the console. The upload
states are what `UploadView.state` holds. The VALUES are part of the JSON of the site and of the bot's screens: they do
not change. (The status words of a room are `STATUS_*` in streaming/monitor.py, which owns them: English templates, shown in
the language of whoever looks.)
"""
from __future__ import annotations

# --- the kind of a room -------------------------------------------------------------------------------------
KIND_RECORDING = "recording"
KIND_CLOSING = "closing"
KIND_NO_STREAM = "nostream"  # on air, but BIGO gives no public stream
KIND_CHECKING = "checking"
KIND_OFFLINE = "offline"
KIND_FINISHED = "finished"
KIND_ERROR = "error"
KIND_STOPPED = "stopped"
KIND_OFF = "off"  # switched off by hand (a room that is still being recorded keeps its recording kind)
KIND_HELD = "held"  # on air, but recording is held back (the disk is low, or the user paused): not recorded, not an error

# --- the kind of an event of the feed (the colour the page gives it) ------------------------------------------
EVENT_ERROR = "error"
EVENT_RECORDING = "recording"
EVENT_SENT = "sent"
EVENT_INFO = "info"

KINDS_RECORDED = (KIND_RECORDING, KIND_CLOSING)  # a room being recorded
KINDS_ONLINE = (KIND_RECORDING, KIND_CLOSING, KIND_NO_STREAM)  # on air

# --- the state of the upload panel --------------------------------------------------------------------------
STATE_DISABLED = "disabled"
STATE_NOT_CONFIGURED = "not_configured"
STATE_STARTING = "starting"
STATE_READY = "ready"
STATE_OFFLINE = "offline"
STATE_UNAUTHORIZED = "unauthorized"
STATE_ERROR = "error"
STATE_STOPPED = "stopped"
