import io
import json
import re

import pytest

from taster import cli, guard
from taster.agent import ADD, ASK_PERSON, REFUSE, Report


def event(root, command, tool="Bash", when="PreToolUse"):
    return {"turn_id": "example", "hook_event_name": when, "cwd": str(root),
            "tool_name": tool, "tool_input": {"command": command}}


def judge(verdict, asked=None):
    def consider(project, want):
        if asked is not None:
            asked.append(want)
        return Report(want, "app", verdict, "why " * 1100)
    return consider


def test_config_and_trust(tmp_path, capsys):
    path = tmp_path / ".codex/hooks.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"description": "keep", "hooks": {"Stop": [{"hooks": [{"command": "mine"}]}]}}))
    for _ in range(2):
        assert cli.main(["protect", "--codex", "--project", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "/hooks" in out and "trust" in out and "once" in out
    data = json.loads(path.read_text())
    assert data["description"] == "keep" and not (tmp_path / ".claude").exists()
    hooks = data["hooks"]
    assert len(hooks["Stop"]) == 2 and hooks["Stop"][0]["hooks"][0]["command"] == "mine"
    assert "matcher" not in hooks["Stop"][1]
    for name in ["PreToolUse", "PostToolUse"]:
        group, = hooks[name]
        assert all(re.fullmatch(group["matcher"], tool) for tool in ("Bash", "apply_patch"))
        assert group["hooks"] == [{"type": "command", "command": "taster guard", "timeout": 300}]


def test_refuse_bad_or_linked_config(tmp_path):
    folder = tmp_path / ".codex"
    folder.mkdir()
    path = folder / "hooks.json"
    path.write_text('{"hooks":{"Stop":false}}')
    with pytest.raises(guard.ProjectError):
        guard.protect(tmp_path, True)
    assert json.loads(path.read_text())["hooks"]["Stop"] is False
    path.rename(folder / "saved")
    path.symlink_to("saved")
    with pytest.raises(guard.ProjectError):
        guard.protect(tmp_path, True)


def test_ask_is_unsupported_but_only_with_turn_id(small_project):
    call = event(small_project, "pip install lib")
    result = guard.answer(call, judge(ASK_PERSON))["hookSpecificOutput"]
    assert result["permissionDecision"] == "deny"
    assert result["permissionDecisionReason"].endswith("Ask the person before you go on.")
    assert guard.answer(call, judge(REFUSE))["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "additionalContext" in guard.answer(call, judge(ADD))["hookSpecificOutput"]
    del call["turn_id"]
    assert guard.answer(call, judge(ASK_PERSON))["hookSpecificOutput"]["permissionDecision"] == "ask"


def test_error_still_denied(monkeypatch, capsys, small_project):
    monkeypatch.setattr(guard, "answer", lambda *_: 1/0)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event(small_project, "pip install lib"))))
    assert cli.main(["guard"]) == 0
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and out["permissionDecisionReason"].endswith("Ask the person before you go on.")


def patch_event(root, body):
    return event(root, "*** Begin Patch\n" + body + "\n*** End Patch", "apply_patch")


def test_multiple_files_and_context_are_judged_without_writing(tmp_path):
    root = tmp_path
    path = root / "package.json"
    path.write_text('{\n  "dependencies": {\n    "kept": "1"\n  }\n}\n')
    (root / "requirements.txt").write_text("existing\n")
    call = patch_event(root, '''*** Update File: package.json
@@
   "dependencies": {
+    "new": "^2",
     "kept": "1"
*** Add File: requirements-dev.txt
+bad==1
*** Update File: README.md
@@
+pip install text''')
    asked = []

    def consider(project, want):
        asked.append(want)
        return Report(want, "app", REFUSE if want == "bad==1" else ASK_PERSON, "issue")

    result = guard.answer(call, consider)["hookSpecificOutput"]
    assert result["permissionDecision"] == "deny" and "bad==1" in result["permissionDecisionReason"]
    assert asked == ["new@^2", "bad==1"]
    assert not (root / "requirements-dev.txt").exists() and "new" not in path.read_text()


def test_move_with_multiple_hunks(tmp_path):
    (tmp_path / "requirements.txt").write_text("old\n")
    (tmp_path / "other").write_text("# hello\nfirst\nmiddle\nlast\n")
    call = patch_event(tmp_path, """*** Update File: other
*** Move to: requirements-dev.txt
@@ # hello
-first
+bad
@@
 middle
-last
+other
*** End of File""")
    asked = []
    assert guard.answer(call, judge(ADD, asked))["hookSpecificOutput"]["additionalContext"]
    assert asked == ["bad", "middle", "other"]


def test_move_without_edits(tmp_path):
    (tmp_path / "requirements.txt").write_text("")
    (tmp_path / "other").write_text("bad\n")
    call = patch_event(tmp_path, "*** Update File: other\n*** Move to: requirements.txt")
    assert guard.answer(call, judge(REFUSE))["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("body", [
    "*** Add File: package.json\n+{bad",
    "*** Add File: package.json\n+{\"dependencies\": []}",
    "*** Add File: pyproject.toml\n+[project",
    "*** Update File: requirements.txt\n@@\n-missing\n+lib",
    "*** Update File: missing\n*** Move to: requirements.txt",
    "*** Add File: ../package.json\n+{}",
    "*** Update File: requirements.txt\n@@\nnot a hunk",
    "*** Add File: requirements.txt\n+lib\n*** Move to: requirements.txt",
    "*** Bad Header: package.json",
])
def test_unreadable_patch_stops(tmp_path, body):
    (tmp_path / "requirements.txt").write_text("old\n")
    reply = guard.answer(patch_event(tmp_path, body), None)
    assert reply["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_missing_patch_stops(tmp_path):
    assert guard.answer(event(tmp_path, "", "apply_patch"), None)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_unrelated_and_removal_are_not_installs(tmp_path):
    call = patch_event(tmp_path, "*** Add File: note.txt\n+pip install example\n*** Delete File: requirements.txt")
    assert guard.answer(call, None) is None


def test_toml_patch_asks_person(small_project):
    call = patch_event(small_project, '''*** Update File: pyproject.toml
@@
 dependencies = [
+    "lib",
'''.rstrip())
    result = guard.answer(call, judge(ASK_PERSON))["hookSpecificOutput"]
    assert result["permissionDecision"] == "deny" and result["permissionDecisionReason"].endswith("Ask the person before you go on.")


def test_patch_enabling_existing_file(tmp_path):
    (tmp_path / "requirements.txt").write_text("old\n")
    (tmp_path / "other.txt").write_text("lib\n")
    call = patch_event(tmp_path, """*** Update File: requirements.txt
@@
 old
+-r other.txt""")
    asked = []
    assert guard.answer(call, judge(REFUSE, asked))["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert asked == ["lib"]


def test_patch_changes_an_included_file(tmp_path):
    (tmp_path / "requirements.txt").write_text("-e .\n-r other.txt\n")
    (tmp_path / "other.txt").write_text("# dependencies\n")
    call = patch_event(tmp_path, """*** Update File: other.txt
@@
 # dependencies
+lib""")
    asked = []
    assert guard.answer(call, judge(REFUSE, asked))["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert asked == ["lib"]


@pytest.mark.parametrize("when", ["PostToolUse", "Stop"])
def test_late_turn_reads_actual_file(tmp_path, when):
    from test_replace import repo

    file = tmp_path / "requirements.txt"
    file.write_text("original\n")
    repo(tmp_path)
    file.write_text("original\nlib\n")
    call = event(tmp_path, "unreadable after the fact", "apply_patch", when)
    asked = []
    result = guard.answer(call, judge(REFUSE, asked))
    assert result["decision"] == "block" and asked == ["lib"]
    if when == "Stop":
        assert "systemMessage" in guard.answer({**call, "stop_hook_active": True}, judge(REFUSE))
