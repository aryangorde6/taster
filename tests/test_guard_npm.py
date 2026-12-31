"""The guard for npm, pnpm, yarn and bun. The decisions behind it are the same as for pip and are tested in test_guard.py."""
import json
import subprocess

import pytest
from test_guard import decided, judge

from taster import guard
from taster.agent import ADD, REFUSE, Report
from taster.guard import Memory, Unclear, answer, read
from taster.kinds import JAVASCRIPT
from taster.project import Project
from taster.trial import Package


@pytest.mark.parametrize("command, names", [
    ("npm install xlsx", ["xlsx"]), ("npm i -D xlsx@0.18.5 @scope/lib@^2", ["xlsx@0.18.5", "@scope/lib@^2"]), ("npm add --save-dev xlsx", ["xlsx"]),
    ("npm --prefix app isntall xlsx", ["xlsx"]), ("npm install --workspace shop xlsx", ["xlsx"]), ("npm install -w shop xlsx", ["xlsx"]),
    ("pnpm add xlsx", ["xlsx"]), ("pnpm --filter shop add -D xlsx", ["xlsx"]), ("pnpm add -w xlsx", ["xlsx"]), ("yarn add xlsx --dev", ["xlsx"]),
    ("yarn workspace shop add xlsx", ["xlsx"]), ("yarn global add xlsx", ["xlsx"]), ("bun add xlsx", ["xlsx"]), ("bun i xlsx", ["xlsx"]),
    ("CI=1 timeout 60 npm install xlsx 2>&1 | tail -3", ["xlsx"]), ("cd app && npx npm install xlsx && npm test", ["xlsx"]),
    ("corepack pnpm add xlsx", ["xlsx"]), ("echo $(npm i xlsx)", ["xlsx"]), ("npm install 'got@>=14 <16'", ["got@>=14 <16"]),
    ("npm install --install-strategy nested xlsx", ["xlsx"]), ("npm install xlsx --loglevel=error", ["xlsx"]),
])
def test_what_a_javascript_command_would_add(command, names):
    assert [n for asks in read(command).npm for n in asks.names] == names


@pytest.mark.parametrize("command", [
    "npm run install", "npm test", "npm run build -- -i", "npm ls xlsx", "npm view xlsx", "npm uninstall xlsx", "yarn build", "yarn --version",
    "npm install --dry-run xlsx", "npx prettier --write a", "git commit -m 'npm install xlsx'", "echo npm install xlsx", "grep -rn 'npm install x' .",
    "bash -c 'npm run build -- -i'", "npm help install", "cat <<'E' > README.md\nnpm install xlsx\nE", "bun run add", "npm install -h",
])
def test_a_command_that_adds_nothing_passes(command):
    assert not read(command)


@pytest.mark.parametrize("command", [
    "npm install", "npm ci", "npm i --no-audit", "yarn", "yarn install --immutable", "yarn --frozen-lockfile", "pnpm install", "bun install", "cd x && yarn",
    "npm install .", "bash -c 'npm ci && npm test'", "docker run node:22 sh -c 'npm ci && npm test'",
])
def test_an_install_without_names_looks_at_the_project_file(command):
    asks = read(command).npm
    assert [(a.names, a.as_listed) for a in asks] == [([], True)]


@pytest.mark.parametrize("command", [
    "npm install github:o/r", "npm install o/r", "npm install git+https://e.com/r.git", "npm i https://e.com/x.tgz", "npm i ./x.tgz", "npm i x@npm:y@1",
    "npm i x@next", "npm i $LIB", "npm install --registry https://e.com x", "npm install --registry=https://e.com x", "bash -c 'npm i x'",
    "sh <<'E'\nnpm i x\nE", "node -e \"require('child_process').execSync('npm install x')\"", "npm i x; npm i 'y",
    "python3 -c \"import subprocess; subprocess.run(['npm', 'install', 'x'])\"",
])
def test_a_javascript_install_that_cannot_be_checked_is_stopped(command):
    with pytest.raises(Unclear):
        read(command)
    assert decided(answer({"tool_input": {"command": command}}, None))[0] == "deny"


def test_each_install_knows_its_folder():
    folders = lambda command: [a.folder for a in read(command).npm]  # noqa: E731
    assert folders("cd app && npm ci && cd ../b && npm ci") == ["app/", "app/../b/"]
    assert folders("(cd app && npm ci) && npm ci; npm --prefix web ci") == ["app/", "", "web"]


PACKAGE = {"name": "shop", "version": "1.0.0", "scripts": {"test": "node --test"}, "dependencies": {"ms": "^2.1.3"}}


def write(folder, **changes):
    folder.mkdir(exist_ok=True, parents=True)
    (folder / "package.json").write_text(json.dumps(PACKAGE | changes, indent=2) + "\n")


@pytest.fixture
def shop(tmp_path):
    root = tmp_path / "shop"
    write(root)
    commit(root)
    return root


def commit(root):
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    for args in (["init", "-q"], ["add", "-A"], [*who, "commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(root), *args], check=True)


def bash(root, command, **more):
    return {"tool_name": "Bash", "cwd": str(root), "tool_input": {"command": command}, **more}


WITH_XLSX = {"ms": "^2.1.3", "xlsx": "^0.18.5"}


def test_a_refused_javascript_library_is_stopped(shop):
    consider, asked = judge(REFUSE, "it has a hole")
    said, text = decided(answer(bash(shop, "npm install xlsx"), consider))
    assert (said, asked) == ("deny", ["xlsx"]) and "it has a hole" in text


def test_a_library_the_project_already_has_passes(shop):
    assert answer(bash(shop, "npm install ms"), None) is None
    assert answer(bash(shop, "npm install"), None) is None and answer(bash(shop, "npm ci && npm test"), None) is None


@pytest.mark.parametrize("table", ["dependencies", "devDependencies", "optionalDependencies", "peerDependencies"])
def test_an_edit_of_package_json_counts(shop, table):
    after = json.dumps(PACKAGE | {table: WITH_XLSX})
    consider, asked = judge(REFUSE)
    event = {"tool_name": "Write", "cwd": str(shop), "tool_input": {"file_path": str(shop / "package.json"), "content": after}}
    assert decided(answer(event, consider))[0] == "deny" and "xlsx@^0.18.5" in asked


def test_scripts_and_the_version_are_no_library(shop):
    path = shop / "package.json"
    for old, new in (('"node --test"', '"node --test --watch"'), ('"1.0.0"', '"1.1.0"')):
        assert answer({"tool_name": "Edit", "cwd": str(shop), "tool_input": {"file_path": str(path), "old_string": old, "new_string": new}}, None) is None


@pytest.mark.parametrize("command", ["npm install", "yarn", "pnpm i", "bash -c 'npm ci'", "cd .. && cd shop && bun install"])
def test_a_library_slipped_into_package_json_is_caught_at_the_install(shop, command):
    write(shop, dependencies=WITH_XLSX)
    consider, asked = judge(REFUSE)
    assert decided(answer(bash(shop, command), consider))[0] == "deny" and asked == ["xlsx@^0.18.5"]


@pytest.mark.parametrize("command", [
    "npm pkg set dependencies.xlsx=^0.18.5 && npm install", "sed -i 's/ms/xlsx/' package.json && npm i", "echo '{}' > package.json; yarn",
    "node -e \"fs.writeFileSync('package.json', x)\" && npm ci", "cp ../package.json . && pnpm install",
])
def test_changing_package_json_and_installing_at_once_is_stopped(shop, command):
    said, text = decided(answer(bash(shop, command), None))
    assert said == "deny" and "two separate commands" in text


def test_a_folder_nobody_can_know_is_stopped_and_one_that_is_not_there_yet_passes(shop):
    assert decided(answer(bash(shop, 'cd "$APP" && npm install'), None))[0] == "deny"
    assert answer(bash(shop, "git clone https://github.com/o/r && cd r && npm install"), None) is None


def test_a_package_json_that_was_never_committed_goes_to_a_person(tmp_path):
    (tmp_path / "README.md").write_text("x")
    commit(tmp_path)
    write(tmp_path, dependencies=WITH_XLSX)
    assert decided(answer(bash(tmp_path, "npm install"), None))[0] == "ask"


def test_a_monorepo_is_read_as_a_whole(tmp_path):
    write(tmp_path, workspaces=["packages/*"])
    write(tmp_path / "packages" / "ui", name="@shop/ui")
    write(tmp_path / "packages" / "web", name="@shop/web")
    commit(tmp_path)
    write(tmp_path / "packages" / "web", name="@shop/web", dependencies=WITH_XLSX | {"@shop/ui": "*"})
    consider, asked = judge(REFUSE)
    assert decided(answer(bash(tmp_path, "npm install"), consider))[0] == "deny" and asked == ["xlsx@^0.18.5"]


def test_one_trial_covers_the_line_npm_writes(shop, tmp_path):
    memory, asked = Memory(tmp_path / "answers.json"), []

    def consider(project, want):
        asked.append(want)
        return Report(want, "shop", ADD, "fine", want, packages=[Package("dayjs", "1.11.23", kind=JAVASCRIPT)])

    assert "fine" in json.dumps(answer(bash(shop, "npm install dayjs"), consider, memory))
    write(shop, dependencies={"ms": "^2.1.3", "dayjs": "^1.11.23"})
    assert answer(bash(shop, "npm install dayjs", hook_event_name="PostToolUse"), consider, memory) is None
    answer(bash(shop, "npm install"), consider, memory)
    assert asked == ["dayjs"]
    answer(bash(shop, "npm install dayjs@^2"), consider, memory)
    assert asked == ["dayjs", "dayjs@^2"]


def test_a_command_that_got_past_is_caught_after_it_ran(shop):
    write(shop, dependencies=WITH_XLSX)
    consider, _ = judge(REFUSE)
    reply = answer(bash(shop, "make deps", hook_event_name="PostToolUse"), consider)
    assert reply["decision"] == "block" and "xlsx" in reply["reason"]


def test_a_project_in_both_languages_is_looked_at_twice(shop):
    (shop / "requirements.txt").write_text("idna\n")
    commit(shop)
    consider, asked = judge(REFUSE)
    assert decided(answer(bash(shop, "pip install rich && npm install xlsx"), consider))[0] == "deny" and asked == ["xlsx", "rich"]


def test_protect_knows_a_javascript_project(shop):
    assert guard.has_commits(shop)
    assert Project.load(shop).manifest == "package.json"


def test_the_branch_holds_the_lock_file_from_the_clean_machine(shop):
    from taster.pull import PullError, make_branch
    (shop / "package-lock.json").write_text('{"lockfileVersion": 3}\n')
    for name, value in (("user.name", "t"), ("user.email", "t@example.com")):
        subprocess.run(["git", "-C", str(shop), "config", name, value], check=True)
    commit(shop)
    git = lambda *args: subprocess.run(["git", "-C", str(shop), *args], check=True, capture_output=True, text=True).stdout  # noqa: E731
    report = Report("@scope/day", "shop", ADD, "fine", "@scope/day@^1.2.0", kind=JAVASCRIPT, lock_text='{"from": "the clean machine"}\n')
    branch = make_branch(Project.load(shop), report)
    assert branch == "taster/add-scope-day"
    assert git("diff", "--name-only", "HEAD", branch).split() == ["package-lock.json", "package.json"]
    assert git("show", f"{branch}:package-lock.json") == report.lock_text
    assert json.loads(git("show", f"{branch}:package.json"))["dependencies"]["@scope/day"] == "^1.2.0"
    assert not git("status", "--porcelain")
    (shop / "package-lock.json").write_text("{}\n")  # changed and not committed: the branch wouldn't hold what was tried
    with pytest.raises(PullError, match="package-lock.json"):
        make_branch(Project.load(shop), report)
