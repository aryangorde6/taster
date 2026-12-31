from taster import cli
from test_check import project


def test_progress_keeps_the_summary_on_stdout(project, capsys):
    assert cli.main(project.argv) == 0
    out, err = capsys.readouterr()
    assert len(out.splitlines()) == 1
    assert "installed versions" in err and "OSV" in err and "(3/3)" in err
