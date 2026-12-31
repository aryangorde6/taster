"""Compare Python versions the way pip does (PEP 440), so 2.0rc1 comes before 2.0 and 1!1.0 after 99.0."""

from __future__ import annotations

import re
from math import inf

_VERSION = re.compile(
    r"v?(?:(?P<epoch>\d+)!)?(?P<release>\d+(?:\.\d+)*)"
    r"(?:[-_.]?(?P<pre>alpha|a|beta|b|preview|pre|c|rc)[-_.]?(?P<pre_n>\d*))?"
    r"(?:-(?P<post_only>\d+)|[-_.]?(?P<post>post|rev|r)[-_.]?(?P<post_n>\d*))?"
    r"(?:[-_.]?(?P<dev>dev)[-_.]?(?P<dev_n>\d*))?"
    r"(?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?", re.I)
_STAGE = {"a": 0, "alpha": 0, "b": 1, "beta": 1}  # anything else before a release is a candidate


def order(version: str) -> tuple:
    """A value that sorts versions. Trailing zeros don't count. One that can't be read sorts before all others."""
    found = _VERSION.fullmatch(version.strip())
    if not found:
        return (-1, (), (), 0, 0, ())
    release = tuple(int(n) for n in found["release"].split("."))
    while len(release) > 1 and release[-1] == 0:
        release = release[:-1]
    post = int(found["post_only"] or found["post_n"] or 0) if found["post_only"] or found["post"] else -1
    dev = int(found["dev_n"] or 0) if found["dev"] else inf
    if found["pre"]:
        stage = (0, _STAGE.get(found["pre"].lower(), 2), int(found["pre_n"] or 0))
    else:  # 1.0.dev1 comes before 1.0a1, and both before 1.0
        stage = (-1,) if found["dev"] and post < 0 else (1,)
    local = tuple((1, int(p), "") if p.isdigit() else (0, 0, p.lower()) for p in re.split(r"[-_.]", found["local"] or "") if p)
    return (int(found["epoch"] or 0), release, stage, post, dev, local)


def admits(spec: str, version: str) -> bool:
    """Whether a version fits a requirement such as ">=1.2,<3". An empty spec fits everything."""
    for part in filter(None, (p.strip() for p in spec.split(","))):
        sign, number = re.match(r"(===|[<>=!~]=|[<>])\s*(.*)", part).groups()
        have, want = order(version), order(number.removesuffix(".*"))
        if not want[5]:
            have = (*have[:5], ())  # 1.0+cu121 counts as 1.0, unless the requirement names a local build too
        written = _VERSION.match(number)
        width = written["release"].count(".") + 1 if written else 1
        same = have[0] == want[0] and _pad(have[1], width) == _pad(want[1], width) if number.endswith(".*") else have == want
        early = have[2] != (1,) or have[4] != inf  # a pre-release or a development version
        fits = {
            "==": same, "===": same, "!=": not same, ">=": have >= want, "<=": have <= want,
            ">": have > want and not (have[:3] == want[:3] and have[3] >= 0 > want[3]),
            "<": have < want and not (early and have[:2] == want[:2] and want[2] == (1,) and want[4] == inf),
            "~=": have >= want and have[0] == want[0] and _pad(have[1], width - 1) == _pad(want[1], width - 1),
        }[sign]
        if not fits:
            return False
    return True


def _pad(numbers: tuple[int, ...], width: int) -> tuple[int, ...]:
    return (numbers + (0,) * width)[:width]
