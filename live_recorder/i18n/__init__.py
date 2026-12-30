"""The language of everything the program says: the console, the web page, the Telegram bot.

English is the language of the code: every text is written in English where it is used, through ``tr()``. Another language
is a catalog next to this file: ``ru_*.py`` modules, each with a dict ``TEXTS = {English text: translation}`` (split by
area so that several people can add texts without touching the same file). A text without a translation is shown in
English, so a missing line never breaks anything; ``python -m live_recorder.i18n`` lists what is missing.

    tr("Added: {name}", name=room.folder_name)

The text is a template for ``str.format`` (only when parameters are given) and is looked up in the catalog as it is
written; the translation has to use the same ``{names}``. The language of the program is the ``language`` key of
config.json (``en`` or ``ru``). The web page can show another one: its requests carry the language of the viewer
(``set_request_language``), and the texts built while answering are in that language.

What is kept and shown later (the status of a room, the events of the feed) is kept as the ``Msg`` that ``tr()`` returned,
not as its text: it renders again in any language (``localize``) and is compared by its template (``status_key``), never by
the words of one language. A constant that holds a template (``STATUS_RECORDING``) is written ``mark("RECORDING")``, so that
the coverage check sees it, and shown with ``tr(STATUS_RECORDING)``.
"""
from __future__ import annotations

import contextlib
import importlib
import json
import pkgutil
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from pathlib import Path
from typing import Any

LANGUAGES = ("en", "ru")
DEFAULT_LANGUAGE = "en"
LANGUAGE_NAMES = {"en": "English", "ru": "Русский"}  # i18n: keep

_process_language = DEFAULT_LANGUAGE
_request_language: ContextVar[str | None] = ContextVar("request_language", default=None)
_catalogs: dict[str, dict[str, str]] = {}


def normalize_language(value: object) -> str | None:
    """"ru", " RU ", "ru-RU" -> "ru"; anything that is not a supported language -> None."""
    if not isinstance(value, str):
        return None
    code = value.strip().lower().replace("_", "-").split("-")[0]
    return code if code in LANGUAGES else None


def set_language(value: object) -> str:
    """The language of the whole program (config.json `language`); an unknown value leaves English."""
    global _process_language
    _process_language = normalize_language(value) or DEFAULT_LANGUAGE
    return _process_language


def default_language() -> str:
    """The language of the program (config.json), whatever a web request asks for."""
    return _process_language


def language() -> str:
    """The language of the text being built now: the viewer's inside a web request, the program's elsewhere."""
    return _request_language.get() or _process_language


@contextlib.contextmanager
def use_language(value: object) -> Iterator[str]:
    """Texts built inside the block are in this language (an unsupported one, or None, changes nothing)."""
    code = normalize_language(value)
    token = _request_language.set(code) if code else None
    try:
        yield language()
    finally:
        if token is not None:
            _request_language.reset(token)


def set_request_language(value: object) -> None:
    """For a web request: the rest of the current thread builds its texts in this language (see use_language); a value that
    is no language puts the program's own back. A server thread serves many requests: set it at the start of each one and
    clear it (``set_request_language(None)``) when the answer is sent."""
    _request_language.set(normalize_language(value))


def catalog(code: str) -> Mapping[str, str]:
    """{English text: translation} of a language, merged from every ``<code>_*.py`` module of this package."""
    if code == DEFAULT_LANGUAGE:
        return {}
    cached = _catalogs.get(code)
    if cached is None:
        cached = {}
        for module in pkgutil.iter_modules(__path__):
            if module.name.startswith(code + "_"):
                cached.update(importlib.import_module(f"{__name__}.{module.name}").TEXTS)
        _catalogs[code] = cached
    return cached


def _render(template: str, params: Mapping[str, Any], code: str) -> str:
    text = catalog(code).get(template, template)
    if not params:
        return text
    localized = {name: localize(value, code) if isinstance(value, Msg) else value for name, value in params.items()}
    try:
        return text.format(**localized)
    except (KeyError, IndexError, ValueError):  # a translation with a wrong {name} must not take the screen down
        try:
            return template.format(**localized)
        except (KeyError, IndexError, ValueError):
            return template


class Msg(str):
    """A text from ``tr()``. It is the string in the current language and remembers the template and the parameters, so a
    place that keeps it (the status of a room, the event feed) can show it again in another language (``localize``).
    Parameters that are ``Msg`` themselves are shown in the language of the whole."""

    template: str
    params: dict[str, Any]

    def __new__(cls, template: str, params: Mapping[str, Any], code: str | None = None) -> Msg:
        self = super().__new__(cls, _render(template, params, code or language()))
        self.template = template
        # An exception is kept as its text: the traceback it carries would stay alive as long as the kept message does.
        self.params = {name: str(value) if isinstance(value, BaseException) else value for name, value in params.items()}
        return self

    def render(self, code: str) -> str:
        return _render(self.template, self.params, code)

    def __reduce__(self) -> tuple[Any, ...]:  # a copy or a pickle is the plain text (the class cannot be rebuilt by __new__)
        return (str, (str(self),))


def tr(text: str, /, **params: Any) -> str:
    """The text in the current language (see the module docstring). It is a ``Msg``; typed as ``str`` because that is how
    it is used everywhere (and so a variable first set from ``tr()`` can be given any other string later)."""
    return Msg(text, params)


def mark(text: str) -> str:
    """A text that is a template and is shown later with ``tr(NAME)``: this returns it as it is. The coverage check reads
    every ``mark("...")`` as a text that needs a translation, which a plain string constant would not be."""
    return text


def localize(value: object, code: str | None = None) -> str:
    """A text kept from ``tr()`` in the current (or the given) language; any other value as plain ``str``."""
    if isinstance(value, Msg):
        return value.render(code or language())
    return str(value)


def process_text(value: object) -> str:
    """A text kept from ``tr()`` in the program's language, whatever the current request asks for (log, Telegram, console)."""
    return localize(value, _process_language)


def status_key(value: object) -> str:
    """What a kept text IS, whatever language it is shown in: its template (``STATUS_RECORDING`` for ``tr(STATUS_RECORDING)``).
    A plain string is its own key. Compare and classify by this, never by the words on the screen."""
    return str(getattr(value, "template", value))


def same_text(first: object, second: object) -> bool:
    """Whether two kept texts say the same thing: the same template and the same words (the parameters count: two different
    errors are two texts). Judged in the program's language, so a request's language never makes two texts differ."""
    return status_key(first) == status_key(second) and process_text(first) == process_text(second)


def joined(*messages: object, sep: str = ", ") -> Msg:
    """One ``Msg`` made of several, each shown in the language of the whole (``joined(tr("a"), tr("b"))`` is "a, b" or "а, б").
    Its template is built from the number of parts, so it needs no catalog entry."""
    names = [f"p{index}" for index in range(len(messages))]
    template = sep.replace("{", "{{").replace("}", "}}").join("{" + name + "}" for name in names)
    return Msg(template, dict(zip(names, messages)))


def plural(count: int, forms: str) -> str:
    """The form of a word that goes with a count. `forms` is "one|other" in English; the catalog gives Russian
    "one|few|many" (1 файл, 2 файла, 5 файлов), looked up by the English text as any other translation."""
    parts = catalog(language()).get(forms, forms).split("|")
    if language() == "ru" and len(parts) == 3:
        if 11 <= count % 100 <= 14:
            return parts[2]
        return parts[0] if count % 10 == 1 else parts[1] if 2 <= count % 10 <= 4 else parts[2]
    return parts[0] if count == 1 else parts[-1]


def language_from_config_file(path: Path) -> str:
    """The `language` of a config.json read without validating the rest (for the first lines the program prints)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:  # unreadable or invalid: the real loader reports it
        return DEFAULT_LANGUAGE
    return (normalize_language(data.get("language")) or DEFAULT_LANGUAGE) if isinstance(data, dict) else DEFAULT_LANGUAGE


def init_from_config_file(path: Path) -> str:
    return set_language(language_from_config_file(path))
