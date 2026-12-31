"""The names, requests and version rules of each registry."""

from __future__ import annotations

import re
from enum import StrEnum

from . import semver, versions

_PIP = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)(\[[A-Za-z0-9,._ -]+\])?((?:\s*(?:[<>=!~]=|[<>])\s*[A-Za-z0-9.*+!_-]+\s*,?)*)$")
_PART = r"[a-zA-Z0-9~][a-zA-Z0-9._~-]*"
_NPM = re.compile(rf"((?:@{_PART}/)?{_PART})()(?:@(.+))?")


class Kind(StrEnum):
    PYTHON = "PyPI"
    JAVASCRIPT = "npm"

    def library(self, want: str) -> re.Match:
        """Three groups for both languages. Only Python has extras."""
        if self is PYTHON:
            parsed = _PIP.match(want.strip())
            if parsed:
                return parsed
            raise ValueError(f"{want.strip()!r} isn't a library name with an optional version")
        parsed = _NPM.fullmatch(want.strip())
        if (not parsed or len(parsed[1]) > 214 or parsed[1].lower() in ("node_modules", "favicon.ico")
                or not semver.valid(parsed[3] or "")):
            raise ValueError("Use an npm name with an optional version or range, such as @scope/name@^1.2")
        return parsed

    def key(self, name: str) -> str:
        return re.sub(r"[-_.]+", "-", name).lower() if self is PYTHON else name.lower()

    def order(self, version: str) -> tuple:
        return (versions if self is PYTHON else semver).order(version)

    def admits(self, spec: str, version: str) -> bool:
        return (versions if self is PYTHON else semver).admits(spec, version)

    def pin(self, name: str, version: str) -> str:
        return f"{name}=={version}" if self is PYTHON else f"{name}@{version}"

    def requirement(self, want: str, version: str, moved: bool) -> str:
        name, extra, spec = self.library(want).groups()
        if self is JAVASCRIPT:
            return f"{name}@^{version}"
        return f"{name}{extra or ''}>={version}" if not spec or moved else re.sub(r"\s+", "", want)

    def page(self, name: str, version: str = "") -> str:
        if self is JAVASCRIPT:
            return f"https://www.npmjs.com/package/{name}"
        return f"https://pypi.org/project/{name}/" + (f"{version}/" if version else "")

    def searches(self, name: str, vulnerable: bool) -> list[str]:
        if self is PYTHON:
            return [f"Replace {name} with", f"merged pull request: migrate from {name} to another Python library"]
        first = f"replace vulnerable {name} npm package with" if vulnerable else f"chore: replace deprecated {name} with"
        return [first, f"merged pull request: migrate from {name} to another npm library"]

    @property
    def languages(self) -> tuple[str, ...]:
        return ("Python",) if self is PYTHON else ("JavaScript", "TypeScript", "Vue", "Svelte")

    @property
    def own(self) -> str:
        return "Python's own" if self is PYTHON else "Node's own"


PYTHON, JAVASCRIPT = Kind.PYTHON, Kind.JAVASCRIPT
