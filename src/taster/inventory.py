"""The project's own requirements and the installed packages behind each one."""

from __future__ import annotations

import json
import re
import shlex
import tomllib
from dataclasses import dataclass, field, replace

from . import npm
from .kinds import JAVASCRIPT, PYTHON
from .project import Project, ProjectError, npm_manifest, package_json
from .trial import Package, TrialError

_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
_NAME = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _lists(data):
    project = data.get("project", {})
    return [project.get("dependencies", []), *project.get("optional-dependencies", {}).values(),
            *data.get("dependency-groups", {}).values()]


def declared(project: Project) -> dict[str, str]:
    """One spelling per direct dependency, including optional and development lists."""
    text = project.manifest_text()
    if project.kind is JAVASCRIPT:
        data = package_json(text.removeprefix("\ufeff"))
        names = [name for section in _SECTIONS for name in data.get(section, {})]
    else:
        lines = (text.splitlines() if project.manifest != "pyproject.toml" else
                 [line for group in _lists(tomllib.loads(text)) for line in group if isinstance(line, str)])
        names = [match[1] for line in lines if (match := _NAME.match(line))]
    if any(project.kind.library(name)[1] != name for name in names):
        raise ProjectError("invalid dependency name")
    return {project.kind.key(n): n for n in names}


def include_extras(project: Project, names: set[str]) -> Project:
    """The usual test install can leave a library in an optional group out."""
    if project.manifest != "pyproject.toml":
        return project
    groups = _lists(tomllib.loads(project.manifest_text()))
    extra = [line for group in groups[1:] for line in group if isinstance(line, str)
             and (m := _NAME.match(line)) and PYTHON.key(m[1]) in names]
    return replace(project, install=project.install + "".join(" " + shlex.quote(line) for line in extra))


def swap(project: Project, old: str, requirement: str) -> bytes:
    text = project.manifest_text()
    name, _, spec = project.kind.library(requirement).groups()
    if project.kind.key(name) in declared(project):
        raise ProjectError(f"{name} is already listed in {project.manifest}")
    if project.kind is JAVASCRIPT:
        data = package_json(text.encode())
        for section in _SECTIONS:
            if old in data.get(section, {}):
                data[section] = {name if n == old else n: spec if n == old else s for n, s in data[section].items()}
        if old in data.get("peerDependenciesMeta", {}):
            meta = data["peerDependenciesMeta"]
            meta[name] = meta.pop(old)
        return npm_manifest(text, data).encode()

    def change(line):
        m = _NAME.match(line)
        if not m or PYTHON.key(m[1]) != PYTHON.key(old):
            return line
        body = re.split(r";|\s+#|[\r\n]", line, maxsplit=1)[0].rstrip()
        try:
            PYTHON.library(body)
        except ValueError:
            raise ProjectError(f"can't safely change the requirement for {old}") from None
        return line[:m.start(1)] + requirement + line[len(body):]

    if project.manifest != "pyproject.toml":
        return "".join(change(line) for line in text.splitlines(keepends=True)).encode()
    # Try one quoted value at a time. Only accept edits that reproduce the
    # intended parsed table, even with identical text in comments or metadata.
    expected = tomllib.loads(text)
    for group in _lists(expected):
        for i, line in enumerate(group):
            if not isinstance(line, str) or line == change(line):
                continue
            group[i] = change(line)
            for match in re.finditer(r"""(["'])""" + re.escape(line) + r"\1", text):
                edited = text[:match.start()+1] + group[i] + text[match.end()-1:]
                if tomllib.loads(edited) == expected:
                    text = edited
                    break
            else:
                raise ProjectError("couldn't change the dependency without changing other settings")
    return text.encode()


@dataclass
class Inventory:
    packages: dict[str, Package]  # npm installation paths or normalized Python names
    edges: dict[str, list[str]]
    modules: dict[str, list[str]] = field(default_factory=dict)

    def tree(self, name: str, kind) -> list[Package]:
        path = "node_modules/" + name if kind is JAVASCRIPT else kind.key(name)
        return self.at(path)

    def at(self, path: str) -> list[Package]:
        todo, found = [path], {}
        while todo:
            current = todo.pop()
            if current in found or current not in self.packages:
                continue
            found[current] = self.packages[current]
            todo.extend(self.edges.get(current, []))
        return list(found.values())


def npm_tree(lock: dict) -> Inventory:
    packages, edges = {}, {}
    for path, info in lock["packages"].items():
        if "node_modules/" not in path or info.get("link"):
            continue
        if item := npm.lock_package(path, info):
            packages[path] = item
    for path in packages:
        info = lock["packages"][path]
        edges[path] = []
        for section in ("dependencies", "optionalDependencies", "peerDependencies"):
            for name in info.get(section, {}):
                parent = path + "/"
                while True:
                    target = parent + "node_modules/" + name
                    if target in packages:
                        edges[path].append(target)
                        break
                    if not parent:
                        if section == "dependencies" and name not in info.get("optionalDependencies", {}):
                            raise TrialError("npm's lock file is missing a required dependency")
                        break
                    parent = parent.rpartition("node_modules/")[0]
    return Inventory(packages, edges)


# Run only inside the clean machine. Distribution names can differ from imports.
_INSPECT = """
import importlib.metadata as md, json
print(json.dumps([[
    d.name, d.version, d.requires or [], d.metadata.get_all("Project-URL", []),
    d.metadata.get("Home-page", ""), (d.metadata.get_payload() or "")[:60000]
] for d in md.distributions()] + [md.packages_distributions()]))
"""


def installed(machine, lock=None) -> Inventory:
    if machine.kind is JAVASCRIPT:
        return npm_tree(machine.before if lock is None else lock)
    step = machine._run("/work/venv/bin/python -I -c " + shlex.quote(_INSPECT), limit=20_000_000)
    if not step.ok:
        raise TrialError("couldn't list installed Python packages")
    rows = json.loads(step.output)
    modules, packages, edges = {}, {}, {}
    for module, owners in rows.pop().items():
        for owner in owners:
            modules.setdefault(PYTHON.key(owner), []).append(module)
    installed_names = {PYTHON.key(r[0]) for r in rows}
    for name, version, requires, links, homepage, words in rows:
        key = PYTHON.key(name)
        urls = tuple([link.split(",", 1)[-1].strip() for link in links] + [homepage])
        packages[key] = Package(name, version, links=urls, description=words)
        edges[key] = [PYTHON.key(m[1]) for line in requires if (m := _NAME.match(line))]
        for line in requires:
            if ";" not in line and (m := _NAME.match(line)) and PYTHON.key(m[1]) not in installed_names:
                raise TrialError("an installed library is missing a required dependency")
    return Inventory(packages, edges, modules)


def newer(machine, main, problems):
    """Only suggest an upgrade for a known fix or a newer, non-deprecated npm release."""
    fixes = [p.fixed_in for p in problems if p.package == main.name and p.fixed_in]
    if main.kind is PYTHON:
        if fixes and all(p.fixed_in and p.package == main.name for p in problems):
            return max(fixes, key=PYTHON.order)
        return ""
    if not main.deprecated and not fixes and not any(p.package != main.name for p in problems):
        return ""
    packages, step = machine.resolve(main.name + "@latest")
    if not step.ok or not packages:
        raise TrialError(f"couldn't check the latest release of {main.name}")
    latest = packages[0]
    if latest.deprecated or JAVASCRIPT.order(latest.version) <= JAVASCRIPT.order(main.version):
        return ""
    if any(JAVASCRIPT.order(v) > JAVASCRIPT.order(latest.version) for v in fixes):
        return ""
    nested = [p for p in problems if p.source == "OSV" and p.package != main.name]
    if nested:
        tree = npm_tree(json.loads(machine.lock_text)).tree(main.name, JAVASCRIPT)
        for problem in nested:
            if any(p.name == problem.package and (not problem.fixed_in or
                   JAVASCRIPT.order(p.version) < JAVASCRIPT.order(problem.fixed_in)) for p in tree):
                return ""
    if any(p.source == "OSV" and not p.fixed_in and p.package == main.name for p in problems):
        return ""
    return latest.version
