"""The npm steps on the same isolated volumes as the Python trial."""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import replace
from pathlib import Path

from . import semver
from .kinds import JAVASCRIPT
from .project import Project, npm_dependency
from .trial import CleanMachine, Package, Probe, Step, TrialError, decoys

_LIMIT = 20_000_000
_ANSI = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_IMPORT = """import(process.argv[1]).then(
  () => console.log('TASTER null'),
  e => console.log('TASTER ' + JSON.stringify(String(e).slice(0, 300)))
)"""


def counts(output: str) -> tuple[int | None, int]:
    """Node and TAP, Vitest and Jest (tests rather than suites), Mocha and AVA."""
    text = _ANSI.sub("", output)
    summaries = re.findall(r"(?im)^\s*tests?:?[ \t]+(.+)$", text)
    if summaries and re.search(r"\d+ (?:passed|failed)", summaries[-1]):
        text = summaries[-1]

    def count(word: str, default: int | None) -> int | None:
        values = re.findall(rf"(?im)(?:^\s*[#ℹi]?\s*|[{{,]\s*){word}:?\s+(\d+)\b|\b(\d+)\s+(?:tests?\s+)?{word}(?:ed|ing)\b", text)
        return int("".join(values[-1])) if values else default

    return count("pass", None), count("fail", 0)


class TestStep(Step):
    @property
    def passed(self):
        return counts(self.output)[0]

    @property
    def failed(self):
        # Equal failure counts alone don't mean the same tests failed.
        text = _ANSI.sub("", self.output)
        names = re.findall(r"(?m)^\s*(?:not ok \d+ - |✖ |× |● |FAIL\s+|\d+\) )(.+)$", text)
        n = counts(text)[1]
        return frozenset(names) if n and len(set(names)) == n else frozenset()


def _supports(platform: str, allowed: list[str]) -> bool:
    return f"!{platform}" not in allowed and (not any(not s.startswith("!") for s in allowed) or platform in allowed or "any" in allowed)


def lock_package(path: str, info: dict, prior: str = "") -> Package | None:
    version = info.get("version")
    if info.get("optional") and not (_supports("linux", info.get("os", [])) and _supports("x64", info.get("cpu", []))
                                     and _supports("glibc", info.get("libc", []))):
        return None
    package = info.get("name") or path.rsplit("node_modules/", 1)[1]
    if not version or not semver.exact(version) or JAVASCRIPT.library(package)[1] != package:
        raise TrialError("npm gave an unreadable name or version in the lock file")
    return Package(package, version, prior if prior != version else "", kind=JAVASCRIPT,
                   deprecated=info.get("deprecated") or "", has_install_script=bool(info.get("hasInstallScript")))


def changes(before: dict, after: dict, name: str) -> list[Package]:
    """Compare installation paths, since a nested dependency can have its own version."""
    old = before.get("packages", {})
    main = f"node_modules/{name}"
    found = []
    for path, info in after["packages"].items():
        if "node_modules/" not in path or info.get("link"):
            continue
        version = info.get("version")
        prior = old.get(path, {}).get("version", "")
        if prior == version and path != main:
            continue
        item = lock_package(path, info, prior)
        if not item:
            continue
        if path == main and item.name != name:
            raise TrialError("npm resolved the request to a different library")
        if path == main:
            found.insert(0, item)
        else:
            found.append(item)
    if not found or found[0].name != name or main not in after["packages"]:
        raise TrialError("npm didn't list the requested library in the lock file")
    return found


def metadata(data: dict, package: Package) -> Package:
    repo = data.get("repository", "")
    url = data.get("repository.url") or (repo.get("url") if isinstance(repo, dict) else repo)
    links = tuple(link for link in (url, data.get("homepage")) if isinstance(link, str) and link)
    words = data.get("readme") or data.get("description") or ""
    return replace(package, links=links, description=str(words)[:60_000],
                   deprecated=str(data.get("deprecated") or package.deprecated),
                   command_only=bool(data.get("bin") and not (data.get("main") or data.get("exports"))))


class NpmMachine(CleanMachine):
    kind = JAVASCRIPT
    environment = ("npm_config_cache=/work/npm", "npm_config_update_notifier=false", "npm_config_audit=false",
                   "npm_config_fund=false", "npm_config_progress=false", "CI=1")
    lock_text = ""

    def __init__(self):
        super().__init__(image="node:22-slim")

    def load(self, project: Project) -> None:
        super().load(project)
        self.lock = project.lock or "package-lock.json"
        self.manifest = project.manifest_text()
        self.cache_files = ("project/node_modules", f"project/{self.lock}")
        self.prepare = "mkdir -p node_modules"

    def install_project(self, command: str, timeout: int = 420) -> Step:
        # npm can consult yarn.lock when it has no lock of its own.
        if not self._run("if test -f yarn.lock; then mv yarn.lock /work/yarn.lock; fi").ok:
            raise TrialError("couldn't set aside yarn.lock")
        step = super().install_project(command, timeout)
        if step.ok:
            self.before = json.loads(self._read(self.lock))
        return step

    def _read(self, path: str) -> str:
        step = self._run(f"cat {path}", limit=_LIMIT)
        if not step.ok:
            raise TrialError("couldn't read npm's lock file")
        return step.output

    def test(self, command: str, timeout: int = 420) -> Step:
        if not command:
            return Step(False, 0, "no tests ran")
        step = self._run(command, timeout=timeout)
        passed, failed = counts(step.output)
        if step.ok and (passed == 0 or re.search(r"(?im)^\s*(?:[#ℹ]\s*)?tests\s+0\b|no tests? (?:found|ran|specified)", step.output)):
            return replace(step, ok=False, output="no tests ran")
        return TestStep(step.ok and not failed, step.seconds, step.output, step.timed_out)

    def record(self, main: Package) -> Package:
        view = self._run(f"npm view {shlex.quote(main.pin)} name version repository.url homepage deprecated readme bin main exports --json",
                         network=True, limit=_LIMIT)
        if not view.ok:
            raise TrialError("npm didn't return the library's record")
        record = json.loads(view.output)
        if record.get("name") != main.name or record.get("version") != main.version:
            raise TrialError("npm returned a record for a different release")
        return metadata(record, main)

    def resolve(self, request: str) -> tuple[list[Package], Step]:
        name = self.kind.library(request)[1]
        self.plan = f"/work/plan-{self._count}"
        step = self._run(
            f"mkdir {self.plan} && cp package.json {self.lock} {self.plan}/ && cd {self.plan} && "
            f"npm install --package-lock-only --ignore-scripts -- {shlex.quote(request)}", network=True, timeout=180)
        if not step.ok:
            if "ETARGET" in step.output:
                versions = self._run(f"npm view {shlex.quote(name)} versions --json", network=True, limit=_LIMIT)
                if versions.ok:
                    last = json.loads(versions.output)
                    step = replace(step, note=", ".join(last[-3:]) if isinstance(last, list) else str(last))
            return [], step
        self.lock_text = self._read(f"{self.plan}/{self.lock}")
        lock = json.loads(self.lock_text)
        packages = changes(self.before, lock, name)
        main = packages[0]
        packages[0] = self.record(main)
        # npm can save a range exactly as requested. Test the same caret range we hand back.
        requirement = self.kind.requirement(request, main.version, False)
        manifest = npm_dependency(self.manifest, requirement)
        lock["packages"][""].setdefault("dependencies", {})[name] = f"^{main.version}"
        self.lock_text = json.dumps(lock, ensure_ascii=False, indent=2) + "\n"
        for file, data in (("package.json", manifest), (self.lock, self.lock_text)):
            if not self._run(f"cat > {self.plan}/{file}", stdin=data.encode()).ok:
                raise TrialError("couldn't prepare the npm trial")
        return packages, step

    def install(self, packages: list[Package]) -> Step:
        fetch = self._run(f"cd {self.plan} && npm ci --ignore-scripts", network=True, timeout=300)
        if not fetch.ok:
            raise TrialError("npm couldn't fetch the packages for the offline trial")
        hook = Path(__file__).with_name("hook.js").read_bytes()
        step = self._run(f"cp {self.plan}/package.json {self.plan}/{self.lock} . && {decoys()} && "
                         "cat > /work/hook.cjs && : > /work/seen && NODE_OPTIONS='--require /work/hook.cjs' npm install --offline",
                         stdin=hook, timeout=180)
        if step.ok:
            actual = self._read(self.lock)
            if json.loads(actual)["packages"] != json.loads(self.lock_text)["packages"]:
                raise TrialError("npm changed the lock file after the checks")
            self.lock_text = actual
        return step

    def probe(self, names: list[str]) -> Probe:
        probe = Probe(names[:1])
        if names and not names[0].startswith("@types/"):
            name = shlex.quote(names[0])
            step = self._run(f"TASTER_IMPORT={name} node --require /work/hook.cjs -e {shlex.quote(_IMPORT)} -- {name}", timeout=180)
            found = re.findall(r"(?m)^TASTER (.*)$", step.output)
            if not step.ok or not found:
                raise TrialError("importing the library ended the check early")
            if error := json.loads(found[-1]):
                probe.errors[names[0]] = error
        seen = self._run("head -n 100 /work/seen", limit=200_000)
        if not seen.ok:
            raise TrialError("the npm observation log couldn't be read")
        probe.seen = [json.loads(line) for line in seen.output.splitlines()]
        return probe


def retry(asked: str, main: Package, blocks: list) -> str:
    """Never pin a nested dependency at the root. Try a newer parent and check its whole tree."""
    latest = asked in (main.name, main.name + "@latest")
    if main.deprecated or any(f.package != main.name for f in blocks):
        return "" if latest else main.name + "@latest"
    if any(not f.fixed_in for f in blocks):
        return ""
    floor = max((f.fixed_in for f in blocks), key=semver.order)
    return f"{main.name}@>={floor}" if semver.exact(floor) else ""
