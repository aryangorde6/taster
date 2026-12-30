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
from pathlib import Path

from .agent import ADD, REFUSE, Report
from .project import Project, ProjectError
from .services import ServiceError
from .trial import TrialError, key

AT_ONCE = 3
REMEMBER_SECONDS = 24 * 3600
MANIFESTS = re.compile(r"^(pyproject\.toml|requirements[\w.-]*\.txt)$")
_ENDS = {";", "&&", "||", "|", "&", "(", ")", "\n"}
_ADDS = re.compile(r"\b(pip3?|uv|poetry|pdm|pipenv)\b[^\n;&|]*(\b(install|add)\b|\s--with\b)")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[^\]]*\])?\s*([<>=!~]=?=?[^;]*)?$")
# Options that take a value, so the value isn't read as a library.
_VALUED = {
    "-r", "--requirement", "-c", "--constraint", "-i", "--index-url", "--extra-index-url", "--index", "--default-index", "-f", "--find-links",
    "-t", "--target", "--prefix", "--root", "--python", "-p", "--group", "-G", "--optional", "--extra", "-E", "--platform", "--python-version",
    "--project", "--directory", "--cache-dir", "--upgrade-strategy", "--only-binary", "--no-binary", "--timeout", "--retries", "--package",
}
# Options that fetch from somewhere other than PyPI, which is all Taster can check.
_ELSEWHERE = {"-i", "--index-url", "--extra-index-url", "--index", "--default-index", "-f", "--find-links"}


class Unclear(Exception):
    """The command adds something, but not in a way Taster can check."""


def libraries(command: str) -> list[str]:
    """The libraries a shell command would add, by name. Files and the project itself are not counted here."""
    if not _ADDS.search(command):
        return []
    try:
        lexer = shlex.shlex(command.replace("\\\n", " ").replace("\n", " ; "), posix=True, punctuation_chars=";&|()")
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError as error:
        raise Unclear("the command couldn't be read") from error
    found, part = [], []
    for word in [*words, ";"]:
        if word in _ENDS or set(word) <= set(";&|()"):
            found += _from_part(part)
            part = []
        else:
            part.append(word)
    if not found and re.search(r"(\$\(|`|\beval\b|\b(ba|z)?sh\s+-c\b|\bxargs\b)", command):
        raise Unclear("the install is wrapped inside another command")
    return found


def _from_part(words: list[str]) -> list[str]:
    while words and (re.match(r"^\w+=", words[0]) or words[0] in ("sudo", "env", "time", "exec", "command", "nohup")):
        words = words[1:]
    if not words:
        return []
    program, rest = words[0].rsplit("/", 1)[-1], words[1:]
    if re.fullmatch(r"python[\d.]*|py", program) and rest[:2] == ["-m", "pip"]:
        program, rest = "pip", rest[2:]
    if program == "uv" and rest[:1] == ["pip"]:
        program, rest = "pip", rest[1:]
    if program == "uv" and rest[:1] == ["run"]:
        return _from_uv_run(rest[1:])
    adds = {"pip": "install", "uv": "add", "poetry": "add", "pdm": "add", "pipenv": "install"}
    program = "pip" if re.fullmatch(r"pip[\d.]*", program) else program
    if program not in adds:
        return []
    verb = next((i for i, w in enumerate(rest) if not w.startswith("-")), None)
    if verb is None or rest[verb] != adds[program]:
        return []
    found, skip = [], False
    for word in rest[verb + 1:]:
        if skip:
            skip = False
        elif word.startswith("-"):
            name = word.split("=", 1)[0]
            if name in _ELSEWHERE:
                raise Unclear("it installs from somewhere other than PyPI")
            skip = name in _VALUED and "=" not in word
            if name in ("-e", "--editable"):
                skip = True
        elif re.match(r"^\.{0,2}/|^\.{1,2}(\[|$)", word):
            continue  # the project itself, or a folder in it
        elif "://" in word or "@" in word or word.endswith((".whl", ".tar.gz", ".zip")):
            raise Unclear(f"{word} doesn't come from PyPI by name")
        elif _NAME.match(word):
            found.append(word)
        else:
            raise Unclear(f"{word!r} isn't a plain library name")
    return found


def _from_uv_run(rest: list[str]) -> list[str]:
    """`uv run --with x python app.py` uses x without adding it to the project. It still runs here."""
    found, i = [], 0
    while i < len(rest) and rest[i].startswith("-"):
        name, _, value = rest[i].partition("=")
        if name in ("--with", "--with-editable", "--with-requirements"):
            if name != "--with":
                raise Unclear(f"{name} can't be checked")
            if not value:
                i += 1
                value = rest[i] if i < len(rest) else ""
            found += [part for part in value.split(",") if part]
        elif name in _VALUED and not value:
            i += 1
        i += 1
    return found + _from_part(rest[i:])


def declared(name: str, text: str) -> dict[str, str]:
    """The libraries a manifest names: {plain name: the line as written}."""
    if name.endswith(".toml"):
        try:
            project = tomllib.loads(text).get("project", {})
        except tomllib.TOMLDecodeError:
            return {}
        lines = [*project.get("dependencies", []), *[d for group in project.get("optional-dependencies", {}).values() for d in group]]
    else:
        lines = [line.split("#", 1)[0].strip() for line in text.splitlines()]
        lines = [line for line in lines if line and not line.startswith("-")]
    return {key(m[0]): line for line in lines if (m := re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", line))}


def from_edit(tool_input: dict) -> list[str]:
    """The libraries an edit of pyproject.toml or requirements.txt would add."""
    path = Path(tool_input.get("file_path", ""))
    if not MANIFESTS.match(path.name):
        return []
    before = path.read_text(encoding="utf-8") if path.is_file() else ""
    after = tool_input["content"] if "content" in tool_input else before
    for change in tool_input.get("edits") or [tool_input]:
        if change.get("old_string"):
            after = after.replace(change["old_string"], change.get("new_string", ""), -1 if change.get("replace_all") else 1)
    have, wanted = declared(path.name, before), declared(path.name, after)
    fresh = [line for name, line in wanted.items() if have.get(name) != line and name not in _own_name(after)]
    return [re.sub(r"\s*;.*$", "", line) for line in fresh]


def _own_name(text: str) -> set[str]:
    match = re.search(r'(?m)^name\s*=\s*["\']([^"\']+)', text)
    return {key(match[1])} if match else set()


def answer(event: dict, consider: Callable[[Project, str], Report], memory: "Memory | None" = None) -> dict | None:
    """The reply for one tool call: None to let it through untouched, or a decision with the reason."""
    tool, tool_input = event.get("tool_name", ""), event.get("tool_input") or {}
    try:
        wants = libraries(tool_input.get("command", "")) if "command" in tool_input else from_edit(tool_input)
    except Unclear as problem:
        return _reply("deny", f"Taster can't check this install: {problem}. Add libraries by name, in one plain command.")
    except (OSError, UnicodeDecodeError, KeyError) as problem:
        return _reply("ask", f"Taster couldn't read this change to the project's libraries: {type(problem).__name__}")
    if not wants:
        return None
    if len(wants) > AT_ONCE:
        return _reply("deny", f"That adds {len(wants)} libraries at once. Add at most {AT_ONCE} at a time, so each one can be tried.")
    where = Path(tool_input.get("file_path") or event.get("cwd") or ".").resolve()
    try:
        project = Project.load(_project_folder(where))
    except ProjectError as problem:
        return _reply("ask", f"Taster has no project to try this in: {problem}")
    have = declared(project.manifest, (project.root / project.manifest).read_text(encoding="utf-8"))
    refused, unsure, fine, offered = [], [], [], False
    for want in wants:
        if "command" in tool_input and _covered(want, have):
            continue  # already one of the project's own libraries
        try:
            verdict, headline, instead = _judge(project, want, consider, memory)
        except (TrialError, ServiceError, ProjectError, ValueError) as problem:
            unsure.append(f"{want}: Taster couldn't finish its check ({problem})")
            continue
        if verdict == REFUSE:
            refused.append(f"{want}: don't add it. {headline}.")
        elif verdict != ADD:
            unsure.append(f"{want}: needs a person to decide. {headline}.")
        elif instead:
            refused.append(f"{want}: not this version. Use {instead!r} instead; Taster has already tried it with this project.")
            offered = True
        else:
            fine.append(f"{want}: {headline}.")
    if refused:
        advice = "" if offered else " Don't look for a way around this. Pick another library, write the few lines yourself, or tell the person."
        return _reply("deny", " ".join(refused + unsure) + advice)
    if unsure:
        return _reply("ask", " ".join(unsure))
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "Taster: " + " ".join(fine)}} if fine else None


def _judge(project: Project, want: str, consider: Callable[[Project, str], Report], memory: "Memory | None") -> tuple[str, str, str]:
    """(verdict, reason, the version to use instead of the one asked for)."""
    if memory and (known := memory.get(project, want)):
        return known
    report = consider(project, want)
    moved = report.verdict == ADD and bool(report.skipped)  # the version asked for was turned down on the way
    result = (report.verdict, report.headline, report.requirement if moved else "")
    if memory and report.verdict in (ADD, REFUSE):
        memory.put(project, want, result)
        if moved:
            memory.put(project, report.requirement, (ADD, report.headline, ""))
    return result


def _covered(want: str, have: dict[str, str]) -> bool:
    """Whether this is a library the project already names, asked for without a different version."""
    name = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", want)[0]
    line = have.get(key(name))
    return line is not None and (want == name or want.replace(" ", "") == line.replace(" ", ""))


def _project_folder(where: Path) -> Path:
    start = where if where.is_dir() else where.parent
    for folder in (start, *start.parents):
        if (folder / "pyproject.toml").is_file() or (folder / "requirements.txt").is_file():
            return folder
        if (folder / ".git").exists():
            break
    raise ProjectError("no pyproject.toml or requirements.txt here")


def _reply(decision: str, reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision, "permissionDecisionReason": reason[:4000]}}


class Memory:
    """Answers from the last day, so asking twice about the same library and the same project is instant."""

    def __init__(self, path: Path | None = None):
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        self.path = path or base / "taster" / "answers.json"

    def get(self, project: Project, want: str) -> tuple[str, str, str] | None:
        entry = self._read().get(self._id(project, want))
        return tuple(entry["answer"]) if entry and time.time() - entry["at"] < REMEMBER_SECONDS else None

    def put(self, project: Project, want: str, result: tuple[str, str, str]) -> None:
        known = {k: v for k, v in self._read().items() if time.time() - v["at"] < REMEMBER_SECONDS}
        known[self._id(project, want)] = {"at": time.time(), "answer": list(result)}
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
    def _id(project: Project, want: str) -> str:
        manifest = (project.root / project.manifest).read_bytes()
        return hashlib.sha256(b"\0".join([str(project.root).encode(), manifest, want.replace(" ", "").encode()])).hexdigest()
