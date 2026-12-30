"""Turn what the services say into findings. Each finding says how much it matters and where it came from."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone

from .trial import Package, key

BLOCK, ASK, NOTE = "block", "ask", "note"  # stops it, needs a person, worth knowing
QUIET_YEARS = 2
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
            severity = next((s for r in group if (s := (r.get("database_specific") or {}).get("severity"))), "UNKNOWN").upper()
            summary = " ".join((record.get("summary") or "no summary given").split())[:160]
            fix = _fixed_after(group, package)
            text = f"{package.pin} has a {severity.lower()} security hole: {summary}. " + (f"Fixed in {fix}" if fix else "No fixed version is listed")
            level = BLOCK if severity in ("HIGH", "CRITICAL") else ASK
            found.append(Finding(level, "OSV", text, link, package.name, fix))
    return sorted(found, key=lambda f: next((i for i, word in enumerate(_WORST_FIRST) if word in f.text), len(_WORST_FIRST)))


def repository(package: Package, record: dict, now: datetime | None = None) -> list[Finding]:
    now = now or datetime.now(timezone.utc)
    link, found = record.get("html_url", ""), []
    if record.get("archived"):
        found.append(Finding(ASK, "GitHub", f"{package.name}'s repository is archived: nobody is fixing it any more", link, package.name))
    pushed = datetime.fromisoformat(record["pushed_at"].replace("Z", "+00:00"))
    years = (now - pushed).days / 365.25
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


def page(package: Package, url: str, text: str) -> list[Finding]:
    lines = [line for line in text.splitlines() if line.strip()]
    for line, after in zip(lines, [*lines[1:], ""]):
        if match := _GIVEN_UP.search(line):
            start = max(0, match.start() - 70)
            said = line[start:match.end() + 70]
            if "temporary" in match[0].lower():  # until when is usually in the next line
                said += " " + after[:110]
            quote = " ".join(re.sub(r"[*_`#>\[\]]|\(https?://[^)]*\)", " ", said).split())
            return [Finding(ASK, "Firecrawl", f'{package.name}\'s own page says: "{quote}"', url, package.name)]
    return [Finding(NOTE, "Firecrawl", f"{package.name}'s own page doesn't say it was given up", url, package.name)]


def github_repository(package: Package) -> tuple[str, str] | None:
    """The repository the package's own metadata points to, preferring one with the same name."""
    pairs = []
    for link in package.links:
        match = re.match(r"https?://(?:www\.)?github\.com/([\w.-]+)/([\w.-]+)", link)
        if match and match[1].lower() not in ("sponsors", "orgs", "users"):
            pairs.append((match[1], match[2].removesuffix(".git")))
    return next((p for p in pairs if key(p[1]) == key(package.name)), pairs[0] if pairs else None)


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
    fixes = {
        event["fixed"]
        for record in group for affected in record.get("affected", [])
        if key(affected.get("package", {}).get("name", "")) == key(package.name)
        for span in affected.get("ranges", []) if span.get("type") == "ECOSYSTEM"
        for event in span.get("events", []) if "fixed" in event
    }
    later = [f for f in fixes if order(f) > order(package.version)]
    return min(later, key=order, default="")


def order(version: str) -> tuple[int, ...]:
    """Enough of version ordering to compare releases: 1.26.4 < 2.0. Trailing zeros don't count."""
    numbers = [int(n) for n in re.match(r"v?(\d+(?:\.\d+)*)?", version)[1].split(".")] if re.match(r"v?\d", version) else [0]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers)


def admits(spec: str, version: str) -> bool:
    """Whether a version fits a requirement such as ">=1.2,<3". An empty spec fits everything."""
    have = order(version)
    for part in filter(None, (p.strip() for p in spec.split(","))):
        sign, number = re.match(r"(===|[<>=!~]=|[<>])\s*(.*)", part).groups()
        wild, want = number.endswith(".*"), order(number.removesuffix(".*"))
        width = number.removesuffix(".*").count(".") + 1
        same = _pad(have, width)[:width] == _pad(want, width)[:width] if wild else have == want
        fits = {
            "==": same, "===": same, "!=": not same, ">=": have >= want, "<=": have <= want, ">": have > want, "<": have < want,
            "~=": have >= want and _pad(have, width)[:width - 1] == _pad(want, width)[:width - 1],
        }[sign]
        if not fits:
            return False
    return True


def _pad(numbers: tuple[int, ...], width: int) -> tuple[int, ...]:
    return numbers + (0,) * (width - len(numbers))
