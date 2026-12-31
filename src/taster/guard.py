"""Stand between a coding agent and its package installer.

The agent's tool sends each command here, as JSON, before running it (a "pre tool use" hook). Commands
that add no library pass untouched. A new library is checked and tried first. Anything that can't be
checked is stopped or handed to a person; it never slips through because something went wrong.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import reduce
from pathlib import Path

from . import guard_npm, patch, semver
from .agent import ADD, REFUSE, Report
from .kinds import JAVASCRIPT, PYTHON, Kind
from .project import Project, ProjectError
from .services import ServiceError
from .trial import TrialError, key
from .versions import admits

AT_ONCE = 3
REMEMBER_SECONDS = 24 * 3600
MANIFESTS = re.compile(r"^(pyproject\.toml|requirements[\w.-]*\.txt|package\.json)$")
_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n(.*?)\n[ \t]*\2(?=\n|$)", re.S)
_WRITES = re.compile(r"\bsed\s+[^\n;|]*-i|>\s*['\"]?[\w./-]*(pyproject\.toml|requirements)|\btee\b|write_text|\bopen\(|\.write\(|\bpatch\b|git apply|perl\s+-\S*i")
# A first, quick look. Commands without any of this pass without being taken apart.
_ADDS = re.compile(r"\b(pip[\d.]*|uv|uvx|poetry|pdm|pipenv|pipx|pip-sync|conda|mamba|micromamba|easy_install)\b[^\n;&|]*(\b(install|add|inject|sync)\b|\s(--with|-w)\b)|\b(pip-sync|easy_install)\b")
_IN_PYTHON = re.compile(r"""['"]pip[\d.]*['"]\s*,\s*['"]install\b|\b(system|run|call|check_call|check_output|Popen)\(\s*f?['"][^'"]*\bpip[\d.]*\s+install\b""")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[^\]]*\])?\s*([<>=!~]=?=?[^;]*)?$")
_VERB = {"pip": "install", "uv": "add", "poetry": "add", "pdm": "add", "pipenv": "install", "pipx": "install"}
_ONLY_TEXT = {"echo", "printf", "grep", "rg", "git", "cat", "ls", "man", "which", "type", "head", "tail", "gh"}  # what follows is no command
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "eval"}
_FILE = {"-r", "--requirement", "--requirements", "--with-requirements"}
_EXTRAS = {"-E", "--extras", "--extra"}
_WITH = {"--with", "-w"}
# Options that fetch from somewhere other than PyPI, which is all Taster can check.
_ELSEWHERE = {"-i", "--index-url", "--extra-index-url", "--index", "--default-index", "-f", "--find-links", "--source", "--pypi-mirror"}
# Options that take a value, so the value isn't read as a library.
_VALUED = _FILE | _EXTRAS | _ELSEWHERE | {
    "-e", "--editable", "-c", "--constraint", "--constraints", "-t", "--target", "--prefix", "--root", "--python", "-p", "--group", "-G", "--optional",
    "--platform", "--python-version", "--python-platform", "--implementation", "--abi", "--project", "-P", "--directory", "-C", "--config-settings", "--config-setting",
    "--cache-dir", "--upgrade-strategy", "--only-binary", "--no-binary", "--timeout", "--retries", "--package", "--report", "--log", "--proxy", "--cert",
    "--client-cert", "--trusted-host", "--src", "--progress-bar", "--root-user-action", "--use-feature", "--use-deprecated", "--keyring-provider",
    "--exists-action", "--marker", "--markers", "-m", "--script", "--bounds", "--index-strategy", "--resolution", "--prerelease", "--exclude-newer", "--link-mode",
    "--config-file", "--upgrade-package", "--reinstall-package", "--refresh-package", "--no-build-package", "--no-binary-package", "--overrides",
    "-L", "--lockfile", "--venv", "--categories", "--suffix", "--pip-args", "--tag", "--branch", "--rev", "--color",
}

_ITSELF = re.compile(
    r"\b(pip[\d.]*\s[^\n;&|]*\binstall\b[^\n;&|]*(\s-e\b|--editable|\s-\w*r\s*\S|--requirement|\s['\"]?\.)"
    r"|(uv|poetry|pdm|pipenv)\s+(pip\s+)?(sync|install|run|lock)|pip-sync)")


class Unclear(Exception):
    """The command adds something, but not in a way Taster can check."""


@dataclass
class Adds:
    names: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)  # lists of libraries, as in `pip install -r file`
    npm: list[guard_npm.Asks] = field(default_factory=list)  # one for each JavaScript install

    def __iadd__(self, other: "Adds") -> "Adds":
        self.names += other.names
        self.files += other.files
        self.npm += other.npm
        return self

    def __bool__(self) -> bool:
        return bool(self.names or self.files or self.npm)


def libraries(command: str) -> list[str]:
    """The libraries a shell command would add, by name. Files and the project itself are not counted here."""
    adds = read(command)
    return adds.names + [name for ask in adds.npm for name in ask.names]


def read(command: str) -> Adds:
    """What a shell command would add. Anything that installs in a way that can't be read is `Unclear`."""
    command = command.replace("\\\n", " ")
    if re.search(r"\bpython[\d.]*\b[^\n]*(\s-c\b|\s-?\s*<<)", command) and _IN_PYTHON.search(command):
        raise Unclear("the install is inside a script")
    if guard_npm.IN_CODE.search(command) and re.search(r"\b(node|bun|python[\d.]*)\b", command):
        raise Unclear("the install is inside a script")
    if not _adds(command):
        return Adds()
    for body in _HEREDOC.finditer(command):  # a script fed to a shell runs; any other text is only text
        line = command[command.rfind("\n", 0, body.start()) + 1:body.start()] + body[3]
        if re.search(r"\b(ba|z|da|k)?sh\b", line) and (_ADDS.search(body[4]) or guard_npm.ADDS.search(body[4]) and read(body[4])):
            raise Unclear("the install is inside a script")
    command = _HEREDOC.sub(lambda m: m[3], command)
    try:
        # Keep the newline so a shell comment ends before the next command.
        lexer = shlex.shlex(command.replace("\n", "\n ; "), posix=True, punctuation_chars=";&|()<>")
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError as error:
        raise Unclear("the command couldn't be read") from error
    found, part, skip, folder, outside = Adds(), [], False, "", []
    for word in [*words, ";"]:
        if set(word) <= set(";&|()<>") and set(word) & set("<>"):  # a redirection: drop its number and its target
            if part and part[-1].isdigit():
                part.pop()
            skip = True
        elif skip and not set(word) <= set(";&|()"):
            skip = False
        elif set(word) <= set(";&|()"):
            if part[:1] == ["cd"] and len(part) == 2:
                folder = os.path.join(folder, os.path.expanduser(part[1]))
            adds = _from_part(part)
            for asks in adds.npm:
                asks.folder = os.path.join(folder, asks.folder)
            found += adds
            part, skip = [], False
            for sign in word:  # what a (cd app && ...) changes ends with it
                if sign == "(":
                    outside.append(folder)
                elif sign == ")" and outside:
                    folder = outside.pop()
        else:
            part.append(word)
    return found


def _adds(text: str) -> bool:
    return bool(_ADDS.search(text) or guard_npm.ADDS.search(text))


def _from_part(words: list[str]) -> Adds:
    """What one simple command adds. The installer may come later in it: `timeout 60 pip`, `poetry run pip`, `python -m pip`."""
    words = [w.strip("`") for w in words]
    assignments = []
    while words and re.match(r"^\w+=", words[0]):
        assignments.append(words.pop(0))
    if not words:
        return Adds()
    first = words[0].rsplit("/", 1)[-1]
    listed = Adds()
    for word in words[1:]:
        if guard_npm.ADDS.search(word) and " " in word.strip() and first not in _ONLY_TEXT:  # sh -c "npm ci && npm test"
            inside = read(word)
            if inside.names or inside.files or any(asks.names for asks in inside.npm):
                raise Unclear("the install is wrapped inside another command")
            listed += inside
        if _ADDS.search(word) and (first in _SHELLS or {w.rsplit("/", 1)[-1] for w in words} & _SHELLS or re.search(r"\$\(|`", word)):
            raise Unclear("the install is wrapped inside another command")
    if first in _ONLY_TEXT or listed:
        return listed
    for i, word in enumerate(words):
        program, rest = word.rsplit("/", 1)[-1], words[i + 1:]
        program = "pip" if re.fullmatch(r"pip[\d.]*", program) else program
        if program == "easy_install" or program in ("conda", "mamba", "micromamba") and "install" in rest:
            raise Unclear(f"{program} doesn't install from PyPI in a way that can be checked")
        if program == "pip-sync":
            return Adds(files=[w for w in rest if not w.startswith("-")] or ["requirements.txt"])
        if program in guard_npm.MANAGERS or program in guard_npm.RUNNERS:
            asks = guard_npm.command(program, rest, Unclear, assignments + words[:i])
            if not asks:
                return Adds()  # the manager's arguments aren't separate commands
            adds = Adds(npm=[asks])
        else:
            adds = _from_installer(program, rest) if program in _VERB else None
        if adds is None:
            continue
        if "xargs" in words[:i]:
            raise Unclear("the install is wrapped inside another command")
        return adds
    return Adds()


def _from_installer(program: str, rest: list[str]) -> Adds | None:
    """What this call adds, or None when it isn't an install at all."""
    verb, rest, unsure = _VERB[program], *_skip_options(rest)
    if program == "uv" and rest[:1] == ["run"]:
        return _from_uv_run(rest[1:])
    if program == "uv" and rest[:1] in (["pip"], ["tool"]):
        verb, rest, unsure = "install", *_skip_options(rest[1:])
        if rest[:1] == ["sync"]:
            return Adds(files=[w for w in rest[1:] if not w.startswith("-")])
    if unsure and verb in rest:  # an option nobody here knows may have taken the word before it
        rest = rest[rest.index(verb):]
    if rest[:1] == ["inject"] and program == "pipx":
        return _from_words(program, rest[2:])
    return _from_words(program, rest[1:]) if rest[:1] == [verb] else None


def _skip_options(rest: list[str]) -> tuple[list[str], bool]:
    """The words from the first one that isn't an option, and whether an unknown option came right before it."""
    i, unknown = 0, False
    while i < len(rest) and rest[i].startswith("-"):
        takes = rest[i] in _VALUED
        unknown = not takes and "=" not in rest[i]
        i += 1 + takes
    return rest[i:], unknown


def _from_words(program: str, words: list[str]) -> Adds:
    found, extras, other, option = Adds(), [], False, ""
    if "--dry-run" in words:
        return found
    for word in words:
        if option:
            name, value, option = option, word, ""
        elif not word.startswith("-"):
            name, value = "", word
        elif word.startswith("--"):
            name, has, value = word.partition("=")
            if not has and (name in _VALUED or name in _WITH):
                option = name
                continue
        else:  # one letter, several in a row (-qU), or one with its value stuck to it (-rlist.txt)
            letters = [f"-{c}" for c in re.match(r"[A-Za-z]*", word[1:])[0]]
            at = next((i for i, c in enumerate(letters) if c in _VALUED or c in _WITH and program == "uv"), None)
            if at is None:
                continue
            name, value = letters[at], word[at + 2:].removeprefix("=")
            if not value:
                option = name
                continue
        if name in _ELSEWHERE:
            raise Unclear("it installs from somewhere other than PyPI")
        if name in _WITH:
            found.names += _split(value)
        elif name in _FILE:
            found.files.append(value)
        elif name in _EXTRAS:
            extras += re.split(r"[\s,]+", value.strip())
        elif name in ("-e", "--editable") and "://" in value:
            raise Unclear(f"{value} doesn't come from PyPI by name")
        elif name:
            other = other or name in ("-e", "--editable")
        elif re.match(r"^\.{0,2}/|^\.{1,2}(\[|$)", value) and not value.endswith((".whl", ".tar.gz", ".zip")):
            other = True  # the project itself, or a folder in it
        elif "://" in value or "@" in value or value.endswith((".whl", ".tar.gz", ".zip")):
            raise Unclear(f"{value} doesn't come from PyPI by name")
        elif _NAME.match(value):
            found.names.append(value)
        else:
            raise Unclear(f"{value!r} isn't a plain library name")
    if option:
        raise Unclear(f"{option} has no value")
    if words and not (found.names or found.files or other) and not all(w.startswith("-") for w in words):
        raise Unclear("no library name could be read from it")
    if extras and program in ("poetry", "uv"):
        found.names = [n if "[" in n else re.sub(r"^[\w.-]+", lambda m: f"{m[0]}[{','.join(extras)}]", n) for n in found.names]
    return found


def _split(value: str) -> list[str]:
    """"a[x,y]>=1,<2,b" -> "a[x,y]>=1,<2" and "b": a comma ends a library only before the next name."""
    return [part.strip() for part in re.split(r",(?=\s*[A-Za-z0-9])(?![^\[]*\])", value) if part.strip()]


def _from_uv_run(rest: list[str]) -> Adds:
    """`uv run --with x python app.py` uses x without adding it to the project. It still runs here."""
    found, i = Adds(), 0
    while i < len(rest) and rest[i].startswith("-"):
        name, _, value = rest[i].partition("=")
        if name in ("--with-editable", "--with-requirements"):
            raise Unclear(f"{name} can't be checked")
        if name in _WITH or name in _VALUED:
            if not value:
                i += 1
                value = rest[i] if i < len(rest) else ""
            if name in _WITH:
                found.names += _split(value)
        i += 1
    found += _from_part(rest[i:])
    return found


def _lines(name: str, text: str) -> list[str]:
    """Every library a file asks for, as written. In a pyproject.toml that includes extras, groups and what builds it."""
    if name == "package.json":
        return guard_npm.lines(text)
    if name.endswith(".toml"):
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return []
        table = lambda *path: reduce(lambda at, step: at.get(step, {}) if isinstance(at, dict) else {}, path, data)  # noqa: E731
        lists = [table("project", "dependencies"), *_values(table("project", "optional-dependencies")), *_values(table("dependency-groups")),
                 table("tool", "uv", "dev-dependencies"), *_values(table("tool", "pdm", "dev-dependencies")), table("build-system", "requires")]
        return [line for each in lists if isinstance(each, list) for line in each if isinstance(line, str)]
    lines = [re.sub(r"(^|\s)#.*", "", line).strip() for line in text.replace("\\\n", " ").splitlines()]
    return [line for line in lines if line and not re.match(r"(-c|--constraint|--hash)\b", line)]


def _values(table) -> list:
    return list(table.values()) if isinstance(table, dict) else []


def declared(name: str, text: str) -> dict[str, str]:
    """The libraries a manifest names: {plain name: the line as written}."""
    found: dict[str, str] = {}
    for line in _lines(name, text):
        if name == "package.json":
            found.setdefault(guard_npm.name(line).lower(), line)
        elif match := re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", line):
            found.setdefault(key(match[0]), line)
    return found


def _after_edit(tool_input: dict, where: Path) -> tuple[Path, str] | None:
    """The project file an edit touches, and the text it would have afterwards."""
    path = where / tool_input.get("file_path", "")
    if not _is_list(path) or "node_modules" in path.parts:
        return None
    after = tool_input["content"] if "content" in tool_input else path.read_text(encoding="utf-8") if path.is_file() else ""
    for change in tool_input.get("edits") or [tool_input]:
        if change.get("old_string"):
            after = after.replace(change["old_string"], change.get("new_string", ""), -1 if change.get("replace_all") else 1)
        elif change.get("new_string") and "content" not in tool_input and not after:  # an edit that starts a new file
            after = change["new_string"]
    return path, after


def _is_list(path: Path) -> bool:
    return bool(MANIFESTS.match(path.name)) or path.parent.name == "requirements" and path.suffix in (".txt", ".in")


def _new_lines(name: str, now: str, before: str) -> list[str]:
    """Libraries the file names now that it didn't before."""
    if name == "package.json":
        had = {guard_npm.canonical(line) for line in _lines(name, before)}
        return [line for line in _lines(name, now) if guard_npm.canonical(line) not in had]
    had = {line.replace(" ", "") for line in _lines(name, before)}
    own = {key(m[1])} if name.endswith(".toml") and (m := re.search(r'(?m)^name\s*=\s*["\']([^"\']+)', now)) else set()
    new = [line for line in _lines(name, now) if line.replace(" ", "") not in had and not re.match(r"(-r|--requirement)\b", line)]
    return [re.sub(r"\s*;.*$", "", line) for line in new if key(re.split(r"[\s\[<>=!~;@(]", line)[0]) not in own]


def _before(project: Project, path: Path) -> str | None:
    """What a file said in the last commit: "" when it is new, None when there is no commit to compare with."""
    try:
        return project.committed_text(path.resolve().relative_to(project.root).as_posix())
    except ValueError:
        return ""  # outside the project, so nothing in it was ever checked


def _from_file(project: Project, path: Path, seen: set[Path]) -> list[str]:
    """What a list of libraries asks for that the last commit didn't, with the lists it includes."""
    path = path.resolve()
    if path in seen or (project.kind is PYTHON and len(seen) > 20):
        return []
    seen.add(path)
    try:
        now = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Unclear(f"{path.name} couldn't be read. Write the file first, then install it with a second command") from error
    before = _before(project, path)
    found = [] if before is None else _new_lines(path.name, now, before)
    for line in _lines(path.name, now) if path.suffix not in (".toml", ".json") else []:
        if match := re.match(r"(?:-r|--requirement)[\s=]*(\S+)", line):
            found += _from_file(project, path.parent / match[1], seen)
    return found


def _adapt(event, reply):
    # This hook protocol treats an unsupported "ask" as a failed hook and proceeds.
    output = (reply or {}).get("hookSpecificOutput", {})
    if isinstance(event, dict) and "turn_id" in event and output.get("permissionDecision") == "ask":
        suffix = " Ask the person before you go on."
        return _reply("deny", output["permissionDecisionReason"][:4000 - len(suffix)].rstrip() + suffix)
    return reply


def failure(event, reason):
    if isinstance(event, dict) and event.get("hook_event_name") in ("PostToolUse", "Stop"):
        return {"systemMessage": reason}
    return _adapt(event, _reply("ask", reason))


def answer(event: dict, consider: Callable[[Project, str], Report], memory: "Memory | None" = None) -> dict | None:
    return _adapt(event, _answer(event, consider, memory))


def _answer(event, consider, memory):
    """The reply for one event: None to let it through untouched, or a decision with the reason."""
    late = event.get("hook_event_name") in ("PostToolUse", "Stop")  # a look at the result, not at a plan
    tool_input = {} if late else event.get("tool_input") or {}
    command = tool_input.get("command", "")
    where = Path(event.get("cwd") or ".")
    if not late and (event.get("tool_name") == "apply_patch" or
                     "turn_id" in event and isinstance(command, str) and command.lstrip().startswith("*** Begin Patch")):
        try:
            edits = patch.edits(command, where, _is_list)
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            return _reply("deny", "Taster couldn't read this patch safely. Check the paths, file contents and patch context.")
        replies = []
        for path, text in edits.items():
            kind = JAVASCRIPT if path.name == "package.json" else PYTHON
            replies.append(_decide(event, kind, where, Adds(), (path, text), False, False, consider, memory))
        return _strongest(replies)
    try:
        adds = read(command) if command else Adds()
        edit = _after_edit(tool_input, where) if tool_input and not command else None
    except Unclear as problem:
        return _cannot(problem)
    except (OSError, UnicodeDecodeError, KeyError) as problem:
        return _reply("ask", f"Taster couldn't read this change to the project's libraries: {type(problem).__name__}")
    itself = bool(command and _ITSELF.search(command))
    if (itself or adds.files) and _writes_a_list(command, adds.files) or adds.npm and guard_npm.WRITES.search(command):
        return _reply("deny", "Taster: change the project file and install it in two separate commands, so a new library can be checked in between.")
    replies = []
    for asks in adds.npm:
        if asks.as_listed and re.search(r"[$`*]", asks.folder):
            return _cannot(Unclear(f"the folder {asks.folder!r} can't be known before the command runs"))
        if not asks.names and not (where / asks.folder).is_dir():
            continue  # a project that isn't here yet, such as one that is cloned first
        replies.append(_decide(event, JAVASCRIPT, where / asks.folder, Adds(asks.names), None, asks.as_listed, late, consider, memory))
    if edit and edit[0].name == "package.json" or late:
        replies.append(_decide(event, JAVASCRIPT, where, Adds(), edit, False, late, consider, memory))
    if adds.names or adds.files or itself or late or edit and edit[0].name != "package.json":
        replies.append(_decide(event, PYTHON, where, adds, edit, itself, late, consider, memory))
    return _strongest(replies)


def _strongest(replies):
    order = ["deny", "block", "ask", ""]
    said = lambda reply: reply.get("decision") or reply.get("hookSpecificOutput", {}).get("permissionDecision", "")  # noqa: E731
    return min((r for r in replies if r), key=lambda r: order.index(said(r)), default=None)


def _decide(event: dict, kind: Kind, where: Path, adds: Adds, edit: tuple[Path, str] | None, itself: bool, late: bool,
            consider: Callable[[Project, str], Report], memory: "Memory | None") -> dict | None:
    """The reply about the Python or the JavaScript libraries of one event."""
    try:
        project = Project.load(_project_folder((edit[0] if edit else where).resolve(), kind), kind=kind).as_committed()
    except ProjectError as problem:
        adding = adds.names or adds.files or (edit and declared(edit[0].name, edit[1]))
        if itself and kind is JAVASCRIPT:  # a package.json that was never committed may name anything
            manifest = where / "package.json"
            adding = manifest.is_file() and guard_npm.lines(manifest.read_text(encoding="utf-8", errors="replace"))
        return _reply("ask", f"Taster has no project to try this in: {problem}") if adding else None
    manifest = project.root / project.manifest
    committed = _before(project, manifest)
    if committed is None:  # no commit to compare with, so what is on the disk now has to do
        committed = project.manifest_text()
        if itself and kind is JAVASCRIPT and guard_npm.lines(committed):
            return _reply("ask", "Taster needs a first commit to tell which npm libraries are new.")
    wants, members = list(adds.names), guard_npm.members(project.root) if kind is JAVASCRIPT else []
    try:
        if edit:
            path = edit[0].resolve()
            before = committed if path == manifest else _before(project, path)
            wants = _new_lines(path.name, edit[1], path.read_text(encoding="utf-8") if before is None and path.is_file() else before or "")
        elif itself or late or adds.files:  # libraries may have been written into a file some other way
            seen: set[Path] = set()
            listed = members if kind is JAVASCRIPT else [where / f for f in adds.files]
            if kind is PYTHON and not listed:
                listed = [f for f in sorted(project.root.glob("requirements*.txt")) if f.is_file()]
            for path in [manifest, *listed]:
                wants += _from_file(project, path, seen)
    except Unclear as problem:
        return _cannot(problem) if not late else None
    have = declared(project.manifest, committed)
    if own := guard_npm.own_versions(members):
        wants = [want for want in wants if not guard_npm.local(want, own)]
    wants = [want for want in dict.fromkeys(wants) if not _covered(want, have, kind)]
    if len(wants) > AT_ONCE and not late:
        return _reply("deny", f"That adds {len(wants)} libraries at once. Add at most {AT_ONCE} at a time, so each one can be tried.")
    refused, unsure, fine, offered = [], [], [], False
    for want in wants:
        try:
            kind.library(want)  # an address or an option in a list isn't something Taster can look up
        except ValueError as problem:
            if kind is JAVASCRIPT:
                reason = "package.json has a dependency that isn't a library name and version on npm"
                if not late:
                    return _cannot(Unclear(reason))
                unsure.append(reason)
            else:
                unsure.append(f"{want}: Taster couldn't finish its check ({problem}).")
            continue
        try:
            verdict, headline, instead = _judge(project, want, consider, memory)
        except (TrialError, ServiceError, ProjectError, ValueError) as problem:
            unsure.append(f"{want}: Taster couldn't finish its check ({problem}).")
            continue
        if verdict == REFUSE:
            refused.append(f"{want}: don't add it. {headline}.")
            offered = offered or TRIED in headline
        elif verdict != ADD:
            unsure.append(f"{want}: needs a person to decide. {headline}.")
        elif instead:
            refused.append(f"{want}: not this version. {headline}. Use {instead!r} instead; Taster has already tried it with this project.")
            offered = True
        else:
            fine.append(f"{want}: {headline}.")
    advice = "" if offered else " Don't look for a way around this. Pick another library, write the few lines yourself, or tell the person."
    if late:
        return _afterwards(event, refused, unsure, advice)
    if refused:
        return _reply("deny", " ".join(refused + unsure) + advice)
    if unsure:
        return _reply("ask", " ".join(unsure))
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "Taster: " + " ".join(fine)}} if fine else None


def _cannot(problem: Unclear) -> dict:
    return _reply("deny", f"Taster can't check this install: {problem}. Add libraries by name, in one plain command.")


def _writes_a_list(command: str, files: list[str]) -> bool:
    """Whether the same command also changes a list it installs from. Then a new library would be in before it was seen."""
    rest = re.sub(r"(-\w*r|--requirements?)[ =]?\S+", "", command)
    if _WRITES.search(command) and re.search(r"pyproject\.toml|requirements[\w.-]*\.txt", rest):
        return True
    names = [re.escape(f.rsplit("/", 1)[-1]) for f in files]
    return any(re.search(rf"(>|\btee\b|\s-i\b|\b(cp|mv|curl|wget)\b)[^\n;&|]*{name}", rest) for name in names)


def _afterwards(event: dict, refused: list[str], unsure: list[str], advice: str) -> dict | None:
    """After a command, or when the agent wants to stop: send it back over a refused library.

    When it stops a second time with the library still there, the person is told instead, so it can't go round forever.
    """
    if refused and not event.get("stop_hook_active"):
        reason = "The project file now names a library Taster refuses. Take it out of the file and uninstall it. "
        return {"decision": "block", "reason": reason + " ".join(refused) + advice}
    if event.get("hook_event_name") == "Stop" and (refused or unsure):
        return {"systemMessage": "Taster: look at this before you commit. " + " ".join(refused + unsure)}
    return None


TRIED = "Taster has already tried it with this project"


def _another(report: Report) -> str:
    """What to tell the agent about a replacement. Only one that passed everything is a clear "use this"."""
    note = f". {report.instead_note}" if report.instead_note else ""
    if not report.instead:
        return note
    other = report.instead
    who = f"{', '.join(p['name'] for p in other.projects[:3])} made the same move"
    if other.report.verdict == ADD:
        return (f". Use {other.report.to_add!r} instead: {TRIED}, and {who}. "
                f"It is a different library, so write the code for {other.name}{note}")
    return f". {other.name} may do instead ({who}), but a person has to decide: {other.report.headline}{note}"


def _judge(project: Project, want: str, consider: Callable[[Project, str], Report], memory: "Memory | None") -> tuple[str, str, str]:
    """(verdict, reason, the version to use instead of the one asked for)."""
    if memory and (known := memory.get(project, want)):
        return known
    report = consider(project, want)
    moved = report.verdict == ADD and bool(report.skipped)  # the version asked for was turned down on the way
    result = (report.verdict, report.skipped[0] if moved else report.headline, report.requirement if moved else "")
    if report.skipped and not moved:  # whatever the newer one turns out to be, the one asked for is known to be bad
        later = "" if report.verdict == REFUSE else f". A newer version may be fine, but a person has to decide: {report.headline}"
        result = (REFUSE, report.skipped[0] + later, "")
    if result[0] == REFUSE or report.instead or report.instead_note:
        result = (REFUSE if report.instead and report.instead.report.verdict == ADD else result[0], result[1] + _another(report), "")
    if memory and report.instead and report.instead.report.verdict == ADD:
        other = report.instead.report
        version = next((p.version for p in other.packages if project.kind.key(p.name) == project.kind.key(other.want)), "")
        memory.put(project, other.requirement, (ADD, other.headline, ""), version)
    if memory and (report.verdict == REFUSE or all(event.ok for event in report.events)):
        name = _parts(want, project.kind)[0]
        tried = next((p.version for p in report.packages if project.kind.key(p.name) == project.kind.key(name)), "")
        memory.put(project, want, result, tried)
        if moved:
            memory.put(project, report.requirement, (ADD, report.headline, ""), tried)
    return result


def _parts(want: str, kind: Kind = PYTHON) -> tuple[str, str]:
    """'lib[extra] >= 2' -> ('lib', '>=2')."""
    if kind is JAVASCRIPT:
        name = guard_npm.name(want)
        spec = want[len(name) + 1:]
        return name, "" if spec == "latest" else spec
    match = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)?(?:\[[^\]]*\])?(.*)", want.replace(" ", ""))
    return match[1] or "", match[2]


def _covers(entry: dict, want: str, spec: str, kind: Kind = PYTHON) -> bool:
    """Whether pip or npm would bring the same release for this request as for one that was answered before."""
    if not entry["tried"]:
        return entry["answer"][0] == REFUSE and not _parts(entry["want"], kind)[1]  # there is no such library, whatever version is asked for
    if kind is JAVASCRIPT:
        return semver.admits(spec, entry["tried"]) and (not _parts(entry["want"], kind)[1] or semver.exact(spec))
    if not _extras(want) <= _extras(entry["want"]) or not admits(spec, entry["tried"]):
        return False
    newest = all(part.startswith(">") for part in _parts(entry["want"])[1].split(",") if part)  # nothing held pip back then
    return newest or bool(re.fullmatch(r"={2,3}[^*]+", spec))


def _extras(want: str) -> set[str]:
    found = re.search(r"\[([^\]]*)\]", want)
    return {key(e.strip()) for e in found[1].split(",") if e.strip()} if found else set()


def _canonical(want: str, kind: Kind) -> str:
    return guard_npm.canonical(want) if kind is JAVASCRIPT else want.replace(" ", "")


def _covered(want: str, have: dict[str, str], kind: Kind = PYTHON) -> bool:
    """Whether this is a library the project already names, asked for without a different version."""
    name = _parts(want, kind)[0]
    line = have.get(kind.key(name))
    return line is not None and (want == name or _canonical(want, kind) == _canonical(line, kind))


def _project_folder(where: Path, kind: Kind = PYTHON) -> Path:
    files = ("package.json",) if kind is JAVASCRIPT else ("pyproject.toml", "requirements.txt")
    start = where if where.is_dir() else where.parent
    for folder in (start, *start.parents):
        if any((folder / file).is_file() for file in files):
            return folder
        if (folder / ".git").exists():
            break
    raise ProjectError(f"no {' or '.join(files)} here")


def _reply(decision: str, reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision, "permissionDecisionReason": reason[:4000]}}


def protect(folder: Path, codex: bool = False) -> Path:
    """Add the guard to the selected project settings without replacing other hooks."""
    path = folder / (".codex/hooks.json" if codex else ".claude/settings.json")
    if path.parent.is_symlink() or path.is_symlink() or path.exists() and path.stat().st_nlink != 1:
        raise ProjectError("can't put hooks in a linked settings file or folder")
    try:
        settings = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        hooks = settings.setdefault("hooks", {})
        tools = "^(Bash|apply_patch)$"
        for event, matcher in (("PreToolUse", tools if codex else "Bash|Write|Edit|MultiEdit"),
                               ("PostToolUse", tools if codex else "Bash"), ("Stop", "")):
            groups = hooks.setdefault(event, [])
            if not isinstance(groups, list):
                raise ValueError
            if any(g.get("matcher", "") == matcher and any(h.get("command") == "taster guard" and h.get("type") == "command"
                   for h in g.get("hooks", [])) for g in groups):
                continue
            run = {"type": "command", "command": "taster guard", "timeout": 300}
            if not codex and event == "PreToolUse":
                run["onFailure"] = "block"
            groups.append({**({"matcher": matcher} if matcher else {}), "hooks": [run]})
    except (ValueError, TypeError, AttributeError) as error:
        raise ProjectError(f"{path} isn't settings Taster can add to") from error
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    return path


def has_commits(folder: Path) -> bool:
    try:
        kind = JAVASCRIPT if (folder / "package.json").is_file() else PYTHON
        return Project.load(folder, kind=kind).committed_text("pyproject.toml") is not None
    except ProjectError:
        return True  # that has its own message


class Memory:
    """Answers from the last day, for one project with one list of libraries.

    An answer about a version also holds for a differently written request that would give the same version,
    so `lib`, once tried, isn't tried again when the agent writes `lib>=2` into the project file.
    """

    def __init__(self, path: Path | None = None):
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        self.path = path or base / "taster" / "answers.json"

    def get(self, project: Project, want: str) -> tuple[str, str, str] | None:
        name, spec = _parts(want, project.kind)
        known = [e for e in self._read().get(self._id(project), []) if e["name"] == project.kind.key(name) and time.time() - e["at"] < REMEMBER_SECONDS]
        exact = next((e for e in known if e["want"] == _canonical(want, project.kind)), None)
        if exact:
            return tuple(exact["answer"])
        same = next((e for e in known if not e["answer"][2] and _covers(e, want, spec, project.kind)), None)
        return tuple(same["answer"]) if same else None

    def put(self, project: Project, want: str, result: tuple[str, str, str], tried: str) -> None:
        now, known = time.time(), self._read()
        known = {i: kept for i, entries in known.items() if (kept := [e for e in entries if now - e["at"] < REMEMBER_SECONDS])}
        entry = {"at": now, "want": _canonical(want, project.kind), "name": project.kind.key(_parts(want, project.kind)[0]), "tried": tried, "answer": list(result)}
        known.setdefault(self._id(project), []).insert(0, entry)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fresh = self.path.with_suffix(f".{os.getpid()}")
        fresh.write_text(json.dumps(known), encoding="utf-8")
        fresh.replace(self.path)

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _id(project: Project) -> str:
        fingerprint = hashlib.sha256(f"{project.kind}\0{project.root}\0".encode())
        # npm's installation depends on lock files and workspace manifests too.
        fingerprint.update(project.shape() if project.kind is JAVASCRIPT else project.manifest_text().encode())
        return fingerprint.hexdigest()
