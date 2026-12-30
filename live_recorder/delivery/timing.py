"""The pauses and limits of the uploader. The service keeps one as `service.timing` and reads it whenever it needs a value,
so a test (or a future setting) can replace it with `dataclasses.replace` after the service has been built."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class UploadTiming:
    scan_interval_seconds: float = 15.0
    # A part that is not a complete MP4 and has not changed for this long, with no recorder writing there, is cut off for good.
    invalid_after_seconds: float = 10 * 60
    # Parts recorded in the hour before the very first start of this feature still count as fresh, not backlog.
    fresh_margin_seconds: float = 3600
    ready_wait_seconds: float = 5.0
    offline_delay_seconds: float = 30.0
    topic_retry_seconds: float = 300.0  # no topic / no rights: the room's files wait, no attempts are spent
    task_restart_seconds: float = 5.0
    clean_start_delay_seconds: float = 3.0
    clean_batch: int = 100
    clean_interval_seconds: float = 60.0
    clean_retry_seconds: float = 600.0  # a file that could not be deleted (opened elsewhere) is tried again after this long
    clean_next_batch_seconds: float = 1.0  # a full batch was handled: the next one is looked at after this short pause
    pump_interval_seconds: float = 1.0  # how often the journal is asked for files that are waiting to be sent
    publish_interval_seconds: float = 1.0
    reconcile_interval_seconds: float = 300.0
    probe_retry_seconds: float = 60.0  # a file ffmpeg had no time to look at is looked at again after this long
    probe_busy_limit: int = 5  # ...but only so many times in a row: then it counts as a failed attempt
    retry_backoff_base_seconds: float = 5.0  # after a failed attempt: 5 s, 10 s, 20 s ... up to the cap
    retry_backoff_cap_seconds: float = 300.0
    throttle_seconds: float = 300.0  # the same complaint is shown at most this often
    title_sync_ready_seconds: float = 30.0  # the Telegram connection is waited for in turns of this length before the topic titles are synced
    title_sync_attempts: int = 3  # the topic titles are synced once per start; a failed list of the topics is tried again this many times
    title_sync_retry_seconds: float = 60.0
    title_sync_poll_seconds: float = 1.0  # between two looks at the Telegram connection while the titles wait for it
    title_rename_pause_seconds: float = 1.0  # between two renames of topics (they are rare: once per room, at the first start after the change)
    journal_write_tries: int = 3  # a write that records an outcome (a delivery) is tried this many times before it is given up
    shutdown_poll_seconds: float = 0.25  # the exit looks this often whether the running transfers are done (within the wait it was given)
    shutdown_settle_seconds: float = 10.0  # ...and gives a deletion that has already started this long to finish before the journal closes
    shutdown_settle_poll_seconds: float = 0.05
    # A part is "slow" when it took longer to fill than `slow_part_ratio` of its length plus `slow_part_slack_seconds` (the start of
    # a session: the stream opens, ffmpeg starts). Such parts are counted over the last `slow_part_window_seconds`.
    slow_part_ratio: float = 1.10
    slow_part_slack_seconds: float = 15.0
    slow_part_window_seconds: float = 24 * 3600
