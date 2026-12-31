import json
import shutil
import subprocess
from pathlib import Path

import pytest
from test_agent import FakeMachine, FakeServices, OK, hole
from test_instead import page, record
from test_produck import FakeRouter

from taster import checks, cli, instead, npm
from taster.agent import ADD, ASK_PERSON, REFUSE, Taster
from taster.kinds import JAVASCRIPT as JS, PYTHON
from taster.produck import ProduckServices
from taster.project import Project, ProjectError
from taster.trial import Package, Probe, Step


@pytest.fixture
def shop(tmp_path):
    (tmp_path / "package.json").write_text('{"name":"shop","scripts":{"test":"node --test"}}')
    return tmp_path


def lib(name="lib", version="1.2.3", **kw):
    return Package(name, version, links=("git+https://github.com/o/r.git",), kind=JS, **kw)


class Machine(FakeMachine):
    lock_text = "the lock"

    def __init__(self, *plans, **kw):
        super().__init__(**kw)
        self.plans = list(plans or [[lib()]])

    def resolve(self, want):
        self.asked.append(want)
        plan = self.plans.pop(0)
        return ([], plan) if isinstance(plan, Step) else (plan, OK)


def run(shop, want="lib", machine=None, services=None):
    return Taster(Project.load(shop), services or FakeServices(), machine=lambda: machine or Machine()).consider(want)


def test_mixed_project_requires_a_choice(shop, capsys):
    (shop / "requirements.txt").touch()
    assert cli.main(["add", "dayjs", "--project", str(shop)]) == cli.FAILED
    assert "--js or --python" in capsys.readouterr().err
    assert Project.load(shop, kind=JS).manifest == "package.json"
    assert Project.load(shop, kind=PYTHON).manifest == "requirements.txt"


@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
def test_edit_preserves_style(shop, ending):
    path = shop / "package.json"
    nl = ending or "\n"
    path.write_bytes(('{' + nl + '\t"dependencies": {"z":"1","a_b":"2"}' + nl + '}' + ending).encode())
    project = Project.load(shop)
    before = project.shape()
    project.add_dependency("@a/name@^1.2.3")
    body = path.read_bytes().decode()
    assert body.startswith('{' + nl + '\t"dependencies": {' + nl + '\t\t"@a/name": "^1.2.3"')
    assert body.endswith("}" + ending)
    assert list(json.loads(body)["dependencies"]) == ["@a/name", "a_b", "z"]
    assert before != project.shape()


def test_tracked_private_files_and_copies_stay_out(shop):
    (shop / "node_modules").mkdir()
    (shop / "node_modules/lib").touch()
    (shop / ".npmrc").touch()
    for args in (["init", "-q"], ["add", "-f", "."], ["commit", "-qm", "base"]):
        subprocess.run(["git", *args], cwd=shop, check=True)
    project = Project.load(shop)
    assert project.files() == project.as_committed().files() == ["package.json"]
    (shop / "package.json").write_text("[]")
    with pytest.raises(ProjectError):
        Project.load(shop)


@pytest.mark.parametrize("script", ["", 'echo "Error: no test specified" && exit 1'])
def test_no_test_script(shop, script):
    (shop / "package.json").write_text(json.dumps({"scripts": {"test": script}} if script else {}))
    assert run(shop).verdict == ASK_PERSON
    assert Project.load(shop, test="node --test").test == "node --test"


@pytest.mark.parametrize("lock,manager", [("yarn.lock", "yarn"), ("pnpm-lock.yaml", "pnpm"), ("bun.lock", "bun")])
def test_other_managers(shop, lock, manager):
    (shop / lock).touch()
    report = run(shop)
    assert report.verdict == ADD and not report.lock_text
    assert f"then run {manager} install" in cli._show(report, "")
    (shop / "package-lock.json").touch()
    assert Project.load(shop).install == "npm ci"
    report = run(shop)
    assert report.lock_text and "lock_text" not in report.as_dict()
    assert "To add: npm install lib@^1.2.3" in cli._show(report, "")


@pytest.mark.parametrize("output", ["# pass 7\n# fail 2", "ℹ pass 7\nℹ fail 2", "Tests  2 failed | 7 passed (9)",
                                    "Tests: 2 failed, 7 passed, 9 total\nSuites: 1 passed", "7 passing (5ms)\n2 failing",
                                    "7 tests passed\n2 tests failed", "# pass  7\n# fail  2", "# { total: 9, pass: 7, fail: 2 }"])
def test_counts(output):
    assert npm.counts(output) == (7, 2)


def test_lock_paths_platform_and_changes():
    before = {"packages": {"node_modules/same": {"version": "1.0.0"}, "node_modules/lib": {"version": "0.5.0"}}}
    after = {"packages": {**before["packages"], "node_modules/lib": {"version": "1.2.3", "deprecated": "old"},
                          "node_modules/lib/node_modules/b": {"version": "2.0.0", "hasInstallScript": True},
                          "node_modules/b": {"version": "1.0.0"},
                          "node_modules/@binary/linux": {"version": "1.0.0", "optional": True, "os": ["linux"], "cpu": ["x64"]},
                          "node_modules/win": {"version": "1.0.0", "optional": True, "os": ["win32"]},
                          "node_modules/arm": {"version": "1.0.0", "optional": True, "cpu": ["!x64"]}}}
    packages = npm.changes(before, after, "lib")
    assert [p.pin for p in packages] == ["lib@1.2.3", "b@2.0.0", "b@1.0.0", "@binary/linux@1.0.0"]
    assert packages[0].replaces == "0.5.0" and packages[0].deprecated and packages[1].has_install_script


def serious(name="lib", fix=None):
    record = hole("GHSA-1", "HIGH", fix, name)
    record["affected"][0]["ranges"][0]["type"] = "SEMVER"
    return record


def test_move_to_fix_checks_new_tree(shop):
    machine = Machine([lib()], [lib(version="2.0.0")])
    report = run(shop, "lib@1", machine, FakeServices({("lib", "1.2.3"): [serious(fix="2.0.0")]}))
    assert report.verdict == ADD and report.requirement == "lib@^2.0.0"
    assert machine.asked == ["lib@1", "lib@>=2.0.0"] and machine.installed == [lib(version="2.0.0")]
    assert checks.github_repository(lib()) == ("o", "r")


def test_no_npm_fix_or_no_clean_parent(shop):
    machine = Machine([lib()], Step(False, 0, "ETARGET"))
    report = run(shop, "lib", machine, FakeServices({("lib", "1.2.3"): [serious(fix="2.0.0")]}))
    assert report.verdict == REFUSE and "No fixed version" in report.headline
    machine = Machine([lib(), lib("child")], [lib(version="2.0.0"), lib("child")])
    report = run(shop, "lib@1", machine, FakeServices({("child", "1.2.3"): [serious("child", "2.0.0")]}))
    assert report.verdict == REFUSE and report.dead_end and machine.asked == ["lib@1", "lib@latest"]


def test_deprecated_old_version_or_whole_library(shop):
    old = lib(deprecated="use the other one")
    machine = Machine([old], [lib(version="2.0.0")])
    report = run(shop, "lib@1", machine)
    assert machine.asked == ["lib@1", "lib@latest"]
    assert report.verdict == ADD and report.skipped
    pages = [page("Replace deprecated lib with axios", f"{o}/app") for o in "ab"]
    projects = [record("a/app", language="Vue"), record("b/app", language="Svelte")]
    machine = Machine([old], [lib("axios")])
    report = run(shop, machine=machine, services=FakeServices(pages=pages, projects=projects))
    assert report.verdict == REFUSE and "use the other one" in report.headline
    assert report.instead.report.verdict == ADD and machine.installed == [lib("axios")]


def test_not_found_and_offline_failure(shop):
    assert run(shop, machine=Machine(Step(False, 0, "E404"))).verdict == REFUSE
    report = run(shop, machine=Machine(Step(False, 0, "ETARGET", note="1.0.0, 1.2.0")))
    assert report.verdict == ASK_PERSON and "1.2.0" in report.headline
    machine = Machine([lib(has_install_script=True)])
    machine.install = lambda _: Step(False, 1, "failed")
    report = run(shop, machine=machine)
    assert report.verdict == ASK_PERSON and "fetch or build" in report.headline


@pytest.mark.parametrize("main,probe,verdict", [
    (lib(), Probe(["lib"], errors={"lib": "ReferenceError: window is not defined"}), ADD),
    (lib(), Probe(["lib"], errors={"lib": "ReferenceError: document is not defined"}), ADD),
    (lib(), Probe(["lib"], errors={"lib": "ReferenceError: navigator is not defined"}), ADD),
    (lib(), Probe(["lib"], errors={"lib": "unrelated error"}), ASK_PERSON),
    (lib("@types/abc"), Probe(), ADD),
    (lib(command_only=True), Probe(["lib"], errors={"lib": "Cannot find module"}), ADD),
    (lib(), Probe(["lib"], [{"kind": "secret", "phase": "install", "detail": ".netrc", "by": "lib"}]), REFUSE),
])
def test_observation(shop, main, probe, verdict):
    report = run(shop, main.name, Machine([main], probe=probe))
    assert report.verdict == verdict


def test_replacements_are_specific_and_known():
    titles = ["replace request with @cypress/request", "replace requests with wrong", "replace request with built-in fetch",
              "replace request with node:http", "replace request with https", "replace request with axios"]
    moves = instead.read("request", [page(t, f"{i}/r") for i, t in enumerate(titles)], JS)
    assert [m.new for m in moves] == ["@cypress/request", JS.own, JS.own, JS.own, "axios"]
    moves = instead.read("xlsx", [page("replace vulnerable xlsx@0.18.5 with @e965/xlsx", f"{i}/r") for i in range(6)], JS)
    records = [record(f"{i}/r", 100, lang) for i, lang in enumerate(("JavaScript", "TypeScript", "Vue", "Svelte", "Python"))]
    assert not instead.rank(moves, records[:1] + [record("5/r", 99, "Vue")], JS)[0]
    assert len(instead.rank(moves, records, JS)[0][0].projects) == 4


def test_services_use_the_right_registry_and_separate_cache(tmp_path):
    router = FakeRouter({"status": 200, "hits": []}, {"status": 200, "hits": []}, {"status": 200, "hits": []},
                        [{"name": "a", "version": "1", "status": 200, "vulns": []}])
    ProduckServices(router, keep=tmp_path).moves("request")
    npm_service = ProduckServices(router, keep=tmp_path, kind=JS)
    npm_service.moves("request")
    npm_service.vulnerable_moves("xlsx")
    npm_service.holes([("a", "1")])
    assert "Python library" in router.sent[0]
    assert "replace deprecated request" in router.sent[1] and "npm library" in router.sent[1]
    assert "replace vulnerable xlsx npm package with" in router.sent[2]
    assert 'ecosystem: "npm"' in router.sent[3] and "SEMVER" in router.sent[3]
    assert JS.page("xlsx") == "https://www.npmjs.com/package/xlsx"


def test_hook_watches_lifecycle_and_import_only(tmp_path):
    if not shutil.which("node"):
        pytest.skip("needs an existing Node runtime")
    hook = Path(npm.__file__).with_name("hook.js").read_text().replace("/work/seen", str(tmp_path / "seen"))
    (tmp_path / "hook.cjs").write_text(hook)
    (tmp_path / "sample").touch()
    script = "require('fs').readFileSync(process.env.HOME + '/sample'); require('child_process').execSync('true')"
    for env in ({}, {"npm_lifecycle_event": "postinstall"}, {"TASTER_IMPORT": "lib"}):
        subprocess.run([shutil.which("node"), "--require", "./hook.cjs", "-e", script], cwd=tmp_path,
                       env={"HOME": str(tmp_path), **env}, check=True)
    events = [json.loads(line) for line in (tmp_path / "seen").read_text().splitlines()]
    assert [(e["phase"], e["kind"]) for e in events] == [(p, k) for p in ("install", "import") for k in ("secret", "process")]


@pytest.mark.parametrize("text, asks", [
    ("## Migration guides\n\n- Request migration guide - (Note that Request is unmaintained)\n- Axios", False),
    ("Note that Got is unmaintained.", True), ("Please note that this package is unmaintained.", True), ("Got is unmaintained.", True),
    ("Sadly, Development is discontinued and nobody answers: this project is no longer maintained.", True),
    ("Version 11 is no longer maintained.", False), ("Version 16 is no longer maintained.", True),
])
def test_a_page_that_calls_another_library_unmaintained(text, asks):
    package = Package("got", "16.3.2", links=("https://github.com/sindresorhus/got",), kind=JS)
    assert (checks.page(package, "u", text)[0].level == checks.ASK) is asks


def test_a_project_with_another_name_still_speaks_about_itself():
    package = Package("xlsx", "0.18.5", links=("https://github.com/SheetJS/sheetjs",), kind=JS)
    assert checks.page(package, "u", "We are sorry that SheetJS is no longer maintained.")[0].level == checks.ASK
