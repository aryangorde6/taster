import json

import pytest

from taster import cli
from taster.agent import ADD, REFUSE, Report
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
