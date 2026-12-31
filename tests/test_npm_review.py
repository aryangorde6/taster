"""Regressions from reading the JavaScript guard and branch handoff."""

import json

import pytest
from test_guard import decided, judge
from test_guard_npm import WITH_XLSX, bash, commit, shop, write  # noqa: F401
from test_pull import git

from taster import guard, pull
from taster.agent import ADD, REFUSE, Report
from taster.kinds import JAVASCRIPT
from taster.project import Project


@pytest.mark.parametrize("command", [
    "npm --registry https://elsewhere.example install xlsx",
    "pnpm --registry=https://elsewhere.example add xlsx",
    "npm --userconfig other.conf i xlsx",
    "npm_config_registry=https://elsewhere.example npm i xlsx",
    "npm install ../other", "npm install bundle.tgz",
])
def test_install_from_another_source_is_stopped(command):
    with pytest.raises(guard.Unclear):
        guard.read(command)


@pytest.mark.parametrize("command", [
    "npx -y npm@10 install xlsx", "npx pnpm@latest add xlsx", "corepack yarn@4.0.0 add xlsx",
    "yarn add xlsx --mode skip-build", "bun add --concurrent-scripts 2 xlsx",
    "npm install --registry https://registry.npmjs.org/ xlsx",
    "# get the dependencies\nnpm install xlsx", "npm test # baseline\nnpm i xlsx",
])
def test_read_the_actual_name(command):
    assert [name for ask in guard.read(command).npm for name in ask.names] == ["xlsx"]


@pytest.mark.parametrize("command", [
    "corepack enable yarn", "npm uninstall -g yarn", "npm list yarn", "pnpm why yarn", "yarn why yarn",
    "npm view yarn", "npm run build -- --manager yarn", "npx prettier yarn", "pnpm dlx prettier yarn", "bunx prettier yarn",
])
def test_yarn_as_an_argument_is_not_an_install(command):
    assert not guard.read(command)


@pytest.mark.parametrize("command", [
    "jq .version package.json && npm ci",
    "npm pkg set version=1.1.0 && npm install",
    "npm pkg set 'scripts.test=node --test' && npm ci",
])
def test_a_read_or_a_non_dependency_edit_does_not_stop_install(shop, command):
    assert guard.answer(bash(shop, command), None) is None


def test_relative_edits_use_the_event_folder(shop):
    event = {"cwd": str(shop), "tool_input": {"file_path": "package.json",
             "old_string": '"ms": "^2.1.3"', "new_string": '"ms": "^2.1.3", "xlsx": "^0.18.5"'}}
    consider, asked = judge(REFUSE)
    assert decided(guard.answer(event, consider))[0] == "deny"
    assert asked == ["xlsx@^0.18.5"]


def test_an_empty_dependency_version_means_any_version(shop):
    write(shop, dependencies={"xlsx": ""})
    consider, asked = judge(REFUSE)
    assert decided(guard.answer(bash(shop, "npm ci"), consider))[0] == "deny"
    assert asked == ["xlsx@*"]


def test_new_local_tarball_in_package_json_cannot_be_checked(shop):
    write(shop, dependencies={"lib": "file:../lib-1.0.0.tgz"})
    reply = guard.answer(bash(shop, "npm install"), None)
    assert decided(reply)[0] == "deny" and "npm" in decided(reply)[1]


def test_a_bom_does_not_hide_changes(shop):
    write(shop, dependencies=WITH_XLSX)
    path = shop / "package.json"
    path.write_text("\ufeff" + path.read_text())
    consider, asked = judge(REFUSE)
    assert decided(guard.answer(bash(shop, "yarn"), consider))[0] == "deny"
    assert asked == ["xlsx@^0.18.5"]


def test_hyphen_range_and_prerelease_are_distinct_in_the_file(shop):
    write(shop, dependencies={"lib": "1.0.0-2.0.0"})
    commit(shop)
    write(shop, dependencies={"lib": "1.0.0 - 2.0.0"})
    consider, asked = judge(REFUSE)
    assert decided(guard.answer(bash(shop, "npm install"), consider))[0] == "deny"
    assert asked == ["lib@1.0.0 - 2.0.0"]


def test_memory_does_not_collapse_range_to_prerelease(shop, tmp_path):
    memory = guard.Memory(tmp_path / "memory.json")
    project = Project.load(shop)
    memory.put(project, "lib@1.0.0 - 2.0.0", (ADD, "fine", ""), "1.9.1")
    assert memory.get(project, "lib@1.0.0-2.0.0") is None


def test_changing_only_the_committed_lock_invalidates_the_answer(shop, tmp_path):
    lock = shop / "package-lock.json"
    memory = guard.Memory(tmp_path / "memory.json")
    for version in ("1.1.0", "1.2.0"):
        lock.write_text(json.dumps({"packages": {"node_modules/lib": {"version": version}}}))
        commit(shop)
        project = Project.load(shop).as_committed()
        assert memory.get(project, "lib") is None
        memory.put(project, "lib", (ADD, "fine", ""), version)


def test_a_large_workspace_checks_the_last_member(shop):
    write(shop, workspaces=["packages/*"])
    folders = [shop / "packages" / f"app-{i:02}" for i in range(22)]
    for folder in folders:
        write(folder, name=folder.name)
    commit(shop)
    write(folders[-1], name=folders[-1].name, dependencies=WITH_XLSX)
    consider, asked = judge(REFUSE)
    assert decided(guard.answer(bash(shop, "npm ci"), consider))[0] == "deny"
    assert asked == ["xlsx@^0.18.5"]


def test_a_workspace_name_at_an_incompatible_version_needs_the_registry(shop):
    write(shop, workspaces=["packages/*"])
    write(shop / "packages/ui", name="@shop/ui", version="1.0.0")
    commit(shop)
    write(shop, workspaces=["packages/*"], dependencies={"@shop/ui": "^2"})
    consider, asked = judge(REFUSE)
    assert decided(guard.answer(bash(shop, "npm install"), consider))[0] == "deny"
    assert asked == ["@shop/ui@^2"]


def test_deleting_a_tracked_lock_would_leave_the_old_lock_on_the_branch(shop):
    lock = shop / "package-lock.json"
    lock.write_text("{}")
    commit(shop)
    lock.unlink()
    with pytest.raises(pull.PullError, match="package-lock.json"):
        pull.ready(Project.load(shop))


def test_do_not_commit_an_empty_lock_when_the_machine_gave_none(shop):
    (shop / "package-lock.json").write_text("{}")
    commit(shop)
    report = Report("dayjs", "shop", ADD, "fine", "dayjs@^1.2.0", kind=JAVASCRIPT)
    with pytest.raises(pull.PullError, match="lock"):
        pull.make_branch(Project.load(shop), report)
    assert git(shop, "branch", "--list", "taster/*") == ""


def test_unused_workspace_setting_cannot_break_a_direct_check(shop):
    write(shop, workspaces=None)
    consider, asked = judge(REFUSE)
    assert decided(guard.answer(bash(shop, "npm i xlsx"), consider))[0] == "deny"
    assert asked == ["xlsx"]


def test_a_registry_or_url_is_not_echoed_in_a_denial(shop):
    link = "https://private.example/lib.tgz"
    decision, text = decided(guard.answer(bash(shop, f"npm i {link}"), None))
    assert decision == "deny" and link not in text


def test_implicit_install_requires_a_baseline_for_comparison(tmp_path):
    write(tmp_path, dependencies=WITH_XLSX)
    reply = guard.answer(bash(tmp_path, "npm install"), None)
    assert decided(reply)[0] == "ask" and "commit" in decided(reply)[1]


def test_one_off_and_wrapped_installs_are_distinct():
    assert not guard.read("npx create-vite --template react --package-manager yarn")
    assert guard.read("npx --package npm@10 npm install xlsx").npm[0].names == ["xlsx"]


@pytest.mark.parametrize("command", [
    "npm install @shop/lib --@shop:registry=https://elsewhere.example",
    "npx --registry https://elsewhere.example npm install xlsx",
    "npx --registry=https://elsewhere.example npm install xlsx",
])
def test_scoped_and_runner_registry_options_are_checked(command):
    with pytest.raises(guard.Unclear):
        guard.read(command)


def test_branch_preserves_a_utf8_bom(shop):
    manifest = shop / "package.json"
    manifest.write_text("\ufeff" + manifest.read_text())
    commit(shop)
    report = Report("dayjs", "shop", ADD, "fine", "dayjs@^1.2.0", kind=JAVASCRIPT)
    branch = pull.make_branch(Project.load(shop), report)
    after = git(shop, "show", f"{branch}:package.json")
    assert after.startswith("\ufeff") and json.loads(after[1:])["dependencies"]["dayjs"] == "^1.2.0"
    assert git(shop, "diff", "--name-only", "HEAD", branch) == "package.json"


def test_pnpm_excluded_folders_are_not_installed(shop):
    (shop / "pnpm-workspace.yaml").write_text("packages:\n  - 'packages/*'\n  - '!packages/archive'\n")
    write(shop / "packages/archive", name="archive")
    commit(shop)
    write(shop / "packages/archive", name="archive", dependencies=WITH_XLSX)
    consider, asked = judge(REFUSE)
    assert guard.answer(bash(shop, "pnpm install"), consider) is None
    assert not asked


def test_all_members_are_read_even_when_there_are_more_than_two_hundred(shop):
    write(shop, workspaces=["packages/*"])
    for i in range(201):
        write(shop / "packages" / f"p{i:03}", name=f"p{i}")
    commit(shop)
    write(shop / "packages/p200", name="p200", dependencies=WITH_XLSX)
    consider, asked = judge(REFUSE)
    assert decided(guard.answer(bash(shop, "npm ci"), consider))[0] == "deny"
    assert asked == ["xlsx@^0.18.5"]


def test_a_committed_subproject_is_checked_from_its_own_folder(shop):
    web = shop / "apps/web"
    write(web, name="web")
    commit(shop)
    write(web, name="web", dependencies=WITH_XLSX)
    consider, asked = judge(REFUSE)
    assert decided(guard.answer(bash(shop, "npm --prefix apps/web ci"), consider))[0] == "deny"
    assert asked == ["xlsx@^0.18.5"]


def test_a_new_workspace_library_changes_the_cached_trial(shop, tmp_path):
    write(shop, workspaces=["packages/*"])
    member = shop / "packages/ui"
    write(member, name="ui")
    commit(shop)
    memory = guard.Memory(tmp_path / "answers.json")
    memory.put(Project.load(shop).as_committed(), "dayjs", (ADD, "fine", ""), "1.11.0")
    write(member, name="ui", dependencies=WITH_XLSX)
    commit(shop)
    assert memory.get(Project.load(shop).as_committed(), "dayjs") is None


def test_library_list_includes_named_installs_from_both_languages():
    command = "pip install rich && npm install xlsx && yarn add @scope/name@1 && npm ci"
    assert guard.libraries(command) == ["rich", "xlsx", "@scope/name@1"]
