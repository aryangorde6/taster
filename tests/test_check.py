import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from taster import agent, cli, npm
from taster.kinds import JAVASCRIPT, PYTHON
from taster.produck import ProduckServices
from taster.services import ServiceError
from taster.trial import Package, Step, TrialError
from test_agent import FakeServices, hole
from test_produck import FakeRouter


@pytest.fixture
def project(tmp_path, monkeypatch):
    data = {"dependencies": {"safe": "*", "request": "^2"}, "devDependencies": {"tool": "1"}}
    packages = {"": data, "node_modules/safe": {"version": "5.0.0"},
                "node_modules/tool": {"version": "1.1.0", "dependencies": {"shared": "2"}},
                "node_modules/request": {"version": "2.88.2", "dependencies": {"shared": "1"}},
                "node_modules/shared": {"version": "2.0.0"},
                "node_modules/request/node_modules/shared": {"version": "1.0.0", "dependencies": {"request": "*"}}}
    (tmp_path / "package.json").write_text(json.dumps(data))
    path = tmp_path / "package-lock.json"
    path.write_text(json.dumps({"packages": packages}))
    state = SimpleNamespace(argv=["check", "--js", "--project", str(tmp_path)], packages=packages, path=path, data=data,
                            batches=[], repos=[], views=[], missing=set(), deprecated=set(), latest={}, bad_view=set(), partial=False,
                            installed=[], latest_tree=None)

    class Services(FakeServices):
        def holes(self, packages):
            state.batches.append(packages)
            found = {k: v for k, v in super().holes(packages).items() if k not in state.missing}
            if state.partial:
                raise ServiceError("OSV", "incomplete", known=found)
            return found

        def repository(self, owner, name):
            state.repos.append(name)
            return super().repository(owner, name)

        def page(self, *_):
            pytest.fail("paid page")

        def moves(self, *_):
            pytest.fail("paid search")

    class Machine:
        kind = JAVASCRIPT

        def __enter__(self):
            return self

        def __exit__(self, *_):
            state.closed = True

        def load(self, project):
            pass

        def install_project(self, command):
            state.installed.append(command)
            self.before = {"packages": packages}
            return Step(True, 0, "")

        def record(self, p):
            state.views.append(p.pin)
            if p.name in state.bad_view:
                raise TrialError("unavailable")
            return replace(p, links=(f"https://github.com/o/{p.name}",), deprecated="retired" if p.name in state.deprecated else "")

        def resolve(self, request):
            name = request.split("@")[0]
            version = state.latest.get(name, packages["node_modules/" + name]["version"])
            self.lock_text = json.dumps({"packages": state.latest_tree or packages})
            return [Package(name, version, kind=self.kind)], Step(True, 0, "")

    state.services = Services()
    monkeypatch.setattr(cli, "_check_services", lambda: state.services)
    monkeypatch.setattr(npm, "NpmMachine", Machine)
    return state


def test_one_batch_exact_nested_versions_and_no_install(project, capsys):
    assert cli.main(project.argv) == 0
    assert not project.installed and project.closed
    assert len(project.batches) == 1
    assert set(project.batches[0]) == {("safe", "5.0.0"), ("request", "2.88.2"), ("tool", "1.1.0"),
                                       ("shared", "1.0.0"), ("shared", "2.0.0")}
    assert set(project.views) == {"safe@5.0.0", "tool@1.1.0", "request@2.88.2"}
    assert set(project.repos) == {"safe", "request", "tool"}
    out = capsys.readouterr().out
    assert "3 libraries" in out and "safe" not in out and len(out.splitlines()) == 1


def test_worst_first_and_only_affected_parents(project, capsys):
    project.services.known = {("shared", "1.0.0"): [hole("CVE-1", "CRITICAL", name="shared")],
                              ("tool", "1.1.0"): [hole("CVE-2", "HIGH", "2.0.0", name="tool")]}
    project.deprecated.add("request")
    project.latest["tool"] = "2.0.0"
    assert cli.main(project.argv) == 1
    out = capsys.readouterr().out
    assert "2 should go" in out and "brings shared@1.0.0" in out and "deprecated" in out
    assert out.index("taster replace request") < out.index("taster add tool")
    assert "safe" not in out and "taster replace shared" not in out


def test_new_parent_still_brings_problem(project, capsys):
    project.services.known = {("shared", "1.0.0"): [hole("CVE-1", "CRITICAL", "1.2.0", name="shared")]}
    project.latest["request"] = "3.0.0"
    assert cli.main(project.argv) == 1
    assert "taster replace request" in capsys.readouterr().out
    project.latest_tree = {"node_modules/request": {"version": "3.0.0"}}
    assert cli.main(project.argv) == 1
    assert "taster add request" in capsys.readouterr().out


@pytest.mark.parametrize("partial", [True, False])
def test_no_answer_overrides_bad_but_keeps_known_evidence(project, capsys, partial):
    project.partial = partial
    project.missing.add(("shared", "1.0.0"))
    project.services.known = {("safe", "5.0.0"): [hole("MAL-1", "LOW", name="safe")]}
    assert cli.main(project.argv) == 2
    out = capsys.readouterr().out
    assert "malicious" in out and "OSV gave no answer for shared@1.0.0" in out and "1 incomplete" in out
    assert "taster replace request" not in out


@pytest.mark.parametrize("service", ["GitHub", "OSV", "npm"])
def test_outage(project, capsys, service):
    project.services.down = [service]
    if service == "npm":
        project.bad_view.add("request")
    assert cli.main(project.argv) == 2
    assert service in capsys.readouterr().out


def test_no_lock(project):
    project.path.unlink()
    assert cli.main(project.argv) == 0
    assert project.installed == ["npm install --ignore-scripts"]


def test_absent_version_is_unknown(project, capsys):
    del project.packages["node_modules/safe"]
    project.path.write_text(json.dumps({"packages": project.packages}))
    assert cli.main(project.argv) == 2
    assert "installed version" in capsys.readouterr().out


def test_warning_only(project, capsys):
    project.services.repo = {"archived": True}
    assert cli.main(project.argv) == 0
    assert "needs a look" in capsys.readouterr().out


def test_python_with_extra_and_nested(project, monkeypatch, tmp_path, capsys):
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies=["direct"]\n[project.optional-dependencies]\nfoo=["extra"]\n')
    project.services.known = {("direct", "1"): [hole("GHSA-1", "HIGH", "2", name="direct")]}

    class Python:
        kind = PYTHON

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def load(self, project):
            pass

        def install_project(self, command):
            assert "extra" in command
            return Step(True, 0, "")

        def _run(self, *args, **kwargs):
            data = [[name, "1", reqs, [], f"https://github.com/a/{name}", ""] for name, reqs in
                    [("direct", ["sub>=1"]), ("extra", ["sub"]), ("sub", []), ("unrelated", [])]]
            return Step(True, 0, json.dumps(data + [{}]))

    monkeypatch.setattr(agent, "CleanMachine", Python)
    assert cli.main(["check", "--python", "--project", str(tmp_path)]) == 1
    assert project.batches == [[("direct", "1"), ("sub", "1"), ("extra", "1")]]
    assert project.repos == ["direct", "extra"] and "taster add direct" in capsys.readouterr().out


def test_no_paid_routes_in_discovery(monkeypatch):
    class Router(FakeRouter):
        def search(self, code):
            assert "firecrawl" not in code and "exa:" not in code
            assert "osv:" in code and "github:" in code
            return super().search(code)

    services = ProduckServices(Router())
    monkeypatch.setattr(cli.ProduckServices, "from_environment", lambda: services)
    assert cli._check_services().calls[0]["tool"] == "search"


def test_empty_project(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text("{}")
    monkeypatch.setattr(cli, "_check_services", lambda: pytest.fail("connected"))
    assert cli.main(["check", "--project", str(tmp_path)]) == 0


def test_missing_nested_version(project):
    del project.packages["node_modules/shared"]
    project.path.write_text(json.dumps({"packages": project.packages}))
    assert cli.main(project.argv) == 2


def test_stale_lock(project):
    project.packages[""]["dependencies"]["safe"] = "10"
    project.path.write_text(json.dumps({"packages": project.packages}))
    assert cli.main(project.argv) == 2


def test_unreadable_requirement_not_reported_clean(tmp_path):
    (tmp_path / "requirements.txt").write_text("-r requirements-dev.txt\n")
    assert cli.main(["check", "--project", str(tmp_path)]) == 2


def test_check_example(project):
    project.deprecated.add("request")
    project.services.known = {("shared", "1.0.0"): [hole("CVE-1", "CRITICAL", name="shared")]}
    assert cli.main(project.argv) == 1
