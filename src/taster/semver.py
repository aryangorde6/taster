"""npm versions and ranges. Build labels don't affect precedence."""

from __future__ import annotations

import re

_FIELD = r"(?:0|[1-9][0-9]*|[xX*])"
_LABEL = r"[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*"
_VERSION = re.compile(rf"v?({_FIELD}(?:\.{_FIELD}){{0,2}})(?:-({_LABEL}))?(?:\+{_LABEL})?")
_COMPARATOR = re.compile(r"(>=?|<=?|=|~>?|\^)?(.+)")


def _parse(text: str) -> tuple[tuple, int]:
    match = _VERSION.fullmatch(text)
    if not match or len(text) > 256:
        raise ValueError("invalid npm version")
    fields = match[1].split(".")
    numbers = [int(n) for n in fields if n.isdigit()]
    width = len(numbers)
    if any(not n.isdigit() for n in fields[:width]) or match[2] and width != 3:
        raise ValueError("invalid partial version")
    pre = (match[2] or "").split(".") if match[2] else []
    if any(s.isdigit() and len(s) > 1 and s.startswith("0") for s in pre):
        raise ValueError("invalid pre-release number")
    labels = tuple((0, int(s)) if s.isdigit() else (1, s) for s in pre)
    return (tuple(numbers + [0] * (3 - width)), not pre, labels), width


def order(version: str) -> tuple:
    try:
        return _parse(version.strip())[0]
    except ValueError:
        return ((-1,), False, ())


def exact(version: str) -> bool:
    try:
        return _parse(version)[1] == 3
    except ValueError:
        return False


def _group(text: str) -> list[tuple]:
    if not text:
        raise ValueError("empty npm range")
    ends = text.split(" - ")
    if len(ends) == 2:
        return [(">=", *_parse(ends[0])), ("<=", *_parse(ends[1]))]
    parts = re.sub(r"([<>=~^]) +", r"\1", text).split()
    result = []
    for part in parts:
        sign, number = _COMPARATOR.fullmatch(part).groups()
        result.append((sign or "=", *_parse(number)))
    return result


def _ranges(spec: str) -> list[list[tuple]]:
    if spec in ("", "latest"):
        return [_group("*")]
    if len(spec) > 512 or not spec.isprintable():
        raise ValueError("invalid npm range")
    return [_group(" ".join(group.split())) for group in spec.split("||")]


def valid(spec: str) -> bool:
    try:
        _ranges(spec)
        return True
    except ValueError:
        return False


def _fits(have: tuple, sign: str, want: tuple, width: int) -> bool:
    if not width:
        return sign not in ("<", ">")
    if sign.startswith("~"):
        return have >= want and have[0][:min(2, width)] == want[0][:min(2, width)]
    if sign == "^":  # lock the first nonzero field, or all the ones given for ^0.0
        keep = next((i + 1 for i, n in enumerate(want[0]) if n), width)
        return have >= want and have[0][:keep] == want[0][:keep]
    if width < 3 and sign in ("=", ">", "<="):
        have, want = have[0][:width], want[0][:width]
    return {"=": have == want, ">": have > want, ">=": have >= want,
            "<": have < want, "<=": have <= want}[sign]


def admits(spec: str, version: str) -> bool:
    """A pre-release needs an explicit pre-release comparator for that same major.minor.patch."""
    have = order(version)
    if have[0][0] < 0:
        return False
    try:
        for group in _ranges(spec):
            if not have[1] and not any(not v[1] and v[0] == have[0] for _, v, _ in group):
                continue
            if all(_fits(have, *part) for part in group):
                return True
    except ValueError:
        return False
    return False
