import json
import shlex
import subprocess
import sys
import tomllib
from types import SimpleNamespace

import pytest

from taster import agent, cli, coder, inventory, npm, pull
from taster.kinds import JAVASCRIPT, PYTHON
from taster.project import Project
from taster.replace import _notes, _same
from taster.trial import Package, Probe, Step
from test_agent import FakeServices, hole

OK = npm.TestStep(True, 0, "# pass 8\n# fail 0")
FAIL = npm.TestStep(False, 0, "never include this" + "x"*5000 + "\nnot ok 1 - payment\n# pass 7\n# fail 1")
BRANCH = "taster/replace-request"
EDITOR = """
from pathlib import Path
import sys, os
task = sys.stdin.read()
assert not any(k in os.environ for k in ('PRODUCK_API_KEY', 'EXAMPLE_TOKEN', 'DB_PASSWORD'))
assert 'orders.js' in task and 'got' in task and '16.3.2' in task
assert 'web page' not in task and 'never include this' not in task
assert 'got' in Path('package.json').read_text()
assert not Path('.git').exists()
p = Path('orders.js')
if 'payment' in task:
    assert 'program output' in task
    p.write_text("import('got') // fixed")
else:
    assert 'open work' not in p.read_text()
    p.write_text("import('got')")
print('one <note>\\n## two | [link](where)')
"""


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


def repo(root):
    git(root, "init", "-q")
    git(root, "add", ".")
    git(root, "commit", "-qm", "start")


def lock(name, version):
    return {"packages": {"": {"devDependencies": {name: "^" + version}}, "node_modules/" + name: {"version": version}}}


@pytest.fixture
def shop(tmp_path, monkeypatch):
    root = tmp_path / "shop"
    root.mkdir()
    old, new = lock("request", "2.88.2"), lock("got", "16.3.2")
    (root / "package.json").write_text(json.dumps({"scripts": {"test": "node --test"}, **old["packages"][""]}))
    (root / "package-lock.json").write_text(json.dumps(old))
    (root / "orders.js").write_text("require('request')")
    (root / "test.js").write_text("test()")
    repo(root)
    (root / "orders.js").write_text("open work")
    editor = tmp_path / "editor.py"
    editor.write_text(EDITOR)
    services = FakeServices(
        text="web page",
        pages=[{"title": "replace request with got", "text": "- State: merged", "url": f"https://github.com/{n}/app/pull/2"} for n in "ab"],
        projects=[{"name": f"{n}/app", "stars": 200, "language": "JavaScript", "fork": False} for n in "ab"])
    state = SimpleNamespace(root=root, editor=editor, services=services, tests=[OK, OK, OK], machines=[], deprecated="web page",
                            argv=["replace", "request", "--js", "--project", str(root), "--agent", shlex.join([sys.executable, str(editor)])],
                            new=new, latest="2.88.2")

    class Machine:
        kind = JAVASCRIPT
        before = old
        lock = "package-lock.json"
        closed = False
        lock_text = ""

        def __enter__(self):
            state.machines.append(self)
            return self

        def __exit__(self, *_):
            self.closed = True

        def load(self, project):
            project.manifest_text()  # the real npm machine reads it at every load
            self.files = project._contents()
            assert all(b"open work" not in content for content, _ in self.files.values())

        def install_project(self, command):
            return OK

        def test(self, command):
            return state.tests.pop(0)

        def record(self, p):
            return Package(p.name, p.version, links=("https://github.com/foo/request",), kind=self.kind, deprecated=state.deprecated)

        def resolve(self, request):
            name = request.split("@")[0]
            version = state.latest if name == "request" else "16.3.2"
            return [Package(name, version, links=(f"https://github.com/foo/{name}",), kind=self.kind)], OK

        def install(self, packages):
            return OK

        def probe(self, names):
            return Probe(names)

        def _run(self, command, **kwargs):
            if kwargs.get("network"):
                assert "ignore-scripts" in command and self.files["orders.js"][0] == b"require('request')"
            return OK

        def _read(self, name):
            return json.dumps(new)

    monkeypatch.setattr(npm, "NpmMachine", Machine)
    monkeypatch.setattr(cli, "_services", lambda: services)
    return state


def test_preview_from_commit(shop, capsys, monkeypatch):
    monkeypatch.setenv("EXAMPLE_TOKEN", "fake")
    monkeypatch.setenv("DB_PASSWORD", "fake")
    assert cli.main(shop.argv) == 0
    out = capsys.readouterr().out
    assert "a/app, b/app" in out and "diff --git" in out and "+import('got')" in out and "8 passed" in out
    assert "package-lock.json" in out and not git(shop.root, "branch", "--list", BRANCH)
    assert git(shop.root, "worktree", "list").count("\n") == 0
    assert all(m.closed for m in shop.machines)
    assert (shop.root / "orders.js").read_text() == "open work"


def test_branch_and_retry(shop):
    shop.tests = [OK, OK, FAIL, OK]
    assert cli.main([*shop.argv, "--branch"]) == 0
    root = shop.root
    assert git(root, "log", "-1", "--format=%s", BRANCH) == "Replace request with got"
    assert git(root, "show", BRANCH + ":orders.js").endswith("// fixed")
    data = json.loads(git(root, "show", BRANCH + ":package.json"))
    assert data["devDependencies"] == {"got": "^16.3.2"} and "dependencies" not in data
    assert json.loads(git(root, "show", BRANCH + ":package-lock.json")) == shop.new
    assert git(root, "rev-parse", BRANCH + "^") == git(root, "rev-parse", "HEAD")
    assert (root / "orders.js").read_text() == "open work"
    assert len(shop.machines) == 3 and all(m.closed for m in shop.machines)


def test_pr(shop, monkeypatch):
    sent = []
    monkeypatch.setattr(pull, "_publish", lambda *args: sent.append(args) or "example")
    assert cli.main([*shop.argv, "--pull-request"]) == 0
    _, name, title, body = sent[0]
    assert name == BRANCH and title == "Replace request with got"
    assert all(s in body for s in ("deprecated", "a/app", "b/app", "8 passed", "1 package went out", "1 came in",
                                   "The agent's own notes", "one", "two"))
    assert "<note>" not in body and "\n## two" not in body


def test_refuse_after_two_tries(shop):
    shop.tests = [OK, OK, FAIL, FAIL]
    assert cli.main([*shop.argv, "--branch"]) == 1
    assert all(m.closed for m in shop.machines)
    assert not git(shop.root, "branch", "--list", BRANCH)


@pytest.mark.parametrize("edit", [
    "Path('test.js').write_text('skip')", "Path('package.json').unlink()", "Path('package-lock.json').unlink()",
    "Path('x.py').symlink_to('test.js')", "Path('../out.js').touch()", "Path('x.txt').touch()",
    "Path('keep.js').write_text(\"require('request/sub')\")", "Path('app.spec.ts').touch()",
    *[f"Path('{n}').mkdir(); Path('{n}/config.js').touch()" for n in (".github", ".claude", ".codex", "tests")],
])
def test_bad_edit_never_reaches_test_machine(shop, edit):
    shop.editor.write_text(EDITOR + edit)
    assert cli.main(shop.argv) == 1
    assert len(shop.machines) == 1


@pytest.mark.parametrize("text", ["import x from 'request'", "import('request/a')", 'require ("request")', "import 'request'"])
def test_imports(text):
    assert coder.users({"x.ts": (text.encode(), 0)}, "request", [], JAVASCRIPT) == ["x.ts"]


def test_python_imports():
    files = {"a.py": (b"from jose.jwt import x", 0), "b.py": (b"import jose as j", 0), "c.py": (b"# import jose", 0)}
    assert coder.users(files, "python-jose", ["jose"], PYTHON) == ["a.py", "b.py"]


def test_missing_editor(shop, capsys):
    assert cli.main([*shop.argv[:-1], "missing-example-program"]) == 3
    assert "missing-example-program" in capsys.readouterr().err


def test_missing_or_dirty_before_services(shop, monkeypatch):
    monkeypatch.setattr(cli, "_services", lambda: pytest.fail("connected"))
    for bad in ("unlisted", "request@1", "request;do"):
        assert cli.main(["replace", bad, *shop.argv[2:]]) == 3
    (shop.root / "package-lock.json").unlink()
    assert cli.main(shop.argv) == 3


def test_stop_if_fine_or_a_newer_release(shop, capsys):
    shop.deprecated = ""
    assert cli.main(shop.argv) == 0
    assert "nothing to replace" in capsys.readouterr().out
    shop.deprecated = "old"
    shop.latest = "3.0.0"
    assert cli.main(shop.argv) == 2
    assert "taster add request" in capsys.readouterr().out


def test_only_one_known_move(shop, capsys):
    shop.services.projects.pop()
    assert cli.main(shop.argv) == 2
    assert "no replacement" in capsys.readouterr().out


def test_explicit_still_checked(shop, capsys):
    shop.deprecated = ""
    shop.services.down = ("Exa",)
    shop.services.known = {("got", "16.3.2"): [hole("GHSA-1", "LOW")]}
    assert cli.main([*shop.argv, "--with", "got"]) == 2
    assert "--with" in capsys.readouterr().out
    shop.services.known.clear()
    shop.tests = [OK, OK, OK]
    assert cli.main([*shop.argv, "--with", "got"]) == 0


def test_unchecked_lock(shop):
    shop.new["packages"]["node_modules/got"]["version"] = "16.4.0"
    assert cli.main(shop.argv) == 1


def test_failures_and_disappearances():
    assert _same(FAIL, FAIL) and _same(FAIL, OK)
    assert not _same(FAIL, npm.TestStep(True, 0, "# pass 7"))
    assert not _same(FAIL, npm.TestStep(False, 0, FAIL.output.replace("payment", "new")))
    assert not _same(OK, npm.TestStep(True, 0, "# pass 7"))


@pytest.mark.parametrize("section", ["dependencies", "devDependencies", "optionalDependencies", "peerDependencies"])
def test_npm_sections(tmp_path, section):
    (tmp_path / "package.json").write_text(json.dumps({section: {"@a/x": "1"}}))
    p = Project.load(tmp_path)
    assert json.loads(inventory.swap(p, "@a/x", "@b/y@^1.0.0")) == {section: {"@b/y": "^1.0.0"}}


def test_python_lists(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text("""[project]
description = "old"
dependencies = ['old'] # old
[project.optional-dependencies]
extra = ["old[abc]>1"]
[dependency-groups]
docs = ["Old==1", {include-group="other"}]
""")
    p = Project.load(tmp_path)
    data = tomllib.loads(inventory.swap(p, "old", "new>=2").decode())
    assert data["project"] == {"description": "old", "dependencies": ["new>=2"], "optional-dependencies": {"extra": ["new>=2"]}}
    assert data["dependency-groups"]["docs"] == ["new>=2", {"include-group": "other"}]


def test_requirements(tmp_path):
    (tmp_path / "requirements.txt").write_text("old==1 ; condition # comment\nother\n")
    assert inventory.swap(Project.load(tmp_path), "old", "new>=2") == b"new>=2 ; condition # comment\nother\n"


def test_python_full_path(tmp_path, monkeypatch):
    editor = tmp_path / "editor.py"
    editor.write_text("""import sys
from pathlib import Path
assert "app.py" in sys.stdin.read()
Path('app.py').write_text("import jwt")
""")
    root = tmp_path / "shop"
    root.mkdir()
    (root / "requirements.txt").write_text("python-jose==2\n")
    (root / "app.py").write_text("from jose import jwt")
    repo(root)
    ok = Step(True, 0, "4 passed")

    class Python:
        kind = PYTHON
        prepare = "venv"
        changed = False

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def load(self, project):
            self.project = project

        def install_project(self, command):
            return ok

        def test(self, command):
            if self.changed:
                assert self.project._contents()["app.py"][0] == b"import jwt"
            return ok

        def resolve(self, request):
            return [Package("PyJWT", "3", links=("https://github.com/o/pyjwt",))], ok

        def install(self, packages):
            return ok

        def probe(self, names):
            return Probe(names)

        def _run(self, command, **opts):
            if command.startswith("venv"):
                self.changed = True
                assert "PyJWT==3" in command and "--only-binary" in command
                return ok
            if "pip check" in command:
                return ok
            name, v = ("PyJWT", "3") if self.changed else ("python-jose", "2")
            return Step(True, 0, json.dumps([[name, v, [], [], "https://github.com/o/project", ""], {"jose": ["python-jose"]}]))

    monkeypatch.setattr(agent, "CleanMachine", Python)
    monkeypatch.setattr(cli, "_services", FakeServices)
    assert cli.main(["replace", "python-jose", "--with", "pyjwt", "--python", "--branch", "--project", str(root),
                     "--agent", shlex.join([sys.executable, str(editor)])]) == 0
    assert git(root, "show", "taster/replace-python-jose:requirements.txt") == "pyjwt>=3"
    assert git(root, "show", "taster/replace-python-jose:app.py") == "import jwt"


def test_interrupted_trial(shop, monkeypatch):
    roots = []
    original = coder.write

    def copy(root, files):
        roots.append(root)
        original(root, files)

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(coder, "write", copy)
    monkeypatch.setattr(cli.replace, "_fresh", interrupt)
    with pytest.raises(KeyboardInterrupt):
        cli.main(shop.argv)
    assert not roots[0].exists() and all(m.closed for m in shop.machines)


def test_default_editor_has_only_file_tools(monkeypatch, tmp_path):
    called = []

    class Process:
        returncode = 0
        pid = 100

        def communicate(self, data, timeout):
            assert data == b"edit" and timeout == 300
            return b"none", b""

        def wait(self):
            pass

    monkeypatch.setattr(coder.subprocess, "Popen", lambda args, **kw: called.append((args, kw)) or Process())
    monkeypatch.setattr(coder.os, "killpg", lambda *_: None)
    assert coder.run(tmp_path, "edit", None) == "none"
    args, options = called[0]
    assert args[1:] == ("-p", "--tools", "Read,Edit,Write,Glob,Grep", "--permission-mode", "acceptEdits",
                        "--strict-mcp-config", "--no-session-persistence")
    assert options["cwd"] == tmp_path and not options.get("shell")


def test_the_agents_list_is_short_and_flat():
    said = "I moved it.\nDIFFERENT:\n- `got` retries <b>twice</b>\n\n- " + "x" * 900 + "\n" + "- more\n" * 20
    lines = _notes(said)
    assert lines[0] == " got  retries  b twice /b " and len(lines[1]) == 300 and len(lines) == 8
    assert _notes("no list\nhere") == ["no list here"] and _notes("") == ["No notes supplied"]
    assert _notes("DIFFERENT:\n- none") == ["none"]
