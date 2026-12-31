"""What a JavaScript install command or a package.json asks for. The guard decides; this only reads."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .kinds import JAVASCRIPT

MANAGERS = {"npm", "pnpm", "yarn", "bun"}
_INSTALL = {"install", "i", "in", "ins", "inst", "insta", "instal", "isnt", "isnta", "isntal", "isntall", "add", "a", "install-test", "it"}
_AS_LISTED = {"ci", "clean-install", "ic", "install-clean", "isntall-clean", "install-ci-test", "cit", "sit"}  # npm ci and its other names
# A first, quick look. A bare `yarn` installs too.
ADDS = re.compile(rf"\b(npm|pnpm|yarn|bun)\b[^\n;&|]*\b({'|'.join(sorted(_INSTALL | _AS_LISTED, key=len, reverse=True))})\b|\byarn\b")
IN_CODE = re.compile(r"""\b(exec|execSync|spawn|spawnSync|execFile|execFileSync|system|run|call|Popen)\(\s*\[?\s*f?['"`](npm|pnpm|yarn|bun)\b[^)]*\b(install|i|add)\b""")
WRITES = re.compile(r"\bnpm\s+pkg\s+set\b|(>|\btee\b|\bsed\b[^\n;|]*-i|\b(cp|mv|curl|wget|jq)\b|writeFile|write_text|\.write\()[^\n;&]*package\.json|package\.json[^\n;&]*(writeFile|write_text)")
_FOLDER = {"--prefix", "-C", "--dir", "--cwd"}
_VALUED = _FOLDER | {
    "--workspace", "--filter", "-F", "--tag", "--omit", "--include", "--cache", "--loglevel", "--save-prefix", "--before", "--network-timeout",
    "--install-strategy", "--audit-level", "--scope", "--store-dir", "--lockfile-dir", "--virtual-store-dir", "--modules-folder", "--cache-folder",
    "--mutex", "--backend", "--reporter", "--network-concurrency", "--child-concurrency", "--node-linker", "--otp", "--cpu", "--os", "--libc",
}
_ELSEWHERE = {"--registry", "--userconfig", "--globalconfig", "--config", "-c", "--use-yarnrc", "--proxy", "--https-proxy"}
_LISTS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
_OWN = ("workspace:", "file:", "link:", "portal:")  # folders of the project itself


@dataclass
class Asks:
    names: list[str] = field(default_factory=list)
    as_listed: bool = False  # installs what package.json names
    folder: str = ""


def command(program: str, rest: list[str], unclear: type[Exception]) -> Asks | None:
    """What this call adds, or None when it installs nothing."""
    words, folder, i = [], "", 0
    valued = _VALUED | ({"-w"} if program == "npm" else set())
    while i < len(rest):
        name, has, value = rest[i].partition("=")
        if not rest[i].startswith("-"):
            words.append(rest[i])
        elif name in _ELSEWHERE:
            elsewhere = name
            words.append("--elsewhere")
        elif name in valued and not has:
            i += 1
            value = rest[i] if i < len(rest) else ""
        if name in _FOLDER:
            folder = value
        i += 1
    if words[:1] == ["global"]:
        words = words[1:]
    if words[:1] == ["workspace"] and program == "yarn":  # yarn workspace shop add x
        words = words[2:]
    verb, names = (words[0], words[1:]) if words else ("install" if program == "yarn" else "", [])
    if verb not in _INSTALL | _AS_LISTED or "--dry-run" in rest or {"--help", "-h", "--version", "-v"} & set(rest):
        return None
    if "--elsewhere" in names:
        raise unclear(f"{elsewhere} can bring it from somewhere other than npm")
    found = Asks(folder=folder)
    if verb in _AS_LISTED or program == "yarn" and verb == "install":
        names = []
    for name in names:
        if re.match(r"\.{0,2}/|\.{1,2}$|~/", name) and not name.endswith((".tgz", ".tar.gz", ".tar")):
            found.as_listed = True  # the project itself, or a folder in it
            continue
        try:
            JAVASCRIPT.library(name)
        except ValueError:
            raise unclear(f"{name!r} isn't a plain library name from npm") from None
        found.names.append(name)
    found.as_listed = found.as_listed or not names
    return found


def name(line: str) -> str:
    """'@scope/lib@^1' -> '@scope/lib'. The first @ after the start, because what follows may hold more of them."""
    return line[:1] + line[1:].partition("@")[0]


def members(root: Path) -> list[Path]:
    """The package.json files of a monorepo's own folders. One install at the top installs what all of them name."""
    patterns: list = []
    try:
        listed = json.loads((root / "package.json").read_text(encoding="utf-8")).get("workspaces", [])
        patterns = listed.get("packages", []) if isinstance(listed, dict) else listed
    except (OSError, ValueError, AttributeError):
        pass
    if (root / "pnpm-workspace.yaml").is_file():
        text = (root / "pnpm-workspace.yaml").read_text(encoding="utf-8", errors="replace")
        patterns = [*patterns, *re.findall(r"(?m)^\s*-\s*['\"]?([^'\"#\s]+)", text)]
    plain = [p.removeprefix("./").strip("/") for p in patterns if isinstance(p, str) and p[:1] not in ("!", "/") and ".." not in p]
    found = {path for p in plain if p for path in root.glob(f"{p}/package.json") if "node_modules" not in path.parts}
    return sorted(found)[:200]


def own_names(files: list[Path]) -> set[str]:
    """What a monorepo's own folders call themselves. npm takes those from the folder, not from the registry."""
    names = set()
    for file in files:
        try:
            names.add(str(json.loads(file.read_text(encoding="utf-8")).get("name", "")).lower())
        except (OSError, ValueError, AttributeError):
            continue
    return names


def lines(text: str) -> list[str]:
    """Every library a package.json asks for, as name@version. An unreadable file names none: npm can't install from it either."""
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return []
    tables = [data.get(name) for name in _LISTS] if isinstance(data, dict) else []
    return list(dict.fromkeys(f"{name}@{spec}" for table in tables if isinstance(table, dict) for name, spec in table.items()
                              if isinstance(spec, str) and not spec.startswith(_OWN)))
