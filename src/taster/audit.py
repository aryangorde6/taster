"""Check the project's existing libraries without page reads or replacement searches."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from . import checks, inventory
from .agent import Event, Taster
from .checks import BLOCK, NOTE, Finding
from .kinds import JAVASCRIPT
from .project import Project, package_json
from .services import ServiceError
from .trial import TrialError


@dataclass
class Row:
    name: str
    findings: list[Finding] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    fix: str = ""

    @property
    def blocked(self):
        return any(f.level == BLOCK for f in self.findings)

    def order(self):
        if self.blocked:
            for rank, word in enumerate(("listed as malicious", "a critical ", "a high ")):
                if any(f.source == "OSV" and word in f.text for f in self.findings):
                    return rank
            return 3
        return 4 if self.missing else 5

    def show(self):
        # The two worst reasons are enough to act on. Taster gives the rest when it looks at the library itself.
        worst = sorted(self.findings, key=lambda f: f.level != BLOCK)
        notes = [f.text if f.package == self.name or f.source != "OSV" else "brings " + f.text for f in worst]
        notes = list(dict.fromkeys(notes))
        if len(notes) > 2:
            notes[2:] = [f"{len(notes) - 2} more concern{'s' if len(notes) > 3 else ''}"]
        notes += self.missing
        label = "should go" if self.blocked else "needs a look"
        result = f"  {self.name} ({label})  " + ". ".join(dict.fromkeys(notes))
        if self.fix:
            result += f"\n    Try {self.fix}: taster add {self.name}"
        elif self.findings and not self.missing:
            result += f"\n    To replace it: taster replace {self.name}"
        return result


def _packages(project, machine):
    if project.kind is JAVASCRIPT and project.lock:
        lock = json.loads(project._contents()[project.lock][0])
        if "packages" in lock:
            manifest = package_json(project.manifest_text().encode())
            root = lock["packages"].get("", {})
            if any(root.get(section, {}) != manifest.get(section, {}) for section in inventory._SECTIONS):
                raise TrialError("the npm lock file and package.json list different requirements")
            machine.before = lock
            return inventory.npm_tree(lock)
    command = project.install
    if project.kind is JAVASCRIPT:
        command += " --ignore-scripts"
    if not machine.install_project(command).ok:
        raise TrialError("the project didn't install, so the versions aren't known")
    return inventory.installed(machine)


def _health(row, main, machine, services, records):
    if main.kind is JAVASCRIPT:
        try:
            main = machine.record(main)
        except (TrialError, ValueError, AttributeError):
            row.missing.append(f"npm gave no record for {main.pin}")
    row.findings += checks.withdrawn(main)
    repo = checks.github_repository(main)
    if not repo:
        row.missing.append("no GitHub repository to check")
    else:
        try:
            if repo not in records:
                records[repo] = services.repository(*repo)
            if not records[repo]:
                row.missing.append("GitHub couldn't find the repository")
            else:
                findings = checks.repository(main, records[repo])
                row.findings += [f for f in findings if f.level != NOTE]
                if any("doesn't say when" in f.text for f in findings):
                    row.missing.append("last change unknown")
        except ServiceError:
            row.missing.append("GitHub gave no answer")
    return main


def _inspect(names, trees, machine, services, say):
    start = time.monotonic()
    pins = list(dict.fromkeys((p.name, p.version) for tree in trees.values() for p in tree))
    try:
        answers = services.holes(pins) if pins else {}
    except ServiceError as error:
        answers = error.known
    say(Event(f"Look up {len(pins)} releases with OSV", all(k in answers for k in pins), time.monotonic() - start))
    rows, records = [], {}
    for i, name in enumerate(names.values(), 1):
        start = time.monotonic()
        tree = trees[name]
        row = Row(name)
        rows.append(row)
        if not tree or machine.kind.key(tree[0].name) != machine.kind.key(name):
            row.missing.append("couldn't identify the installed version")
            continue
        main = _health(row, tree[0], machine, services, records)
        known = {}
        for p in tree:
            k = (p.name, p.version)
            if isinstance(answers.get(k), list) and all(isinstance(v, dict) and isinstance(v.get("id"), str) for v in answers[k]):
                known[k] = p
            else:
                row.missing.append(f"OSV gave no answer for {p.pin}")
        row.findings += checks.holes(list(known.values()), answers)
        issues = [f for f in row.findings if f.source in ("OSV", "npm", "PyPI")]
        if issues:
            try:
                row.fix = inventory.newer(machine, main, issues)
            except (TrialError, ValueError):
                row.missing.append(f"couldn't check the latest release of {name}")
        say(Event(f"Check direct libraries ({i}/{len(names)})", not row.missing, time.monotonic() - start))
    return rows


def run(project: Project, services, say=lambda event: None):
    start = time.monotonic()
    if project.manifest == "requirements.txt" and any(
            line.strip() and not line.lstrip().startswith("#") and not line.lstrip()[0].isalnum()
            for line in project.manifest_text().splitlines()):
        return 2, "Check incomplete: requirements.txt contains an option or an indirect requirement"
    names = inventory.declared(project)
    if not names:
        return 0, "No direct libraries listed"
    project = inventory.include_extras(project, set(names))
    try:
        say(Event("Read the project’s library lists", True, time.monotonic() - start))
        start = time.monotonic()
        taster = Taster(project, services(), say)
        with taster.machine() as machine:
            machine.load(project)
            installed = _packages(project, machine)
            trees = {n: installed.tree(n, project.kind) for n in names.values()}
            say(Event("Find the installed versions", True, time.monotonic() - start))
            rows = _inspect(names, trees, machine, taster.services, say)
    except (TrialError, ServiceError, ValueError) as error:
        return 2, f"Check incomplete: {error}"
    bad = sum(row.blocked for row in rows)
    incomplete = sum(bool(row.missing) for row in rows)
    listed = [row for row in rows if row.findings or row.missing]
    noun = "library" if len(rows) == 1 else "libraries"
    summary = f"{len(rows)} {noun} looked at, {bad} should go, {len(rows) - len(listed)} with no concerns found"
    if incomplete:
        summary += f", {incomplete} incomplete"
    return (2 if incomplete else int(bool(bad))), "\n".join([summary, *(r.show() for r in sorted(listed, key=Row.order))])
