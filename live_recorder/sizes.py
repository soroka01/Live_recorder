"""The size of a file or a part as the console and the bot say it (one formula for both: neither front end imports the other)."""
from __future__ import annotations

from .i18n import tr


def size_text(size: int | float) -> str:
    """"1.5 GB" from a gigabyte up, else whole megabytes ("250 MB"), in the language of the text being built."""
    return f"{size / 1e9:.1f} {tr('GB')}" if size >= 1e9 else f"{size / 1e6:.0f} {tr('MB')}"
