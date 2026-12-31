"""Read an apply_patch command in memory. Nothing here writes project files."""

from __future__ import annotations

import json
import re
import shlex
import tomllib
from pathlib import Path

from . import guard_npm, requirements

_HEADER = re.compile(r"\*\*\* (Add|Update|Delete) File: (.+)")
_MOVE = "*** Move to: "


def _path(where, value):
    path = where / value
    target = path.resolve()
    if not value.strip() or not target.is_relative_to(where) or target != path or ".." in path.parts:
        raise ValueError
    return target


def _find(lines, wanted, start, end=False):
    if not wanted:
        return len(lines) if end else start
    stop = len(lines) - len(wanted)
    for pos in range(max(start, stop) if end else start, stop + 1):
        if lines[pos:pos + len(wanted)] == wanted:
            return pos
    raise ValueError


def _apply(text, body):
    lines = text.splitlines()
    pos = i = 0
    output = []
    while i < len(body):
        header = body[i]
        if header == "@@" or header.startswith("@@ "):
            i += 1
            if header.startswith("@@ "):
                anchor = _find(lines, [header[3:]], pos)
                output.extend(lines[pos:anchor + 1])
                pos = anchor + 1
        old, new = [], []
        while i < len(body) and not body[i].startswith(("@@", "*** ")):
            line = body[i] or " "
            if line[0] not in " +-":
                raise ValueError
            if line[0] != "+":
                old.append(line[1:])
            if line[0] != "-":
                new.append(line[1:])
            i += 1
        if not old and not new:
            raise ValueError
        end = i < len(body) and body[i] == "*** End of File"
        if end:
            i += 1
        at = _find(lines, old, pos, end)
        output.extend(lines[pos:at])
        output.extend(new)
        pos = at + len(old)
    return "\n".join(output + lines[pos:]) + "\n"


def _validate(path, text):
    if path.name == "package.json":
        data = json.loads(text.removeprefix("\ufeff"))
        for section in guard_npm._LISTS:
            deps = data.get(section, {})
            if not isinstance(deps, dict) or not all(isinstance(v, str) for v in deps.values()):
                raise ValueError
    elif path.name == "pyproject.toml":
        data = tomllib.loads(text)
        project = data.get("project", {})
        groups = [project.get("dependencies", []), *project.get("optional-dependencies", {}).values(),
                  *data.get("dependency-groups", {}).values()]
        if any(not isinstance(group, list) for group in groups):
            raise ValueError


def edits(command, where: Path, is_list):
    """Reconstruct each destination list. A failed match can't be judged safely."""
    lines = command.strip().splitlines()
    if len(lines) < 3 or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        raise ValueError
    where = where.resolve()
    results, touched = {}, set()
    i = 1
    while i < len(lines) - 1:
        match = _HEADER.fullmatch(lines[i])
        if not match:
            raise ValueError
        action, name = match.groups()
        source = target = _path(where, name)
        i += 1
        if action == "Update" and lines[i].startswith(_MOVE):
            target = _path(where, lines[i][len(_MOVE):])
            i += 1
        if {source, target} & touched:
            raise ValueError
        touched.update((source, target))
        start = i
        while i < len(lines) - 1 and not _HEADER.fullmatch(lines[i]):
            if lines[i].startswith("*** ") and lines[i] != "*** End of File":
                raise ValueError
            i += 1
        body = lines[start:i]
        if not (is_list(target) or target.suffix in (".txt", ".in")) or action == "Delete":
            continue
        if action == "Add":
            if any(not line.startswith("+") for line in body):
                raise ValueError
            text = "\n".join(line[1:] for line in body) + "\n"
        else:
            if not source.is_file() or (not body and source == target):
                raise ValueError
            text = _apply(source.read_text(encoding="utf-8"), body)
        _validate(target, text)
        results[target] = text
    return _with_includes(results, where, is_list)


def _with_includes(results, where, is_list):
    """A new -r can activate a file that was already committed."""
    edits = {path: text for path, text in results.items() if is_list(path)}
    roots = [p for p in edits if p.name not in ("package.json", "pyproject.toml")]
    main = where / "requirements.txt"
    if any(p not in edits for p in results) and main.is_file() and main not in roots:
        roots.append(main)
    for path in roots:
        seen, active = set(), set()

        def expand(source):
            if source in active or len(seen) >= 50:
                raise ValueError
            if source in seen:
                return []
            seen.add(source)
            active.add(source)
            text = results.get(source)
            if text is None:
                if not source.is_file() or source.is_symlink():
                    raise ValueError
                text = source.read_text(encoding="utf-8")
            lines = []
            for raw in text.splitlines():
                line = re.sub(r"(^|\s)#.*", "", raw).strip()
                if match := requirements._INCLUDE.fullmatch(line):
                    name, = shlex.split(match[1])
                    child = (source.parent / name).resolve()
                    if not child.is_relative_to(where) or child.suffix not in (".txt", ".in"):
                        raise ValueError
                    lines.extend(expand(child))
                elif not requirements._EDITABLE.fullmatch(line):
                    lines.append(raw)
            active.remove(source)
            return lines

        expanded = expand(path)
        if seen.intersection(results):
            edits[path] = "\n".join(expanded)
    return edits
