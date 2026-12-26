"""The only dynamic tools given to a shared Codex. The contributor sets the root and mode.
There is no command, network, link creation or delegation tool. The project is checked
before launch and each tool checks its paths again. As with any shared working tree, the
owner must keep other processes from replacing directories during a file operation.
"""

from __future__ import annotations

import fnmatch
import os
import secrets
import shutil
import stat
from pathlib import Path
from typing import Any, Callable, Iterator

from .harness import UnsafeInput, check_input_names
from .sharing import SharingError, _check_contents, _private

# Do not expose repositories' private configuration or install settings for other programs.
GUARDED = {".git", ".claude", ".codex", ".t3", ".agents", ".vscode", ".idea", ".husky",
           ".ssh", ".aws", ".gnupg", ".env", ".mcp.json", ".npmrc", ".netrc", ".git-credentials"}
LINES, FOUND = 2000, 2000  # in one answer, which then says how to get the rest


class Refused(Exception):
    """The text is shown to the agent."""


def _guarded(name: str) -> bool:
    name = name.casefold()
    return name in GUARDED or (name.startswith(".env.") and
                               not name.endswith((".example", ".sample", ".template")))


class Folder:
    def __init__(self, folder: str, writes: bool):
        self.root = os.path.abspath(folder)
        if not os.path.isdir(self.root) or os.path.realpath(self.root) != self.root:
            raise Refused("the shared folder is missing")
        self.tools: dict[str, tuple[Callable[..., str], str, dict[str, str], tuple[str, ...]]] = {
            "list_files": (self.list_files, "List a file or the files below a folder.", {
                "path": "a file or folder, the shared folder if left out",
                "pattern": "for the path below it, such as *.py", "offset": "files to skip"}, ()),
            "read_file": (self.read_file, "Read a text file.", {
                "path": "the file", "offset": "lines to skip", "limit": "lines to return"},
                ("path",)),
            "search_files": (self.search_files, "Find lines containing the given text.", {
                "text": "literal text", "path": "a file or folder",
                "pattern": "only in files such as *.py", "offset": "matches to skip"},
                ("text",))}
        if writes:
            self.tools |= {
                "write_file": (self.write_file, "Make a text file, or replace all of it.", {
                    "path": "the file", "content": "all of its text"}, ("path", "content")),
                "edit_file": (self.edit_file, "Replace a text that is in the file exactly once.", {
                    "path": "the file", "old": "the text now", "new": "the text to put there"},
                    ("path", "old", "new"))}

    # --- where ---

    def place(self, name: str) -> str:
        """The real path of `name`, which is in the folder. Judged by its text first, because
        even to look at a path such as \\\\server\\share contacts that server."""
        path = os.path.normpath(os.path.join(self.root, name))
        if "\0" in name or not self._holds(path):
            raise Refused("that is not a path in the shared folder")
        relative = self.shown(path)
        if relative != ".":
            check_input_names([relative])
            if any(map(_guarded, Path(relative).parts)):
                raise Refused("private settings are outside this share")
        real = os.path.realpath(path)
        if not self._holds(real) or os.path.realpath(self.root) != self.root:
            raise Refused("that leads out of the shared folder")
        shown = Path(self.shown(real))
        if any(map(_guarded, shown.parts)):
            raise Refused("private settings are outside this share")
        try:
            info = os.lstat(real)
        except FileNotFoundError:
            return real
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise Refused("not a regular file or folder")
        if stat.S_ISREG(info.st_mode):
            if info.st_nlink > 1:
                # Every name of this file must be visible to the shared agent.
                def eligible(alias: Path, other: os.stat_result) -> bool:
                    return not os.path.samestat(info, other) or not any(map(_guarded, alias.parts))

                try:
                    _check_contents(Path(self.root), eligible)
                except SharingError as error:
                    raise Refused("that file cannot be shared") from error
            if _private(Path(real), shown):
                raise Refused("private records are outside this share")
        return real

    def _holds(self, path: str) -> bool:
        root, path = os.path.normcase(self.root), os.path.normcase(path)
        return path == root or path.startswith(root.rstrip(os.sep) + os.sep)

    def shown(self, path: str) -> str:
        return os.path.relpath(path, self.root).replace(os.sep, "/")

    def files(self, path: str, pattern: str) -> Iterator[str]:
        """Walk visible files without following symbolic links or junctions."""
        if os.path.isfile(path):
            if (fnmatch.fnmatch(os.path.basename(path), pattern)
                    or fnmatch.fnmatch(self.shown(path), pattern)):
                yield path
            return
        if not os.path.isdir(path):
            raise Refused("no such file or folder")
        for folder, folders, names in os.walk(path):
            folders[:] = sorted(name for name in folders if not _guarded(name)
                                and not self._leads_on(os.path.join(folder, name)))
            for name in sorted(names):
                full = os.path.join(folder, name)
                below = os.path.relpath(full, path).replace(os.sep, "/")
                if (fnmatch.fnmatch(below, pattern) or fnmatch.fnmatch(name, pattern)) and (
                        not _guarded(name) and not self._leads_on(full)):
                    try:
                        yield self.place(full)
                    except (Refused, OSError, UnsafeInput):
                        continue

    @staticmethod
    def _leads_on(path: str) -> bool:
        return os.path.normcase(os.path.realpath(path)) != os.path.normcase(path)

    # --- the tools ---

    def list_files(self, path: str = "", pattern: str = "*", offset: int = 0) -> str:
        return _part((self.shown(file) for file in self.files(self.place(path), pattern)),
                     offset, FOUND)

    def read_file(self, path: str, offset: int = 0, limit: int = LINES) -> str:
        if limit == 0:
            raise Refused("choose a positive line count")
        return _part(iter(self._text(self.place(path)).split("\n")), offset, limit)

    def search_files(self, text: str, path: str = "", pattern: str = "*",
                     offset: int = 0) -> str:
        def found() -> Iterator[str]:
            for file in self.files(self.place(path), pattern):
                try:
                    lines = self._text(file).split("\n")
                except (Refused, OSError):
                    continue  # not a text file, or gone by now
                for number, line in enumerate(lines, 1):
                    if text in line:
                        yield f"{self.shown(file)}:{number}: {line}"
        return _part(found(), offset, FOUND)

    def write_file(self, path: str, content: str) -> str:
        return self._put(self.place(path), content)

    def edit_file(self, path: str, old: str, new: str) -> str:
        place = self.place(path)
        text = self._text(place)
        if "\r\n" in text and old not in text:  # an agent rarely says which line ends it saw
            old, new = (part.replace("\r\n", "\n").replace("\n", "\r\n") for part in (old, new))
        if not old or text.count(old) != 1:
            raise Refused(f"the text is in the file {text.count(old) if old else 0} times, not once")
        return self._put(place, text.replace(old, new))

    @staticmethod
    def _text(path: str) -> str:
        if not os.path.isfile(path):
            raise Refused("not a regular file")
        with open(path, "rb") as file:
            raw = file.read()
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise Refused("that is not a UTF-8 text file") from None

    def _put(self, place: str, text: str) -> str:
        """All of it or nothing. A new file takes the place of the old one, so another name of
        the old one, wherever that is, keeps its content."""
        content = text.encode("utf-8")
        if os.path.isdir(place):
            raise Refused("that is a folder")
        os.makedirs(os.path.dirname(place), exist_ok=True)
        draft = f"{place}.{secrets.token_hex(4)}.new"
        try:
            with open(draft, "xb") as file:
                file.write(content)
            if os.path.exists(place):
                shutil.copymode(place, draft)
            os.replace(draft, place)
        finally:
            if os.path.lexists(draft):
                os.unlink(draft)
        return f"wrote {len(content)} bytes to {self.shown(place)}"

    # --- the protocol ---

    def listed(self) -> list[dict[str, Any]]:
        numbers = {"offset": 0, "limit": 1}
        return [{"type": "function", "name": name,
                 "description": f"{text} Paths are in the shared folder.",
                 "inputSchema": {"type": "object", "additionalProperties": False,
                                 "required": list(required), "properties": {
                                     key: {"type": "integer" if key in numbers else "string",
                                           **({"minimum": numbers[key]} if key in numbers else {}),
                                           "description": about} for key, about in takes.items()}}}
                for name, (_, text, takes, required) in self.tools.items()]

    def call(self, name: Any, given: Any) -> dict[str, Any]:
        try:
            if type(name) is not str or name not in self.tools or type(given) is not dict:
                raise Refused("there is no such tool")
            run, _, takes, required = self.tools[name]
            for key, value in given.items():
                number = key in ("offset", "limit")
                if key not in takes or type(value) is not (int if number else str) or (
                        number and value < 0):
                    raise Refused(f"this cannot be given: {key}")
            if missing := set(required) - given.keys():
                raise Refused(f"this is missing: {min(missing)}")
            text, failed = run(**given), False
        except Refused as error:
            text, failed = str(error), True
        except (OSError, ValueError, RecursionError) as error:
            text, failed = getattr(error, "strerror", None) or type(error).__name__, True
        return {"contentItems": [{"type": "inputText", "text": text}], "success": not failed}


def _part(lines: Iterator[str], offset: int, limit: int) -> str:
    """Some of the lines, and whether there are more."""
    taken: list[str] = []
    for number, line in enumerate(lines):
        if number < offset:
            continue
        if len(taken) == limit:
            return "\n".join(taken) + f"\n[There is more. Ask again with offset {offset + limit}.]"
        taken.append(line)
    return "\n".join(taken)
