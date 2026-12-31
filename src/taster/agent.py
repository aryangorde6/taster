"""The agent: check a library, try it, pick a safer version when there is one, and decide."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace

from . import checks, instead, npm
from .kinds import JAVASCRIPT, PYTHON, Kind
from .checks import ASK, BLOCK, NOTE, Finding
from .project import Project
from .services import LimitReached, ServiceError, Services
from .trial import CleanMachine, Package, Step

ADD, REFUSE, ASK_PERSON = "add", "refuse", "ask"
MAX_TRIES = 3


def library(want: str, kind: Kind = PYTHON) -> re.Match:
    return kind.library(want)


@dataclass
class Event:
    what: str
    ok: bool
    seconds: float
    detail: str = ""


@dataclass
class Report:
    want: str
    project: str
    verdict: str = ASK_PERSON
    headline: str = ""
    requirement: str = ""  # the line that would be added
    findings: list[Finding] = field(default_factory=list)
    packages: list[Package] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # versions turned down on the way
    tests_before: int | None = None
    tests_after: int | None = None
    events: list[Event] = field(default_factory=list)
    calls: list[dict] = field(default_factory=list)  # what went through Produck
    failing_anyway: int = 0  # tests that fail on a clean machine without the library too
    tried: bool = False  # it was installed on the clean machine
    dead_end: bool = False  # no version of it can go in: a hole nobody fixed, or nothing pip can add safely
    instead: "Instead | None" = None
    instead_note: str = ""  # what else is known about replacing it, or why nothing is offered

    kind: Kind = PYTHON
    lock_text: str = field(default="", repr=False)

    @property
    def to_add(self) -> str:
        return "npm install " + self.requirement if self.kind is JAVASCRIPT else self.requirement

    def as_dict(self) -> dict:
        return asdict(self, dict_factory=lambda pairs: {k: v for k, v in pairs if k not in ("description", "lock_text")})  # whole pages of text


@dataclass
class Instead:
    """Another library, which known projects moved to. It went through the same checks and the same trial."""

    name: str
    projects: list[dict]  # name, stars, link to the merged pull request
    report: Report


class Taster:
    def __init__(self, project: Project, services: Services, say: Callable[[Event], None] = lambda _: None,
                 machine: Callable[[], CleanMachine] | None = None):
        self.project, self.services, self.say = project, services, say
        self.kind = project.kind
        self.machine = machine or (npm.NpmMachine if self.kind is JAVASCRIPT else CleanMachine)
        if hasattr(services, "kind"):
            services.kind = self.kind

    def consider(self, want: str) -> Report:
        want = want.strip()
        report, parsed = Report(want, self.project.root.name, kind=self.kind), self.kind.library(want)
        report.calls = getattr(self.services, "calls", report.calls)
        with self.machine() as machine:
            machine.load(self.project)
            step = self._time(report, "Install the project on a clean machine", lambda: machine.install_project(self.project.install))
            if not step.ok:
                return _end(report, ASK_PERSON, "The project itself doesn't install on a clean machine, so nothing can be tried in it",
                            Finding(ASK, "Clean machine", step.tail(6)))
            before = self._time(report, "Run the project's tests as they are", lambda: machine.test(self.project.test))
            report.tests_before = before.passed
            self._look(report, machine, before, want)
            if report.dead_end:
                self._find_another(report, machine, before, parsed[1])
            return report

    def _look(self, report: Report, machine: CleanMachine, before, want: str, closely: bool = False) -> Report:
        """Check one library and, if nothing speaks against it, try it. `closely` is for one Taster suggests itself."""
        parsed = self.kind.library(want)
        key = self.kind.key
        name, extras = parsed[1], parsed[2] or ""
        asked, floors = want, {}
        for _ in range(MAX_TRIES):
            packages, step = self._time(report, f"Work out what {asked} brings", lambda: machine.resolve(asked, *floors.values()))
            if not step.ok:
                if report.skipped and "ETARGET" in step.output:
                    report.dead_end = True
                    return _end(report, REFUSE, report.skipped[-1] + ". No fixed version is listed on npm")
                return self._not_found(report, name, step, machine)
            report.packages = packages
            main = next((p for p in packages if key(p.name) == key(name)), None)
            if main is None and packages:
                return self._only_extras(report, name, packages)
            if main is None:
                return _end(report, ASK_PERSON, f"{name} is already in the project",
                            Finding(NOTE, "Clean machine", "pip has nothing to install for this request"))
            report.findings = self._check(report, main, packages, closely)
            blocks = [f for f in report.findings if f.level == BLOCK]
            if not blocks:
                break
            if self.kind is JAVASCRIPT:
                retry = npm.retry(asked, main, blocks)
                own = next((f for f in blocks if f.package == main.name), None)
                why = own.text if own else f"{main.pin} brings something with a serious hole: {blocks[0].text}"
                if not retry:
                    report.dead_end = True
                    return _end(report, REFUSE, why)
                report.skipped.append(why)
                asked = retry
                continue
            if any(not f.fixed_in for f in blocks):
                report.dead_end = True
                return _end(report, REFUSE, next(f.text for f in blocks if not f.fixed_in))
            report.skipped.append(blocks[0].text)
            for package in {f.package for f in blocks}:
                best = max((f.fixed_in for f in blocks if f.package == package), key=self.kind.order)
                if key(package) == key(name):
                    asked = f"{name}{extras}>={best}"
                else:
                    floors[key(package)] = f"{package}>={best}"
        else:
            report.dead_end = True
            return _end(report, REFUSE, f"No version of {name} without a serious security hole after {MAX_TRIES} tries")

        known = before.failed if not before.ok and before.passed else frozenset()  # these fail without the library too
        if not self.project.test or not before.ok and not known:  # the three services had nothing against it, but a trial would show nothing
            if not self.project.test:
                why = "No test script is set in package.json. Name a test command with --test"
            elif before.timed_out:
                why = "The project's own tests don't finish in time, even without the library"
            elif "no tests ran" in before.output:
                why = "No tests ran in this project, so nothing would show whether the library fits. Name another test command with --test"
            else:
                why = "The project's own tests fail before the library goes in, so a new failure couldn't be seen"
            return _end(report, ASK_PERSON, why, Finding(ASK, "Clean machine", before.tail(6) or why))
        report.tried = True
        step = self._time(report, f"Install {main.pin} with the network off", lambda: machine.install(packages))
        if not step.ok and self.kind is JAVASCRIPT:
            why = f"{main.pin} may need to fetch or build something while installing with the network off"
            if any(p.has_install_script for p in packages):
                report.findings += _observations(machine.probe([]))
            secret = next((f for f in report.findings if f.level == BLOCK), None)
            return _end(report, REFUSE if secret else ASK_PERSON, secret.text if secret else why, Finding(ASK, "Clean machine", why))
        if not step.ok:
            return _end(report, REFUSE, f"{main.pin} doesn't install next to this project", Finding(BLOCK, "Clean machine", step.tail(6)))
        probe = self._time(report, "Import it and watch what it reaches for", lambda: machine.probe([p.name for p in packages]))
        report.findings += _behaviour(probe, main)
        after = self._time(report, "Run the project's tests again", lambda: machine.test(self.project.test))
        report.tests_after = after.passed
        report.failing_anyway = len(known)
        if after.timed_out:
            report.findings.append(Finding(ASK, "Clean machine", f"The project's tests didn't finish in time with {main.pin} in place. Without it they took {before.seconds:.0f} seconds"))
        elif known and after.failed <= known and (after.ok or after.failed):
            report.findings.append(Finding(NOTE, "Clean machine", f"{len(known)} of the project's tests already fail on a clean machine without it, and no others fail with it"))
        elif not after.ok:
            new = sorted(after.failed - known)
            text = f"{new[0]} passed before and fails now" if known and new else f"The project's tests fail with {main.pin} in place: {after.tail(4)}"
            report.findings.append(Finding(ASK if known else BLOCK, "Clean machine", text))
        if not after.timed_out and (after.ok or known) and (after.passed or 0) < (before.passed or 0):
            report.findings.append(Finding(ASK, "Clean machine", f"{before.passed} tests passed before, {after.passed} after"))
        report.requirement = self.kind.requirement(want, main.version, asked != want)
        if self.project.lock:
            report.lock_text = getattr(machine, "lock_text", "")
        if self.project.manager not in ("", "npm"):
            note = f"Tried package.json with npm. Take just package.json, then run {self.project.manager} install"
            report.findings.append(Finding(NOTE, "Clean machine", note))
        if floors:  # one new line wouldn't bring the same packages again
            report.findings.append(Finding(ASK, "Clean machine", f"It was tried together with {', '.join(floors.values())}, because it brings an older one with a security hole by itself. Both lines have to go in"))
        return self._decide(report, main)

    def _only_extras(self, report: Report, name: str, packages: list[Package]) -> Report:
        """The library is there already, and only what its extra brings is new."""
        new = ", ".join(p.pin for p in packages)
        report.findings = self._ask(report, "OSV", f"Look up {new} for known holes", lambda: checks.holes(packages, self._holes(packages)))
        worst = next((f for f in report.findings if f.level == BLOCK), None)
        if worst:
            return _end(report, REFUSE, worst.text)
        return _end(report, ASK_PERSON, f"{name} is already in the project. This would add {new}, which Taster looked up but didn't try")

    def _holes(self, packages: list[Package]) -> dict:
        return self.services.holes([(p.name, p.version) for p in packages])

    def _find_another(self, report: Report, machine: CleanMachine, before, name: str) -> None:
        """Other projects had the same problem. Find what they moved to, and try that in this project."""
        started, what = time.monotonic(), f"Look for projects that moved away from {name} (Exa)"
        try:
            search = self.services.moves
            if self.kind is JAVASCRIPT and not any(p.deprecated for p in report.packages if p.name == name):
                search = getattr(self.services, "vulnerable_moves", search)
            moves = instead.read(name, search(name), self.kind)
            self._event(report, Event(what, True, time.monotonic() - started, "" if moves else "none found"))
            started, what = time.monotonic(), "Look up who those projects are (GitHub)"
            records = self.services.repositories([m.project for m in moves]) if moves else []
            if moves:
                self._event(report, Event(what, True, time.monotonic() - started))
        except ServiceError as error:
            self._event(report, Event(what, False, time.monotonic() - started, error.message))
            report.instead_note = f"Taster couldn't look for a replacement: {error.service} gave no answer ({error.message})"
            return
        options, own = instead.rank(moves, records, self.kind)
        if own:
            report.instead_note = f"{_names(own.projects)} went back to {self.kind.own} tools instead, which adds no library"
        elif not options:
            report.instead_note = f"Taster knows no replacement: it found no library that {instead.PROJECTS} known projects moved to"
        for option in options[:2]:
            other = Report(option.name, report.project, tests_before=report.tests_before, kind=self.kind)
            self._look(other, machine, before, option.name, closely=True)
            report.events += other.events
            other.events = []
            if other.verdict == ADD or (other.verdict == ASK_PERSON and not report.instead):
                report.instead = Instead(option.name, list(option.projects), other)
            if other.verdict == ADD or other.tried:  # after a trial the machine isn't clean any more
                break
        if options and not report.instead:
            report.instead_note = f"{_names(options[0].projects)} moved to {options[0].name}, but Taster refuses that too" + (f". {report.instead_note}" if own else "")

    # -- parts ---------------------------------------------------------------------------------

    def _check(self, report: Report, main: Package, packages: list[Package], closely: bool = False) -> list[Finding]:
        """Ask the three services at once. One that doesn't answer becomes a question, not a pass."""
        page = main.kind.page(main.name, main.version)
        repo = checks.github_repository(main)

        def holes() -> list[Finding]:
            found = checks.holes(packages, self._holes(packages))
            what = f"{main.pin} has" if len(packages) == 1 else f"None of the {len(packages)} packages it brings has"
            return found or [Finding(NOTE, "OSV", f"{what} {'no' if len(packages) == 1 else 'a'} known security hole", "https://osv.dev")]

        def health() -> list[Finding]:
            if repo is None:
                return [Finding(ASK, "GitHub", f"{main.name} doesn't say where its code is", page, main.name)]
            record = self.services.repository(*repo)
            if record is None:
                return [Finding(ASK, "GitHub", f"{main.name} points to a repository that isn't there: {'/'.join(repo)}", page, main.name)]
            return checks.repository(main, record)

        def docs() -> list[Finding]:
            return own_words(self.services, main, page, closely)

        jobs = {"OSV": (f"Look up {len(packages)} package{'s' * (len(packages) != 1)} for known holes", holes),
                "GitHub": (f"Look at how {main.name} is looked after", health),
                "Firecrawl": (f"Read {main.name}'s own page", docs)}
        with ThreadPoolExecutor(len(jobs)) as pool:
            running = {source: pool.submit(self._ask, report, source, what, job) for source, (what, job) in jobs.items()}
            found = checks.withdrawn(main) + [finding for future in running.values() for finding in future.result()]
        return found + [asked_directly(service, said) for service, said in getattr(self.services, "around", {}).items()]

    def _ask(self, report: Report, source: str, what: str, job: Callable[[], list[Finding]]) -> list[Finding]:
        started = time.monotonic()
        try:
            found, ok, detail = job(), True, ""
        except ServiceError as error:
            detail, ok = error.message, False
            tries = "1 try" if error.attempts == 1 else f"{error.attempts} tries"
            found = [Finding(ASK, source, f"{source} gave no answer after {tries}, so this part isn't known: {error.message}")]
            answered = [p for p in report.packages if (p.name, p.version) in error.known]
            found = checks.holes(answered, error.known) + found  # a hole that is known counts, whatever else is missing
        self._event(report, Event(f"{what} ({source})", ok, time.monotonic() - started, detail))
        return found

    def _not_found(self, report: Report, name: str, step: Step, machine: CleanMachine) -> Report:
        """pip found nothing it may install: the name or the version doesn't exist, or it comes only as source code."""
        if self.kind is JAVASCRIPT:
            if "E404" in step.output and not step.timed_out:
                why = f"There is no library called {name} on npm"
                return _end(report, REFUSE, why, Finding(BLOCK, "npm", why, self.kind.page(name)))
            why = f"npm couldn't work out what {name} brings"
            if "ETARGET" in step.output:
                why = f"npm has no release that fits {report.want}" + (f". The last ones are {step.note}" if step.note else "")
            return _end(report, ASK_PERSON, why, Finding(ASK, "npm", why, self.kind.page(name)))
        url, output = f"https://pypi.org/project/{name}/", step.tail(4)
        others = re.search(r"\(from versions: (?!none)([^)]+)\)", step.output)
        why = ""
        if step.timed_out:
            why = f"pip didn't finish working out what {name} brings"
        elif others:
            last = ", ".join(others[1].split(", ")[-3:])
            why = f"pip finds no ready-built release that fits {report.want}. The last ones it finds are {last}"
        elif "conflicting dependencies" in step.output or "ResolutionImpossible" in step.output:
            why = f"What {name} needs doesn't fit together: pip finds no set of versions that works"
        if why:
            return _end(report, ASK_PERSON, why, Finding(ASK, "Clean machine", step.tail(1) or why, url))
        try:
            status, source = self.services.page(url)[0], "Firecrawl"
        except ServiceError:
            status, source = {True: 200, False: 404}.get(machine.on_pypi(name)), "PyPI"
        if status is None:
            return _end(report, ASK_PERSON, f"pip can't install {name}, and its page couldn't be read", Finding(ASK, "Firecrawl", "no answer about its page", url))
        if status == 404:
            return _end(report, REFUSE, f"There is no library called {name} on PyPI. The name may be a slip or made up",
                        Finding(BLOCK, source, f"PyPI has no page for {name}", url))
        report.dead_end = True
        return _end(report, ASK_PERSON, f"{name} exists, but not as something pip can add here without running its setup script",
                    Finding(ASK, "Clean machine", output, url))

    def _decide(self, report: Report, main: Package) -> Report:
        blocks = [f for f in report.findings if f.level == BLOCK]
        asks = [f for f in report.findings if f.level == ASK]
        changed = [p for p in report.packages if p.replaces]
        if blocks:
            return _end(report, REFUSE, blocks[0].text)
        for package in changed:
            asks.append(Finding(ASK, "Clean machine", f"It would change {package.name} from {package.replaces} to {package.version}", package=package.name))
            report.findings.append(asks[-1])
        if asks:
            return _end(report, ASK_PERSON, asks[0].text)
        tests = f"{'the same' if report.failing_anyway else 'all'} {report.tests_after} tests still pass" if report.tests_after else "the tests still pass"
        return _end(report, ADD, f"{main.pin} went in on a clean machine and {tests}")

    def _time(self, report: Report, what: str, job: Callable):
        started = time.monotonic()
        result = job()
        step = result[1] if isinstance(result, tuple) else result
        self._event(report, Event(what, getattr(step, "ok", True), time.monotonic() - started, getattr(step, "note", "")))
        return result

    def _event(self, report: Report, event: Event) -> None:
        report.events.append(event)
        self.say(event)


def asked_directly(service: str, said: str) -> Finding:
    return Finding(NOTE, service, f"Asked directly, not through Produck: {said}", {"OSV": "https://osv.dev"}.get(service, "https://github.com"))


def own_words(services: Services, package: Package, page: str, closely: bool = False) -> list[Finding]:
    """What a library's own page says about its future. Looking closely, also its README on GitHub, where a warning often is."""
    repo = checks.github_repository(package)
    sources, limit = [(page, package.kind.value, lambda: package.description)], ""
    if closely and repo:
        sources.append((f"https://github.com/{'/'.join(repo)}", "GitHub", lambda: services.readme(*repo)))
    for link, second, other_way in sources:
        source = "Firecrawl"
        try:
            status, text = services.page(link)
            if status >= 400 or not text.strip():
                raise ServiceError("Firecrawl", f"{link} answered {status}")
        except ServiceError as error:
            source, text = second, other_way()  # the same words from another place
            if not text.strip():
                raise
            limit = limit or (error.message if isinstance(error, LimitReached) else "")
        found = [replace(f, source=source) for f in checks.page(package, link, text)]
        if found[0].level != NOTE:
            break
    if limit:
        found.append(Finding(NOTE, found[0].source, f"Read from {found[0].source}, not through Firecrawl: {limit}", found[0].link, package.name))
    return found


def _names(projects) -> str:
    names = [p["name"] for p in projects[:3]]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _observations(probe) -> list[Finding]:
    found = []
    for item in probe.seen:
        when = "Installing it" if item.get("phase") == "install" else "Just importing it"
        if item["kind"] == "secret":
            found.append(Finding(BLOCK, "Clean machine", f"{when} opened a key file (~/{item['detail']}), from {item['by']}"))
        elif item["kind"] == "network":
            found.append(Finding(ASK, "Clean machine", f"{when} tried to reach {item['detail']}, from {item['by']}"))
        else:
            found.append(Finding(ASK, "Clean machine", f"{when} started a program ({item['detail']}), from {item['by']}"))
    return found


def _behaviour(probe, main: Package) -> list[Finding]:
    found = _observations(probe)
    if main.kind is JAVASCRIPT and main.name.startswith("@types/"):
        return found + [Finding(NOTE, "Clean machine", f"{main.name} supplies types only")]
    for module, error in probe.errors.items():
        if main.kind is JAVASCRIPT:
            if re.search(r"\b(window|document|navigator) is not defined", error):
                found.append(Finding(NOTE, "Clean machine", f"{module} needs a browser. The project's tests decide"))
                continue
            if main.command_only and re.search(r"Cannot find (module|package)|No .exports.", error):
                found.append(Finding(NOTE, "Clean machine", f"{module} supplies a command only"))
                continue
        found.append(Finding(ASK, "Clean machine", f"`import {module}` fails: {error}"))
    if not probe.modules and main.command_only:
        found.append(Finding(NOTE, "Clean machine", f"{main.name} supplies a command only"))
    elif not probe.modules:
        found.append(Finding(ASK, "Clean machine", f"There is nothing in {main.name} that Taster can import, so how it behaves isn't known"))
    if not found:
        found.append(Finding(NOTE, "Clean machine", f"Importing {main.name} opened no key files, used no network and started no programs"))
    return found


def _end(report: Report, verdict: str, headline: str, finding: Finding | None = None) -> Report:
    report.verdict, report.headline = verdict, headline
    if finding:
        report.findings.append(finding)
    return report
