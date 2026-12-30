"""The agent: check a library, try it, pick a safer version when there is one, and decide."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field

from . import checks
from .checks import ASK, BLOCK, NOTE, Finding
from .project import Project
from .services import ServiceError, Services
from .trial import CleanMachine, Package, key

ADD, REFUSE, ASK_PERSON = "add", "refuse", "ask"
MAX_TRIES = 3
_WANT = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)(\[[A-Za-z0-9,._ -]+\])?((?:\s*(?:[<>=!~]=|[<>])\s*[A-Za-z0-9.*+!_-]+\s*,?)*)$")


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

    as_dict = asdict


class Taster:
    def __init__(self, project: Project, services: Services, say: Callable[[Event], None] = lambda _: None,
                 machine: Callable[[], CleanMachine] = CleanMachine):
        self.project, self.services, self.say, self.machine = project, services, say, machine

    def consider(self, want: str) -> Report:
        want = want.strip()
        report = Report(want, self.project.root.name)
        parsed = _WANT.match(want)
        if not parsed:
            raise ValueError(f"{want!r} isn't a library name with an optional version")
        name, extras = parsed[1], parsed[2] or ""
        report.calls = getattr(self.services, "calls", report.calls)
        with self.machine() as machine:
            machine.load(self.project)
            step = self._time(report, "Install the project on a clean machine", lambda: machine.install_project(self.project.install))
            if not step.ok:
                return _end(report, ASK_PERSON, "The project itself doesn't install on a clean machine, so nothing can be tried in it",
                            Finding(ASK, "Clean machine", step.tail(6)))
            before = self._time(report, "Run the project's tests as they are", lambda: machine.test(self.project.test))
            report.tests_before = before.passed

            asked, floors = want, {}
            for _ in range(MAX_TRIES):
                packages, step = self._time(report, f"Work out what {asked} brings", lambda: machine.resolve(asked, *floors.values()))
                if not step.ok:
                    return self._not_found(report, name, step.tail(4))
                report.packages = packages
                main = next((p for p in packages if key(p.name) == key(name)), None)
                if main is None:
                    return _end(report, ASK_PERSON, f"{name} is already in the project",
                                Finding(NOTE, "Clean machine", "pip has nothing to install for this request"))
                report.findings = self._check(report, main, packages)
                blocks = [f for f in report.findings if f.level == BLOCK]
                if not blocks:
                    break
                if any(not f.fixed_in for f in blocks):
                    return _end(report, REFUSE, next(f.text for f in blocks if not f.fixed_in))
                report.skipped.append(blocks[0].text)
                for package in {f.package for f in blocks}:
                    best = max((f.fixed_in for f in blocks if f.package == package), key=checks.order)
                    if key(package) == key(name):
                        asked = f"{name}{extras}>={best}"
                    else:
                        floors[key(package)] = f"{package}>={best}"
            else:
                return _end(report, REFUSE, f"No version of {name} without a serious security hole after {MAX_TRIES} tries")

            if not before.ok:  # the three services had nothing against it, but a trial would show nothing
                return _end(report, ASK_PERSON, "The project's own tests fail before the library goes in, so a new failure couldn't be seen",
                            Finding(ASK, "Clean machine", before.tail(6)))
            step = self._time(report, f"Install {main.pin} with the network off", lambda: machine.install(packages))
            if not step.ok:
                return _end(report, REFUSE, f"{main.pin} doesn't install next to this project", Finding(BLOCK, "Clean machine", step.tail(6)))
            probe = self._time(report, "Import it and watch what it reaches for", lambda: machine.probe([p.name for p in packages]))
            report.findings += _behaviour(probe, main)
            after = self._time(report, "Run the project's tests again", lambda: machine.test(self.project.test))
            report.tests_after = after.passed
            if not after.ok:
                report.findings.append(Finding(BLOCK, "Clean machine", f"The project's tests fail with {main.pin} in place: {after.tail(4)}"))
            elif after.passed != before.passed:
                report.findings.append(Finding(ASK, "Clean machine", f"{before.passed} tests passed before, {after.passed} after"))
            report.requirement = f"{name}{extras}>={main.version}" if not parsed[3] or report.skipped else re.sub(r"\s+", "", want)
            return self._decide(report, main)

    # -- parts ---------------------------------------------------------------------------------

    def _check(self, report: Report, main: Package, packages: list[Package]) -> list[Finding]:
        """Ask the three services at once. One that doesn't answer becomes a question, not a pass."""
        page = f"https://pypi.org/project/{main.name}/{main.version}/"
        repo = checks.github_repository(main)

        def holes() -> list[Finding]:
            found = checks.holes(packages, self.services.holes([(p.name, p.version) for p in packages]))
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
            status, text = self.services.page(page)
            if status >= 400:
                raise ServiceError("Firecrawl", f"{page} answered {status}")
            return checks.page(main, page, text)

        jobs = {"OSV": (f"Look up {len(packages)} package{'s' * (len(packages) != 1)} for known holes", holes),
                "GitHub": (f"Look at how {main.name} is looked after", health),
                "Firecrawl": (f"Read {main.name}'s own page", docs)}
        with ThreadPoolExecutor(len(jobs)) as pool:
            running = {source: pool.submit(self._ask, report, source, what, job) for source, (what, job) in jobs.items()}
            return [finding for future in running.values() for finding in future.result()]

    def _ask(self, report: Report, source: str, what: str, job: Callable[[], list[Finding]]) -> list[Finding]:
        started = time.monotonic()
        try:
            found, ok, detail = job(), True, ""
        except ServiceError as error:
            detail, ok = error.message, False
            tries = "1 try" if error.attempts == 1 else f"{error.attempts} tries"
            found = [Finding(ASK, source, f"{source} gave no answer after {tries}, so this part isn't known: {error.message}")]
        self._event(report, Event(f"{what} ({source})", ok, time.monotonic() - started, detail))
        return found

    def _not_found(self, report: Report, name: str, output: str) -> Report:
        """pip found nothing it may install. Either the name doesn't exist, or it comes only as source code."""
        url = f"https://pypi.org/project/{name}/"
        try:
            status, _ = self.services.page(url)
        except ServiceError as error:
            return _end(report, ASK_PERSON, f"pip can't install {name}, and its page couldn't be read", Finding(ASK, "Firecrawl", error.message, url))
        if status == 404:
            return _end(report, REFUSE, f"There is no library called {name} on PyPI. The name may be a slip or made up",
                        Finding(BLOCK, "Firecrawl", f"PyPI has no page for {name}", url))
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
        tests = f"all {report.tests_after} tests still pass" if report.tests_after else "the tests still pass"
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


def _behaviour(probe, main: Package) -> list[Finding]:
    found = []
    for item in probe.seen:
        if item["kind"] == "secret":
            found.append(Finding(BLOCK, "Clean machine", f"Just importing it opened a key file (~/{item['detail']}), from {item['by']}"))
        elif item["kind"] == "network":
            found.append(Finding(ASK, "Clean machine", f"Just importing it tried to reach {item['detail']}, from {item['by']}"))
        else:
            found.append(Finding(ASK, "Clean machine", f"Just importing it started a program ({item['detail']}), from {item['by']}"))
    for module, error in probe.errors.items():
        found.append(Finding(ASK, "Clean machine", f"`import {module}` fails: {error}"))
    if not found:
        found.append(Finding(NOTE, "Clean machine", f"Importing {main.name} opened no key files, used no network and started no programs"))
    return found


def _end(report: Report, verdict: str, headline: str, finding: Finding | None = None) -> Report:
    report.verdict, report.headline = verdict, headline
    if finding:
        report.findings.append(finding)
    return report
