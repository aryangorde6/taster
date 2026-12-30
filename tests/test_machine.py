import subprocess

import pytest

from taster.trial import CleanMachine, TrialError


@pytest.mark.parametrize("code", [137, 143])
def test_a_machine_killed_halfway_is_not_blamed_on_the_library(monkeypatch, code):
    monkeypatch.setattr(subprocess, "run", lambda args, **_: subprocess.CompletedProcess(args, code, b"", b""))
    with pytest.raises(TrialError, match="nothing is known about this library"):
        CleanMachine()._run("pip install rich")
