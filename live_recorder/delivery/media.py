"""Media facts and a thumbnail through the bundled ffmpeg (this project has no ffprobe)."""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..core.logging_setup import LOG
from ..core.process import NO_WINDOW, ffmpeg_exe
from ..i18n import tr

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VIDEO_RE = re.compile(r"Stream #\d+:\d+.*?Video:.*?,\s*(\d{2,5})x(\d{2,5})")
# What ffmpeg says when something else holds the file for a moment (an antivirus scan, a sync tool) -- it is not damaged.
_BUSY_MARKERS = ("permission denied", "being used by another process", "device or resource busy")


class MediaError(RuntimeError):
    """The file is not a playable video (for example an MP4 whose recording was cut off)."""


class MediaBusy(RuntimeError):
    """ffmpeg did not manage to look at the file (a loaded disk, or something holds the file for a moment): the file is not at fault, ask again later."""


@dataclass(frozen=True)
class MediaTiming:
    probe_timeout_seconds: float = 60.0
    thumbnail_timeout_seconds: float = 60.0


@dataclass(frozen=True)
class MediaInfo:
    duration: float
    width: int
    height: int


class MediaInspector:
    """What the delivery asks about a recording: its facts, whether it is complete, a picture from it.

    It holds no state; the delivery gets one (a test hands in another) instead of calling ffmpeg functions itself.
    `timing` is read whenever ffmpeg is run, so a test can replace it.
    """

    timing = MediaTiming()

    def probe(self, path: Path) -> MediaInfo:
        command = [ffmpeg_exe(), "-hide_banner", "-i", str(path)]
        try:
            completed = subprocess.run(
                command, capture_output=True, timeout=self.timing.probe_timeout_seconds, check=False, creationflags=NO_WINDOW
            )
        except subprocess.TimeoutExpired as exc:
            raise MediaBusy(tr("ffmpeg did not manage to check the file within {seconds} s", seconds=int(self.timing.probe_timeout_seconds))) from exc
        # Any other failure to run ffmpeg (a broken installation) is not the file's fault either: it is not hidden behind
        # MediaError, so the delivery counts a failed attempt and the owner sees the real reason.
        text = completed.stderr.decode("utf-8", errors="replace")
        duration = _DURATION_RE.search(text)
        video = _VIDEO_RE.search(text)
        if duration is None or video is None:
            if any(marker in text.lower() for marker in _BUSY_MARKERS):
                raise MediaBusy(tr("the file is held by another program"))
            reason = next((line.strip() for line in reversed(text.splitlines()) if line.strip()), "")
            raise MediaError(reason[:200] or tr("no video data"))
        hours, minutes, seconds = duration.groups()
        total = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        return MediaInfo(total, int(video.group(1)), int(video.group(2)))

    def is_finalized(self, path: Path) -> bool:
        """True when the file is a complete MP4: top-level boxes include `moov` and end exactly at the end of the file.

        ffmpeg writes `moov` only when it closes a part; while a part is open there is no `moov` (and `mdat` is not
        sized yet), whatever the file's modification time says.
        """
        try:
            size = path.stat().st_size
            with path.open("rb") as stream:
                offset = 0
                seen_moov = False
                while offset < size:
                    stream.seek(offset)
                    header = stream.read(16)
                    if len(header) < 8:
                        return False
                    length = int.from_bytes(header[:4], "big")
                    kind = header[4:8]
                    if length == 1:
                        if len(header) < 16:
                            return False
                        length = int.from_bytes(header[8:16], "big")
                    elif length == 0:
                        return False  # "extends to the end of the file": a box that is still being written
                    if length < 8 or offset + length > size:
                        return False
                    seen_moov = seen_moov or kind == b"moov"
                    offset += length
                return seen_moov and offset == size
        except OSError:
            return False

    def thumbnail(self, path: Path, destination: Path, at_seconds: float = 1.0) -> Path | None:
        command = [
            ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{max(0.0, at_seconds):.1f}", "-i", str(path),
            "-frames:v", "1", "-vf", "scale='min(320,iw)':-2", str(destination),
        ]
        try:
            completed = subprocess.run(
                command, capture_output=True, timeout=self.timing.thumbnail_timeout_seconds, check=False, creationflags=NO_WINDOW
            )
        except (OSError, subprocess.SubprocessError):
            LOG.debug("The thumbnail was not made for %s", path, exc_info=True)
            return None
        if completed.returncode != 0 or not destination.is_file() or destination.stat().st_size == 0:
            destination.unlink(missing_ok=True)
            return None
        return destination
