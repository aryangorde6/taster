"""What a JavaScript install command or a package.json asks for. The guard decides; this only reads."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .kinds import JAVASCRIPT

MANAGERS = {"npm", "pnpm", "yarn", "bun"}
RUNNERS = {"npx", "corepack", "bunx"}
_INSTALL = {"install", "i", "in", "ins", "inst", "insta", "instal", "isnt", "isnta", "isntal", "isntall", "add", "a", "install-test", "it"}
_AS_LISTED = {"ci", "clean-install", "ic", "install-clean", "isntall-clean", "install-ci-test", "cit", "sit"}  # npm ci and its other names
# A first, quick look. A bare `yarn` installs too.
ADDS = re.compile(rf"\b(npm|pnpm|yarn|bun)\b[^\n;&|]*\b({'|'.join(sorted(_INSTALL | _AS_LISTED, key=len, reverse=True))})\b|\byarn\b")
IN_CODE = re.compile(r"""\b(exec|execSync|spawn|spawnSync|execFile|execFileSync|system|run|call|Popen)\(\s*\[?\s*f?['"`](npm|pnpm|yarn|bun)\b[^)]*\b(install|i|add)\b""")
WRITES = re.compile(r"\bnpm\s+pkg\s+set\b[^\n;&|]*\b(?:dependencies|devDependencies|optionalDependencies|peerDependencies)\b"
                    r"|(>|\btee\b|\bsed\b[^\n;|]*-i|\b(cp|mv|curl|wget)\b|writeFile|write_text|\.write\()[^\n;&]*package\.json"
                    r"|package\.json[^\n;&]*(writeFile|write_text)")
_FOLDER = {"--prefix", "-C", "--dir", "--cwd"}
_VALUED = _FOLDER | {
    "--workspace", "--filter", "-F", "--tag", "--omit", "--include", "--cache", "--loglevel", "--save-prefix", "--before", "--network-timeout",
    "--install-strategy", "--audit-level", "--scope", "--store-dir", "--lockfile-dir", "--virtual-store-dir", "--modules-folder", "--cache-folder",
    "--mutex", "--backend", "--reporter", "--network-concurrency", "--child-concurrency", "--node-linker", "--otp", "--cpu", "--os", "--libc",
    "--mode", "--concurrent-scripts",
}
_ELSEWHERE = {"--registry", "--userconfig", "--globalconfig", "--config", "-c", "--use-yarnrc", "--proxy", "--https-proxy"}
_LISTS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
_PUBLIC = "https://registry.npmjs.org"


@dataclass
class Asks:
    names: list[str] = field(default_factory=list)
    as_listed: bool = False  # installs what package.json names
    folder: str = ""


def _source(option: str) -> bool:
    return option in _ELSEWHERE or option.startswith("--@") and option.endswith(":registry")


def _runner(rest: list[str]) -> tuple[str, list[str]]:
    """Only the command a runner launches can be an installer. Its arguments may mention yarn."""
    options, i = [], 0
    while i < len(rest) and rest[i].startswith("-"):
        option, equals, _ = rest[i].partition("=")
        end = i + 1
        if not equals and (_source(option) or option in ("-p", "--package", "--cache")):
            end += 1
        if _source(option):
            options.extend(rest[i:end])
        i = end
    if i >= len(rest):
        return "", []
    return rest[i].rsplit("/", 1)[-1].partition("@")[0], options + rest[i + 1:]


def command(program: str, rest: list[str], unclear: type[Exception], prefix: list[str] | None = None) -> Asks | None:
    """What this call adds, or None when it installs nothing."""
    if program in RUNNERS:
        program, rest = _runner(rest)
        if program not in MANAGERS:
            return None
    words, folder, i = [], "", 0
    valued = _VALUED | ({"-w"} if program == "npm" else set())
    elsewhere = ""
    for word in prefix or ():
        name, _, value = word.partition("=")
        if name.lower() == "npm_config_registry" and value.rstrip("/") != _PUBLIC:
            elsewhere = name
    while i < len(rest):
        name, has, value = rest[i].partition("=")
        if not rest[i].startswith("-"):
            words.append(rest[i])
        elif (name in valued or _source(name)) and not has:
            i += 1
            value = rest[i] if i < len(rest) else ""
        if _source(name) and not (name.endswith("registry") and value.rstrip("/") == _PUBLIC):
            elsewhere = name
        if name in _FOLDER:
            folder = value
        i += 1
    if words[:1] == ["global"]:
        words = words[1:]
    if words[:1] == ["workspace"] and program == "yarn":  # yarn workspace shop add x
        words = words[2:]
    verb, names = (words[0], words[1:]) if words else ("install" if program == "yarn" else "", [])
    if verb in ("exec", "dlx") and names and names[0] in MANAGERS:
        return command(names[0], rest[rest.index(names[0]) + 1:], unclear, prefix)
    if verb not in _INSTALL | _AS_LISTED or "--dry-run" in rest or {"--help", "-h", "--version", "-v"} & set(rest):
        return None
    if elsewhere:
        raise unclear(f"{elsewhere} can bring it from somewhere other than npm")
    found = Asks(folder=folder)
    if verb in _AS_LISTED or program == "yarn" and verb == "install":
        names = []
    for name in names:
        if name in (".", "./"):
            found.as_listed = True
            continue
        if name.endswith((".tgz", ".tar.gz", ".tar")):
            raise unclear("an archive can't be checked by name on npm")
        try:
            JAVASCRIPT.library(name)
        except ValueError:
            raise unclear("use an npm library name and version. Files, URLs and aliases can't be checked") from None
        found.names.append(name)
    found.as_listed = found.as_listed or not names
    return found


def name(line: str) -> str:
    """'@scope/lib@^1' -> '@scope/lib'. The first @ after the start, because what follows may hold more of them."""
    return line[:1] + line[1:].partition("@")[0]


def canonical(line: str) -> str:
    """Keep the spaces that distinguish a hyphen range from a pre-release."""
    return " ".join(line.split())


def members(root: Path) -> list[Path]:
    """The package.json files of a monorepo's own folders. One install at the top installs what all of them name."""
    patterns: list = []
    try:
        listed = json.loads((root / "package.json").read_bytes()).get("workspaces", [])
        patterns = listed.get("packages", []) if isinstance(listed, dict) else listed
        if not isinstance(patterns, list):
            patterns = []
    except (OSError, ValueError, AttributeError):
        pass
    if (root / "pnpm-workspace.yaml").is_file():
        text = (root / "pnpm-workspace.yaml").read_text(encoding="utf-8", errors="replace")
        patterns = [*patterns, *re.findall(r"(?m)^\s*-\s*['\"]?([^'\"#\s]+)", text)]
    found, excluded = set(), set()
    for pattern in patterns:
        if not isinstance(pattern, str):
            continue
        folder = pattern.removeprefix("!").removeprefix("./").rstrip("/")
        if not folder or folder.startswith("/") or ".." in folder:
            continue
        matches = excluded if pattern.startswith("!") else found
        matches.update(p for p in root.glob(f"{folder}/package.json") if "node_modules" not in p.parts)
    return sorted(found - excluded)


def own_versions(files: list[Path]) -> dict[str, str]:
    """npm may fetch a workspace name from the registry when its local version doesn't fit."""
    versions = {}
    for file in files:
        try:
            data = json.loads(file.read_bytes())
            versions[str(data.get("name", "")).lower()] = str(data.get("version", ""))
        except (OSError, ValueError, AttributeError):
            continue
    return versions


def local(want: str, versions: dict[str, str]) -> bool:
    library = name(want)
    version = versions.get(library.lower())
    spec = want[len(library) + 1:]
    return version is not None and (spec in ("", "*") or JAVASCRIPT.admits(spec, version))


def lines(text: str) -> list[str]:
    """Every library a package.json asks for, as name@version. An unreadable file names none: npm can't install from it either."""
    try:
        data = json.loads(text.removeprefix("\ufeff") or "{}")
    except ValueError:
        return []
    tables = [data.get(name) for name in _LISTS] if isinstance(data, dict) else []
    return list(dict.fromkeys(f"{name}@{spec.strip() or '*'}" for table in tables if isinstance(table, dict) for name, spec in table.items()
                              if isinstance(spec, str) and not spec.startswith("workspace:")))
