"""Read the project a library would be added to, and add it when it passes."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import tarfile
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

from .kinds import JAVASCRIPT, PYTHON, Kind

# Never copied into the clean machine, even when tracked by git.
_SECRET = re.compile(r"(^|/)(\.env(\..+)?|\.netrc|id_[a-z0-9]+|credentials.*\.json|service-account.*\.json|.+\.(pem|key|p12))$")
_SECRET_OK = re.compile(r"(^|/)\.env\.(example|sample|template)$")
_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "dist", "build"}
_PYTEST = re.compile(r"(?mi)^\s*pytest\b(?!-)[^;\n]*$")  # one with a marker (; python_version < "3.10") may not go in, so it doesn't count
_FOR_TESTS = ("test", "tests", "testing", "dev")  # where projects list what their tests need
_FOR_TESTS_FILES = ("requirements-dev.txt", "requirements-test.txt")
# Files that decide what installing the project gives.
_SETUP = re.compile(r"(^|/)(pyproject\.toml|setup\.py|setup\.cfg|Pipfile|[\w.-]*\.lock|[\w.-]*(requirements|constraints)[\w.-]*\.(txt|in)|requirements/[^/]+)$")
MAX_PROJECT_BYTES = 200 * 1024 * 1024
_TOO_LARGE = "the project is larger than 200 MB"
_LOCKS = {"pnpm-lock.yaml": "pnpm", "yarn.lock": "yarn", "bun.lock": "bun", "bun.lockb": "bun"}
NPM_LOCKS = ("npm-shrinkwrap.json", "package-lock.json")


class ProjectError(Exception):
    """The project can't be read or changed the way Taster needs."""


@dataclass(frozen=True)
class Project:
    root: Path
    install: str  # shell command, run on the clean machine from the project folder
    test: str
    manifest: str  # the file a new dependency is written to
    snapshot: tuple[tuple[str, bytes, int], ...] | None = None  # (path, content, mode) of the last commit, used instead of the disk
    by_hand: str | None = None  # the install command, when a person gave one
    kind: Kind = PYTHON
    lock: str = ""
    manager: str = ""
    test_by_hand: str | None = None

    @classmethod
    def load(cls, root: Path, install: str | None = None, test: str | None = None, kind: Kind | None = None) -> "Project":
        root = root.resolve()
        if not root.is_dir():
            raise ProjectError(f"{root} is not a folder")
        python = ("pyproject.toml", "requirements.txt")
        js = (root / "package.json").is_file()
        if kind is None and js and any((root / name).is_file() for name in python):
            raise ProjectError("both Python and JavaScript files are here. Choose --js or --python")
        if kind is JAVASCRIPT or js and kind is None:
            if not js:
                raise ProjectError("no package.json here")
            names = {f for f in (*NPM_LOCKS, *_LOCKS) if (root / f).is_file()}
            return cls._npm(root, (root / "package.json").read_bytes(), names, install, test)
        read = {f: (root / f).read_text(encoding="utf-8", errors="replace") for f in (*python, *_FOR_TESTS_FILES) if (root / f).is_file()}
        command, manifest = _how_to_install(read)
        return cls(root, install or command, test or "python -m pytest -q", manifest, by_hand=install)

    @classmethod
    def _npm(cls, root: Path, text: bytes, names: set[str], install: str | None, test: str | None) -> "Project":
        data = package_json(text)
        script = data.get("scripts", {}).get("test")
        has_tests = isinstance(script, str) and script.strip() and "no test specified" not in script.lower()
        lock = next((f for f in NPM_LOCKS if f in names), "")
        manager = "npm" if lock else next((v for k, v in _LOCKS.items() if k in names), "npm")
        return cls(root, install or ("npm ci" if lock else "npm install"), test or ("npm test" if has_tests else ""),
                   "package.json", by_hand=install, kind=JAVASCRIPT, lock=lock, manager=manager, test_by_hand=test)

    def as_committed(self) -> "Project":
        """The project as last committed. What an agent wrote since may already need the library being judged."""
        try:
            done = subprocess.run(["git", "-C", str(self.root), "archive", "--format=tar", "HEAD", "."], capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return self
        if done.returncode:
            return self
        with tarfile.open(fileobj=io.BytesIO(done.stdout)) as archive:
            files = tuple(
                (m.name.removeprefix("./"), archive.extractfile(m).read(), 0o755 if m.mode & 0o100 else 0o644)
                for m in archive.getmembers() if m.isfile() and _may_travel(m.name)
            )
        if self.kind is JAVASCRIPT:
            data = {name: text for name, text, _ in files}
            if self.manifest not in data:
                raise ProjectError("the last commit has no package.json to try this in")
            project = self._npm(self.root, data[self.manifest], set(data), self.by_hand, self.test_by_hand)
            return replace(project, snapshot=files)
        try:  # how to install it comes from the commit too, not from what was changed since
            command, manifest = _how_to_install({name: data.decode("utf-8", "replace") for name, data, _ in files if "/" not in name})
        except ProjectError:
            return self
        return replace(self, snapshot=files, install=self.by_hand or command) if manifest == self.manifest else self

    def committed_text(self, name: str) -> str | None:
        """What a file said in the last commit: "" when it wasn't there, None when there is no commit at all."""
        if self.snapshot is not None:
            return next((data.decode("utf-8", "replace") for known, data, _ in self.snapshot if known == name), "")
        try:
            show = lambda *what: subprocess.run(["git", "-C", str(self.root), *what], capture_output=True, timeout=30)  # noqa: E731
            if show("rev-parse", "--verify", "--quiet", "HEAD").returncode:
                return None
            done = show("show", f"HEAD:./{name}")
        except (OSError, subprocess.SubprocessError):
            return None
        return "" if done.returncode else done.stdout.decode("utf-8", "replace")

    def manifest_text(self) -> str:
        return self._contents()[self.manifest][0].decode("utf-8") if self.snapshot else (self.root / self.manifest).read_text(encoding="utf-8")

    def _contents(self) -> dict[str, tuple[bytes, int]]:
        if self.snapshot is not None:
            return {name: (data, mode) for name, data, mode in self.snapshot}
        paths = [(name, self.root / name) for name in self.files()]
        paths = [(name, path) for name, path in paths if not path.is_symlink() and path.is_file()]
        if sum(path.stat().st_size for _, path in paths) > MAX_PROJECT_BYTES:  # before anything is read
            raise ProjectError(_TOO_LARGE)
        return {name: (path.read_bytes(), 0o755 if os.access(path, os.X_OK) else 0o644) for name, path in paths}

    def files(self) -> list[str]:
        """Paths to copy: what git tracks, or every file when it isn't a git repo. Secrets are left out."""
        if self.snapshot is not None:
            return sorted(name for name, _, _ in self.snapshot)
        try:
            out = subprocess.run(
                ["git", "-C", str(self.root), "ls-files", "-z"], capture_output=True, check=True, timeout=30
            ).stdout
            names = [n for n in out.decode("utf-8", "surrogateescape").split("\0") if n]
        except (subprocess.SubprocessError, OSError):
            names = []
        if not names:
            for folder, dirs, files in os.walk(self.root):
                dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
                names += [str((Path(folder) / f).relative_to(self.root)) for f in files]
        return sorted(n for n in names if _may_travel(n))

    def shape(self) -> bytes:
        """Everything that decides what installing the project gives: the setup files, and which files exist."""
        contents = self._contents()
        parts = ["\n".join(sorted(contents)).encode("utf-8", "surrogateescape")]
        parts += [contents[name][0] for name in sorted(contents)
                  if _SETUP.search(name) or Path(name).name in ("package.json", *NPM_LOCKS, *_LOCKS)]
        return hashlib.sha256(b"\0".join(hashlib.sha256(p).digest() for p in parts)).digest()

    def tar(self) -> bytes:
        contents = self._contents()
        if sum(len(data) for data, _ in contents.values()) > MAX_PROJECT_BYTES:
            raise ProjectError(_TOO_LARGE)
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for name, (data, mode) in contents.items():
                info = tarfile.TarInfo(name)
                info.size, info.mode = len(data), mode
                archive.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

    def add_dependency(self, requirement: str) -> str:
        """Write one requirement into the manifest and return the new text's path. Changes nothing else."""
        path = self.root / self.manifest
        if self.kind is JAVASCRIPT:
            text = path.read_bytes().decode("utf-8")
            path.write_bytes(npm_dependency(text, requirement).encode())
            return self.manifest
        text = path.read_text(encoding="utf-8")
        if self.manifest == "requirements.txt":
            path.write_text(text + ("" if text.endswith("\n") or not text else "\n") + requirement + "\n", encoding="utf-8")
            return self.manifest
        before = tomllib.loads(text)
        new = _insert_dependency(text, requirement)
        try:
            after = tomllib.loads(new)
        except tomllib.TOMLDecodeError as error:
            raise ProjectError("couldn't add the requirement to pyproject.toml cleanly") from error
        expected = before["project"].get("dependencies", []) + [requirement]
        if after["project"]["dependencies"] != expected:
            raise ProjectError("couldn't add the requirement to pyproject.toml without changing something else")
        before["project"]["dependencies"] = after["project"]["dependencies"] = []
        if before != after:
            raise ProjectError("adding the requirement would have changed other settings")
        path.write_text(new, encoding="utf-8")
        return self.manifest


def package_json(text: str | bytes) -> dict:
    try:
        data = json.loads(text)
    except ValueError as error:
        raise ProjectError("package.json isn't valid JSON") from error
    if not isinstance(data, dict) or any(not isinstance(data.get(k, {}), dict) for k in ("scripts", "dependencies")):
        raise ProjectError("package.json needs an object with named scripts and dependencies")
    return data


def npm_dependency(text: str, requirement: str) -> str:
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    data = package_json(text.removeprefix(bom))
    name, _, spec = JAVASCRIPT.library(requirement).groups()
    deps = data.setdefault("dependencies", {})
    deps[name] = spec
    # npm compares names in English, with punctuation before digits and letters.
    punctuation = str.maketrans({c: chr(i) for i, c in enumerate("_-./@~")})
    data["dependencies"] = dict(sorted(deps.items(), key=lambda pair: pair[0].lower().translate(punctuation)))
    return npm_manifest(text, data)


def npm_manifest(text: str, data: dict) -> str:
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    pad = re.search(r'\n([ \t]*)"', text)
    indent = pad[1] if pad else "  " if "\n" in text.rstrip() else None
    newline = "\r\n" if "\r\n" in text else "\n"
    body = json.dumps(data, ensure_ascii=False, indent=indent)
    return bom + body.replace("\n", newline) + (newline if text.endswith("\n") else "")


def _how_to_install(read: dict[str, str]) -> tuple[str, str]:
    """The install command, and the file that lists the project's libraries, from the texts of its setup files."""
    data = {}
    if "pyproject.toml" in read:
        try:
            data = tomllib.loads(read["pyproject.toml"])
        except tomllib.TOMLDecodeError as error:
            raise ProjectError(f"pyproject.toml can't be read: {error}") from error
    project = data.get("project", {})
    # A project without any library may leave the list out. With a requirements.txt next to it, the libraries are there.
    listed = "dependencies" in project or project and "dependencies" not in project.get("dynamic", []) and "requirements.txt" not in read
    if listed:
        return _install_command(data, {f: read[f] for f in _FOR_TESTS_FILES if f in read}), "pyproject.toml"
    if "requirements.txt" in read:
        files = [f for f in ("requirements.txt", *_FOR_TESTS_FILES) if f in read]
        named = "\n".join(read[f] for f in files)
        return "pip install" + "".join(f" -r {f}" for f in files) + ("" if _PYTEST.search(named) else " pytest"), "requirements.txt"
    if "dependencies" in data.get("tool", {}).get("poetry", {}):
        raise ProjectError("this project lists its libraries the older Poetry way ([tool.poetry.dependencies]), which Taster can't read. "
                           "It reads [project] in pyproject.toml, and requirements.txt")
    raise ProjectError("no [project] dependencies in pyproject.toml, and no requirements.txt")


def _install_command(data: dict, files: dict[str, str]) -> str:
    """How to install a project with what its tests need, from its pyproject.toml and the requirements files next to it."""
    project, groups = data["project"], {_plain(name): group for name, group in data.get("dependency-groups", {}).items()}
    extras = project.get("optional-dependencies", {})
    extra = next((e for e in _FOR_TESTS if e in extras), None)
    wants = list(project.get("dependencies", [])) + extras.get(extra, [])
    # Without a build system the project is only a folder of code: its libraries go in, and it runs from where it is.
    parts = ["-e", f".[{extra}]" if extra else "."] if "build-system" in data else wants
    group = _group(groups, next((g for g in _FOR_TESTS if g in groups), ""))
    parts += group + [part for file in files for part in ("-r", file)]
    if not any(_PYTEST.search(w) for w in [*wants, *group, *files.values()]):
        parts.append("pytest")
    return "pip install " + " ".join(shlex.quote(p) for p in parts)


def _plain(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _group(groups: dict, name: str, seen: tuple[str, ...] = ()) -> list[str]:
    """One [dependency-groups] list, with the groups it includes."""
    found = []
    for item in groups.get(name, []) if name not in seen else []:
        if isinstance(item, str):
            found.append(item)
        elif "include-group" in item:
            found += _group(groups, _plain(item["include-group"]), (*seen, name))
    return found


def _may_travel(name: str) -> bool:
    if set(Path(name).parts) & {"node_modules", ".npmrc"}:
        return False
    return not _SECRET.search(name) or bool(_SECRET_OK.search(name))


def _insert_dependency(text: str, requirement: str) -> str:
    section = re.search(r"(?m)^[ \t]*\[project\][ \t]*(#.*)?$", text)
    if not section:
        raise ProjectError("no [project] section in pyproject.toml")
    if "dependencies" not in tomllib.loads(text)["project"]:
        return f'{text[:section.end()]}\ndependencies = ["{requirement}"]{text[section.end():]}'
    start = re.compile(r"(?m)^[ \t]*dependencies[ \t]*=[ \t]*\[").search(text, section.end())
    if not start:
        raise ProjectError("dependencies isn't a plain list in pyproject.toml")
    end, last, comma = _scan_list(text, start.end())
    body = text[start.end():end]
    if last is None and body.strip():  # only a comment so far
        return f'{text[:end].rstrip()}\n    "{requirement}",\n{text[end:]}'
    if last is None:  # an empty list
        return f'{text[:start.end()]}"{requirement}"{text[end:]}'
    text = text if comma else text[:last] + "," + text[last:]
    end += 0 if comma else 1
    if "\n" not in body:
        return f'{text[:end].rstrip().rstrip(",")}, "{requirement}"{text[end:]}'
    pad = re.search(r"\n([ \t]*)[\"']", body)
    head = text[:end].rstrip()
    return f'{head}\n{pad.group(1) if pad else "    "}"{requirement}",\n{text[end:]}'


def _scan_list(text: str, i: int) -> tuple[int, int | None, bool]:
    """Where the list closes, where its last string ends, and whether a comma follows that string."""
    quote, last, comma = "", None, False
    while i < len(text):
        c = text[i]
        if quote:
            if c == quote:
                quote, last, comma = "", i + 1, False
        elif c in "\"'":
            quote = c
        elif c == ",":
            comma = True
        elif c == "#":
            i = text.find("\n", i)
            if i < 0:
                break
        elif c == "]":
            return i, last, comma
        i += 1
    raise ProjectError("the dependencies list in pyproject.toml never closes")
