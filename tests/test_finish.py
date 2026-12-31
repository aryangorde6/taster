import json

import pytest

from taster import agent, cli, requirements
from taster.kinds import PYTHON
from taster.project import Project
from taster.trial import Step
from test_agent import FakeServices, hole
from test_check import project


def test_progress_keeps_the_summary_on_stdout(project, capsys):
    assert cli.main(project.argv) == 0
    out, err = capsys.readouterr()
    assert len(out.splitlines()) == 1
    assert "installed versions" in err and "OSV" in err and "(3/3)" in err


@pytest.mark.parametrize("editable", ["-e .", "-e .[dev]", "--editable=.[dev]"])
def test_editable_includes_lists_once(tmp_path, monkeypatch, capsys, editable):
    (tmp_path / "pyproject.toml").write_text('[project]\nname="app"\ndependencies=["A"]\n[project.optional-dependencies]\ndev=["b"]\n')
    (tmp_path / "requirements.txt").write_text(editable + "\na\n-r sub/first.txt\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub/first.txt").write_text("--requirement=../more.txt\n")
    (tmp_path / "more.txt").write_text("c==1\n")
    seen = []

    class Machine:
        kind = PYTHON

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def load(self, project):
            pass

        def install_project(self, command):
            assert "c==1" in command and "index-url" not in command and "hash" not in command
            return Step(True, 0, "")

        def _run(self, *_args, **_kwargs):
            return Step(True, 0, json.dumps([[n, "1", [], [], "https://github.com/o/" + n, ""] for n in "abc"] + [{}]))

    class Services(FakeServices):
        def holes(self, packages):
            seen.extend(packages)
            return super().holes(packages)

    monkeypatch.setattr(cli, "_check_services", lambda: Services({("c", "1"): [hole("GHSA-1", "HIGH", name="c")]}))
    monkeypatch.setattr(agent, "CleanMachine", Machine)
    args = ["check", "--project", str(tmp_path)]
    assert cli.main(args) == 1
    assert sorted(seen) == [(n, "1") for n in "abc"]
    assert "taster replace c" in capsys.readouterr().out
    (tmp_path / "more.txt").write_text("--index-url https://private.invalid\nc==1 --hash=sha256:foo\n--other\n")
    assert cli.main(args) == 2
    out = capsys.readouterr().out
    assert all(f"more.txt line {i}" in out for i in [1, 2, 3])
    assert "private.invalid" not in out and "taster replace c" in out


@pytest.mark.parametrize("path", ["../other.txt", "other.txt", "requirements.txt", "missing.txt", "/other.txt"])
def test_bad_include_reports_location(tmp_path, path):
    root = tmp_path / "app"
    root.mkdir()
    (tmp_path / "other.txt").write_text("outside\n")
    (root / "other.txt").symlink_to(tmp_path / "other.txt")
    (root / "requirements.txt").write_text(f"inside\n-r {path}\n")
    lists = requirements.read(Project.load(root))
    assert lists.names == {"inside": "inside"}
    assert "requirements.txt line 2" in lists.problems[0]


def test_replace_editable_and_included_lists(tmp_path, monkeypatch):
    import shlex
    import sys

    from test_agent import FakeMachine
    from test_replace import git, repo

    root = tmp_path / "app"
    root.mkdir()
    (root / "pyproject.toml").write_text('[project]\nname="app"\ndependencies=["other"]\n')
    (root / "requirements.txt").write_text("-e .[dev]\nold\n-r more.txt\n")
    (root / "more.txt").write_text("old==1 # keep\n")
    (root / "app.py").write_text("import old")
    repo(root)
    editor = tmp_path / "edit.py"
    editor.write_text("from pathlib import Path\nPath('app.py').write_text('import new')")
    argv = ["replace", "old", "--with", "new", "--branch", "--project", str(root),
            "--agent", shlex.join([sys.executable, str(editor)])]

    class Python(FakeMachine):
        kind = PYTHON
        prepare = "venv"
        changed = False

        def load(self, project):
            self.project = project

        def _run(self, command, **kw):
            if command.startswith("venv"):
                assert "new>=1.0" in command and "old" not in command
                assert b"new>=1.0" in self.project._contents()["more.txt"][0]
                self.changed = True
            name = "new" if self.changed else "old"
            return Step(True, 0, json.dumps([[name, "1.0", [], [], "https://github.com/o/lib", ""], {}]))

    monkeypatch.setattr(cli, "_services", FakeServices)
    monkeypatch.setattr(agent, "CleanMachine", Python)
    (root / "more.txt").write_text("old==2")
    assert cli.main(argv) == 3
    (root / "more.txt").write_text("old==1 # keep\n")
    assert cli.main(argv) == 0
    assert git(root, "show", "taster/replace-old:requirements.txt") == "-e .[dev]\nnew>=1.0\n-r more.txt"
    assert git(root, "show", "taster/replace-old:more.txt") == "new>=1.0 # keep"


def test_workspace_nested_and_hoisted(project, tmp_path, capsys):
    data = {"workspaces": ["packages/*"]}
    (tmp_path / "package.json").write_text(json.dumps(data))
    project.packages[""] = data
    for name in ["shop", "tools"]:
        path = tmp_path / "packages" / name
        path.mkdir(parents=True)
        member = {"name": name, "dependencies": {"safe": "*", "shared": "*"}, "devDependencies": {"safe": "*"}}
        if name == "shop":
            member["dependencies"]["tools"] = "*"
        (path / "package.json").write_text(json.dumps(member))
        project.packages["packages/" + name] = member
        project.packages["node_modules/" + name] = {"link": True, "resolved": "packages/" + name}
    project.packages["packages/shop/node_modules/shared"] = {"version": "1.0.0"}
    project.path.write_text(json.dumps({"packages": project.packages}))
    project.services.known = {("shared", "1.0.0"): [hole("GHSA-1", "CRITICAL", name="shared")]}
    assert cli.main(project.argv) == 1
    assert sorted(project.views) == ["safe@5.0.0", "shared@1.0.0", "shared@2.0.0"]
    out = capsys.readouterr().out
    assert "shared in packages/shop" in out and "taster replace shared --project packages/shop" in out
    assert "packages/tools" not in out


@pytest.mark.parametrize("reply", [None, {}, {("request", "2.88.2"): [{"id": ""}]}])
def test_missing_batch_is_incomplete(project, capsys, reply):
    project.services.holes = lambda _: reply
    assert cli.main(project.argv) == 2
    assert "3 incomplete" in capsys.readouterr().out


def test_missing_github_date(project, capsys):
    project.services.repo = {"pushed_at": None}
    assert cli.main(project.argv) == 2
    assert "last change unknown" in capsys.readouterr().out


def test_keep_test_tools_in_an_editable_install(tmp_path):
    (tmp_path / "requirements.txt").write_text("-e .\nmain\n")
    (tmp_path / "requirements-dev.txt").write_text("pytest-cov\n")
    (tmp_path / "requirements-test.txt").write_text("pytest>=8\n")
    p = Project.load(tmp_path)
    lists = requirements.read(p)
    assert set(lists.names) == {"main", "pytest-cov", "pytest"}
    command = lists.prepare(p, set(lists.names)).install
    assert "pytest-cov" in command and "pytest>=8" in command and "-e ." in command


def test_no_npm_record_never_looks_clean(project, monkeypatch, capsys):
    monkeypatch.setattr(agent.npm.NpmMachine, "record", lambda *_: None)
    assert cli.main(project.argv) == 2
    assert "npm gave no record" in capsys.readouterr().out
