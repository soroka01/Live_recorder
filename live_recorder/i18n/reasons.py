"""Why a failure happened, as the text that goes into a status or a notice."""
from __future__ import annotations

from . import Msg


def reason_of(exc: BaseException, limit: int | None = None) -> str:
    """The reason an exception stands for. An exception made with a ``tr()`` text (``TangoError(tr("Tango did not answer"))``) hands that
    ``Msg`` on, so that the status or the notice it goes into is translated as a whole; any other exception is its plain text.
    `limit` cuts a plain text (and a ``Msg`` that is longer than that: it is then plain too) to this many characters."""
    if len(exc.args) == 1 and isinstance(exc.args[0], Msg) and (limit is None or len(exc.args[0]) <= limit):
        return exc.args[0]
    text = str(exc)
    return text if limit is None else text[:limit]
