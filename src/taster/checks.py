"""Turn what the services say into findings. Each finding says how much it matters and where it came from."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone

from .kinds import JAVASCRIPT
from .trial import Package
from .versions import order

BLOCK, ASK, NOTE = "block", "ask", "note"  # stops it, needs a person, worth knowing
QUIET_YEARS = 2
_SEVERITY = ("LOW", "MODERATE", "MEDIUM", "HIGH", "CRITICAL")
_WORST_FIRST = ("is listed as malicious", " has a critical ", " has a high ")


@dataclass(frozen=True)
class Finding:
    level: str
    source: str
    text: str
    link: str = ""
    package: str = ""
    fixed_in: str = ""  # a later version without this problem, when one is known


def holes(packages: list[Package], answers: dict[tuple[str, str], list[dict]]) -> list[Finding]:
    found = []
    for package in packages:
        for group in _same_hole(answers[(package.name, package.version)]):
            record = next((r for r in group if r["id"].startswith("GHSA-")), group[0])
            link = f"https://osv.dev/vulnerability/{record['id']}"
            if any(r["id"].startswith("MAL-") for r in group):
                found.append(Finding(BLOCK, "OSV", f"{package.pin} is listed as malicious", link, package.name))
                continue
            named = [str((r.get("database_specific") or {}).get("severity") or "").upper() for r in group]
            severity = max((s for s in named if s in _SEVERITY), key=_SEVERITY.index, default="UNKNOWN")  # two lists may rate one hole differently
            summary = " ".join((record.get("summary") or "no summary given").split())[:160]
            fix = _fixed_after(group, package)
            text = f"{package.pin} has a {severity.lower()} security hole: {summary}. " + (f"Fixed in {fix}" if fix else "No fixed version is listed")
            level = BLOCK if severity in ("HIGH", "CRITICAL") else ASK
            found.append(Finding(level, "OSV", text, link, package.name, fix))
    return sorted(found, key=lambda f: next((i for i, word in enumerate(_WORST_FIRST) if word in f.text), len(_WORST_FIRST)))


def withdrawn(package: Package) -> list[Finding]:
    """A release its makers took back ("yanked"). pip still installs it when it is asked for by number."""
    if package.deprecated:
        words = " ".join(package.deprecated.split())[:400]
        return [Finding(BLOCK, "npm", f"{package.pin} was deprecated by its makers: {words}",
                        package.kind.page(package.name), package.name)]
    if not package.yanked:
        return []
    return [Finding(ASK, "PyPI", f"{package.pin} was withdrawn (yanked) by its makers", f"https://pypi.org/project/{package.name}/{package.version}/", package.name)]


def repository(package: Package, record: dict, now: datetime | None = None) -> list[Finding]:
    now = now or datetime.now(timezone.utc)
    link, found = record.get("html_url", ""), []
    if record.get("archived"):
        found.append(Finding(ASK, "GitHub", f"{package.name}'s repository is archived: nobody is fixing it any more", link, package.name))
    try:
        pushed = datetime.fromisoformat(record["pushed_at"].replace("Z", "+00:00"))
        years = (now - pushed).days / 365.25
    except (KeyError, AttributeError, ValueError, TypeError):
        pushed, years = None, 0
        found.append(Finding(ASK, "GitHub", f"GitHub doesn't say when {package.name}'s code last changed", link, package.name))
    if years >= QUIET_YEARS and not record.get("archived"):
        found.append(Finding(ASK, "GitHub", f"{package.name}'s code hasn't changed for {years:.1f} years", link, package.name))
    if not (record.get("license") or {}).get("spdx_id"):
        found.append(Finding(ASK, "GitHub", f"GitHub sees no licence for {package.name}", link, package.name))
    if not found:
        stars, day = record.get("stargazers_count", 0), pushed.strftime("%-d %b %Y")
        found.append(Finding(NOTE, "GitHub", f"{package.name} is looked after: last change {day}, {stars:,} stars", link, package.name))
    return found


_GIVEN_UP = re.compile(
    r"no longer (being )?(actively )?(maintained|supported|developed)|\bunmaintained\b|not (actively )?maintained"
    r"|(project|package|library|module) (is|has been) (now )?(deprecated|abandoned|discontinued|retired)"
    r"|this is a temporary fork|(be|is) the last (version|release) of|development (will )?continues? (with|in|at)\b|superseded by", re.I)
_MARKUP = re.compile(r"[*_`#>\[\]]|\(https?://[^)]*\)")
_OLDER = re.compile(r"(?P<python>\b(?:c?python|pypy|django|node)\b[^.]*?)?(?P<before>\b(?:before|below|older than|prior to|earlier than|up to|<)\s*)?"
                    r"(?:\b(?:versions?|releases?|v)\s*)?(?<![\d.])v?(?P<number>\d+(?:\.\d+)*)(?:\.x)?[^.\d]*$", re.I)


# The one word before "is unmaintained", when it is written like a name: a capital letter in the middle of a sentence.
_SUBJECT = re.compile(r"[a-z,(]\s+\(?(?:that\s+)?([A-Z][\w.@/-]*)\s+(?:is|was|has been)\s*(?:now\s+|officially\s+|currently\s+)*$")
_NOT_A_LIBRARY = {"it", "this", "that", "which", "development", "maintenance", "support", "work", "project", "package", "library", "module",
                  "repository", "repo", "code", "github", "npm", "pypi"}


def page(package: Package, url: str, text: str) -> list[Finding]:
    """What a library's page says about its future. A sentence often runs over several lines, so whole paragraphs are read."""
    paragraphs = [" ".join(_MARKUP.sub(" ", p).split()) for p in re.split(r"\n\s*\n", text)]
    paragraphs = [p for p in paragraphs if p]
    for words, after in zip(paragraphs, [*paragraphs[1:], ""]):
        for match in _GIVEN_UP.finditer(words):
            if _about_an_older_one(words[:match.start()], package) or _about_another(words[:match.start()], match[0], package):
                continue
            quote = words[max(0, match.start() - 70):match.end() + 70]
            if "temporary" in match[0].lower():  # until when is usually in the next sentence
                quote = words[max(0, match.start() - 70):match.end() + 180]
                quote += " " + after[:110] if match.end() + 180 >= len(words) else ""
            return [Finding(ASK, "Firecrawl", f'{package.name}\'s own page says: "{quote.strip()}"', url, package.name)]
    return [Finding(NOTE, "Firecrawl", f"{package.name}'s own page doesn't say it was given up", url, package.name)]


def _about_another(before: str, notice: str, package: Package) -> bool:
    """Whether the sentence names another library: got's page says "Note that Request is unmaintained"."""
    named = _SUBJECT.search(before + (re.match(r"\s*(?:is|was|has been)\b", notice) or [""])[0])
    if not named or named[1].lower() in _NOT_A_LIBRARY:
        return False
    plain = lambda text: re.sub(r"[^a-z0-9]", "", text.lower())  # noqa: E731
    own = plain(package.name) + " " + " ".join(plain(link) for link in package.links)  # xlsx lives in the repository "sheetjs"
    return plain(named[1]) not in own


def _about_an_older_one(before: str, package: Package) -> bool:
    """Whether the sentence is about something else: "versions before 2.0 are no longer supported", or "Python 3.8 is"."""
    named = _OLDER.search(re.split(r"(?<!\d)[.!?]\s|[.!?]\s(?=[A-Z])", before)[-1])
    if not named:
        return False
    if named["python"]:
        return True
    old, version, order = named["number"], package.version, package.kind.order
    if named["before"]:
        return order(version) >= order(old)
    return order(version) > order(old) and not package.kind.admits(old if package.kind is JAVASCRIPT else f"=={old}.*", version)


def github_repository(package: Package) -> tuple[str, str] | None:
    """The repository the package's own metadata points to, preferring one with the same name."""
    pairs = []
    for link in package.links:
        if package.kind is JAVASCRIPT:
            link = re.sub(r"^(?:git\+)?(?:ssh://git@|git://|git@)?github\.com[:/]|^github:", "https://github.com/", link.removeprefix("git+"))
        match = re.match(r"https?://(?:www\.)?github\.com/([\w.-]+)/([\w.-]+)", link)
        if match and match[1].lower() not in ("sponsors", "orgs", "users"):
            pairs.append((match[1], match[2].removesuffix(".git")))
    key = package.kind.key
    return next((p for p in pairs if key(p[1]) == key(package.name.rsplit("/", 1)[-1])), pairs[0] if pairs else None)


def _same_hole(records: list[dict]) -> list[list[dict]]:
    """OSV often lists one hole twice (GHSA and PYSEC). Group records that name each other."""
    groups: list[tuple[set[str], list[dict]]] = []
    for record in records:
        if record.get("withdrawn"):
            continue
        names, members = {record["id"], *record.get("aliases", [])}, [record]
        for group in [g for g in groups if g[0] & names]:
            groups.remove(group)
            names |= group[0]
            members = group[1] + members
        groups.append((names, members))
    return [members for _, members in groups]


def _fixed_after(group: list[dict], package: Package) -> str:
    key, order = package.kind.key, package.kind.order
    types = {"ECOSYSTEM", "SEMVER"} if package.kind is JAVASCRIPT else {"ECOSYSTEM"}
    fixes = {
        event["fixed"]
        for record in group for affected in record.get("affected", [])
        if key(affected.get("package", {}).get("name", "")) == key(package.name)
        if affected["package"].get("ecosystem", package.kind) == package.kind
        for span in affected.get("ranges", []) if span.get("type") in types
        for event in span.get("events", []) if "fixed" in event
    }
    later = [f for f in fixes if order(f) > order(package.version)]
    return min(later, key=order, default="")
