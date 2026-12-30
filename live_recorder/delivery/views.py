"""What the dashboard sees of the delivery: cheap, immutable snapshots."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Transfer:
    name: str
    sent: int
    total: int
    stage: str
    speed: float  # bytes per second

    @property
    def fraction(self) -> float:
        return min(1.0, self.sent / self.total) if self.total else 0.0


@dataclass(frozen=True)
class UploadView:
    state: str  # disabled | not_configured | starting | ready | offline | unauthorized | error | stopped
    note: str = ""
    account: str = ""
    premium: bool = False
    group: str = ""
    pending: int = 0
    uploading: int = 0
    uncertain: int = 0
    failed: int = 0
    backlog: int = 0
    uploaded: int = 0
    cut_off: int = 0
    delete_mode: bool = False  # recordings are removed from the disk after delivery
    deleted: int = 0
    transfers: tuple[Transfer, ...] = ()


@dataclass(frozen=True)
class BacklogSummary:
    backlog_paths: tuple[str, ...]
    backlog_bytes: int
    failed_paths: tuple[str, ...]
    failed_bytes: int
