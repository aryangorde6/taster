import json

import pytest

from taster import cli
from taster.agent import ADD, REFUSE, Instead, Report
from taster.services import ServiceError


@pytest.fixture
def ready(monkeypatch, small_project):
    """The command with a scripted answer instead of Docker and Produck."""
    def use(report):
        monkeypatch.setattr(cli, "_services", lambda: None)
        monkeypatch.setattr(cli.Taster, "consider", lambda self, want: report)
        return ["add", "lib", "--project", str(small_project)]

    return use


@pytest.mark.parametrize("verdict, code, word", [(ADD, 0, "ADD IT"), (REFUSE, 1, "DON'T ADD IT"), ("ask", 2, "YOUR CALL")])
def test_the_exit_code_and_the_title_say_the_same(ready, capsys, verdict, code, word):
    assert cli.main(ready(Report("lib", "shop", verdict, "because", "lib>=1"))) == code
    assert word in capsys.readouterr().out


def test_json_is_the_whole_report(ready, capsys):
    cli.main([*ready(Report("lib", "shop", REFUSE, "because")), "--json"])
    assert json.loads(capsys.readouterr().out)["verdict"] == REFUSE


def test_a_refused_key_stops_before_anything_starts(monkeypatch, small_project, capsys):
    monkeypatch.setattr(cli.ProduckServices, "connect", lambda self: (_ for _ in ()).throw(ServiceError("Produck", "the key was refused")))
    monkeypatch.setattr(cli.Taster, "consider", lambda *_: pytest.fail("it went on"))
    monkeypatch.setenv("PRODUCK_API_KEY", "wrong")
    assert cli.main(["add", "lib", "--project", str(small_project)]) == cli.FAILED
    assert "the key was refused" in capsys.readouterr().err
    monkeypatch.delenv("PRODUCK_API_KEY")
    monkeypatch.undo()


def test_outside_text_cannot_repaint_the_terminal(ready, capsys):
    cli.main(ready(Report("lib", "shop", REFUSE, "bad \x1b[2J\x07 text")))
    assert "\x1b[2J" not in capsys.readouterr().out


def test_a_refusal_shows_the_replacement_and_hands_that_over(ready, capsys, monkeypatch):
    other = Report("newlib", "shop", ADD, "newlib==3.0 went in", "newlib>=3.0")
    report = Report("lib", "shop", REFUSE, "lib has a hole", instead=Instead("newlib", [{"name": "big/one", "stars": 900, "link": "x"}], other))
    given = []
    monkeypatch.setattr(cli.pull, "ready", lambda project: None)
    monkeypatch.setattr(cli.pull, "make_branch", lambda project, what: given.append(what.requirement) or "taster/add-newlib")
    monkeypatch.setattr(cli.pull, "open_pull_request", lambda project, what, branch, asked: given.append(asked.want) or "https://pr")
    assert cli.main([*ready(report), "--pull-request"]) == 1
    out = capsys.readouterr().out
    assert given == ["newlib>=3.0", "lib"] and "DON'T ADD IT" in out and "USE THIS ONE" in out and "big/one (900 stars)" in out


def test_an_uncertain_replacement_is_never_handed_over(ready, capsys, monkeypatch):
    other = Report("newlib", "shop", "ask", "temporary fork", "newlib>=3.0")
    report = Report("lib", "shop", REFUSE, "lib has a hole", instead=Instead("newlib", [], other))
    monkeypatch.setattr(cli.pull, "ready", lambda project: None)
    monkeypatch.setattr(cli.pull, "make_branch", lambda *_: pytest.fail("no branch for an open question"))
    assert cli.main([*ready(report), "--branch"]) == 1
    assert "MAYBE THIS ONE" in capsys.readouterr().out


def test_being_stopped_still_cleans_up(monkeypatch, small_project):
    import os
    import signal

    done = []

    class Slow:
        def __init__(self, *_):
            pass

        def consider(self, want):
            try:
                os.kill(os.getpid(), signal.SIGTERM)
                signal.pause()
            finally:
                done.append("clean")

    monkeypatch.setattr(cli, "_services", lambda: None)
    monkeypatch.setattr(cli, "Taster", Slow)
    before = signal.getsignal(signal.SIGTERM)
    try:
        with pytest.raises(SystemExit) as stop:
            cli.main(["add", "lib", "--project", str(small_project)])
    finally:
        signal.signal(signal.SIGTERM, before)
    assert done == ["clean"] and stop.value.code == 143


def test_a_mistake_in_taster_never_looks_like_an_answer(ready, monkeypatch, capsys):
    argv = ready(Report("lib", "shop", ADD, "ok"))
    monkeypatch.setattr(cli.Taster, "consider", lambda self, want: {}["status"])
    assert cli.main(argv) == cli.FAILED
    out = capsys.readouterr()
    assert not out.out and "nothing is known" in out.err
