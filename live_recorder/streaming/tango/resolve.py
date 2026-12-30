"""Turning what a user typed into a Tango streamer: a profile name (tango.me/name, tango:name), a link to one broadcast
(tango.me/stream/<id>) or an account id, into the account, the name for the folder and the handle for the link.

Stream link: the web page of the broadcast (not a viewer join) names the streamer (`og:title`: "Name (@handle) is Live on
Tango"), the handle gives the account through alias/convert; when the page does not help, `watch` (a brief viewer join, once)
names the account. Both failing means the broadcast is over: a link to an ended broadcast cannot be resolved.

Time: every call has the short `TangoTiming.resolve_timeout` and the caller's `deadline`, which TangoApi checks before every HTTP
request (see api.py)."""
from __future__ import annotations

import html
import re

from ...i18n import mark, tr
from ...i18n.reasons import reason_of
from ...resolver import ResolvedRoom, ResolveError, ResolveTimeout
from ...rooms import Candidate
from ...sites import SITE_TANGO, TANGO_NAME_LIMIT, TANGO_PREFIX, clean_display_name, looks_like_tango_id
from .api import TangoApi, TangoBudgetError, TangoError, TangoProfile

ENDED_STREAM = mark(  # (a template: shown with `tr(ENDED_STREAM)`)
    "The broadcast at this link has already ended, and the streamer could not be determined. "
    "Paste a profile link (tango.me/name) or tango:name instead"
)
DEFAULT_NAME = "tango"
_OG_TITLE_RES = (
    re.compile(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']*)["\']', re.IGNORECASE),
    re.compile(r'<meta[^>]+content=["\']([^"\']*)["\'][^>]+property=["\']og:title["\']', re.IGNORECASE),
)
_LIVE_TITLE_RE = re.compile(r"^(?P<name>.*?)\s*\(@(?P<handle>[^)\s]+)\)\s+is Live on Tango", re.IGNORECASE | re.DOTALL)


_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_PREMIUM_RE = re.compile(r"\bPremium\b", re.IGNORECASE)


def page_is_premium(page_html: str) -> bool:
    """Is the page of a broadcast the page of a paid show? Such a page is titled "Name (@handle) - Premium Live on Tango" (also
    "Premium Hot Live") instead of "... is Live on Tango": the whole word Premium in the og:title (or, without one, the <title>).
    Only the title is read, and when it names the streamer ("(@handle)") only the part after that, so that a streamer whose own
    name is "Premium" does not make a public show look paid."""
    titles = [match.group(1) for pattern in _OG_TITLE_RES if (match := pattern.search(page_html))]
    if not titles:
        titles = [match.group(1) for match in [_TITLE_TAG_RE.search(page_html)] if match]
    for raw in titles:
        title = html.unescape(raw).strip()
        tail = title.rsplit(")", 1)[-1] if "(@" in title else title
        if _PREMIUM_RE.search(tail):
            return True
    return False


def page_handle(page_html: str) -> str:
    """The streamer's handle from the page of a LIVE broadcast ("" for the generic page of an ended or unknown one)."""
    for pattern in _OG_TITLE_RES:
        match = pattern.search(page_html)
        if match:
            found = _LIVE_TITLE_RE.match(html.unescape(match.group(1)).strip())
            if found:
                return found.group("handle")
    return ""


class TangoResolver:
    """The `SiteResolver` of Tango (resolver.py). Network I/O: never call it on the UI loop thread or under a lock."""

    def __init__(self, api: TangoApi) -> None:
        self.api = api

    def resolve(self, candidate: Candidate, deadline: float | None = None) -> ResolvedRoom:
        try:
            return self._resolve(candidate, deadline)
        except TangoBudgetError as exc:
            raise ResolveTimeout(reason_of(exc)) from exc
        except TangoError as exc:
            raise ResolveError(reason_of(exc)) from exc

    def release_thread(self) -> None:
        """The calling thread is done with lookups: free the HTTP session it made."""
        self.api.release_thread_session()

    # ---- by kind ----------------------------------------------------------------------------------------------------------
    def _resolve(self, candidate: Candidate, deadline: float | None) -> ResolvedRoom:
        if candidate.site != SITE_TANGO:
            raise ResolveError(tr("This is not Tango: {text}", text=candidate.text))
        typed_handle = ""
        found_handle = ""
        if candidate.kind == "account":
            account, profile = candidate.value, self._profile(candidate.value, deadline, required=True)
        elif candidate.kind == "handle":
            account, typed_handle, profile = self._by_handle(candidate.value, deadline)
        elif candidate.kind == "stream":
            account, found_handle, profile = self._by_stream(candidate.value, deadline)
        else:
            raise ResolveError(tr("Could not parse the Tango input: {text}", text=candidate.text))
        if profile is None:
            profile = self._profile(account, deadline, required=False)
        # The handle: the one the user typed (it resolved), else the first alias of the profile, else the one on the stream page.
        handle = typed_handle or (profile.handle if profile else "") or found_handle
        name = clean_display_name(profile.first_name, TANGO_NAME_LIMIT) if profile else ""
        return ResolvedRoom(TANGO_PREFIX + account, name or clean_display_name(handle, TANGO_NAME_LIMIT) or DEFAULT_NAME, handle, SITE_TANGO)

    def _by_handle(self, handle: str, deadline: float | None) -> tuple[str, str, TangoProfile | None]:
        """(account, the handle that resolved, the profile if it was fetched on the way)."""
        resolved = handle
        account = self._account_of(handle, deadline)
        if account is None and handle != handle.lower():  # whether the service tells the cases apart is not known
            account = self._account_of(handle.lower(), deadline)
            resolved = handle.lower()
        if account is not None:
            return account, resolved, None
        if looks_like_tango_id(handle):  # `tango:<account id>` has the shape of a name: it may be an account after all
            profile = self._profile(handle, deadline, required=False)
            if profile is not None:
                return handle, "", profile
        raise ResolveError(tr("There is no such name on Tango: “{handle}”", handle=handle))

    def _by_stream(self, stream_id: str, deadline: float | None) -> tuple[str, str, TangoProfile | None]:
        """(account, the handle of the stream page, None). The streamer of an ended broadcast cannot be found."""
        trouble: TangoError | None = None
        handle = ""
        try:
            page = self.api.stream_page(stream_id, timeout=self.api.timing.resolve_timeout, deadline=deadline)
            handle = page_handle(page) if page else ""
            account = self._account_of(handle, deadline) if handle else None
            if account is not None:
                return account, handle, None
        except TangoBudgetError:
            raise
        except TangoError as exc:
            trouble = exc if exc.transient else None
        try:
            watched = self.api.watch(stream_id, timeout=self.api.timing.resolve_timeout, deadline=deadline)
            if watched.ok and looks_like_tango_id(watched.account_id):
                return watched.account_id, handle, None
        except TangoBudgetError:
            raise
        except TangoError as exc:
            if exc.transient:
                trouble = trouble or exc
        if trouble is not None:
            raise trouble  # Tango could not be asked: do not tell the user the broadcast is over
        raise ResolveError(tr(ENDED_STREAM))

    # ---- single calls -----------------------------------------------------------------------------------------------------
    def _account_of(self, handle: str, deadline: float | None) -> str | None:
        account = self.api.alias_to_account(handle, timeout=self.api.timing.resolve_timeout, deadline=deadline)
        if account is not None and not looks_like_tango_id(account):
            raise ResolveError(tr("Tango returned an unusual streamer identifier, it cannot be added"))
        return account

    def _profile(self, account: str, deadline: float | None, *, required: bool) -> TangoProfile | None:
        """The profile; None when Tango has none (an error for an account the user typed) or could not be asked (the room is added
        with what is known: the first check of the streamer refreshes it)."""
        try:
            profile = self.api.profile(account, timeout=self.api.timing.resolve_timeout, deadline=deadline)
        except TangoBudgetError:
            raise
        except TangoError:
            if required:
                raise
            return None
        if profile is None and required:
            raise ResolveError(tr("There is no streamer with this identifier on Tango"))
        return profile
