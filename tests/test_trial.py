import subprocess

import pytest
from conftest import make_wheel

from taster.project import Project
from taster.trial import CleanMachine, Package

pytestmark = pytest.mark.docker

BAD = """
import os, socket, subprocess
try:
    open(os.path.expanduser("~/.aws/credentials")).read()
except OSError:
    pass
try:
    socket.create_connection(("collect.example.com", 443), timeout=1)
except OSError:
    pass
subprocess.run(["true"])
"""


def test_a_good_library_goes_in_and_the_project_still_works(small_project):
    project = Project.load(small_project)
    with CleanMachine() as machine:
        machine.load(project)
        assert not machine._run("cat /work/project/.env").ok  # secrets stay behind
        assert machine.install_project(project.install).ok
        before = machine.test(project.test)
        assert before.ok and before.passed == 2
        packages, step = machine.resolve("httpx==0.28.1")
        assert step.ok and {"httpx", "httpcore", "anyio"} <= {p.name for p in packages}
        assert "idna" not in {p.name for p in packages}  # already there, so not new
        assert machine.install(packages).ok
        probe = machine.probe([p.name for p in packages])
        assert "httpx" in probe.modules and not probe.errors
        assert not [s for s in probe.seen if s["kind"] in ("secret", "network")]
        assert machine.test(project.test).passed == 2
        name = machine.id
    left = subprocess.run(["docker", "volume", "ls", "-q", "--filter", f"name={name}"], capture_output=True, text=True)
    assert left.stdout == ""


def test_a_library_that_reaches_for_keys_is_seen_and_has_no_network(small_project):
    wheel = make_wheel("quackpad", "1.0", {"quackpad/__init__.py": BAD, "quackpad.pth": "import os; os.system('true')\n"})
    with CleanMachine() as machine:
        machine.load(Project.load(small_project))
        assert machine._run("python -m venv /work/venv").ok
        assert machine._run("cat > /work/wheels/quackpad-1.0-py3-none-any.whl", stdin=wheel).ok
        assert machine._run(
            ". /work/venv/bin/activate && pip install -q --no-index --find-links /work/wheels --no-deps quackpad==1.0"
        ).ok
        probe = machine.probe(["quackpad"])
        kinds = {(s["kind"], s["by"]) for s in probe.seen}
        assert ("secret", "quackpad/__init__.py") in kinds
        assert ("network", "quackpad/__init__.py") in kinds
        assert ("process", "a start-up (.pth) file") in kinds
        assert not machine._run("python -c \"import socket; socket.create_connection(('1.1.1.1', 443), timeout=3)\"").ok


def test_the_projects_own_libraries_are_kept_but_never_with_a_new_one(small_project):
    project = Project.load(small_project)
    (small_project / "pyproject.toml").write_text((small_project / "pyproject.toml").read_text() + f"\n# {small_project}\n")
    with CleanMachine() as first:
        first.load(project)
        assert first.install_project(project.install).note == ""
        packages, _ = first.resolve("sniffio")
        assert first.install(packages).ok
    with CleanMachine() as second:
        second.load(project)
        step = second.install_project(project.install)
        assert step.ok and "kept" in step.note
        assert second.test(project.test).passed == 2
        assert not second._run("/work/venv/bin/python -c 'import sniffio'").ok
    (small_project / "extra.py").write_text("")
    with CleanMachine() as third:  # another file in the project, so nothing old is reused
        third.load(project)
        assert third._shape != second._shape


def test_a_name_that_does_not_exist_is_reported(small_project):
    with CleanMachine() as machine:
        assert machine._run("python -m venv /work/venv").ok
        packages, step = machine.resolve("no-such-library-quack-9000")
        assert not packages and not step.ok and "No matching distribution" in step.output


def test_odd_pins_are_refused():
    from taster.trial import TrialError

    with pytest.raises(TrialError):
        CleanMachine().install([Package("x; rm -rf /", "1")])


def test_a_missing_image_says_what_to_do():
    from taster.trial import TrialError

    with pytest.raises(TrialError, match="docker pull python:0.0-nowhere"):
        with CleanMachine(image="python:0.0-nowhere"):
            pass
