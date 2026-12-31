"""Exercise the sample migration offline. Only the shop logic and Git are real."""

import base64
import io
import json
import shlex
import shutil
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from taster import agent, cli
from taster.kinds import PYTHON
from taster.trial import Package, Probe, Step
from test_agent import FakeMachine, FakeServices
from test_replace import git, repo


def read_header(text):
    if text.count(".") != 2:
        raise ValueError
    return json.loads(base64.urlsafe_b64decode(text.split(".")[0] + "==="))


def test_python_shop(tmp_path, monkeypatch):
    root = tmp_path / "shop"
    shutil.copytree(Path(__file__).parents[1] / "review/python-shop", root)
    repo(root)
    editor = tmp_path / "edit.py"
    editor.write_text("""from pathlib import Path
import sys
assert "shop.py" in sys.stdin.read()
app = Path("shop.py")
app.write_text(app.read_text().replace("from jose import JWTError, jwt", "import jwt")
               .replace("except JWTError:", "except jwt.InvalidTokenError:"))
print("DIFFERENT:\\n- Header validation may differ for malformed samples.")
""")
    runs = []

    class Machine(FakeMachine):
        kind = PYTHON
        prepare = "venv"
        changed = False

        def __init__(self):
            super().__init__()
            self.files = {}

        def load(self, project):
            self.files.update(project._contents())

        def _run(self, command, **kw):
            if command.startswith("venv"):
                assert self.files["requirements.txt"][0] == b"pyjwt>=2.0\n"
                self.changed = True
            name, version, module = ("PyJWT", "2.0", "jwt") if self.changed else ("python-jose", "3.5.0", "jose")
            return Step(True, 0, json.dumps([[name, version, [], [], "https://github.com/example/shop", ""], {module: [name]}]))

        def resolve(self, request):
            return [Package("PyJWT", "2.0", links=("https://github.com/example/shop",))], Step(True, 0, "")

        def probe(self, names):
            return Probe(["jwt"])

        def test(self, command):
            app = types.ModuleType("shop")
            tests = types.ModuleType("test_shop")
            new = types.SimpleNamespace(get_unverified_header=read_header, InvalidTokenError=ValueError)
            old = types.SimpleNamespace(jwt=new, JWTError=ValueError)
            modules = {"shop": app, "jwt": new} if self.changed else {"shop": app, "jose": old}
            with patch.dict(sys.modules, modules):
                exec(self.files["shop.py"][0], vars(app))
                exec(self.files["test_shop.py"][0], vars(tests))
                suite = unittest.defaultTestLoader.loadTestsFromModule(tests)
                result = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
            assert result.wasSuccessful()
            runs.append(result.testsRun)
            return Step(True, 0, f"{result.testsRun} passed")

    monkeypatch.setattr(cli, "_services", FakeServices)
    monkeypatch.setattr(agent, "CleanMachine", Machine)
    assert cli.main(["replace", "python-jose", "--with", "pyjwt", "--project", str(root), "--branch",
                     "--agent", shlex.join([sys.executable, str(editor)])]) == 0
    assert runs == [8, 8, 8]
    assert "import jwt" in git(root, "show", "taster/replace-python-jose:shop.py")
    assert not git(root, "status", "--porcelain")
