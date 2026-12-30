"""The message of an exception that was raised with a text from `tr()`, kept as that text (not as the words of one language)."""
from __future__ import annotations

from ..i18n import Msg


def message_of(error: BaseException) -> str:
    """What the exception says: the `Msg` it was raised with, so that it can be shown again in another language
    (`localize`, `process_text`), else its plain text."""
    first = error.args[0] if error.args else ""
    return first if isinstance(first, Msg) else str(error)
