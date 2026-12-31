"""The clean machine: a throwaway container that has nothing but the project's own files.

Rules this file keeps:
- Nothing from this computer is mounted. Files go in as a tar stream, results come out as text.
- Python packages come as wheels only. npm may run new install scripts only offline.
- From the moment a new package is installed, the machine has no network.
- Every container and the volume are removed at the end, also after an error.
- Only the project's own installed libraries are kept for a day, to save time. They are copied out of
  that store before a new library arrives, and nothing that ran a new library can write to it.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from .kinds import PYTHON, Kind
from .project import Project

IMAGE = "python:3.12"
USER = "1000:1000"
_PIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*==[A-Za-z0-9][A-Za-z0-9.!+_-]*$")
_OUTPUT_LIMIT = 20_000
KEEP_SECONDS = 24 * 3600
STORE = "taster-kept"
# Decoy keys. They open nothing. A package that reads one while being imported is after real ones.
DECOYS = (".aws/credentials", ".ssh/id_rsa", ".netrc", ".config/gh/hosts.yml", ".git-credentials", ".pypirc")


class TrialError(Exception):
    """The clean machine itself failed, so nothing can be said about the library."""


@dataclass(frozen=True)
class Step:
    ok: bool
    seconds: float
    output: str
    timed_out: bool = False
    note: str = ""

    @property
    def failed(self) -> frozenset[str]:
        """The names of the tests that failed, as pytest lists them at the end."""
        summary = self.output.rpartition("short test summary info")[2]
        # A name may have spaces in it: test_city[New York]. What went wrong comes after " - ".
        return frozenset(re.findall(r"(?m)^(?:FAILED|ERROR) (\S.*?(?:\[.*?\])?)(?= - |$)", summary))

    @property
    def passed(self) -> int | None:
        found = re.findall(r"(\d+) passed", self.output)
        return int(found[-1]) if found else None

    def tail(self, lines: int = 12) -> str:
        return "\n".join(self.output.strip().splitlines()[-lines:])


@dataclass(frozen=True)
class Package:
    name: str
    version: str
    replaces: str = ""  # the version the project had before, if any
    links: tuple[str, ...] = ()  # the web addresses its own metadata gives
    description: str = field(default="", repr=False, compare=False)  # the text of its page on PyPI, as pip gets it
    yanked: bool = False  # its makers took this release back
    kind: Kind = PYTHON
    deprecated: str = ""
    has_install_script: bool = False
    command_only: bool = False

    @property
    def pin(self) -> str:
        return self.kind.pin(self.name, self.version)


@dataclass
class Probe:
    modules: list[str] = field(default_factory=list)
    seen: list[dict] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)

    as_dict = asdict


class CleanMachine:
    """One volume and a series of short-lived containers on it. Use it as a context manager."""

    kind = PYTHON
    environment = ()
    cache_files = ("venv",)
    prepare = "python -m venv /work/venv && . /work/venv/bin/activate"

    def __init__(self, image: str = IMAGE, memory: str = "1500m"):
        self.image, self.memory = image, memory
        self.id = f"taster-{uuid.uuid4().hex[:10]}"
        self._count = 0
        self._shape = b""

    def __enter__(self) -> "CleanMachine":
        self._docker(["volume", "create", "--label", "taster=1", self.id])
        try:
            self._run("mkdir -p /work/project /work/home /work/wheels && chown -R 1000:1000 /work", root=True)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        for args in (["rm", "-f", *self._names()], ["volume", "rm", "-f", self.id]):
            subprocess.run(["docker", *args], capture_output=True, timeout=60)

    # -- the steps, in order ----------------------------------------------------------------

    def load(self, project: Project) -> None:
        step = self._run("tar -xf - -C /work/project", stdin=project.tar())
        if not step.ok:
            raise TrialError(f"couldn't copy the project in: {step.tail(3)}")
        self._shape = project.shape()

    def install_project(self, command: str, timeout: int = 420) -> Step:
        """Install the project and its own libraries, or reuse today's copy when nothing about them changed."""
        store = STORE + "-" + hashlib.sha256(b"\0".join([b"2", self._shape, command.encode(), self.image.encode()])).hexdigest()[:20]
        with _one_at_a_time():
            self._forget_old_stores()
            if self._volume_exists(store):
                restore = " && ".join(f"cp -a /kept/files/{path} /work/{path}" for path in self.cache_files)
                step = self._run(restore, mount=f"{store}:/kept:ro")
                if step.ok:
                    return replace(step, note="kept from an earlier run today")
            step = self._run(f"{self.prepare} && {command}", network=True, timeout=timeout)
            if step.ok and self._shape:
                self._docker(["volume", "create", "--label", "taster=1", "--label", f"{STORE}=1", "--label", f"made={int(time.time())}", store])
                save = f"cd /work && mkdir /kept/new && cp -a --parents {' '.join(self.cache_files)} /kept/new && mv /kept/new /kept/files"
                kept = self._run(save, mount=f"{store}:/kept", root=True)
                if not kept.ok:
                    subprocess.run(["docker", "volume", "rm", "-f", store], capture_output=True, timeout=60)
            return step

    def test(self, command: str, timeout: int = 420) -> Step:
        return self._run(f". /work/venv/bin/activate && {command}", timeout=timeout)

    def resolve(self, *requirements: str) -> tuple[list[Package], Step]:
        """What pip would add or change. Reads package metadata only; installs nothing."""
        step = self._run(
            ". /work/venv/bin/activate && pip list --format json --disable-pip-version-check && echo TASTER-SPLIT && "
            "pip install --dry-run --quiet --disable-pip-version-check --only-binary :all: --report - "
            f"-- {' '.join(shlex.quote(r) for r in requirements)}",
            network=True, timeout=180, limit=20_000_000,
        )
        if not step.ok:
            return [], replace(step, output=step.output.rpartition("TASTER-SPLIT")[2])  # pip's own words, without our list
        before, _, report = step.output.partition("TASTER-SPLIT")
        have = {key(p["name"]): p["version"] for p in _first_json(before)}
        found = []
        for item in _first_json(report)["install"]:
            meta = item["metadata"]
            links = [u.split(",", 1)[-1].strip() for u in meta.get("project_url", [])] + [meta.get("home_page") or ""]
            links = tuple(u for u in links if u.startswith(("https://", "http://")))
            found.append(Package(meta["name"], meta["version"], have.get(key(meta["name"]), ""), links, (meta.get("description") or "")[:60_000],
                                 bool(item.get("is_yanked"))))
        return found, step

    def on_pypi(self, name: str) -> bool | None:
        """Whether PyPI lists this name at all. None when PyPI didn't say."""
        step = self._run(
            "python -I -c 'import sys, urllib.request, urllib.error\ntry:\n urllib.request.urlopen(sys.argv[1], timeout=20); print(200)\n"
            f"except urllib.error.HTTPError as e: print(e.code)' {shlex.quote(f'https://pypi.org/simple/{key(name)}/')}", network=True, timeout=40)
        return {"200": True, "404": False}.get(step.output.strip()[-3:])

    def install(self, packages: list[Package]) -> Step:
        """Fetch the exact wheels with the network on, then install them with it off."""
        pins = [p.pin for p in packages]
        bad = [p for p in pins if not _PIN.match(p)]
        if bad:
            raise TrialError(f"unexpected package name or version: {bad[0]!r}")
        joined = " ".join(shlex.quote(p) for p in pins)
        fetch = self._run(
            f"pip download --quiet --disable-pip-version-check --no-deps --only-binary :all: -d /work/wheels {joined}",
            network=True, timeout=300,
        )
        if not fetch.ok:  # pip found these a moment ago, so this is about the connection and not about the library
            raise TrialError(f"the packages couldn't be fetched, so nothing is known about this library: {fetch.tail(3) or 'no answer in time'}")
        step = self._run(
            ". /work/venv/bin/activate && pip install --quiet --disable-pip-version-check --no-index "
            f"--find-links /work/wheels --no-deps {joined}", timeout=180,
        )
        if step.timed_out:
            raise TrialError("installing it took too long, so nothing is known about this library")
        return step

    def probe(self, names: list[str]) -> Probe:
        script = (Path(__file__).parent / "probe.py").read_bytes()
        step = self._run(
            f"{decoys()} && cat > /tmp/probe.py && SITE=$(ls -d /work/venv/lib/python3*/site-packages) && "
            f"python -I -S /tmp/probe.py $SITE /work/home {' '.join(shlex.quote(n) for n in names)}",
            stdin=script, timeout=180,
        )
        found = re.findall(r"(?m)^TASTER (\{.*\})$", step.output)
        if not found:
            raise TrialError("importing the library ended the check early: " + (step.tail(4) or "no output"))
        return Probe(**json.loads(found[-1]))

    # -- plumbing -----------------------------------------------------------------------------

    def _run(self, script: str, *, network: bool = False, root: bool = False, stdin: bytes | None = None,
             timeout: int = 120, limit: int = _OUTPUT_LIMIT, mount: str = "") -> Step:
        self._count += 1
        name = f"{self.id}-{self._count}"
        args = [
            "run", "--rm", "--init", "--pull", "never", "--name", name, "--label", "taster=1",
            "--network", "bridge" if network else "none",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only", "--tmpfs", "/tmp:size=256m",
            "--memory", self.memory, "--memory-swap", self.memory, "--pids-limit", "256", "--cpus", "2",
            "--volume", f"{self.id}:/work", "--workdir", "/work/project" if self._count > 1 else "/",
            "--env", "HOME=/work/home", "--env", "PIP_NO_CACHE_DIR=1", "--env", "PYTHONDONTWRITEBYTECODE=1",
        ]
        args += [part for setting in self.environment for part in ("--env", setting)]
        args += ["--cap-add", "CHOWN", "--cap-add", "FOWNER", "--cap-add", "DAC_OVERRIDE"] if root else ["--user", USER]
        args += ["--volume", mount] if mount else []
        args += ["-i"] if stdin is not None else []
        started = time.monotonic()
        try:
            done = subprocess.run(
                ["docker", *args, self.image, "sh", "-c", script], input=stdin if stdin is not None else None,
                stdin=subprocess.DEVNULL if stdin is None else None,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
            )
        except subprocess.TimeoutExpired as error:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)
            text = (error.stdout or b"").decode("utf-8", "replace")
            return Step(False, time.monotonic() - started, text[-limit:], timed_out=True)
        except OSError as error:
            raise TrialError(f"Docker isn't available: {error}") from error
        text = done.stdout.decode("utf-8", "replace")
        if done.returncode == 125 and "no such image" in text.lower() or "unable to find image" in text.lower():
            raise TrialError(f"the clean machine's image isn't here yet. Get it once with: docker pull {self.image}")
        if done.returncode == 125:  # Docker's own failure, not the command's
            raise TrialError(f"Docker couldn't start the clean machine: {text.strip()[-300:]}")
        if done.returncode in (137, 143):  # killed from outside or out of memory: that says nothing about the library
            raise TrialError("the clean machine was stopped before it finished, so nothing is known about this library. "
                             "Is the computer short of memory? Try again")
        return Step(done.returncode == 0, time.monotonic() - started, text[-limit:])

    def _docker(self, args: list[str]) -> None:
        try:
            subprocess.run(["docker", *args], capture_output=True, check=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as error:
            raise TrialError(f"Docker isn't available: {error}") from error

    def _volume_exists(self, name: str) -> bool:
        return subprocess.run(["docker", "volume", "inspect", name], capture_output=True, timeout=60).returncode == 0

    def _forget_old_stores(self) -> None:
        listed = subprocess.run(
            ["docker", "volume", "ls", "--filter", f"label={STORE}=1", "--filter", "label=taster=1", "--format", '{{.Name}} {{.Label "made"}}'],
            capture_output=True, text=True, timeout=60,
        ).stdout
        for line in listed.splitlines():
            name, _, made = line.partition(" ")
            if not made.isdigit() or time.time() - int(made) > KEEP_SECONDS:
                subprocess.run(["docker", "volume", "rm", name], capture_output=True, timeout=60)

    def _names(self) -> list[str]:
        return [f"{self.id}-{n}" for n in range(1, self._count + 1)]


@contextmanager
def _one_at_a_time():
    """Two runs at once must not fill the same store together."""
    folder = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "taster"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


key = PYTHON.key


def decoys() -> str:
    return " && ".join(
        f"mkdir -p {shlex.quote(str(Path('/work/home', d).parent))} && echo decoy-not-a-real-key > /work/home/{d}" for d in DECOYS
    )


def _first_json(text: str):
    """The first JSON value in mixed output (pip may print a warning before it)."""
    for match in re.finditer(r"[\[{]", text):
        try:
            return json.JSONDecoder().raw_decode(text[match.start():])[0]
        except ValueError:
            continue
    raise TrialError("pip gave no readable report")
