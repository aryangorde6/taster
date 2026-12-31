"""Read Python dependency lists without passing unknown pip options to the installer."""

from __future__ import annotations

import os
import re
import shlex
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import inventory
from .kinds import PYTHON
from .project import Project, _FOR_TESTS_FILES

_EDITABLE = re.compile(r"(?:-e\s*|--editable[=\s]+)(\.(?:\[[\w.,-]+\])?)$")
_INCLUDE = re.compile(r"(?:-r\s*|--requirement[=\s]+)(.+)$")


@dataclass
class Lists:
    names: dict[str, str] = field(default_factory=dict)
    files: dict[str, set[str]] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    arguments: list[str] = field(default_factory=list)

    def add(self, path, name):
        key = PYTHON.key(name)
        self.names.setdefault(key, name)
        self.files[path].add(key)

    def prepare(self, project: Project, names: set[str]) -> Project:
        if not self.files:
            return project
        if set(self.files) == {"pyproject.toml"}:
            return inventory.include_extras(project, names)
        # Explicit arguments keep unsupported lines (including custom indexes)
        # out of the trial. Do not install from a partly understood file.
        args = self.arguments.copy()
        if "-e" not in args and project.manifest == "pyproject.toml" and "-e" in shlex.split(project.install):
            args += ["-e", "."]
        if "pytest" not in self.names:
            args.append("pytest")
        return replace(project, install="pip install " + shlex.join(args))


def read(project: Project) -> Lists:
    if project.kind is not PYTHON:
        return Lists(inventory.declared(project))
    result = Lists()
    snapshot = {name: data for name, data, _ in project.snapshot} if project.snapshot is not None else None

    def contents(name):
        if snapshot is not None:
            return snapshot[name].decode("utf-8-sig") if name in snapshot else None
        path = project.root / name
        if not path.resolve().is_relative_to(project.root) or path.is_symlink():
            raise ValueError
        return path.read_text(encoding="utf-8-sig") if path.is_file() else None

    def problem(path, number, why):
        result.problems.append(f"{path} line {number}: {why}")

    def visit(path, text, parents):
        result.files[path] = set()
        for number, raw in enumerate(text.splitlines(), 1):
            line = re.sub(r"(^|\s)#.*", "", raw).strip()
            if not line:
                continue
            if match := _EDITABLE.fullmatch(line):
                result.arguments += ["-e", match[1]]
                continue
            if match := _INCLUDE.fullmatch(line):
                try:
                    target, = shlex.split(match[1])
                    child = Path(os.path.normpath(Path(path).parent / target))
                    name = str(child)
                    if (Path(target).is_absolute() or ".." in child.parts or name in parents or len(parents) >= 50
                            or not name.isprintable() or any(part.startswith(".") for part in child.parts)):
                        raise ValueError
                    if name not in result.files:
                        other = contents(name)
                        if other is None:
                            raise ValueError
                        visit(name, other, parents | {name})
                except (ValueError, OSError, RuntimeError):
                    problem(path, number, "couldn't follow this requirement file inside the project")
                continue
            if line.startswith("-"):
                option = line.split()[0].split("=")[0]
                problem(path, number, option if option in ("--hash", "--index-url", "--extra-index-url") else "unsupported pip option")
                continue
            body = re.split(r"\s+--", line, maxsplit=1)[0]
            if body != line:
                problem(path, number, "unsupported pip option or hash")
            body = body.removesuffix("\\").strip()
            try:
                name = PYTHON.library(body.partition(";")[0])[1]
            except ValueError:
                problem(path, number, "couldn't read this requirement")
                continue
            result.add(path, name)
            result.arguments.append(body)

    for filename in ("requirements.txt", *_FOR_TESTS_FILES):
        if filename not in result.files and (text := contents(filename)) is not None:
            visit(filename, text, {filename})
    config = contents("pyproject.toml")
    if config is not None:
        data = tomllib.loads(config)
        result.files["pyproject.toml"] = set()
        for group in inventory._lists(data):
            for line in group:
                if isinstance(line, str) and (m := inventory._NAME.match(line)):
                    result.add("pyproject.toml", m[1])
                    result.arguments.append(line)
    return result
