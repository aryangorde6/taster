"""Work out what other projects use instead of a library, from pull requests they really merged.

A web page can recommend anything, and so can a pull request's title. What counts here is that at least two known
Python projects, with different owners, merged the same move. Whatever comes out is still checked and tried like any
other library.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass

from .trial import key

PROJECTS = 2  # this many known projects must have made the same move
KNOWN_STARS = 100
OWN = "Python's own"  # they went back to the standard library, so there is nothing to install

_PULL = re.compile(r"https?://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)/?$")
_FILLER = (r"(?:(?:the|a|an|its|our|new|newer|patched|maintained|actively|upstream|official|modern|safer|secure|faster|lighter|abandoned|"
           r"unmaintained|vulnerable|deprecated|insecure)\s+)*")
_NAME = _FILLER + r"(?:[\w.-]+/)?(?P<new>[A-Za-z0-9][\w.-]*)"
_THING = r"(?:\s+(?:dependency|dependencies|library|package|module|usage|dep))?"
_SWITCH = r"\b(?:replac|migrat|switch|swap|mov|chang|convert|port|transition)\w*\b"
_DROP = r"\b(?:drop|remov|deprecat|ditch)\w*\b"
_BETWEEN = r"(?:(?!\b(?:with|by|to|into)\b|->|→|=>)[^.;])*?"  # after one of these words comes what they moved to, not from
_AND_MORE = r"(?:\s*(?:,|&|\+|\band\b)\s*(?!(?:use|using|switch|switching|move|moving)\b)[\w.-]+)*"  # "replace a and b with c"
_STANDARD = re.compile(r"^(?:the\s+)?(?:pythons?3?\s+)?(?:own\s+)?(?:standard|stdlib|std|built-?in|native)\b", re.I)
_CLEARLY = r"in favou?r of|->|→|=>|(?:and|,)\s+(?:use|using|switch to|switching to|move to|moving to)"
_LEADS_TO = rf"(?:with|by|to|for|{_CLEARLY})"
_NOT_NAMES = {"python", "pythons", "use", "using", "support", "something", "another", "other", "custom", "own", "internal", "latest", "version",
              "fix", "make", "avoid", "allow", "get", "reduce", "improve", "address", "testing", "tests", "native", "it", "its", "this", "that",
              "simplify", "speed", "performance", "security", "compatibility", "maintainability", "consistency", "clarity", "reasons", "better",
              "enable", "resolve", "remove", "keep", "prevent", "ensure", "handle", "match", "work", "be", "a", "an", "the", "and", "or"}


@dataclass(frozen=True)
class Move:
    new: str
    project: str
    link: str


@dataclass(frozen=True)
class Option:
    name: str
    projects: tuple[dict, ...]  # who moved to it: name, stars and the pull request, best known first


def read(old: str, hits: list[dict]) -> list[Move]:
    """The moves away from `old` in these search results. Only merged pull requests count."""
    moves = {}
    for hit in hits:
        pull = _PULL.match(hit.get("url", ""))
        head = {}
        for name, value in re.findall(r"(?m)^- (State|Repository|Number): (\S+)\s*$", hit.get("text", "")):
            head.setdefault(name, value)  # the first line is GitHub's; a later one may be the author's own text
        if not pull or head.get("State") != "merged" or head.get("Number", "#" + pull[2]) != "#" + pull[2]:
            continue
        new = _new_name(old, hit.get("title", ""))
        if new:
            project = head.get("Repository", pull[1])  # the page says where a renamed project is now
            moves.setdefault((key(new), project.lower()), Move(new, project, hit["url"]))
    return list(moves.values())


def rank(moves: list[Move], records: list[dict]) -> tuple[list[Option], Option | None]:
    """What enough known projects moved to, most of them first, and apart from that whether Python's own tools did."""
    known = {r["name"].lower(): r for r in records if r["stars"] >= KNOWN_STARS and r["language"] == "Python" and not r["fork"]}
    groups: dict[str, dict[str, dict]] = {}
    names: dict[str, list[str]] = {}
    for move in moves:
        record = known.get(move.project.lower())
        if not record:
            continue
        owner, mover = record["name"].split("/")[0].lower(), {"name": record["name"], "stars": record["stars"], "link": move.link}
        group = groups.setdefault(key(move.new), {})
        if owner not in group or group[owner]["stars"] < mover["stars"]:  # one vote for each owner
            group[owner] = mover
        names.setdefault(key(move.new), []).append(move.new)
    options = [
        Option(max(set(names[k]), key=names[k].count), tuple(sorted(group.values(), key=lambda m: -m["stars"])))
        for k, group in groups.items() if len(group) >= PROJECTS
    ]
    options.sort(key=lambda o: (-len(o.projects), -o.projects[0]["stars"]))
    return [o for o in options if o.name != OWN], next((o for o in options if o.name == OWN), None)


def _new_name(old: str, title: str) -> str:
    title = " ".join(re.sub(r"[`\"*]|['’](?=s\b)|(?<!\w)['’]|['’](?!\w)", "", title).split())
    was = r"(?<![\w@/.-])" + r"[-_. ]?".join(map(re.escape, re.split(r"[-_.]+", old))) + r"(?![\w/-])"
    source = rf"{was}{_THING}{_AND_MORE}"
    after = re.search(rf"(?:{_SWITCH}{_BETWEEN}{source}\s*{_LEADS_TO}|{_DROP}{_BETWEEN}{source}\s*(?:{_CLEARLY})"
                      rf"|^(?:[\w()/-]+:\s*)?from\s+{was}{_THING}\s+to|^{was}\s*(?:->|→|=>))\s*(?P<rest>.+)", title, re.I)
    if after:
        if _STANDARD.match(after["rest"]):
            return OWN
        found = re.match(_NAME, after["rest"], re.I)
    else:
        found = re.search(
            rf"\b(?:us|adopt|prefer|depend|switch|mov|migrat|chang)\w*\s+(?:on\s+|to\s+|over to\s+)?{_NAME}\s+(?:\w+\s+)?"
            rf"(?:as (?:a |an |the )?(?:drop-?in )?(?:replacement|alternative|substitute) (?:for|to|of)|instead of|in place of|in lieu of|"
            rf"rather than|over)\s+{_FILLER}{was}", title, re.I) or re.search(
            rf"\b(?:switch|mov|migrat|chang|convert)\w*\s+to\s+{_NAME}\s+from\s+{was}", title, re.I)
    if not found:
        return ""
    new = re.sub(r"\.io$", "", found["new"].rstrip(".-_"))
    if key(new) == key(old) or new.lower() in _NOT_NAMES or re.fullmatch(r"v?\d[\d.]*|cve-.*", new, re.I):
        return ""
    return OWN if new.lower().split(".")[0] in sys.stdlib_module_names else new
