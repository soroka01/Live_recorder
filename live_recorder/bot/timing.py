"""The bot's pauses and windows in one place; the bot keeps them as `bot.timing` and reads them when it needs them."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BotTiming:
    poll_seconds: int = 25  # the long poll for updates
    refresh_seconds: float = 8.0  # how often the open panel is redrawn
    notify_tick_seconds: float = 2.0  # how often the background loop looks at the events
    notify_throttle_seconds: float = 1800.0  # the same room's errors are announced at most this often
    confirm_valid_minutes: int = 10  # a "yes" button older than this is refused: it may be a stale message
    max_notify_lines: int = 12  # lines in one notification message
    conflict_wait_seconds: float = 30.0  # another program reads the same bot (409): wait this long before asking again
    retry_delay_seconds: float = 3.0  # the pause after a failed poll; it doubles on every failure in a row...
    retry_cap_seconds: float = 60.0  # ...up to this
