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
