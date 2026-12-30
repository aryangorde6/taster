"""Read the project a library would be added to, and add it when it passes."""

from __future__ import annotations

import hashlib
import io
import os
import re
import subprocess
import tarfile
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

# Never copied into the clean machine, even when tracked by git.
_SECRET = re.compile(r"(^|/)(\.env(\..+)?|\.netrc|id_[a-z0-9]+|credentials.*\.json|service-account.*\.json|.+\.(pem|key|p12))$")
_SECRET_OK = re.compile(r"(^|/)\.env\.(example|sample|template)$")
_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "dist", "build"}
MAX_PROJECT_BYTES = 200 * 1024 * 1024


class ProjectError(Exception):
    """The project can't be read or changed the way Taster needs."""


@dataclass(frozen=True)
class Project:
    root: Path
    install: str  # shell command, run on the clean machine from the project folder
    test: str
    manifest: str  # the file a new dependency is written to
    committed: str | None = None  # that file as last committed, used instead of the one on disk when set

    @classmethod
    def load(cls, root: Path, install: str | None = None, test: str | None = None) -> "Project":
        root = root.resolve()
        if not root.is_dir():
            raise ProjectError(f"{root} is not a folder")
        pyproject = root / "pyproject.toml"
        requirements = root / "requirements.txt"
        if pyproject.is_file():
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            if "dependencies" in data.get("project", {}):
                extras = data["project"].get("optional-dependencies", {})
                extra = next((e for e in ("test", "tests", "dev") if e in extras), None)
                target = f".[{extra}]" if extra else "."
                return cls(root, install or f"pip install -e '{target}'", test or "python -m pytest -q", "pyproject.toml")
        if requirements.is_file():
            return cls(root, install or "pip install -r requirements.txt", test or "python -m pytest -q", "requirements.txt")
        raise ProjectError("no [project] dependencies in pyproject.toml, and no requirements.txt")

    def as_committed(self) -> "Project":
        """The same project, with its list of libraries as last committed. Anything added since isn't trusted yet."""
        try:
            done = subprocess.run(["git", "-C", str(self.root), "show", f"HEAD:./{self.manifest}"], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return self
        return replace(self, committed=done.stdout.decode("utf-8")) if done.returncode == 0 else self

    def manifest_text(self) -> str:
        return self.committed if self.committed is not None else (self.root / self.manifest).read_text(encoding="utf-8")

    def _read(self, name: str) -> bytes:
        return self.manifest_text().encode() if name == self.manifest else (self.root / name).read_bytes()

    def files(self) -> list[str]:
        """Paths to copy: what git tracks, or every file when it isn't a git repo. Secrets are left out."""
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
        return sorted(n for n in names if not _SECRET.search(n) or _SECRET_OK.search(n))

    def shape(self) -> bytes:
        """Everything that decides what installing the project gives: the setup files, and which files exist."""
        parts = ["\n".join(self.files()).encode("utf-8", "surrogateescape")]
        for name in ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg", "uv.lock", "poetry.lock"):
            parts.append(self._read(name) if (self.root / name).is_file() else b"")
        return hashlib.sha256(b"\0".join(hashlib.sha256(p).digest() for p in parts)).digest()

    def tar(self) -> bytes:
        buffer = io.BytesIO()
        total = 0
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for name in self.files():
                path = self.root / name
                if path.is_symlink() or not path.is_file():
                    continue
                total += path.stat().st_size
                if total > MAX_PROJECT_BYTES:
                    raise ProjectError("the project is larger than 200 MB")
                data = self._read(name)
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o755 if os.access(path, os.X_OK) else 0o644
                archive.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

    def add_dependency(self, requirement: str) -> str:
        """Write one requirement into the manifest and return the new text's path. Changes nothing else."""
        path = self.root / self.manifest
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
        expected = before["project"]["dependencies"] + [requirement]
        if after["project"]["dependencies"] != expected:
            raise ProjectError("couldn't add the requirement to pyproject.toml without changing something else")
        before["project"]["dependencies"] = after["project"]["dependencies"] = []
        if before != after:
            raise ProjectError("adding the requirement would have changed other settings")
        path.write_text(new, encoding="utf-8")
        return self.manifest


def _insert_dependency(text: str, requirement: str) -> str:
    section = re.search(r"(?m)^\[project\][ \t]*(#.*)?$", text)
    if not section:
        raise ProjectError("no [project] section in pyproject.toml")
    start = re.compile(r"(?m)^dependencies[ \t]*=[ \t]*\[").search(text, section.end())
    if not start:
        raise ProjectError("dependencies isn't a plain list in pyproject.toml")
    end, last, comma = _scan_list(text, start.end())
    body = text[start.end():end]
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
