"""taster add <library>: check it, try it, then open a pull request or say why not."""

from __future__ import annotations

import argparse
import json
import signal
import sys
from pathlib import Path

from . import __version__, audit, coder, guard, pull, replace
from .agent import ADD, ASK_PERSON, REFUSE, Event, Report, Taster, library
from .checks import ASK, BLOCK
from .kinds import JAVASCRIPT, PYTHON
from .produck import ProduckServices
from .project import Project, ProjectError
from .services import ServiceError
from .trial import TrialError

EXIT = {ADD: 0, REFUSE: 1, ASK_PERSON: 2}
FAILED = 3
_TITLE = {ADD: "ADD IT", REFUSE: "DON'T ADD IT", ASK_PERSON: "YOUR CALL"}
_COLOUR = {ADD: "32", REFUSE: "31", ASK_PERSON: "33", BLOCK: "31", ASK: "33"}
_MARK = {BLOCK: "x", ASK: "?"}


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        """A mistyped command isn't an answer, so it doesn't end with 2, which means "your call"."""
        self.print_usage(sys.stderr)
        self.exit(FAILED, f"{self.prog}: error: {message}\n")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="taster", description="Tries a library on a clean machine before you add it to your project.")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="check and try a library, then hand the change over")
    add.add_argument("library", help="for example httpx, 'httpx==0.28.1' or 'dayjs@^1'")
    swap = commands.add_parser("replace", help="move source code from a library you have to a checked replacement")
    swap.add_argument("library")
    swap.add_argument("--with", dest="choice", metavar="NAME", help="try a replacement you choose")
    swap.add_argument("--agent", metavar="COMMAND", help="a trusted editor that reads its task from stdin")
    check = commands.add_parser("check", help="check existing libraries and what they bring")
    for sub in (add, swap, check):
        language = sub.add_mutually_exclusive_group()
        language.add_argument("--js", dest="kind", action="store_const", const=JAVASCRIPT, help="use package.json")
        language.add_argument("--python", dest="kind", action="store_const", const=PYTHON, help="use the Python project")
        sub.add_argument("--project", type=Path, default=Path("."), help="the project it is for (default: this folder)")
    for sub in (add, swap):
        hand = sub.add_mutually_exclusive_group()
        hand.add_argument("--branch", action="store_true", help="if it passes, commit the change on a new branch")
        hand.add_argument("--pull-request", action="store_true", help="if it passes, push that branch and open a pull request")
    add.add_argument("--install", help="how to install the project, when Taster guesses wrong")
    add.add_argument("--test", help="how to run its tests, when Taster guesses wrong")
    add.add_argument("--json", action="store_true", help="print the full report as JSON")
    commands.add_parser("guard", help="answer a coding agent's hook: reads one tool call as JSON, replies with a decision")
    on = commands.add_parser("protect", help="set up a coding agent to check new libraries")
    on.add_argument("--codex", action="store_true", help="write project hooks in .codex/hooks.json")
    on.add_argument("--project", type=Path, default=Path("."))
    args = parser.parse_args(argv)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # stopped from outside: still remove the clean machine on the way out
    if args.command == "guard":
        return _guard()
    if args.command == "protect":
        return _protect(args.project, args.codex)

    try:
        if args.command in ("check", "replace"):
            project = Project.load(args.project, kind=args.kind)
            if args.command == "check":
                code, result = audit.run(project, _check_services, lambda e: _say(e, file=sys.stderr))
            else:
                code, result = replace.run(project, args, _services, _say)
            print("\n".join(_clean(line) for line in result.split("\n")))
            return code
        say = (lambda event: None) if args.json else _say
        project = Project.load(args.project, args.install, args.test, args.kind)
        library(args.library, project.kind)  # before anything connects or starts
        if args.branch or args.pull_request:
            pull.ready(project)
        report = Taster(project, _services(), say).consider(args.library)
        where = ""
        asked = report if report.instead else None  # the library asked for was refused, and another one took its place
        given = report.instead.report if report.instead else report
        if given.verdict == ADD and (args.branch or args.pull_request):
            where = pull.make_branch(project, given)
            if args.pull_request:
                where = pull.open_pull_request(project, given, where, asked)
    except coder.Refusal as error:
        print(f"taster: {_clean(str(error))}", file=sys.stderr)
        return 1
    except (ProjectError, TrialError, ServiceError, pull.PullError, ValueError) as error:
        print(f"taster: {_clean(str(error))}", file=sys.stderr)
        return FAILED
    except Exception as error:  # a mistake in Taster must never look like an answer
        print(f"taster: stopped with an error, so nothing is known about this library: {type(error).__name__}", file=sys.stderr)
        return FAILED
    print(json.dumps({**report.as_dict(), "handed_over": where}, indent=2) if args.json else _show(report, where))
    return EXIT[report.verdict]


def _check_services() -> ProduckServices:
    services = ProduckServices.from_environment()
    services.needs = ("holes", "repository")
    services.connect()
    return services


def _services() -> ProduckServices:
    """Connected before anything slow starts, so a missing or refused key shows at once."""
    services = ProduckServices.from_environment()
    services.connect()
    return services


def _protect(folder: Path, codex: bool = False) -> int:
    try:
        path = guard.protect(folder.resolve(), codex)
    except (ProjectError, OSError) as error:
        print(f"taster: {_clean(str(error))}", file=sys.stderr)
        return FAILED
    if not guard.has_commits(folder):
        print("There is no git commit here yet. The guard finds new libraries by comparing with the last commit, so make one first.")
    if codex:
        print(f"Hooks written to {path}. Codex asks once to trust the hooks. Open /hooks to review and trust them.")
    else:
        print(f"The guard is on: {path}")
    print("Start the agent with PRODUCK_API_KEY set. Take the hooks out of that file to switch it off.")
    return 0


def _guard() -> int:
    """Always exit 0 with a decision. When Taster itself fails, the decision is to ask a person."""
    def consider(project: Project, want: str) -> Report:
        return Taster(project, _services()).consider(want)

    event = {}
    try:
        event = json.load(sys.stdin)
        reply = guard.answer(event, consider, guard.Memory())
    except Exception as error:  # a crash here must not let the command through
        reply = guard.failure(event, f"Taster stopped with an error, so nothing was checked: {type(error).__name__}")
    if reply:
        print(json.dumps(reply))
    return 0


def _say(event: Event, *, file=None) -> None:
    mark = _paint("ok", "32") if event.ok else _paint("--", "33")
    print(f"  {mark}  {event.seconds:5.1f}s  {_clean(event.what)}" + (f": {_clean(event.detail)}" if event.detail else ""), file=file, flush=True)


def _show(report: Report, where: str) -> str:
    lines = ["", f"{_paint(_TITLE[report.verdict], _COLOUR[report.verdict] + ';1')}  {_clean(report.headline)}", ""]
    lines += [f"  turned down  {_clean(s)}" for s in report.skipped]
    for finding in report.findings:
        mark = _paint(_MARK.get(finding.level, "+"), _COLOUR.get(finding.level, "32"))
        lines.append(f"  {mark} {_clean(finding.text)}  [{finding.source}]")
    lines += _show_another(report)
    through = [c for c in report.calls if c["tool"] != "direct"]
    if through:
        lines += ["", "  Through Produck: " + ", ".join(f"{c['service']} {c['route'].split(':', 1)[-1]} ({c['status']})" for c in through)]
    if where:
        lines += ["", f"  Handed over: {where}"]
    elif report.verdict == ADD:
        lines += ["", f"  To add: {report.to_add}"]
    return "\n".join(lines)


def _show_another(report: Report) -> list[str]:
    note = ["", f"  {_clean(report.instead_note)}"] if report.instead_note else []
    if not report.instead:
        return note
    other = report.instead
    good = other.report.verdict == ADD
    title = _paint("USE THIS ONE" if good else "MAYBE THIS ONE", _COLOUR[other.report.verdict] + ";1")
    lines = ["", f"{title}  {_clean(other.name)}: {_clean(other.report.headline)}", ""]
    lines += [f"  + {_clean(p['name'])} ({p['stars']:,} stars) moved to it  {_clean(p['link'])}" for p in other.projects[:5]]
    lines.append(f"  It is a different library, so code written for {_clean(report.want)} has to change.")
    lines += [f"  {_clean(f.text)}" for f in other.report.findings if "then run " in f.text]
    return lines + ([f"  To add: {other.report.to_add}"] if good else []) + note


def _clean(text: str) -> str:
    """Text from outside can't move the cursor or repaint the terminal."""
    return "".join(c if c.isprintable() else " " for c in text)


def _paint(text: str, colour: str) -> str:
    return f"\033[{colour}m{text}\033[0m" if sys.stdout.isatty() else text


if __name__ == "__main__":
    sys.exit(main())
