"""Replace a direct requirement, check the editor's work, then test it from scratch."""

from __future__ import annotations

import json
import re
import shlex
import tempfile
import time
from dataclasses import replace
from pathlib import Path

from . import coder, inventory, pull, requirements
from .agent import ADD, ASK_PERSON, Event, Instead, Report, Taster
from .checks import BLOCK, NOTE
from .kinds import JAVASCRIPT
from .project import Project, ProjectError
from .trial import TrialError


def _snapshot(files):
    return tuple((name, *value) for name, value in files.items())


def _choose(taster, machine, main, packages, before, choice):
    project = taster.project
    old = Report(main.name, project.root.name, packages=packages, kind=main.kind, tests_before=before.passed)
    old.findings = taster._check(old, main, packages)
    issues = sorted((f for f in old.findings if f.level != NOTE), key=lambda f: f.level != BLOCK)
    old.headline = issues[0].text if issues else f"{main.pin} was selected for replacement by hand"
    if choice:
        other = Report(choice, old.project, kind=main.kind, tests_before=before.passed)
        taster._look(other, machine, before, choice, closely=True)
        old.instead = Instead(choice, [], other)
    else:
        if not issues:
            return 0, f"{main.pin}: nothing to replace"
        if not any(f.package for f in issues):
            return 2, old.headline
        if fixed := inventory.newer(machine, main, issues):
            return 2, f"{old.headline}. Try {main.name} {fixed} instead: taster add {main.name}"
        taster._find_another(old, machine, before, main.name)
    if not old.instead:
        return 2, old.headline + ". " + (old.instead_note or "No known replacement")
    other = old.instead.report
    if other.verdict != ADD:
        label = "Your call" if other.verdict == ASK_PERSON else "Refused"
        return 2, f"{label}: {other.headline}. Choose another with --with NAME"
    return old


def _same(before, after):
    if after.timed_out or (not after.ok and not after.failed) or not after.failed <= before.failed:
        return False
    if before.passed is None:
        return after.ok
    return (after.passed or 0) + len(after.failed) >= before.passed + len(before.failed)


def _fresh(machine, project, files, changed, checked, previous, main):
    """Only committed source is present during fetching. Copy edits with the network off."""
    machine.load(project)
    lock = ""
    if project.kind is JAVASCRIPT:
        plan = machine._run("npm install --package-lock-only --ignore-scripts", network=True, timeout=300)
        if not plan.ok:
            raise TrialError("npm couldn't prepare the replacement lock file")
        lock = machine._read(machine.lock)
        actual = inventory.npm_tree(json.loads(lock))
        fetch = machine._run("npm ci --ignore-scripts", network=True, timeout=300)
        if not fetch.ok:
            raise TrialError("npm couldn't fetch the replacement")
        command = "npm ci --offline"
    else:
        # Pin what was checked. The editor's source isn't in the build context.
        pins = " ".join(shlex.quote(p.pin) for p in checked)
        step = machine._run(f"{machine.prepare} && {project.install} --only-binary :all: {pins}", network=True, timeout=420)
        if not step.ok:
            raise TrialError("the changed project didn't install on a clean machine")
        actual = inventory.installed(machine)
        command = "/work/venv/bin/python -m pip check"
    before = {p.pin for p in previous.packages.values()}
    after = {p.pin for p in actual.packages.values()}
    tree = actual.tree(main.name, main.kind)
    if not tree or tree[0].pin != main.pin or after - before - {p.pin for p in checked}:
        raise coder.Refusal("the changed project pulled in a release that wasn't checked")
    if not machine._run(command, timeout=420).ok:
        raise coder.Refusal("the changed project couldn't install offline")
    if lock and machine._read(machine.lock) != lock:
        raise coder.Refusal("npm changed the lock after the checks")
    deleted = sorted(changed - files.keys())
    if deleted and not machine._run("rm -- " + shlex.join(deleted)).ok:
        raise TrialError("couldn't remove old source files on the clean machine")
    # The npm machine reads the project file again whenever something is loaded.
    updates = {name: files[name] for name in changed | {project.manifest} if name in files}
    machine.load(replace(project, snapshot=_snapshot(updates)))
    return machine.test(project.test), lock, len(before - after), len(after - before)


def _notes(text):
    """The editor's list, each line flattened. Without a list, the start of what it said."""
    _, mark, tail = text.rpartition("DIFFERENT:")
    lines = [pull._flat(line.strip()[2:])[:300] for line in tail.splitlines() if mark and line.strip().startswith("- ")]
    return [line for line in lines if line.strip()][:8] or [pull._flat(text)[:600] or "No notes supplied"]


def _evidence(old, main, before, after, count, removed, added, notes):
    movers = old.instead.projects
    flat = pull._flat
    why = flat(old.headline)
    if not why.startswith(old.want):
        why = f"{old.want} brings {why}"
    who = ", ".join(flat(p["name"]) for p in movers[:2])
    if len(movers) > 2:
        who += f" and {len(movers) - 2} more"
    who = who + " made the same move" if who else "chosen with --with"
    tests = (f"Tests before: {before.passed} passed, {len(before.failed)} failed. "
             f"After: {after.passed} passed, {len(after.failed)} failed."
             if None not in (before.passed, after.passed) else "The test command passed before and after. No count was available.")
    result = (f"OUT  {why}\nIN   {flat(main.pin)}: {who}\n"
              f"     Your agent changed {count} source file{'s' if count != 1 else ''}. {tests}\n"
              f"     {removed} package{'s' if removed != 1 else ''} went out and {added} came in.")
    links = [p["link"] for p in movers[:5] if re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+/?", p["link"])]
    listed = _notes(notes)
    body = result + "\n\n" + "\n".join(links) + "\n\n### The agent's own notes\n\n" + "\n".join("- " + line for line in listed) + "\n"
    return result + "\n     May behave differently, says the agent:" + "".join("\n       - " + line for line in listed), body


def _tests(step):
    return f"{step.passed} passed, {len(step.failed)} failed" if step.passed is not None else "passed" if step.ok else "failed"


def run(project, args, services, say=lambda event: None):
    kind = project.kind
    for name in (args.library, args.choice):
        if name is not None and kind.library(name)[1] != name:
            raise ProjectError("give the library name without a version")
    lists = requirements.read(project)
    if lists.problems:
        raise ProjectError(lists.problems[0])
    names = lists.names
    old = names.get(kind.key(args.library))
    if not old:
        raise ProjectError(f"{args.library} isn't in {project.manifest}")
    if args.choice and kind.key(args.choice) in names:
        raise ProjectError(f"{args.choice} is already in {project.manifest}")
    pull.ready(project)
    if lists.files and pull._git(project.root, "--literal-pathspecs", "status", "--porcelain", "--", *lists.files):
        raise ProjectError("commit all dependency lists first")
    base = pull._git(project.root, "rev-parse", "HEAD")
    project = project.as_committed()
    committed = requirements.read(project)
    if (project.snapshot is None or lists != committed
            or project.lock and project.lock not in project.files() or pull._git(project.root, "rev-parse", "HEAD") != base):
        raise ProjectError("commit the project file and lock file first")
    project = lists.prepare(project, {kind.key(old)})
    taster = Taster(project, services(), say)
    with taster.machine() as machine:
        machine.load(project)
        if not machine.install_project(project.install).ok:
            raise TrialError("the project didn't install on a clean machine")
        previous = inventory.installed(machine)
        packages = previous.tree(old, kind)
        if not packages or kind.key(packages[0].name) != kind.key(old):
            raise ProjectError(f"couldn't find {old} on the clean machine")
        if kind is JAVASCRIPT:
            packages[0] = machine.record(packages[0])
        before = machine.test(project.test)
        say(Event("Your tests as they are now", before.ok, before.seconds, _tests(before)))
        result = _choose(taster, machine, packages[0], packages, before, args.choice)
        if isinstance(result, tuple):
            return result
    other = result.instead.report
    main = next(p for p in other.packages if kind.key(p.name) == kind.key(result.instead.name))
    modules = previous.modules.get(kind.key(old)) or [kind.key(old).replace("-", "_")]
    # Project hooks and editor settings must not run in the editing session.
    files = {name: data for name, data in project._contents().items()
             if not set(Path(name).parts) & {".claude", ".codex"}}
    manifests = {n for n, keys in lists.files.items() if kind.key(old) in keys} or {project.manifest}
    for name in manifests:
        source = replace(project, manifest=name)
        files[name] = inventory.swap(source, old, other.requirement), files[name][1]
    with tempfile.TemporaryDirectory(prefix="taster-edit-") as folder:
        root = Path(folder) / "project"
        coder.write(root, files)
        updated = Project.load(root, kind=kind)
        updated = requirements.read(updated).prepare(updated, {kind.key(main.name)})
        staged = project._contents()
        staged.update({name: files[name] for name in manifests})
        trial = replace(project, install=updated.install, snapshot=_snapshot(staged))
        retry = None
        for _ in range(2):
            start = time.monotonic()
            edited, changed, notes = coder.edit(root, files, old, modules, main, args.agent, retry)
            say(Event(f"Your agent moved the code to {main.name}", True, time.monotonic() - start, ", ".join(sorted(changed))))
            with taster.machine() as machine:
                after, lock, removed, added = _fresh(machine, trial, edited, changed, other.packages, previous, main)
            say(Event("The changed project, from scratch", _same(before, after), after.seconds, _tests(after)))
            if _same(before, after):
                break
            retry = after.output
        else:
            return 1, "couldn't replace it: tests failed or disappeared after two tries"
        changes = {n: edited[n][0] if n in edited else None for n in changed | manifests}
        if project.manager == "npm":
            if not lock.strip():
                raise TrialError("the clean machine returned no npm lock file")
            changes[project.lock or "package-lock.json"] = lock.encode()
    summary, body = _evidence(result, main, before, after, len(changed), removed, added, notes)
    where = pull.replacement(project, base, old, main.name, changes, body, args.branch, args.pull_request)
    if project.manager not in ("", "npm"):
        summary += f"\n     Tried with npm. Run {project.manager} install to update your lock file."
    return 0, summary + ("\n  Handed over: " if args.branch or args.pull_request else "\n\n") + where
