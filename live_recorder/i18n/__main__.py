"""``python -m live_recorder.i18n``: checks that every text of the program is translated and the catalogs are sound.

What it finds, in the code (every ``.py`` of the package and main.py): a ``tr()`` whose text is not a plain string (a name or an
attribute is allowed: it stands for a template that is ``mark()``-ed where it is defined, and a CONSTANT that is not is a problem), a parameter a text needs but the call does
not pass, a translation with other ``{names}`` than the English text, an English text (``tr``, ``mark``, ``plural``) without a
translation, a translation nobody uses any more (a warning), two catalogs that translate one text differently, and Russian letters
left in the code outside the catalogs (a string constant; docstrings and comments are not texts). A line that must keep Russian
letters because they are not a text to translate (the name of a language, the keys of the Russian keyboard layout) carries the
comment ``# i18n: keep``.

The web page (``web/static``) is checked the same way: ``index.html`` marks its texts ``data-i`` / ``data-i-<attribute>``, the
scripts write ``t("...")`` and ``plural(n, "one|other")``, the Russian dictionary is ``js/i18n-ru.js``; Russian letters left in
the markup or the scripts (outside the dictionary and the comments) are problems.

The check is strict for every file: Russian letters outside the catalogs and outside a ``# i18n: keep`` line are a problem.
Exit code 1 when anything is wrong.
"""
from __future__ import annotations

import ast
import contextlib
import importlib
import json
import pkgutil
import re
import string
import sys
from pathlib import Path

from . import LANGUAGES, catalog

PACKAGE = Path(__file__).resolve().parent.parent  # live_recorder/
ROOT = PACKAGE.parent  # the folder with main.py
STATIC = PACKAGE / "web" / "static"
NON_ENGLISH = re.compile("[Ѐ-ӿ]")  # Cyrillic
CONSTANT_NAME = re.compile(r"[A-Z][A-Z0-9_]*")  # the name of a constant: tr(NAME) must find a mark() behind it (a lower-case name is a variable)
DICTIONARY_FILE = "js/i18n-ru.js"
DICTIONARY_START = re.compile(r"export const RU = ")
JS_LINE_COMMENT = re.compile(r"(?:(?<=\s)|^)//.*$", re.M)  # (a "//" inside "https://..." is not one: it follows a letter or a colon)
JS_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)
HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)


def placeholders(template: str) -> set[str] | None:
    """The {names} of a format template; None when it is not a valid template."""
    try:
        return {name.split(".")[0].split("[")[0] for _, name, _, _ in string.Formatter().parse(template) if name is not None}
    except ValueError:
        return None


def relative(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def name_of(node: ast.expr) -> str | None:
    """The name a Name (`STATUS_X`) or an Attribute (`module.STATUS_X`, `self.STATUS_X`) stands for."""
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else None


def marked_names(trees: list[ast.AST]) -> set[str]:
    """The names that hold a template: assigned `mark("...")` anywhere, or assigned another such name (`PRIVATE_LABEL = STATUS_PRIVATE`)."""
    marked: set[str] = set()
    aliases: list[tuple[str, str]] = []
    for tree in trees:
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
                continue
            targets = [name_of(target) for target in (node.targets if isinstance(node, ast.Assign) else [node.target])]
            value = node.value
            if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "mark":
                marked.update(name for name in targets if name)
            elif (source := name_of(value)) is not None:
                aliases.extend((name, source) for name in targets if name)
    while True:
        grown = {name for name, source in aliases if source in marked and name not in marked}
        if not grown:
            return marked
        marked |= grown


class Scan:
    def __init__(self) -> None:
        self.texts: dict[str, list[str]] = {}
        self.page_texts: dict[str, list[str]] = {}
        self.problems: list[str] = []
        self.marked: set[str] = set()

    # --- the code ---------------------------------------------------------------------------------------------
    def add(self, template: str, where: str, passed: set[str] | None) -> None:
        self.texts.setdefault(template, []).append(where)
        names = placeholders(template)
        if names is None:
            self.problems.append(f"{where}: not a valid format template: {template!r}")
        elif passed is not None and names - passed:
            self.problems.append(f"{where}: needs {sorted(names - passed)} but the call does not pass them: {template!r}")
        if NON_ENGLISH.search(template):
            self.problems.append(f"{where}: the text of tr() must be English: {template!r}")

    def python_files(self) -> list[Path]:
        files = [path for path in PACKAGE.rglob("*.py") if path.parent != Path(__file__).resolve().parent and "__pycache__" not in path.parts]
        main = ROOT / "main.py"
        return sorted([*files, *([main] if main.exists() else [])])

    def python(self) -> None:
        parsed = []
        for path in self.python_files():
            source = path.read_text(encoding="utf-8")
            parsed.append((path, source, ast.parse(source, filename=str(path))))
        self.marked = marked_names([tree for _path, _source, tree in parsed])
        for path, source, tree in parsed:
            name = relative(path)
            kept = {number for number, line in enumerate(source.splitlines(), 1) if "i18n: keep" in line}
            docstrings = {
                id(node.body[0].value)
                for node in ast.walk(tree)
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)
            }
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and NON_ENGLISH.search(node.value) and id(node) not in docstrings:
                    if node.lineno not in kept:
                        self.problems.append(f"{name}:{node.lineno}: Russian outside a catalog: {node.value[:60]!r}")
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("tr", "plural", "mark")):
                    continue
                self.call(node, f"{name}:{node.lineno}")

    def call(self, node: ast.Call, where: str) -> None:
        function = node.func.id  # type: ignore[attr-defined]
        if function == "plural":  # plural(count, "one|other"): the forms of a word are a text of their own
            if len(node.args) == 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                self.add(node.args[1].value, where, set())
            else:
                self.problems.append(f"{where}: plural() needs the forms as a plain string literal")
            return
        first = node.args[0] if node.args else None
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            has_star = any(keyword.arg is None for keyword in node.keywords) or len(node.args) > 1
            passed = None if has_star or function == "mark" else {keyword.arg for keyword in node.keywords if keyword.arg}
            self.add(first.value, where, passed)
        elif function == "tr" and isinstance(first, (ast.Name, ast.Attribute)):
            # tr(STATUS_RECORDING): the template is mark()-ed where the name is defined. A constant that is not is a text the check
            # never sees (and so never gets a translation); a lower-case name is a variable that gets such a constant: not followed.
            name = name_of(first)
            if name is not None and CONSTANT_NAME.fullmatch(name) and name not in self.marked:
                self.problems.append(f"{where}: tr({name}) but {name} is not defined with mark(...) anywhere")
        else:
            self.problems.append(f"{where}: {function}() needs a plain string literal as its text" + (" (or a name of a mark()-ed one)" if function == "tr" else ""))

    # --- the page ---------------------------------------------------------------------------------------------
    def page(self, static: Path) -> None:
        index = static / "index.html"
        if not index.exists():
            return
        markup = index.read_text(encoding="utf-8")
        self.page_markup(markup, relative(index) if static == STATIC else str(index))
        for path in sorted(static.rglob("*.js")):
            name = relative(path) if static == STATIC else str(path)
            source = path.read_text(encoding="utf-8")
            if path.relative_to(static).as_posix() not in ("js/i18n.js", DICTIONARY_FILE):
                self.page_script(source, name)
                self.page_russian(JS_LINE_COMMENT.sub("", JS_BLOCK_COMMENT.sub("", source)), name)
        self.page_russian(HTML_COMMENT.sub("", markup), relative(index) if static == STATIC else str(index))

    def page_markup(self, markup: str, where_name: str) -> None:
        markup = HTML_COMMENT.sub(lambda match: "\n" * match.group().count("\n"), markup)

        def where(offset: int) -> str:
            return f"{where_name}:{markup.count(chr(10), 0, offset) + 1}"

        for match in re.finditer(r"""\sdata-i-[a-z-]+=(?P<q>["'])(?P<text>.*?)(?P=q)""", markup, re.S):
            self.page_text(match.group("text").strip(), where(match.start()))
        for match in re.finditer(r"""<[^>]*\sdata-i(?=[\s>])[^>]*>(?P<text>[^<]*)<""", markup):
            self.page_text(match.group("text").strip(), where(match.start()))

    def page_script(self, script: str, where_name: str) -> None:
        def where(offset: int) -> str:
            return f"{where_name}:{script.count(chr(10), 0, offset) + 1}"

        for match in re.finditer(r"""(?<![\w.$])t\(\s*(?P<q>["'`])(?P<text>(?:\\.|(?!(?P=q)).)*)(?P=q)""", script):
            raw = match.group("text")
            with contextlib.suppress(ValueError):
                raw = json.loads('"' + raw + '"') if match.group("q") == '"' else raw.replace("\\'", "'")
            self.page_text(raw, where(match.start()))
        for match in re.finditer(r"""(?<![\w.$])plural\([^,()]+,\s*"(?P<text>[^"]+)"\)""", script):  # "one|other" forms of a word
            self.page_text(match.group("text"), where(match.start()))

    def page_russian(self, source: str, where_name: str) -> None:
        for number, line in enumerate(source.splitlines(), 1):
            if NON_ENGLISH.search(line) and "i18n: keep" not in line:
                self.problems.append(f"{where_name}:{number}: Russian outside the dictionary: {line.strip()[:70]!r}")

    def page_text(self, text: str, where: str) -> None:
        if text:
            self.page_texts.setdefault(text, []).append(where)


def conflicts(code: str) -> list[str]:
    """The same English text translated differently in two catalog modules (the merge would silently keep one)."""
    seen: dict[str, tuple[str, str]] = {}
    found = []
    for module in sorted(pkgutil.iter_modules([str(Path(__file__).parent)]), key=lambda item: item.name):
        if not module.name.startswith(code + "_"):
            continue
        for template, translation in importlib.import_module(f"{__package__}.{module.name}").TEXTS.items():
            if template in seen and seen[template][1] != translation:
                found.append(f"[{code}] {module.name} and {seen[template][0]} translate {template!r} differently")
            seen.setdefault(template, (module.name, translation))
    return found


def page_dictionary(static: Path = STATIC) -> dict[str, dict[str, str]]:
    """{language: {English text: translation}} of the page: ``export const RU = {...};`` in js/i18n-ru.js."""
    path = static / DICTIONARY_FILE
    if not path.exists():
        return {}
    source = path.read_text(encoding="utf-8")
    match = DICTIONARY_START.search(source)
    if not match:
        return {}
    data, _ = json.JSONDecoder().raw_decode(source, match.end())  # whatever follows the object is not read
    return {"ru": data}


def main(argv: list[str] | None = None) -> int:
    with contextlib.suppress(AttributeError, ValueError):  # the Windows console code page cannot print every text
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    args = sys.argv[1:] if argv is None else argv
    static = Path(args[0]) if args else STATIC
    scan = Scan()
    scan.python()
    scan.page(static)
    problems = list(scan.problems)
    warnings: list[str] = []

    for code in LANGUAGES:
        if code == "en":
            continue
        texts = catalog(code)
        problems += conflicts(code)
        for template, where in scan.texts.items():
            if template not in texts:
                problems.append(f"[{code}] no translation: {template!r}  ({where[0]})")
        for template, translation in texts.items():
            if template not in scan.texts:
                warnings.append(f"[{code}] not used any more: {template!r}")
            elif placeholders(translation) != placeholders(template):
                problems.append(f"[{code}] other {{names}} than the English text: {template!r} -> {translation!r}")

    pages = page_dictionary(static)
    for code in LANGUAGES:
        if code == "en":
            continue
        texts = pages.get(code, {})
        for template, where in scan.page_texts.items():
            if template not in texts:
                problems.append(f"[{code}] page: no translation: {template!r}  ({where[0]})")
        for template, translation in texts.items():
            if template not in scan.page_texts:
                warnings.append(f"[{code}] page: not used any more: {template!r}")
            elif placeholders(translation) != placeholders(template):
                problems.append(f"[{code}] page: other {{names}} than the English text: {template!r} -> {translation!r}")

    for line in warnings:
        print("warning:", line)
    for line in problems:
        print("PROBLEM:", line)
    total = len(scan.texts) + len(scan.page_texts)
    print(f"{total} texts ({len(scan.texts)} in the code, {len(scan.page_texts)} on the page); {len(problems)} problems, {len(warnings)} warnings")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
