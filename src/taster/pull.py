"""Hand the change over: a branch with one new line, and a pull request that carries the evidence."""

from __future__ import annotations

import re
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path

from .agent import ADD, REFUSE, Report
from .checks import ASK, BLOCK
from .kinds import JAVASCRIPT
from .project import NPM_LOCKS, Project

_MARK = {BLOCK: "✗", ASK: "?", "note": "✓"}
_WORD = {ADD: "Add it", REFUSE: "Don't add it", "ask": "Your call"}


class PullError(Exception):
    """Git or GitHub refused the change."""


def body(report: Report, asked: Report | None = None) -> str:
    """The evidence as Markdown. Text that came from outside is flattened so it can't add its own layout.

    `asked` is the report on the library that was asked for, when this one takes its place.
    """
    lines = _why_another(asked) if asked else []
    lines += [f"**{_WORD[report.verdict]}.** {_flat(report.headline)}", ""]
    if report.requirement and report.verdict == ADD:
        counted = None not in (report.tests_before, report.tests_after)
        tests = f"Tests before: {report.tests_before}, after: {report.tests_after}." if counted else "The project's test command passed before and after."
        lines += [f"Adds `{report.requirement}`. {tests}", ""]
    lines += ["| | What was found | Source |", "|---|---|---|"]
    lines += [f"| {_MARK[f.level]} | {_flat(f.text)} | {f'[{f.source}]({f.link})' if f.link else f.source} |" for f in report.findings]
    if report.skipped:
        lines += ["", "**Versions turned down on the way**", *[f"- {_flat(s)}" for s in report.skipped]]
    if len(report.packages) > 1:
        lines += ["", f"<details><summary>All {len(report.packages)} packages that go in</summary>", "", *[f"- `{p.pin}`" for p in report.packages], "", "</details>"]
    services = "OSV, GitHub, Firecrawl and Exa" if asked else "OSV, GitHub and Firecrawl"
    directly = sorted({c["service"] for c in report.calls if c["tool"] == "direct"})
    around = f" {' and '.join(directly)} had to be asked directly, because Produck gave no answer." if directly else ""
    lines += ["", f"{services} were asked through Produck.{around} What this doesn't show: a package can still misbehave later, when its functions are called."]
    return "\n".join(lines) + "\n"


def _why_another(asked: Report) -> list[str]:
    other = asked.instead
    movers = [f"- [{_flat(p['name'])}]({p['link']}) ({p['stars']:,} stars)" for p in other.projects[:5]]
    return [f"**This adds `{other.name}`, not `{_flat(asked.want)}`.** {_flat(asked.headline)}.", "",
            f"Known projects that merged the same move ({len(other.projects)} found):", *movers, "",
            f"It is a different library, so code written for `{_flat(asked.want)}` has to change.", ""]


def ready(project: Project) -> None:
    """The trial uses the files as they are now, and a branch starts from the last commit. Both must list the same libraries."""
    # A deleted lock is missing on disk but would reappear in the branch from HEAD.
    files = [project.manifest, *NPM_LOCKS] if project.kind is JAVASCRIPT else [project.manifest]
    if _git(project.root, "status", "--porcelain", "--", *files):
        raise PullError(f"{' or '.join(files)} has changes that aren't committed. Commit them or set them aside first, so the branch holds what was tried")


def make_branch(project: Project, report: Report) -> str:
    """Commit the new line on its own branch, in a separate working folder, so open work isn't touched."""
    if report.verdict != ADD:
        raise PullError("only a library that passed gets a branch")
    if project.lock and not report.lock_text.strip():
        raise PullError(f"the clean machine returned no {project.lock}")
    ready(project)
    root = Path(_git(project.root, "rev-parse", "--show-toplevel"))
    inside = project.root.relative_to(root)
    branch = "taster/add-" + re.sub(r"[^a-z0-9.]+", "-", project.kind.library(report.requirement)[1].lower()).strip("-")
    with tempfile.TemporaryDirectory(prefix="taster-") as folder:
        tree = Path(folder) / "tree"
        _git(root, "worktree", "add", "--quiet", "-b", branch, str(tree), "HEAD")
        try:
            changed = [replace(project, root=tree / inside).add_dependency(report.requirement)]
            if project.lock:  # npm's lock file, as the clean machine left it
                (tree / inside / project.lock).write_text(report.lock_text, encoding="utf-8")
                changed.append(project.lock)
            _git(tree / inside, "add", "--", *changed)
            _git(tree / inside, "commit", "--quiet", "-m", f"Add {report.requirement}")
        except BaseException:
            _git(root, "worktree", "remove", "--force", str(tree))
            _git(root, "branch", "-D", branch)
            raise
        _git(root, "worktree", "remove", "--force", str(tree))
    return branch


def open_pull_request(project: Project, report: Report, branch: str, asked: Report | None = None) -> str:
    return _publish(project, branch, f"Add {report.requirement}", body(report, asked))


def _publish(project: Project, branch: str, title: str, evidence: str) -> str:
    _git(project.root, "push", "--quiet", "-u", "origin", branch)
    said = _call(["gh", "pr", "create", "--head", branch, "--title", title, "--body-file", "-"],
                 project.root, evidence).split()
    if not said:
        raise PullError(f"the branch {branch} is pushed, but GitHub didn't say whether the pull request was opened")
    return said[-1]


def _git(folder: Path, *args: str) -> str:
    return _call(["git", *args], folder)


def _call(command: list[str], folder: Path, text: str | None = None) -> str:
    try:
        done = subprocess.run(command, cwd=folder, input=text, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PullError(f"{command[0]} didn't run: {error}") from error
    if done.returncode:
        raise PullError(f"{' '.join(command[:3])} failed: {done.stderr.strip()[-300:]}")
    return done.stdout.strip()


def _flat(text: str) -> str:
    return re.sub(r"[|<>`\[\]]", " ", " ".join(text.split()))


def replacement(project: Project, base: str, old: str, new: str, changes: dict, evidence: str,
                branch: bool, request: bool) -> str:
    """Stage exactly the tested bytes. Create the branch only after a successful commit."""
    ready(project)
    root = Path(_git(project.root, "rev-parse", "--show-toplevel"))
    title = f"Replace {old} with {new}"
    name = "taster/replace-" + re.sub(r"[^a-z0-9.]+", "-", old.lower()).strip("-")
    with tempfile.TemporaryDirectory(prefix="taster-") as folder:
        tree = Path(folder) / "tree"
        try:
            _git(root, "worktree", "add", "--quiet", "--detach", str(tree), base)
            here = tree / project.root.relative_to(root)
            for file, content in changes.items():
                path = here / file
                if path.is_symlink() or not path.resolve().is_relative_to(here) or any(p.is_symlink() for p in path.parents if p != tree):
                    raise PullError(f"can't hand over a link: {file}")
                if content is None:
                    path.unlink()
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
            _git(here, "--literal-pathspecs", "add", "--", *changes)
            if not (branch or request):
                return _git(here, "diff", "--cached", "--no-ext-diff", "--no-textconv")
            _git(here, "commit", "--quiet", "-m", title)
            _git(here, "branch", name, "HEAD")
        finally:
            if (tree / ".git").is_file():
                _git(root, "worktree", "remove", "--force", str(tree))
    if request:
        return _publish(project, name, title, evidence)
    return name
