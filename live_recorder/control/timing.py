"""The waits and limits of the exit protocol, in one place that its objects keep and read when they need them."""
from __future__ import annotations

from dataclasses import dataclass

from ..core.exit_protocol import SHUTDOWN_TIMEOUT, UPLOAD_SHUTDOWN_WAIT_SECONDS


@dataclass(frozen=True)
class ControlTiming:
    # The program closes its recordings and waits for running uploads at the same time, so the longer of the two limits
    # counts, plus the time to disconnect and a margin. Past it the process is killed.
    graceful_timeout: float = float(max(SHUTDOWN_TIMEOUT, UPLOAD_SHUTDOWN_WAIT_SECONDS) + 40)
    # A program that has not reached its dashboard yet (an unscanned QR code, no network) holds no recordings and does not
    # read requests: after this long it is simply ended.
    starting_grace: float = 12.0
    replace_attempts: int = 6
    replace_pause: float = 0.05
    new_instance_wait: float = 45.0
    report_every: float = 5.0
    report_change_every: float = 2.0
    taskkill_timeout: float = 15.0  # `taskkill` that does not return by itself is ended: stop.bat must not wait for ever for it
    gone_after_kill: float = 10.0  # how long a killed process is given to disappear
    poll_seconds: float = 0.25  # how often the commands look at the process and at the status file
