import json
import subprocess

import pytest

from taster import guard
from taster.agent import ADD, ASK_PERSON, REFUSE, Report, Instead
from taster.versions import admits
from taster.guard import Memory, Unclear, answer, libraries
from taster.project import ProjectError
from taster.services import ServiceError
from taster.trial import Package


@pytest.mark.parametrize("command, found", [
    ("ls -la", []),
    ("pip install httpx", ["httpx"]),
    ("cd app && python3 -m pip install -q 'httpx[http2]>=0.28' rich==13.0", ["httpx[http2]>=0.28", "rich==13.0"]),
    ("uv add --dev pytest-xdist; echo done", ["pytest-xdist"]),
    ("uv pip install --python .venv/bin/python python-jose", ["python-jose"]),
    ("sudo .venv/bin/pip3.12 install jose", ["jose"]),
    ("PIP_NO_CACHE_DIR=1 poetry add jose\npytest", ["jose"]),
    ("pip install -e '.[test]' -r requirements.txt", []),
    ("pip install --upgrade pip", ["pip"]),
    ("grep -r 'pip install' README.md", []),
    ("pip list && pip show httpx", []),
    ("uv run --with x,z --python 3.12 pip install y", ["x", "z", "y"]),
    ("uv run --with=x python app.py", ["x"]),
    ("uv run pytest --with x", []),
    ("echo $(pip install x)", ["x"]),
    ("pip install -e '.[test]' 2>&1 | tail -8 && python -m pytest 2>&1 | tail", []),
    ("pip install -q x 2>/dev/null >log.txt; pip install y &> out", ["x", "y"]),
    ("pip install 'x>2' < /dev/null", ["x>2"]),
    ("cat > README.md <<'EOF'\nRun `pip install z`, it's easy\nEOF\npip install x", ["x"]),
    ("python3 - <<'E'\nprint('pip install z')\nE", []),
])
def test_what_a_command_would_add(command, found):
    assert libraries(command) == found


@pytest.mark.parametrize("command", [
    "pip install git+https://github.com/o/r", "pip install x @ https://e.com/x.whl", "pip install --index-url https://e.com/simple x",
    "pip install ./x.whl y.tar.gz", "pip install $LIB", "bash -c 'pip install x'", "uv run --with-requirements r.txt a.py", "bash <<'E'\npip install x\nE", "pip install 'x",
])
def test_installs_that_cannot_be_checked_are_stopped(command):
    with pytest.raises(Unclear):
        libraries(command)
    assert answer({"tool_input": {"command": command}}, None)["hookSpecificOutput"]["permissionDecision"] == "deny"


def bash(project, command):
    return {"tool_name": "Bash", "cwd": str(project / "tests"), "tool_input": {"command": command}}


def decided(reply):
    return reply["hookSpecificOutput"].get("permissionDecision"), json.dumps(reply)


def judge(verdict, headline="because", requirement="", skipped=()):
    asked = []

    def consider(project, want):
        asked.append(want)
        return Report(want, "shop", verdict, headline, requirement or f"{want}>=1", skipped=list(skipped))

    return consider, asked


def test_a_good_library_goes_on_with_the_result_as_context(small_project):
    consider, asked = judge(ADD, "lib went in")
    decision, text = decided(answer(bash(small_project, "pip install lib"), consider))
    assert decision is None and "lib went in" in text and asked == ["lib"]  # the usual permission prompt still applies


def test_a_refused_library_is_stopped_with_the_reason(small_project):
    decision, text = decided(answer(bash(small_project, "pip install lib"), judge(REFUSE, "it has a hole")[0]))
    assert decision == "deny" and "it has a hole" in text


def test_an_unsure_answer_goes_to_a_person(small_project):
    assert decided(answer(bash(small_project, "pip install lib"), judge(ASK_PERSON)[0]))[0] == "ask"


def test_a_safer_version_is_offered_and_then_let_through_without_a_second_trial(small_project, tmp_path):
    consider, asked = judge(ADD, "ok", "lib>=2", skipped=["lib==1 has a hole"])
    memory = Memory(tmp_path / "answers.json")
    decision, text = decided(answer(bash(small_project, "pip install lib==1"), consider, memory))
    assert decision == "deny" and "lib>=2" in text and "instead" in text and "lib==1 has a hole" in text
    decision, _ = decided(answer(bash(small_project, "pip install 'lib>=2'"), consider, memory))
    assert decision is None and asked == ["lib==1"]


def test_the_answer_is_forgotten_when_the_projects_libraries_change(small_project, tmp_path):
    consider, asked = judge(REFUSE)
    memory = Memory(tmp_path / "answers.json")
    for _ in range(2):
        answer(bash(small_project, "pip install lib"), consider, memory)
    assert asked == ["lib"]
    (small_project / "pyproject.toml").write_text((small_project / "pyproject.toml").read_text() + "\n[tool.x]\n")
    answer(bash(small_project, "pip install lib"), consider, memory)
    assert asked == ["lib", "lib"]


def test_the_projects_own_libraries_pass_untouched(small_project):
    assert answer(bash(small_project, "pip install idna"), None) is None
    assert answer(bash(small_project, "pip install -e '.[test]'"), None) is None
    assert decided(answer(bash(small_project, "pip install idna==2.0"), judge(REFUSE)[0]))[0] == "deny"


def test_a_failed_check_never_lets_the_command_through(small_project):
    def consider(project, want):
        raise ServiceError("Produck", "down")

    assert decided(answer(bash(small_project, "pip install lib"), consider))[0] == "ask"


def test_writing_a_library_into_the_project_file_counts_too(small_project):
    path = small_project / "pyproject.toml"
    edit = {"tool_name": "Edit", "tool_input": {"file_path": str(path), "old_string": '"idna>=3",', "new_string": '"idna>=3", "lib>=1",'}}
    consider, asked = judge(REFUSE)
    assert decided(answer(edit, consider))[0] == "deny" and asked == ["lib>=1"]
    edit["tool_input"]["new_string"] = '"idna>=3", # same'
    assert answer(edit, consider) is None
    write = {"tool_name": "Write", "tool_input": {"file_path": str(small_project / "requirements.txt"), "content": "idna\nlib==2  # x\n"}}
    assert decided(answer(write, consider))[0] == "deny" and "lib==2" in asked


@pytest.fixture
def repo(small_project):
    for args in (["init", "-q"], ["add", "pyproject.toml", "shop.py", "tests"], ["-c", "user.name=t", "-c", "user.email=t@e.com", "commit", "-qm", "x"]):
        subprocess.run(["git", *args], cwd=small_project, check=True)
    path = small_project / "pyproject.toml"
    path.write_text(path.read_text().replace('"idna>=3",', '"idna>=3", "lib>=1",'))  # as if a script had written it in
    return small_project


@pytest.mark.parametrize("command", ["pip install -e '.[test]'", "pip install -U -e .", "uv sync", "uv run pytest", "python -m pip install ."])
def test_a_library_slipped_into_the_project_file_is_caught_when_the_project_is_installed(repo, command):
    consider, asked = judge(REFUSE)
    assert decided(answer(bash(repo, command), consider))[0] == "deny" and asked == ["lib>=1"]


@pytest.mark.parametrize("command", [
    """sed -i 's/"idna>=3",/"idna>=3", "lib",/' pyproject.toml && .venv/bin/pip install -e ".[test]" 2>&1 | tail""",
    "python3 - <<'E'\nfrom pathlib import Path\nPath('pyproject.toml').write_text('x')\nE\npip install -e .",
    "echo lib >> requirements.txt; pip install -r requirements.txt",
])
def test_changing_the_file_and_installing_it_in_one_command_is_stopped(small_project, command):
    decision, text = decided(answer(bash(small_project, command), None))
    assert decision == "deny" and "two separate commands" in text


def test_a_command_that_got_past_is_caught_right_after_it_ran(repo):
    after = {**bash(repo, "make deps"), "hook_event_name": "PostToolUse"}
    reply = answer(after, judge(REFUSE, "it has a hole")[0])
    assert reply["decision"] == "block" and "it has a hole" in reply["reason"]
    assert answer(after, judge(ADD)[0]) is None and answer(after, judge(ASK_PERSON)[0]) is None


def test_the_trial_starts_from_the_last_commit(repo):
    (repo / "tests" / "test_new.py").write_text("import lib")  # what the agent wrote since needs the library itself

    def consider(project, want):
        assert "lib" not in project.manifest_text() and b'"lib>=1"' not in project.tar() and "tests/test_new.py" not in project.files()
        return Report(want, "shop", REFUSE, "no")

    assert decided(answer(bash(repo, "uv sync"), consider))[0] == "deny"


def test_the_last_look_sends_the_agent_back_once_and_then_tells_the_person(repo):
    stop = {"hook_event_name": "Stop", "cwd": str(repo)}
    assert answer(stop, judge(REFUSE)[0])["decision"] == "block"
    assert "systemMessage" in answer({**stop, "stop_hook_active": True}, judge(REFUSE)[0])
    assert "systemMessage" in answer(stop, judge(ASK_PERSON)[0])
    assert answer(stop, judge(ADD)[0]) is None
    assert answer({**stop, "cwd": "/"}, None) is None


def test_one_trial_covers_other_ways_to_ask_for_the_same_version(small_project, tmp_path):
    memory, asked = Memory(tmp_path / "a.json"), []

    def consider(project, want):
        asked.append(want)
        return Report(want, "shop", ADD, "ok", "lib>=2.1", packages=[Package("lib", "2.1")])

    for want in ("lib", "'lib>=2'", "lib==2.1", "'lib~=2.0'"):
        assert decided(answer(bash(small_project, f"pip install {want}"), consider, memory))[0] is None
    assert asked == ["lib"]
    answer(bash(small_project, "pip install 'lib<2'"), consider, memory)
    assert asked == ["lib", "lib<2"]


@pytest.mark.parametrize("spec, version, fits", [
    ("", "1.0", True), (">=1.2,<3", "2.9", True), (">=1.2,<3", "3.0", False), ("==1.2.*", "1.2.9", True), ("==1.2.*", "1.3", False),
    ("~=2.1", "2.9", True), ("~=2.1", "3.0", False), ("~=2.1.0", "2.2", False), ("!=2.0", "2.0.0", False), ("==2.0", "2", True),
])
def test_which_versions_fit(spec, version, fits):
    assert admits(spec, version) is fits


def test_too_many_at_once(small_project):
    assert decided(answer(bash(small_project, "pip install a b c d"), None))[0] == "deny"


def test_a_crash_asks_a_person(monkeypatch, capsys):
    from io import StringIO

    from taster import cli

    monkeypatch.setattr("sys.stdin", StringIO("not json"))
    assert cli.main(["guard"]) == 0
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert guard.answer({}, None) is None


def test_protect_adds_the_guard_once_and_keeps_other_settings(tmp_path):
    path = tmp_path / ".claude" / "settings.json"
    path.parent.mkdir()
    path.write_text('{"model": "x", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}')
    guard.protect(tmp_path)
    once = path.read_text()
    guard.protect(tmp_path)
    settings = json.loads(once)
    assert path.read_text() == once and settings["model"] == "x" and len(settings["hooks"]["Stop"]) == 2
    assert settings["hooks"]["PostToolUse"][0]["matcher"] == "Bash"
    assert settings["hooks"]["PreToolUse"][0]["hooks"][0]["onFailure"] == "block"
    path.write_text("[]")
    with pytest.raises(ProjectError):
        guard.protect(tmp_path)


def test_a_version_known_to_be_bad_is_refused_even_when_the_newer_one_is_unsure(small_project):
    consider, _ = judge(ASK_PERSON, "Firecrawl gave no answer", skipped=["lib==1 has a hole"])
    decision, text = decided(answer(bash(small_project, "pip install lib==1"), consider))
    assert decision == "deny" and "lib==1 has a hole" in text and "a person has to decide" in text


def replaced(verdict, headline="went in"):
    other = Report("newlib", "shop", verdict, headline, "newlib>=3", packages=[Package("newlib", "3.0")])
    movers = [{"name": "big/one", "stars": 900, "link": "https://github.com/big/one/pull/1"}, {"name": "big2/two", "stars": 500, "link": "x"}]
    asked = []

    def consider(project, want):
        asked.append(want)
        return Report(want, "shop", REFUSE, "lib has a hole", dead_end=True, instead=Instead("newlib", movers, other))

    return consider, asked


def test_a_tried_replacement_is_named_and_then_let_through(small_project, tmp_path):
    consider, asked = replaced(ADD)
    memory = Memory(tmp_path / "answers.json")
    decision, text = decided(answer(bash(small_project, "pip install lib"), consider, memory))
    assert decision == "deny" and "newlib>=3" in text and "big/one, big2/two" in text and "write the code for newlib" in text
    assert "Pick another library" not in text
    decision, _ = decided(answer(bash(small_project, "pip install newlib"), consider, memory))
    assert decision is None and asked == ["lib"]


def test_a_replacement_with_an_open_question_is_left_to_a_person(small_project, tmp_path):
    consider, asked = replaced("ask", "its own page says it is a temporary fork")
    memory = Memory(tmp_path / "answers.json")
    decision, text = decided(answer(bash(small_project, "pip install lib"), consider, memory))
    assert decision == "deny" and "a person has to decide" in text and "temporary fork" in text and "already tried" not in text
    answer(bash(small_project, "pip install newlib"), consider, memory)
    assert asked == ["lib", "newlib"]  # nothing was let through on the way


@pytest.mark.parametrize("command", [
    "poetry run pip install evil", "timeout 60 pip install evil", "sudo -H pip install evil", "if ! pip install evil; then echo no; fi",
    "python -I -m pip install evil", "pip --log x install evil", "pip \\\n  install evil", "pip install --proxy http://p:1 evil",
    "uv add --script a.py evil", "uv --directory app add evil", "uv -q run -w evil a.py", "uv tool install evil", "pipx inject black evil",
    "nice -n 5 .venv/bin/pip install evil", "pip install -qU evil",
])
def test_an_installer_counts_wherever_it_stands(command):
    assert libraries(command) == ["evil"]


@pytest.mark.parametrize("command", [
    "pip install -ihttps://e.com/simple x", "pip install -qi https://e.com/simple x", "poetry add x --source mine", "poetry add --optional x",
    "pip install rich && bash -c 'pip install x'", "echo x | xargs pip install", "for p in x; do pip install $p; done", "conda install x",
    "cat <<'E' | bash\npip install x\nE", """python3 -c 'import subprocess; subprocess.run(["pip", "install", "x"])'""",
    "python - <<'E'\nimport os\nos.system('pip install x')\nE", "pip install -e git+https://github.com/o/r#egg=x",
])
def test_an_install_nobody_can_read_is_stopped(command):
    with pytest.raises(Unclear):
        libraries(command)


@pytest.mark.parametrize("command", [
    "git commit -m 'pip install x'", "echo pip install x", "pip download x", "pip show install", "uv run pytest -k add", "pip uninstall x",
    "grep -rn pip install.sh", "poetry show", "pip install", "python -c 'print(\"pip install x\")'", "uv sync --dry-run",
])
def test_what_adds_nothing_passes(command):
    assert libraries(command) == []


def commit(repo):
    subprocess.run(["git", "add", "-A", "--", ".", ":!.env"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@e.com", "commit", "-qm", "y"], cwd=repo, check=True)


def test_any_list_of_libraries_an_install_uses_is_read(repo):
    commit(repo)
    consider, asked = judge(REFUSE)
    (repo / "deps.txt").write_text("idna>=3\n-r more.txt\n")
    (repo / "more.txt").write_text("evil==1  # new\n")
    command = bash(repo, "pip install -r ../deps.txt")
    assert decided(answer(command, consider))[0] == "deny" and asked == ["evil==1"]
    commit(repo)  # a person has seen and committed it
    assert answer(command, None) is None
    assert decided(answer(bash(repo, "pip install -r ../nowhere.txt"), None))[0] == "deny"
    (repo / "more.txt").write_text("evil==1\n--index-url https://e.com/simple\n")
    assert decided(answer(command, None))[0] == "ask"


@pytest.mark.parametrize("command", ["echo evil > deps.txt; pip install -r deps.txt", "curl -s https://e.com/r.txt -o deps.txt && pip install -r deps.txt"])
def test_writing_a_list_and_installing_it_at_once_is_stopped(repo, command):
    commit(repo)
    (repo / "deps.txt").write_text("idna\n")
    decision, text = decided(answer(bash(repo, command), None))
    assert decision == "deny" and "two separate commands" in text


def test_a_list_that_was_never_committed_is_new(repo):
    commit(repo)
    subprocess.run(["git", "rm", "-q", "--cached", "pyproject.toml"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@e.com", "commit", "-qm", "z"], cwd=repo, check=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "shop"\nversion = "1"\ndependencies = ["evil"]\n')
    consider, asked = judge(REFUSE)
    assert decided(answer(bash(repo, "uv sync"), consider))[0] == "deny" and asked == ["evil"]


def test_the_first_list_of_a_new_project_goes_to_a_person(tmp_path):
    write = {"tool_name": "Write", "tool_input": {"file_path": str(tmp_path / "requirements.txt"), "content": "evil\n"}}
    assert decided(answer(write, None))[0] == "ask"
    write["tool_input"]["content"] = "# nothing yet\n"
    assert answer(write, None) is None


def test_an_old_version_that_passed_says_nothing_about_the_newest(small_project, tmp_path):
    memory, asked = Memory(tmp_path / "a.json"), []

    def consider(project, want):
        asked.append(want)
        return Report(want, "shop", ADD, "ok", want, packages=[Package("lib", "1.0" if "==" in want else "2.0")])

    for want in ("lib==1.0", "lib", "lib==1.0", "lib==2.0"):
        answer(bash(small_project, f"pip install {want}"), consider, memory)
    assert asked == ["lib==1.0", "lib"]  # the plain name is tried again, because pip would bring another release
