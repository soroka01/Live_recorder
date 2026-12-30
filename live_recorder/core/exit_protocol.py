"""The limits of the exit protocol that the exit code (dashboard, main.py) and the control package (stop.bat) share.

They are protocol constants, not settings: stop.bat's own wait is derived from them, so changing one changes the other.
"""
from __future__ import annotations

# The longest the exit waits for the recordings to close. Usually seconds: ffmpeg finishes the MP4 while the
# streamlink reader is closed separately, in the background.
SHUTDOWN_TIMEOUT = 45
# How long the exit gives the Telegram uploads that are already running. The clock starts with the exit, in parallel
# with closing the recordings: the whole exit takes the longer of the two, not the sum.
UPLOAD_SHUTDOWN_WAIT_SECONDS = 120
