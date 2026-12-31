import json

import pytest

from taster.npm import NpmMachine
from taster.project import Project

pytestmark = pytest.mark.docker


@pytest.fixture
def shop(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({
        "name": "shop", "version": "1.0.0", "scripts": {"test": "node --test"}, "dependencies": {"ms": "^2.1.3"},
    }))
    (tmp_path / "shop.test.cjs").write_text(
        "require('node:test')('time', () => require('node:assert').equal(require('ms')('1s'), 1000))")
    return Project.load(tmp_path)


def test_project_then_dayjs_with_only_the_original_project_kept(shop):
    with NpmMachine() as machine:
        machine.load(shop)
        assert machine.install_project(shop.install).ok
        assert machine.test(shop.test).passed == 1
        baseline = machine._read(machine.lock)
        packages, step = machine.resolve("dayjs@^1")
        assert step.ok and [p.name for p in packages] == ["dayjs"]
        assert packages[0].links
        assert machine.install(packages).ok
        probe = machine.probe(["dayjs"])
        assert probe.modules == ["dayjs"] and not probe.errors and not probe.seen
        assert machine.test(shop.test).passed == 1
    with NpmMachine() as second:
        second.load(shop)
        assert "kept" in second.install_project(shop.install).note
        assert second._run("test ! -d node_modules/dayjs").ok
        assert second.test(shop.test).ok
    (shop.root / "package-lock.json").write_text(baseline)
    locked = Project.load(shop.root)
    with NpmMachine() as machine:
        machine.load(locked)
        assert locked.install == "npm ci" and machine.install_project(locked.install).ok
        packages, step = machine.resolve("xlsx@0.18.5")
        assert step.ok and packages[0].pin == "xlsx@0.18.5"
        assert "ms" not in {p.name for p in packages}
        assert "cfb" in {p.name for p in packages}


def test_npm_reports_missing_names_and_versions(shop):
    with NpmMachine() as machine:
        machine.load(shop)
        assert machine.install_project(shop.install).ok
        assert "E404" in machine.resolve("no-such-quack-lib")[1].output
        step = machine.resolve("ms@9999")[1]
        assert "ETARGET" in step.output and step.note


def test_observe_install_and_import_without_network(shop):
    with NpmMachine() as machine:
        machine.load(shop)
        assert machine.install_project(shop.install).ok
        packages, step = machine.resolve("dayjs")
        assert step.ok and machine.install(packages).ok
        assert machine._run("npm_lifecycle_event=install NODE_OPTIONS='--require /work/hook.cjs' "
                            """node -e "require('dns').lookup('example.invalid', () => {})" """).ok
        assert machine._run("mkdir node_modules/observe && cat > node_modules/observe/index.js",
                            stdin=b"require('fs').readFileSync(process.env.HOME+'/.netrc'); require('child_process').execSync('true')").ok
        seen = machine.probe(["observe"]).seen
        assert {(s["phase"], s["kind"]) for s in seen} >= {("install", "network"), ("import", "secret"), ("import", "process")}
