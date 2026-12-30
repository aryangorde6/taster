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
from .checks import admits
from .project import Project, ProjectError
from .services import ServiceError
from .trial import TrialError, key

AT_ONCE = 3
REMEMBER_SECONDS = 24 * 3600
MANIFESTS = re.compile(r"^(pyproject\.toml|requirements[\w.-]*\.txt)$")
_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n(.*?)\n[ \t]*\2(?=\n|$)", re.S)
_WRITES = re.compile(r"\bsed\s+[^\n;|]*-i|>\s*['\"]?[\w./-]*(pyproject\.toml|requirements)|\btee\b|write_text|\bopen\(|\.write\(|\bpatch\b|git apply|perl\s+-\S*i")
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


_ITSELF = re.compile(
    r"\b(pip[\d.]*\s[^\n;&|]*\binstall\b[^\n;&|]*(\s-e\b|--editable|\s-r\s*\S|--requirement|\s['\"]?\.)"
    r"|(uv|poetry|pdm|pipenv)\s+(sync|install|run|lock))")


class Unclear(Exception):
    """The command adds something, but not in a way Taster can check."""


def libraries(command: str) -> list[str]:
    """The libraries a shell command would add, by name. Files and the project itself are not counted here."""
    if not _ADDS.search(command):
        return []
    for body in _HEREDOC.finditer(command):  # a script fed to a shell runs; any other text is only text
        line = command[command.rfind("\n", 0, body.start()) + 1:body.start()]
        if re.search(r"\b(ba|z|da)?sh\b", line) and _ADDS.search(body[4]):
            raise Unclear("the install is inside a script")
    command = _HEREDOC.sub(lambda m: m[3], command)
    try:
        lexer = shlex.shlex(command.replace("\\\n", " ").replace("\n", " ; "), posix=True, punctuation_chars=";&|()<>")
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError as error:
        raise Unclear("the command couldn't be read") from error
    found, part, skip = [], [], False
    for word in [*words, ";"]:
        if set(word) <= set(";&|()<>") and set(word) & set("<>"):  # a redirection: drop its number and its target
            if part and part[-1].isdigit():
                part.pop()
            skip = True
        elif skip and not set(word) <= set(";&|()"):
            skip = False
        elif set(word) <= set(";&|()"):
            found += _from_part(part)
            part, skip = [], False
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


def _after_edit(tool_input: dict) -> tuple[Path, str] | None:
    """The project file an edit touches, and the text it would have afterwards."""
    path = Path(tool_input.get("file_path", ""))
    if not MANIFESTS.match(path.name):
        return None
    after = tool_input["content"] if "content" in tool_input else path.read_text(encoding="utf-8") if path.is_file() else ""
    for change in tool_input.get("edits") or [tool_input]:
        if change.get("old_string"):
            after = after.replace(change["old_string"], change.get("new_string", ""), -1 if change.get("replace_all") else 1)
    return path, after


def _new_lines(name: str, now: str, committed: str) -> list[str]:
    """Libraries the project file names now that the last commit didn't."""
    have, wanted = declared(name, committed), declared(name, now)
    own = {key(m[1])} if (m := re.search(r'(?m)^name\s*=\s*["\']([^"\']+)', now)) else set()
    return [re.sub(r"\s*;.*$", "", line) for lib, line in wanted.items() if have.get(lib) != line and lib not in own]


def answer(event: dict, consider: Callable[[Project, str], Report], memory: "Memory | None" = None) -> dict | None:
    """The reply for one event: None to let it through untouched, or a decision with the reason."""
    late = event.get("hook_event_name") in ("PostToolUse", "Stop")  # a look at the result, not at a plan
    tool_input = {} if late else event.get("tool_input") or {}
    command = tool_input.get("command", "")
    itself = bool(command and _ITSELF.search(command))
    if itself and _WRITES.search(command) and re.search(r"pyproject\.toml|requirements[\w.-]*\.txt", re.sub(r"(-r|--requirement)[ =]?\S+", "", command)):
        return _reply("deny", "Taster: change the project file and install it in two separate commands, so a new library can be checked in between.")
    try:
        wants = libraries(command) if command else []
        edit = _after_edit(tool_input) if tool_input and not command else None
    except Unclear as problem:
        return _reply("deny", f"Taster can't check this install: {problem}. Add libraries by name, in one plain command.")
    except (OSError, UnicodeDecodeError, KeyError) as problem:
        return _reply("ask", f"Taster couldn't read this change to the project's libraries: {type(problem).__name__}")
    if not (wants or edit or itself or late):
        return None
    try:
        project = Project.load(_project_folder((edit[0] if edit else Path(event.get("cwd") or ".")).resolve())).as_committed()
    except ProjectError as problem:
        return _reply("ask", f"Taster has no project to try this in: {problem}") if wants else None
    committed = project.manifest_text()
    if edit:
        wants = _new_lines(project.manifest, edit[1], committed) if edit[0].name == project.manifest else _new_lines(edit[0].name, edit[1], "")
    elif itself or late:  # libraries may have been written into the project file some other way
        wants += _new_lines(project.manifest, (project.root / project.manifest).read_text(encoding="utf-8"), committed)
    have = declared(project.manifest, committed)
    wants = [want for want in dict.fromkeys(wants) if not _covered(want, have)]
    if len(wants) > AT_ONCE and not late:
        return _reply("deny", f"That adds {len(wants)} libraries at once. Add at most {AT_ONCE} at a time, so each one can be tried.")
    refused, unsure, fine, offered = [], [], [], False
    for want in wants:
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
        return (f". Use {other.report.requirement!r} instead: {TRIED}, and {who}. "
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
        version = next((p.version for p in other.packages if key(p.name) == key(other.want)), "")
        memory.put(project, other.requirement, (ADD, other.headline, ""), version)
    if memory and (report.verdict == REFUSE or all(event.ok for event in report.events)):
        name = _split(want)[0]
        tried = next((p.version for p in report.packages if key(p.name) == key(name)), "")
        memory.put(project, want, result, tried)
        if moved:
            memory.put(project, report.requirement, (ADD, report.headline, ""), tried)
    return result


def _split(want: str) -> tuple[str, str]:
    """'lib[extra] >= 2' -> ('lib', '>=2')."""
    match = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?(.*)", want.replace(" ", ""))
    return match[1], match[2]


def _covered(want: str, have: dict[str, str]) -> bool:
    """Whether this is a library the project already names, asked for without a different version."""
    name = _split(want)[0]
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


def protect(folder: Path) -> Path:
    """Switch the guard on for one project, in Claude Code's project settings. Other settings are kept."""
    path = folder / ".claude" / "settings.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        hooks = settings.setdefault("hooks", {})
        before, after, stop = (hooks.setdefault(name, []) for name in ("PreToolUse", "PostToolUse", "Stop"))
        if "taster guard" not in json.dumps(hooks):
            run = {"type": "command", "command": "taster guard", "timeout": 300}
            before.append({"matcher": "Bash|Write|Edit|MultiEdit", "hooks": [{**run, "onFailure": "block"}]})
            after.append({"matcher": "Bash", "hooks": [run]})
            stop.append({"hooks": [run]})
    except (ValueError, AttributeError) as error:
        raise ProjectError(f"{path} isn't settings Taster can add to") from error
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    return path


class Memory:
    """Answers from the last day, for one project with one list of libraries.

    An answer about a version also holds for a differently written request that would give the same version,
    so `lib`, once tried, isn't tried again when the agent writes `lib>=2` into the project file.
    """

    def __init__(self, path: Path | None = None):
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        self.path = path or base / "taster" / "answers.json"

    def get(self, project: Project, want: str) -> tuple[str, str, str] | None:
        name, spec = _split(want)
        known = [e for e in self._read().get(self._id(project), []) if e["name"] == key(name) and time.time() - e["at"] < REMEMBER_SECONDS]
        exact = next((e for e in known if e["want"] == want.replace(" ", "")), None)
        if exact:
            return tuple(exact["answer"])
        same = next((e for e in known if not e["answer"][2] and (not e["tried"] or admits(spec, e["tried"]))), None)
        return tuple(same["answer"]) if same else None

    def put(self, project: Project, want: str, result: tuple[str, str, str], tried: str) -> None:
        now, known = time.time(), self._read()
        known = {i: kept for i, entries in known.items() if (kept := [e for e in entries if now - e["at"] < REMEMBER_SECONDS])}
        entry = {"at": now, "want": want.replace(" ", ""), "name": key(_split(want)[0]), "tried": tried, "answer": list(result)}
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
        return hashlib.sha256(f"{project.root}\0{project.manifest_text()}".encode()).hexdigest()
