import subprocess

import pytest

from taster.agent import ADD, REFUSE, Report
from taster.checks import ASK, Finding
from taster.project import Project
from taster.pull import PullError, body, make_branch


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(small_project):
    git(small_project, "init", "-q", "-b", "main")
    git(small_project, "config", "user.name", "t")
    git(small_project, "config", "user.email", "t@example.com")
    git(small_project, "add", "pyproject.toml", "shop.py", "tests")
    git(small_project, "commit", "-qm", "start")
    return small_project


def test_the_branch_holds_one_new_line_and_open_work_is_untouched(repo):
    (repo / "shop.py").write_text("half finished")
    branch = make_branch(Project.load(repo), Report("httpx", "shop", ADD, "ok", "httpx>=0.28.1"))
    assert branch == "taster/add-httpx"
    diff = [x for x in git(repo, "diff", "main", branch).splitlines() if x[:1] in "+-" and x[:3] not in ("+++", "---")]
    assert diff == ['+    "httpx>=0.28.1",']
    assert (repo / "shop.py").read_text() == "half finished" and git(repo, "branch", "--show-current") == "main"
    assert len(git(repo, "worktree", "list").splitlines()) == 1


def test_a_refused_library_gets_no_branch(repo):
    with pytest.raises(PullError):
        make_branch(Project.load(repo), Report("x", "shop", REFUSE, "no", "x>=1"))
    assert git(repo, "branch", "--format", "%(refname:short)") == "main"


def test_outside_text_cannot_add_its_own_layout():
    text = body(Report("x", "shop", ASK, "h", findings=[Finding(ASK, "Firecrawl", "a | b\n# Big <img src=x> [click](http://x)")]))
    assert "<img" not in text and "\n# Big" not in text and "[click]" not in text
