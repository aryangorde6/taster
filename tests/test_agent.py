import re
from datetime import datetime, timezone

import pytest

from taster import checks
from taster.agent import ADD, ASK_PERSON, REFUSE, Taster
from taster.project import Project
from taster.services import ServiceError
from taster.trial import Package, Probe, Step

OK = Step(True, 0.1, "2 passed")


def hole(id, severity, fixed=None, name="lib", aliases=()):
    events = [{"introduced": "0"}] + ([{"fixed": fixed}] if fixed else [])
    return {"id": id, "aliases": list(aliases), "summary": "bad input", "database_specific": {"severity": severity},
            "affected": [{"package": {"name": name}, "ranges": [{"type": "ECOSYSTEM", "events": events}]}]}


class FakeServices:
    def __init__(self, holes=None, repo=None, status=200, text="A fine library.", down=(), pages=(), projects=()):
        self.known, self.repo, self.status, self.text, self.down = holes or {}, repo or {}, status, text, down
        self.pages, self.projects = pages, projects

    def _up(self, service):
        if service in self.down:
            raise ServiceError(service, "timed out", attempts=3)

    def holes(self, packages):
        self._up("OSV")
        return {p: self.known.get(p, []) for p in packages}

    def repository(self, owner, name):
        self._up("GitHub")
        return {"pushed_at": datetime.now(timezone.utc).isoformat(), "license": {"spdx_id": "MIT"}, "stargazers_count": 5, **self.repo}

    def page(self, url):
        self._up("Firecrawl")
        return self.status, self.text

    def readme(self, owner, name):
        self._up("GitHub readme")
        return self.text

    def moves(self, name):
        self._up("Exa")
        return self.pages

    def repositories(self, names):
        self._up("GitHub list")
        return self.projects


class FakeMachine:
    def __init__(self, versions=("1.0",), tests=(OK, OK), probe=None, replaces=""):
        self.versions, self.tests, self.seen, self.replaces = list(versions), list(tests), probe or Probe(["lib"]), replaces
        self.asked, self.installed = [], []

    __enter__ = lambda self: self
    __exit__ = lambda self, *_: None
    load = lambda self, project: None
    install_project = lambda self, command: OK
    listed = None
    words = ""  # the description pip gets with the library
    on_pypi = lambda self, name: self.listed

    def test(self, command):
        return self.tests.pop(0)

    def resolve(self, *requirements):
        self.asked.append(requirements)
        if not self.versions:
            return [], Step(False, 0.1, "No matching distribution found")
        name = re.match(r"[\w-]+", requirements[0])[0]
        return [Package(name, self.versions.pop(0), self.replaces, (f"https://github.com/o/{name}",), self.words)], OK

    def install(self, packages):
        self.installed += packages
        return OK

    def probe(self, names):
        return self.seen


def run(small_project, machine=None, services=None, want="lib"):
    machine = machine or FakeMachine()
    report = Taster(Project.load(small_project), services or FakeServices(), machine=lambda: machine).consider(want)
    return report, machine


def test_a_good_library_is_added(small_project):
    report, _ = run(small_project)
    assert (report.verdict, report.requirement) == (ADD, "lib>=1.0")


def test_a_serious_hole_moves_on_to_the_fixed_version_before_anything_is_installed(small_project):
    machine = FakeMachine(versions=["1.0", "1.2"])
    services = FakeServices({("lib", "1.0"): [hole("GHSA-1", "CRITICAL", "1.2")]})
    report, machine = run(small_project, machine, services, "lib==1.0")
    assert report.verdict == ADD and report.requirement == "lib>=1.2"
    assert machine.asked == [("lib==1.0",), ("lib>=1.2",)]
    assert [p.version for p in machine.installed] == ["1.2"]
    assert "1.0" in report.skipped[0]


def test_a_serious_hole_without_a_fix_is_refused_and_never_installed(small_project):
    report, machine = run(small_project, services=FakeServices({("lib", "1.0"): [hole("GHSA-1", "HIGH")]}))
    assert report.verdict == REFUSE and not machine.installed


def test_a_listed_malicious_package_is_refused_and_never_installed(small_project):
    report, machine = run(small_project, services=FakeServices({("lib", "1.0"): [{"id": "MAL-2026-1"}]}))
    assert report.verdict == REFUSE and "malicious" in report.headline and not machine.installed


@pytest.mark.parametrize("service", ["OSV", "GitHub", "Firecrawl"])
def test_a_service_that_is_down_never_becomes_a_yes(small_project, service):
    report, _ = run(small_project, services=FakeServices(down=(service,)))
    assert report.verdict == ASK_PERSON and service in report.headline and "isn't known" in report.headline


def test_reading_a_key_file_on_import_is_refused(small_project):
    probe = Probe(["lib"], [{"kind": "secret", "detail": ".ssh/id_rsa", "by": "lib/__init__.py"}])
    report, _ = run(small_project, FakeMachine(probe=probe))
    assert report.verdict == REFUSE and ".ssh/id_rsa" in report.headline


def test_breaking_the_projects_tests_is_refused(small_project):
    report, _ = run(small_project, FakeMachine(tests=[OK, Step(False, 1, "1 failed, 1 passed")]))
    assert report.verdict == REFUSE and "tests fail" in report.headline


def test_a_project_that_already_fails_cannot_be_judged(small_project):
    report, machine = run(small_project, FakeMachine(tests=[Step(False, 1, "1 failed")]))
    assert report.verdict == ASK_PERSON and not machine.installed
    services = FakeServices({("lib", "1.0"): [hole("GHSA-1", "HIGH")]})  # but a serious hole is still a no
    assert run(small_project, FakeMachine(tests=[Step(False, 1, "1 failed")]), services)[0].verdict == REFUSE


def test_changing_a_version_the_project_has_needs_a_person(small_project):
    report, _ = run(small_project, FakeMachine(replaces="0.9"))
    assert report.verdict == ASK_PERSON and "from 0.9 to 1.0" in report.headline


def test_a_name_that_does_not_exist(small_project):
    report, _ = run(small_project, FakeMachine(versions=[]), FakeServices(status=404))
    assert report.verdict == REFUSE and "no library called lib" in report.headline
    report, _ = run(small_project, FakeMachine(versions=[]), FakeServices(status=200))
    assert report.verdict == ASK_PERSON and "setup script" in report.headline
    report, _ = run(small_project, FakeMachine(versions=[]), FakeServices(down=("Firecrawl",)))
    assert report.verdict == ASK_PERSON


@pytest.mark.parametrize("want", ["--index-url=http://x lib", "lib @ https://x/y.whl", "lib; rm -rf /", "../lib", ""])
def test_only_plain_library_names_are_taken(small_project, want):
    with pytest.raises(ValueError):
        run(small_project, want=want)


def test_one_hole_listed_twice_counts_once_with_its_real_severity():
    records = [hole("PYSEC-9", None, "1.2", aliases=["CVE-1"]), hole("GHSA-9", "HIGH", "1.2", aliases=["CVE-1"])]
    found = checks.holes([Package("lib", "1.0")], {("lib", "1.0"): records})
    assert len(found) == 1 and found[0].level == checks.BLOCK and found[0].fixed_in == "1.2"


def test_repository_and_page_findings():
    now = datetime(2026, 12, 30, tzinfo=timezone.utc)
    record = {"pushed_at": "2023-01-01T00:00:00Z", "license": {"spdx_id": "MIT"}}
    assert "4.0 years" in checks.repository(Package("lib", "1"), record, now)[0].text
    assert checks.repository(Package("lib", "1"), {**record, "archived": True}, now)[0].level == checks.ASK
    assert "no longer maintained" in checks.page(Package("lib", "1"), "u", "Hi\n**This is no longer maintained**, use x")[0].text
    assert "last version" in checks.page(Package("lib", "1"), "u", "lib==3.0 will be the last version of lib. Use newlib")[0].text
    assert checks.page(Package("lib", "1"), "u", "A maintained library. Supports the latest version of Python")[0].level == checks.NOTE
    assert checks.github_repository(Package("a-b", "1", "", ("https://github.com/sponsors/x", "https://github.com/o/docs", "https://github.com/o/a_b.git"))) == ("o", "a_b")


def test_the_requirement_is_written_and_nothing_else_changes(small_project):
    project = Project.load(small_project)
    project.add_dependency("httpx[http2]>=0.28.1")
    text = (small_project / "pyproject.toml").read_text()
    assert '    "idna>=3",  # names\n    "httpx[http2]>=0.28.1",\n]' in text
    assert ".env" not in project.files()


@pytest.mark.parametrize("before, after", [
    ('[]', '["x>=1"]'),
    ('["a"]', '["a", "x>=1"]'),
    ('["a", ]', '["a", "x>=1"]'),
    ('[\n  "a[b]"  # why, though\n]', '[\n  "a[b]",  # why, though\n  "x>=1",\n]'),
    ('[\n  "a",\n  # end\n]', '[\n  "a",\n  # end\n  "x>=1",\n]'),
])
def test_every_shape_of_dependency_list(small_project, before, after):
    path = small_project / "pyproject.toml"
    path.write_text(f'[project]\nname = "s"\nversion = "1"\ndependencies = {before}\n\n[tool.x]\ny = 1\n')
    Project.load(small_project).add_dependency("x>=1")
    assert f"dependencies = {after}\n\n[tool.x]" in path.read_text()


def test_the_worst_hole_is_the_headline(small_project):
    known = {("lib", "1.0"): [hole("GHSA-1", "MODERATE"), hole("GHSA-2", "HIGH"), hole("GHSA-3", "CRITICAL")]}
    assert "critical" in run(small_project, services=FakeServices(known))[0].headline


def failing(*names, passed=5):
    return Step(False, 0.1, "\n".join(f"FAILED tests/test_x.py::{n} - boom" for n in names) + f"\n{len(names)} failed, {passed} passed in 1s")


def test_tests_that_always_fail_there_do_not_stop_the_trial(small_project):
    report, _ = run(small_project, FakeMachine(tests=(failing("net", "clock"), failing("clock", "net"))))
    assert report.verdict == ADD and any("2 of the project's tests already fail" in f.text for f in report.findings)


def test_a_new_failure_next_to_old_ones_goes_to_a_person(small_project):
    report, _ = run(small_project, FakeMachine(tests=(failing("net"), failing("net", "total", passed=4))))
    assert report.verdict == ASK_PERSON and "tests/test_x.py::total passed before and fails now" in report.headline


def test_without_firecrawl_the_text_pip_has_is_read_instead(small_project):
    machine = FakeMachine()
    machine.words = "A fine library."
    report, _ = run(small_project, machine, FakeServices(down=("Firecrawl",)))
    assert report.verdict == ADD and any(f.source == "PyPI" and "doesn't say it was given up" in f.text for f in report.findings)
    machine = FakeMachine()
    machine.words = "This project is no longer maintained."
    report, _ = run(small_project, machine, FakeServices(down=("Firecrawl",)))
    assert report.verdict == ASK_PERSON and "no longer maintained" in report.headline
    assert "description" not in str(report.as_dict())  # whole pages don't belong in the report


@pytest.mark.parametrize("listed, verdict", [(False, REFUSE), (True, ASK_PERSON), (None, ASK_PERSON)])
def test_without_firecrawl_pypi_itself_says_whether_a_name_exists(small_project, listed, verdict):
    machine = FakeMachine(versions=())
    machine.listed = listed
    report, _ = run(small_project, machine, FakeServices(down=("Firecrawl", "Exa")))
    assert report.verdict == verdict and ("no library called" in report.headline) == (listed is False)


@pytest.mark.parametrize("text, asks", [
    ("Python 3.8 is no longer supported.", False), ("Note: versions below 2 are no longer maintained. Use 3.", False),
    ("Version 1.x is no longer maintained.", False), ("Version 3.x is no longer maintained.", True),
    ("Lib is no longer maintained.", True), ("Since 2024 this package has been deprecated.", True),
    ("Python 3.8 is no longer supported. This project is no longer maintained.", True),
])
def test_a_page_about_older_versions_is_not_a_page_about_the_end(text, asks):
    assert (checks.page(Package("lib", "3.1"), "u", text)[0].level == checks.ASK) is asks


@pytest.mark.parametrize("output, words", [
    ("ERROR: Could not find a version that satisfies the requirement lib==9 (from versions: 1.0, 2.0)", "no ready-built release that fits lib==9"),
    ("ERROR: Cannot install a and b because these package versions have conflicting dependencies.", "doesn't fit together"),
])
def test_why_pip_finds_nothing(small_project, output, words):
    machine = FakeMachine()
    machine.resolve = lambda *_: ([], Step(False, 0.1, output))
    report, _ = run(small_project, machine, want="lib==9")
    assert report.verdict == ASK_PERSON and words in report.headline and not report.dead_end
