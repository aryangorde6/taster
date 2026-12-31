from taster import cli
from test_check import project


def test_progress_keeps_the_summary_on_stdout(project, capsys):
    assert cli.main(project.argv) == 0
    out, err = capsys.readouterr()
    assert len(out.splitlines()) == 1
    assert "installed versions" in err and "OSV" in err and "(3/3)" in err


import json

import pytest

from taster import agent, requirements
from taster.kinds import PYTHON
from taster.project import Project
from taster.trial import Step
from test_agent import FakeServices, hole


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
